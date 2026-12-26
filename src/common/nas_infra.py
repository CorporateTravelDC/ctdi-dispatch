"""common/nas_infra.py -- NAS disruption tripwire I/O (spec v4 sections 3-7 and 9; 2026-12-12, approved under the code
freeze). Pure logic lives in common/nas_disruption.py; this module reads the stores, writes the 0103 tables and
pushes through the `nasinfra` family.

Writers called from the ingest handlers (fail-soft, never raise into a handler):
  episodes_from_transitions(rows)   common.nas_status.record_transitions hook: 11.1 STDDS link failures (stdds_link,
                                    stdds_ls) and 11.2 held TBFM DNs (tbfm_iface) become nas_infra_errors episodes
  store_advisory(...)               TFMS general advisories (ATCSCC ADVZY) -> nas_advisories
  store_datis(...)                  each new D-ATIS broadcast -> datis_history

The 10-minute run (scripts/platform-sentinel.py nas-tripwire; corporatetraveldc-nas-tripwire.timer) samples breadth,
evaluates every trigger, applies the own-feed gate, opens / upgrades / closes the one event, sends unpushed episodes
through their zone topics (non-escalating tier) and writes a report beside the other sentinels'.

Topics (section 7): nasinfra-alerts plus nasinfra-<zone> from shared.sector_coalesce._ARTCC_GROUPS. Episodes go
to their zone topic only when shared.sector_coalesce classifies them escalating (the escalating-only gate); an
event opening goes out on its zone topics and nasinfra-alerts (NATIONAL: nasinfra-alerts once, never per zone).
Every push carries kind= for the push parity gate (common/push_policy_registry.py, vertical 'nas').
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import re
import time
from pathlib import Path

from common import nas_disruption as nd

log = logging.getLogger(__name__)

NAME = "nas-tripwire"
FAMILY = "nasinfra"
VERTICAL = "nas"
FAILURE_STATES = frozenset({"FAILED", "UNAVAILABLE", "DEGRADED", "OFFLINE", "DN", "DOWN"})
STDDS_LINK_FIELDS = frozenset({"rollup", "linkStatus", "connectionStatus", "serviceStatus"})
SWIM_FEEDS = ("fdps", "stdds", "tfms", "fns", "tbfm", "itws", "tfdm")
FEED_STALE_S = 10 * 60
FAILOVER_STATE = Path("/var/lib/corporatetraveldc/net-failover-watch/state")
LOAD_GUARD_STATE = Path("/var/lib/corporatetraveldc/thermal_ingest_guard_state.json")
EPISODE_PUSH_BATCH = 200
DETAIL_MAX = 4000

RETENTION_DAYS = {"nas_breadth_samples": 35, "datis_history": 35, "nas_infra_errors": 90,
                  "nas_disruption_signals": 90, "nas_advisories": 90, "nas_status_transitions": 90,
                  "tbfm_release_changes": 90, "tbfm_release_plans": 90}
_TIME_COL = {"nas_breadth_samples": "sampled_at", "datis_history": "seen_at", "nas_infra_errors": "occurred_at",
             "nas_disruption_signals": "at", "nas_advisories": "received_at", "nas_status_transitions": "received_at",
             "tbfm_release_changes": "received_at", "tbfm_release_plans": "received_at"}


def _ensure(c) -> None:
    from common import db_backend
    if db_backend.backend() == "postgres":
        return                                                     # pg_schema/0103_nas_disruption.sql
    c.execute("""CREATE TABLE IF NOT EXISTS nas_infra_errors (
        id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL, facility TEXT NOT NULL, system TEXT NOT NULL,
        state TEXT, occurred_at REAL NOT NULL, last_report_at REAL NOT NULL, n_reports INTEGER NOT NULL DEFAULT 1,
        detail TEXT, pushed_at REAL, episode_key TEXT NOT NULL UNIQUE)""")
    c.execute("""CREATE TABLE IF NOT EXISTS nas_disruption_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT, level TEXT NOT NULL, opened_at REAL NOT NULL, closed_at REAL,
        triggers TEXT, summary TEXT, last_signal_at REAL)""")
    c.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_nas_disruption_events_open ON nas_disruption_events((1)) "
              "WHERE closed_at IS NULL")
    c.execute("""CREATE TABLE IF NOT EXISTS nas_disruption_signals (
        id INTEGER PRIMARY KEY AUTOINCREMENT, trigger TEXT NOT NULL, signal_key TEXT NOT NULL, level TEXT,
        at REAL NOT NULL, our_feed INTEGER NOT NULL DEFAULT 0, event_id INTEGER, detail TEXT,
        UNIQUE (trigger, signal_key))""")
    c.execute("""CREATE TABLE IF NOT EXISTS nas_breadth_samples (
        id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, sampled_at REAL NOT NULL, sites INTEGER NOT NULL,
        site_list TEXT, UNIQUE (kind, sampled_at))""")
    c.execute("""CREATE TABLE IF NOT EXISTS nas_advisories (
        id INTEGER PRIMARY KEY AUTOINCREMENT, advisory_number TEXT, facilities TEXT, title TEXT, body TEXT,
        received_at REAL NOT NULL, advisory_key TEXT NOT NULL UNIQUE)""")
    c.execute("""CREATE TABLE IF NOT EXISTS datis_history (
        id INTEGER PRIMARY KEY AUTOINCREMENT, airport TEXT NOT NULL, atis_code TEXT, body TEXT, seen_at REAL NOT NULL,
        history_key TEXT NOT NULL UNIQUE)""")


def _json(d) -> str | None:
    if d is None:
        return None
    try:
        return json.dumps(d, sort_keys=True, default=str)[:DETAIL_MAX]
    except (TypeError, ValueError):
        return None


def _loads(s) -> dict:
    if isinstance(s, dict):
        return s
    try:
        v = json.loads(s or "{}")
        return v if isinstance(v, dict) else {}
    except (TypeError, ValueError):
        return {}


def _hash(*parts) -> str:
    import hashlib
    return hashlib.sha256("|".join(str(p or "") for p in parts).encode()).hexdigest()[:20]


# ---------------------------------------------------------------------------------------------- episode writers

def record_episode(source: str, facility: str, system: str, state: str | None, at: float,
                   detail: dict | None = None, episode_key: str | None = None) -> bool:
    """Upsert one failure episode (source|facility|system|30-min bucket). A repeat in the same bucket only bumps
    n_reports and last_report_at. Never raises."""
    if not source or not facility or not system:
        return False
    key = episode_key or f"{source}|{facility}|{system}|{nd.bucket(at)}"
    try:
        from common import db
        with db.conn() as c:
            _ensure(c)
            c.execute("""INSERT INTO nas_infra_errors (source, facility, system, state, occurred_at, last_report_at,
                         n_reports, detail, episode_key) VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?)
                         ON CONFLICT (episode_key) DO UPDATE SET n_reports = nas_infra_errors.n_reports + 1,
                         last_report_at = excluded.last_report_at, state = excluded.state""",
                      (source, facility, system, state, at, at, _json(detail), key))
        return True
    except Exception as e:   # noqa: BLE001 -- a handler must never fail on the episode table
        log.warning("nas_infra: episode %s/%s not stored (%s)", source, facility, type(e).__name__)
        return False


def episodes_from_transitions(rows: list[dict]) -> int:
    """common.nas_status hook: fold the 11.1 / 11.2 failure transitions into nas_infra_errors. Transitions keep
    being written as before; this only adds the episode rows."""
    n = 0
    for r in rows or ():
        src, st = r.get("source"), (r.get("new_state") or "").upper()
        detail = _loads(r.get("detail"))
        t = r.get("source_time") or r.get("received_at") or time.time()
        if src == "tbfm_iface":
            if detail.get("episode") != "open":
                continue
            n += record_episode("tbfm_iface", r["facility"], r["field"], st or "DN", t,
                                {"ifs": detail.get("ifs"), "ift": r.get("system"), "dn_since": detail.get("dn_since")})
        elif src == "stdds_ls":
            if st not in FAILURE_STATES:
                continue
            key = detail.get("episode_key")
            link = detail.get("link") or r["field"].removeprefix("ls:")
            n += record_episode("stdds_link", r["facility"], link, st, t,
                                {"title": detail.get("title"), "severity": detail.get("severity"), "via": "LS"},
                                episode_key=key)
        elif src == "stdds_link":
            if r.get("field") not in STDDS_LINK_FIELDS or st not in FAILURE_STATES:
                continue
            fac = detail.get("facility") or r["facility"]
            from common import stdds_ismc
            n += record_episode("stdds_link", fac, r["facility"], st, t,
                                {"field": r.get("field"), "service": detail.get("service"), "via": "ISMC"},
                                episode_key=stdds_ismc.episode_key("stdds_link", fac, r["facility"], t))
    return n


def store_advisory(number: str | None, facilities: str | None, title: str | None, body: str | None,
                   now: float | None = None) -> bool:
    """One ATCSCC general advisory; a verbatim rebroadcast is a no-op (number + content hash)."""
    now = time.time() if now is None else now
    try:
        from common import db
        with db.conn() as c:
            _ensure(c)
            c.execute("""INSERT INTO nas_advisories (advisory_number, facilities, title, body, received_at, advisory_key)
                         VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (advisory_key) DO NOTHING""",
                      (number, (facilities or "")[:400], (title or "")[:400], (body or "")[:8000], now,
                       f"{number or '-'}|{_hash(title, body)}"))
        return True
    except Exception as e:   # noqa: BLE001
        log.warning("nas_infra: advisory not stored (%s)", type(e).__name__)
        return False


def store_datis(airport: str, atis_code: str | None, body: str | None, now: float | None = None) -> bool:
    """One D-ATIS broadcast per (airport, code, text); repeats are no-ops."""
    if not airport:
        return False
    now = time.time() if now is None else now
    try:
        from common import db
        with db.conn() as c:
            _ensure(c)
            c.execute("""INSERT INTO datis_history (airport, atis_code, body, seen_at, history_key)
                         VALUES (?, ?, ?, ?, ?) ON CONFLICT (history_key) DO NOTHING""",
                      (airport, atis_code, (body or "")[:8000], now, f"{airport}|{atis_code or '-'}|{_hash(body)}"))
        return True
    except Exception as e:   # noqa: BLE001
        log.warning("nas_infra: D-ATIS history not stored (%s)", type(e).__name__)
        return False


# ---------------------------------------------------------------------------------------------- readers

def _rows(c, sql: str, args: tuple = ()) -> list[dict]:
    return [dict(r) for r in c.execute(sql, args).fetchall()]


def _iso_epoch(v) -> float | None:
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    import datetime as dt
    try:
        return dt.datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def read_feed_health(c, now: float) -> tuple[dict, dict]:
    """(health per feed, heartbeat epoch per feed) from feed_state 'push:<feed>' rows."""
    health, beats = {}, {}
    for r in _rows(c, "SELECT feed_name, fetched_at, error, consecutive_failures FROM feed_state "
                      "WHERE feed_name LIKE 'push:%'"):
        feed = r["feed_name"].split(":", 1)[1]
        if feed not in SWIM_FEEDS:
            continue
        t = r.get("fetched_at")
        beats[feed] = float(t) if t else None
        health[feed] = {"stale": not t or now - float(t) > FEED_STALE_S,
                        "reconnecting": bool(r.get("error")) or (r.get("consecutive_failures") or 0) > 0}
    return health, beats


def read_failover() -> bool:
    try:
        for line in FAILOVER_STATE.read_text().splitlines():
            if line.startswith("failed_over="):
                return line.split("=", 1)[1].strip() in ("1", "true", "yes")
    except OSError:
        pass
    return False


def read_load_tier() -> int:
    try:
        return int(json.loads(LOAD_GUARD_STATE.read_text()).get("tier") or 0)
    except (OSError, ValueError, TypeError):
        return 0


def read_gs_report() -> dict | None:
    try:
        from common import platform_sentinels as ps
        return json.loads((ps.REPORTS_DIR / "ground-stop-tripwire.json").read_text())
    except (OSError, ValueError, ImportError):
        return None


def _breadth_sites(c, now: float) -> dict[str, list[str]]:
    since = now - nd.WINDOW_S
    out: dict[str, list[str]] = {k: [] for k in nd.KINDS}
    for r in _rows(c, "SELECT source, facility, system FROM nas_infra_errors WHERE last_report_at >= ?", (since,)):
        if r["source"] == "stdds_link":
            out["link"].append(r["facility"])
        elif r["source"] == "tbfm_iface":
            out["tbfm"].append(f"{r['facility']}:{r['system']}")
    for r in _rows(c, "SELECT facility, field, new_state FROM nas_status_transitions WHERE source = 'eram_status' "
                      "AND received_at >= ?", (since,)):
        want = nd.ERAM_EVENT_FIELDS.get(r["field"], False)
        st = (r.get("new_state") or "").upper()
        if want is False or (want is not None and st not in want):
            continue
        out["centre"].append(r["facility"])
    for r in read_restrictions(c, now, nd.WINDOW_S):
        if nd.COMMS_REASON_RX.search(r["reason"]) or r["reason"].upper().startswith("EQ"):
            out["eq"].append(r["facility"])
    try:
        for r in _rows(c, "SELECT artcc FROM tbfm_release_changes WHERE received_at >= ? AND new_apreq = 'MANUAL' "
                          "AND (prev_apreq IS NULL OR prev_apreq <> 'MANUAL')", (since,)):
            out["release"].append(r["artcc"])
    except Exception:   # noqa: BLE001 -- before 0101 lands the table may be missing
        pass
    return {k: sorted(set(v)) for k, v in out.items()}


def read_restrictions(c, now: float, window_s: float) -> list[dict]:
    """TFMS restrictions / stops stored in nas_programs since `window_s` ago: {facility, reason, start}."""
    out = []
    for r in _rows(c, "SELECT facility, raw_json, fetched_at FROM nas_programs WHERE fetched_at >= ? "
                      "AND source IN ('tfms', 'swim_tfms')", (now - max(window_s, 3600),)):
        raw = _loads(r.get("raw_json"))
        reason = str(raw.get("reason") or "")
        fac = (raw.get("issuing_facility") or r.get("facility") or "").strip().upper()
        start = raw.get("start_time") or r.get("fetched_at")
        if fac and start is not None:
            out.append({"facility": fac, "reason": reason, "start": float(start)})
    return out


# 2026-12-14: new sample kinds for the actual-movement counts, so their trailing baseline never mixes in the old
# flight_events counts ("departures"/"arrivals", left as history). The collapse rule stays silent until three days of
# the new counts exist at the time of day being judged.
DEP_KIND, ARR_KIND = "departures_actual", "arrivals_actual"
TRAILING_MIN_DAYS = 3


def _flight_counts(c, now: float) -> tuple[int, int]:
    """Actual takeoffs / landings in the last 30 min, from TFMS departure/arrival messages (common.flight_movements).

    2026-12-14 (spec v4): this used to count flight_events rows with a departure time in the window; 88% of those rows
    carry none, so the count was thin and noisy and fired a false NAS WATCH (04:31 ET). The airline OOOI times are no
    better for this: they are revised estimates, and a held flight keeps a past one. The rows that fall out of the
    retention window are pruned here (one cheap DELETE on the time index every 10 minutes)."""
    from common import flight_movements
    flight_movements.prune(c, now)
    return flight_movements.counts(c, now, nd.WINDOW_S)


def _trailing(c, kind: str, now: float, days: int = 7, min_days: int = 1) -> float | None:
    """Mean of the kind's samples at this time of day (+/-1 h) over the previous `days`; None below 3 samples or when
    they come from fewer than `min_days` distinct days (one day's samples are one day, not a baseline)."""
    rows = _rows(c, "SELECT sampled_at, sites FROM nas_breadth_samples WHERE kind = ? AND sampled_at >= ? "
                    "AND sampled_at < ?", (kind, now - days * 86400, now - 3600))
    tod = now % 86400
    hits = [r for r in rows
            if min(abs(r["sampled_at"] % 86400 - tod), 86400 - abs(r["sampled_at"] % 86400 - tod)) <= 3600]
    if len(hits) < 3 or len({int((now - r["sampled_at"] + 3600) // 86400) for r in hits}) < min_days:
        return None
    return sum(r["sites"] for r in hits) / len(hits)


# ---------------------------------------------------------------------------------------------- ops-plan rules

def tracon_map(c) -> dict[str, str]:
    """airport (FAA id) -> its TRACON, from the NASR reference (0104). Empty when NASR is not loaded."""
    try:
        return {r["nasr_id"]: r["tracon"] for r in _rows(c, "SELECT tracon, nasr_id FROM nasr_tracon_airports")}
    except Exception:   # noqa: BLE001 -- not loaded yet (or the sqlite test double): constraints by TRACON uncredited
        return {}


def prior_programs_fn(c, now: float):
    """R3's history: program advisories (ground delay program or ground stop, not a cancellation) that name the
    airport, issued in the same hour of the week (+/-1 h) over the previous days, the last 12 h excluded.

    2026-12-15 (spec v4 backtest): this read nas_programs, which keeps one row per program at its LAST fetch time. The
    archive replay showed that is not a start time, and the rule fired on ordinary days (12-13, 12-14). The advisory
    archive (nas_advisories) has each program advisory at the time it was issued. None (no pattern yet, so R3 never
    fires) until the archive spans the whole window: about 28 days after it began."""
    from common import ops_plan as op
    try:
        oldest = (dict(c.execute("SELECT MIN(received_at) AS m FROM nas_advisories").fetchone() or {}) or {}).get("m")
    except Exception:   # noqa: BLE001
        oldest = None
    cache: dict[int, list[tuple[str, int]]] = {}

    def _programs(days: int) -> list[tuple[str, int]]:
        if days not in cache:
            out = []
            for r in _rows(c, "SELECT title, facilities, received_at FROM nas_advisories WHERE received_at >= ? "
                              "AND received_at < ?", (now - days * 86400, now - 12 * 3600)):
                title = (r["title"] or "").upper()
                if not op.PROGRAM_RX.search(title) or _CANCEL_RX.search(title):
                    continue
                d = dt.datetime.fromtimestamp(float(r["received_at"]), tz=dt.timezone.utc)
                out.append((f" {title} {(r['facilities'] or '').upper()} ".replace("/", " "), d.weekday() * 24 + d.hour))
            cache[days] = out
        return cache[days]

    def prior(airport: str, how: int, days: int):
        if not oldest or now - float(oldest) < days * 86400:
            return None
        names = {airport.upper(), "K" + airport.upper()}
        return sum(1 for text, h in _programs(days)
                   if any(f" {n} " in text for n in names) and min(abs(h - how), 168 - abs(h - how)) <= 1)
    return prior


_CANCEL_RX = re.compile(r"\b(CNX|CNXL|CANCEL(?:LED|LATION)?)\b")


class WxReports:
    """ops_plan's weather reader over wx_reports (NWWS METAR/SPECI/TAF, nationwide; pg_schema/0111). Times are epoch
    seconds; the table stores ISO UTC text, which sorts in time order. Cached for one pass."""

    def __init__(self, c):
        self.c, self._m, self._t = c, {}, {}

    @staticmethod
    def _iso(t: float) -> str:
        return dt.datetime.fromtimestamp(t, tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def metars(self, icao: str, t0: float, t1: float) -> list[str]:
        k = (icao, int(t0), int(t1))
        if k not in self._m:
            try:
                self._m[k] = [r["raw"] for r in _rows(
                    self.c, "SELECT raw FROM wx_reports WHERE airport = ? AND kind IN ('METAR', 'SPECI') "
                            "AND issued_at >= ? AND issued_at <= ? ORDER BY issued_at", (icao, self._iso(t0),
                                                                                         self._iso(t1)))]
            except Exception:   # noqa: BLE001 -- no table yet: the cause check says "unknown"
                self._m[k] = []
        return self._m[k]

    def taf(self, icao: str, issued_before: float, at: float) -> list:
        from common import cause_check as cc
        k = (icao, int(issued_before))
        if k not in self._t:
            try:
                rows = _rows(self.c, "SELECT raw, issued_at FROM wx_reports WHERE airport = ? AND kind = 'TAF' "
                                     "AND issued_at <= ? AND issued_at >= ? ORDER BY issued_at DESC LIMIT 1",
                             (icao, self._iso(issued_before), self._iso(issued_before - 30 * 3600)))
                self._t[k] = cc.parse_taf(rows[0]["raw"], _iso_epoch(rows[0]["issued_at"]) or issued_before) \
                    if rows else []
            except Exception:   # noqa: BLE001
                self._t[k] = []
        return cc.conditions_at(self._t[k], at)


def ops_plan_signals(c, now: float) -> list[nd.Signal]:
    """The six ops-plan rules over today's (UTC) operations plans in nas_advisories, and R7 (altitude capping, possible,
    probable or required, while EDCT programs are in force) over all of today's advisories. R6 and R1 check each
    stated cause against the NWWS METARs and TAFs in wx_reports. Recorded signals only (level None: they never open an
    event or push) until each rule is backtested (spec v4 section 4)."""
    from common import ops_plan as op
    day0 = now - now % 86400
    rows = _rows(c, "SELECT advisory_number, title, facilities, body, received_at FROM nas_advisories "
                    "WHERE received_at >= ? AND received_at <= ? ORDER BY received_at", (day0, now))
    plans = [op.parse(r["body"], float(r["received_at"])) for r in rows if op.is_ops_plan(r["body"])]
    day = dt.datetime.fromtimestamp(day0, tz=dt.timezone.utc).strftime("%Y-%m-%d")
    hits = []
    if plans:
        tr = tracon_map(c)
        hits = op.evaluate(plans, facility_of=tr.get, prior_programs=prior_programs_fn(c, now), wx=WxReports(c),
                           now=now)
    hits += op.capped_under_programs([{"number": r["advisory_number"], "title": r["title"],
                                       "facilities": r["facilities"], "body": r["body"]} for r in rows])
    return [nd.Signal(h.rule, f"{h.key}|{day}", None, now, "tfms",
                      {"text": h.text, "airports": h.places, **h.detail, "plans": len(plans)}) for h in hits]


def tripwire_candidate_signals(now: float) -> list[nd.Signal]:
    """The hourly tripwire-candidate step (common.tripwire_candidates): the live 28-day baseline, new candidates and
    their Calls, Call scoring. Its own connection, so a failure there never aborts this pass's transaction. Returns
    a recorded signal (level None) for each promoted rule whose anomaly appeared."""
    from common import db, tripwire_candidates as tc
    with db.conn() as c2:
        res = tc.run(c2, now, wx=WxReports(c2), facility_of=tracon_map(c2).get)
    return [nd.Signal("tripwire_rule", s["key"], None, now, "tfms",
                      {"signature": s["signature"], "hour": s["hour"], "score": s["score"]})
            for s in res.get("signals", [])]


# ---------------------------------------------------------------------------------------------- pushes

def _send(topic: str, title: str, body: str, kind: str, priority: int, entity: str, detail: dict) -> bool:
    from shared import sector_coalesce as sc
    if not sc._throttle_allows(topic):
        return False
    if sc.is_topic_sanitize(topic):
        title, body = sc._sanitize_text(title), sc._sanitize_text(body)
    try:
        from common import ntfy_push
        ok = bool(ntfy_push.send(topic, body, title=title, priority=priority, tags="satellite", kind=kind,
                                 vertical=VERTICAL, entity=entity, detail=detail))
        sc._record_fire(topic)
        return ok
    except Exception as e:   # noqa: BLE001
        log.error("nas_infra: push to %s failed (%s)", topic, type(e).__name__)
        return False


# 2026-12-14 (operator): all 20 CONUS centres get a nasinfra zone topic, not only the 8 shared zones. Kept to this
# family: shared.sector_coalesce._ARTCC_GROUPS also routes tbfm/tfms/fdps/itws/stdds, and widening it would start
# per-zone pushes there too. A facility resolves to its centre through the shared map first, then the NASR reference
# (an airport's responsible centre; a TRACON's by the majority of its airports). Topic: nasinfra-<centre>, with the
# shared zones keeping their existing keys (ZTL is "zatl").
CONUS_CENTRES = ("ZAB", "ZAU", "ZBW", "ZDC", "ZDV", "ZFW", "ZHU", "ZID", "ZJX", "ZKC", "ZLA", "ZLC", "ZMA", "ZME",
                 "ZMP", "ZNY", "ZOA", "ZOB", "ZSE", "ZTL")
_ZONE_KEY = {"ZTL": "zatl"}
_centre_cache: dict = {"at": 0.0, "map": {}}


def _nasr_centre_map() -> dict[str, str]:
    """facility (airport FAA id, ICAO id or TRACON) -> its centre, from NASR; cached an hour; {} when not loaded."""
    if time.time() - _centre_cache["at"] < 3600:
        return _centre_cache["map"]
    m: dict[str, str] = {}
    try:
        from common import db
        from collections import Counter
        with db.conn() as c:
            for r in _rows(c, "SELECT nasr_id, icao_id, artcc FROM nasr_airports WHERE artcc IS NOT NULL"):
                a = str(r["artcc"]).strip().upper()
                if a in CONUS_CENTRES:
                    m[str(r["nasr_id"]).upper()] = a
                    if r.get("icao_id"):
                        m[str(r["icao_id"]).upper()] = a
            votes: dict = {}
            for r in _rows(c, "SELECT tracon, nasr_id FROM nasr_tracon_airports"):
                a = m.get(str(r["nasr_id"]).upper())
                if a:
                    votes.setdefault(str(r["tracon"]).upper(), Counter())[a] += 1
            for t, v in votes.items():
                m.setdefault(t, v.most_common(1)[0][0])
    except Exception as e:   # noqa: BLE001 -- no NASR yet: the shared 8 zones still route
        log.debug("nas_infra: NASR centre map unavailable (%s)", type(e).__name__)
    _centre_cache.update(at=time.time(), map=m)
    return m


def centre_of(facility: str | None) -> str | None:
    f = (facility or "").split(":")[0].strip().upper()
    if len(f) == 4 and f.startswith("KZ"):
        f = f[1:]
    if f in CONUS_CENTRES:
        return f
    return _nasr_centre_map().get(f)


def zone_key(facility: str | None) -> str | None:
    from shared import sector_coalesce as sc
    t = sc.sector_ntfy_topic((facility or "").split(":")[0], family=FAMILY)
    if t:
        return t[len(FAMILY) + 1:]
    c = centre_of(facility)
    return _ZONE_KEY.get(c, c.lower()) if c else None


def zone_topics(facilities: list[str]) -> list[str]:
    return sorted({f"{FAMILY}-{k}" for k in (zone_key(f) for f in facilities) if k})


def push_episode(ep: dict) -> bool:
    """Non-escalating tier: recorded against its zone; pushed on its zone topic only when the zone's trend is
    escalating (sector_coalesce's escalating-only gate). Unzoned places stay in the runner feed / map only."""
    from shared import sector_coalesce as sc
    key = zone_key(ep["facility"])
    topic = f"{FAMILY}-{key}" if key else None
    sector = sc.resolve_sector(ep["facility"])
    if sector == "OTHER" and key:
        sector = key                       # a centre outside the shared 8 keeps its own escalation window
    cls = sc.record_event(sector, FAMILY)
    if not topic or cls["sector_silenced"] or cls["feed_silenced"] or not cls["escalating"]:
        return False
    title, body, prio = sc._presentation(cls, sector, f"{ep['source']} {ep['facility']} {ep['system']}: "
                                         f"{ep.get('state') or 'down'}",
                                         f"Since {nd.fmt_utc_et(ep['occurred_at'])}, {ep['n_reports']} report(s).", 3)
    return _send(topic, title, body, "nasinfra_episode", prio, ep["facility"], {"episode_key": ep["episode_key"]})


def push_event(kind: str, event_id: int, level: str, text: str, facilities: list[str], value: float) -> list[str]:
    """Escalating sibling: an event opening / upgrading / recovering. WATCH -> its zone topics + nasinfra-alerts;
    NATIONAL -> nasinfra-alerts once. Presentation (ESCALATING tag, numbers) from sector_coalesce + the time-of-day
    escalation baseline."""
    from shared import sector_coalesce as sc
    cls = sc.record_event("NATIONAL", FAMILY, isolate=True, activity=(f"{FAMILY}_{kind}", "NATIONAL", value))
    if cls["sector_silenced"] or cls["feed_silenced"]:
        return []
    label = {"nasinfra_watch_open": "NAS WATCH", "nasinfra_national_open": "NAS NATIONAL",
             "nasinfra_recovery": "NAS recovered"}.get(kind, "NAS")
    title, body, prio = sc._presentation(cls, "NAS", label, text, 4 if kind != "nasinfra_recovery" else 3)
    topics = [f"{FAMILY}-alerts"] + ([] if level == "national" else zone_topics(facilities))
    detail = {"event_id": event_id, "level": level}
    return [t for t in topics if _send(t, title, body, kind, prio, f"nas-event-{event_id}", detail)]


# ---------------------------------------------------------------------------------------------- the 10-minute run

TMI_PUSH_KIND = "tmi_delay_adjustment"
TMI_END_KIND = "tmi_delay_adjustment_end"
TMI_HIGH_KIND = "tmi_delay_adjustment_high"    # a dc_metro or learned airport (common.airport_priority)
TMI_PUSH_DEFAULT_AIRPORTS = "ALL"


def _tmi_push_airports() -> set[str] | None:
    """Where a GDP blanket pushes (operator 2026-12-24: nationwide). NAS_TMI_PUSH_AIRPORTS defaults to ALL, which
    returns None: every airport pushes. A comma list narrows it to those airports plus every airport on an active
    watch; everything else is then recorded and shown on the map, not pushed."""
    import os
    raw = os.environ.get("NAS_TMI_PUSH_AIRPORTS", TMI_PUSH_DEFAULT_AIRPORTS).strip()
    if not raw or raw.upper() == "ALL":
        return None
    return {a.strip().upper() for a in raw.split(",") if a.strip()} | watched_airports()


def watched_airports() -> set[str]:
    """The origin and destination of every active watch, FAA 3-letter form ("KQAA" -> "QAA"). Empty on a read error."""
    out: set[str] = set()
    try:
        from common import db
        for w in db.get_watchlist_entries() or []:
            for k in ("origin", "destination"):
                v = str(w.get(k) or "").strip().upper()
                if len(v) == 4 and v.startswith("K"):
                    v = v[1:]
                if v:
                    out.add(v)
    except Exception as e:   # noqa: BLE001
        log.warning("nas_infra: watch airports not read (%s)", type(e).__name__)
    return out


def _try_flow_pushes(now: float) -> list[str]:
    """Nationwide GS / GDP / EDCT flow alerts (common.flow_alerts, operator 2026-12-24), on their own connection so a
    read error can never touch the tripwire's own transaction. Never raises."""
    try:
        from common import db, flow_alerts
        progs = edct = None
        try:
            with db.conn() as c:
                progs = _rows(c, "SELECT program_id, type, facility, source, raw_json, fetched_at FROM nas_programs "
                                 "WHERE active = 1 AND type IN ('GS', 'GDP')")
        except Exception as e:   # noqa: BLE001
            log.warning("nas_infra: flow alerts: programs not read (%s)", type(e).__name__)
        try:
            with db.conn() as c:
                edct = _rows(c, "SELECT elem_name, parameters_type, tmi_state, affected_flights, avg_delay_after_min, "
                                "max_delay_after_min, cumulative_end_time, event_end_time, last_seen "
                                "FROM tfms_param_delay_stats WHERE tmi_state = 'ACTUAL'")
        except Exception as e:   # noqa: BLE001 -- the SWIM tables are created by the ingest, not here
            log.warning("nas_infra: flow alerts: EDCT statistics not read (%s)", type(e).__name__)
        if progs is None and edct is None:
            return []
        return flow_alerts.run(progs, edct, now, watched_airports())
    except Exception as e:   # noqa: BLE001 -- a push failure never stops the tripwire pass
        log.warning("nas_infra: flow alerts skipped (%s)", type(e).__name__)
        return []


def _try_tmi_pushes(fresh: list[nd.Signal]) -> list[str]:
    """One push (and email) per new blanket (nationwide by default), a resolved notice when its period ends, both through
    common.reconcile_alert (quiet windows 21:00-22:00 and 05:00-06:00 ET held, never dropped) to the TFMS flow alerts
    topic (common.flow_alerts.TOPIC, vertical nas; operator 2026-12-24). Never raises."""
    sent: list[str] = []
    try:
        mine = [s for s in fresh if s.trigger in ("gdp_delay_adjustment", "gdp_delay_adjustment_end")]
        if not mine:
            return sent
        from common import airport_priority, flow_alerts, reconcile_alert, tmi_adjust
        where = _tmi_push_airports()
        watched = watched_airports()
        for s in mine:
            el = str(s.detail.get("element") or "").upper()
            if where is not None and el not in where:
                continue
            if s.trigger == "gdp_delay_adjustment":
                tier = airport_priority.tier_for(el, watched)
                r = reconcile_alert.alert(f"tmi:{s.key}", f"{el} GDP blanket"[:80],
                                          tmi_adjust.summary(s.detail, nd.fmt_utc_et),
                                          priority=airport_priority.priority_for(tier),
                                          kind=TMI_HIGH_KIND if tier in airport_priority.HIGH else TMI_PUSH_KIND, topic=flow_alerts.TOPIC, vertical=flow_alerts.VERTICAL,
                                          resolved_kind=TMI_END_KIND)
            else:
                r = reconcile_alert.resolve(f"tmi:{s.key}", f"{el} blanket period over." + _outside_ref(f"tmi:{s.key}"))
            sent.append(f"{s.trigger}:{el}:{r}")
    except Exception as e:   # noqa: BLE001 -- a push failure never stops the tripwire pass
        log.warning("nas_infra: TMI push skipped (%s)", type(e).__name__)
    return sent


def _outside_ref(entity: str) -> str:
    """The text " Public record: <snapshot URL>" when common.wayback_save holds one for this blanket, else "".
    Never raises."""
    try:
        from common import wayback_save
        refs = wayback_save.refs_for_entity(entity)
        return f" Public record: {refs[-1]}" if refs else ""
    except Exception:   # noqa: BLE001
        return ""


def _try_wayback(fresh: list[nd.Signal], now: float) -> dict:
    """The outside public record (common.wayback_save, operator 2026-12-24). It runs after every push of this pass is
    sent, so it never holds a push. It queues this pass's GS/GDP starts and changes (common.flow_alerts.LAST_EVENTS)
    and each new GDP blanket, then sends what the gates and the time budget allow. Off unless WAYBACK_SAVE_ENABLED=1.
    Never raises."""
    try:
        from common import flow_alerts, wayback_save
        if not wayback_save.enabled():
            return {"enabled": False}
        events = list(flow_alerts.LAST_EVENTS)
        for s in fresh:
            if s.trigger == "gdp_delay_adjustment":
                events.append({"event_key": f"tmi:{s.key}:onset", "entity": f"tmi:{s.key}",
                               "urls": wayback_save.urls_for_blanket(s.detail.get("advisory"), s.at)})
        return wayback_save.run_pass(events, now)
    except Exception as e:   # noqa: BLE001 -- the tripwire pass never stops for this step
        log.warning("nas_infra: wayback step skipped (%s)", type(e).__name__)
        return {"error": type(e).__name__}


def _insert_signal(c, s: nd.Signal, event_id: int | None) -> bool:
    cur = c.execute("""INSERT INTO nas_disruption_signals (trigger, signal_key, level, at, our_feed, event_id, detail)
                       VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (trigger, signal_key) DO NOTHING""",
                    (s.trigger, s.key, s.level, s.at, 1 if s.our_feed else 0, event_id, _json(s.detail)))
    return (cur.rowcount or 0) > 0


def collect(c, now: float, gs_report: dict | None) -> tuple[list[nd.Signal], dict]:
    """Every trigger's signals plus the breadth picture (no writes except the breadth samples)."""
    notes: dict = {"unavailable": []}

    def _try(name, fn, default):
        try:
            return fn()
        except Exception as e:   # noqa: BLE001 -- one missing input never stops the others
            notes["unavailable"].append(f"{name}:{type(e).__name__}")
            return default

    sites = _try("breadth", lambda: _breadth_sites(c, now), {k: [] for k in nd.KINDS})
    dep, arr = _try("flight_counts", lambda: _flight_counts(c, now), (0, 0))
    sample_at = nd.bucket(now, 600)
    for kind, val, lst in [(k, len(v), v) for k, v in sites.items()] + [(DEP_KIND, dep, []), (ARR_KIND, arr, [])]:
        c.execute("""INSERT INTO nas_breadth_samples (kind, sampled_at, sites, site_list) VALUES (?, ?, ?, ?)
                     ON CONFLICT (kind, sampled_at) DO NOTHING""", (kind, sample_at, val, ",".join(lst)[:2000]))
    levels, bases = {}, {}
    for k in nd.KINDS:
        hist = _rows(c, "SELECT sampled_at, sites FROM nas_breadth_samples WHERE kind = ? AND sampled_at >= ?",
                     (k, now - nd.BASELINE_DAYS * 86400))
        oldest = c.execute("SELECT MIN(sampled_at) AS m FROM nas_breadth_samples WHERE kind = ?", (k,)).fetchone()
        base = nd.baseline([(r["sampled_at"], r["sites"]) for r in hist], now, (dict(oldest) or {}).get("m"))
        bases[k] = base
        levels[k] = (len(sites[k]), nd.level_for(len(sites[k]), base))
    esc = nd.breadth_escalation(levels, now)

    sig: list[nd.Signal] = []
    sig += _try("advisories", lambda: nd.advisory_signals(_rows(
        c, "SELECT advisory_number, advisory_key, title, body, received_at FROM nas_advisories WHERE received_at >= ?",
        (now - 3 * 3600,))), [])
    sig += nd.gs_tripwire_signals(gs_report, now)
    sig += _try("delay_adjustment", lambda: nd.delay_adjustment_signals(_rows(
        c, "SELECT advisory_number, advisory_key, title, body, received_at FROM nas_advisories WHERE received_at >= ? "
           "AND UPPER(title) LIKE '%CDM%' AND (UPPER(title) LIKE '%DELAY ADJUSTMENT%' OR UPPER(title) LIKE '%BLANKET%')",
        (now - 12 * 3600,)), now), [])
    sig += _try("notams", lambda: nd.notam_signals(_rows(
        c, "SELECT notam_id, text_body, effective_start, effective_end FROM notams WHERE inserted_at >= ? "
           "AND UPPER(text_body) LIKE '%GROUND STOP%'", (now - 3 * 86400,)), now), [])
    sig += _try("datis", lambda: nd.atis_signals([
        {"airport": r["airport"], "body": r["body"], "seen_at": _iso_epoch(r["last_seen"])}
        for r in _rows(c, "SELECT airport, body, last_seen FROM datis_snapshots")], now), [])
    sig += _try("acars", lambda: nd.acars_signals([
        {"id": r["id"], "at": _iso_epoch(r["received_at"]) or now, "text": r["msg_text"]}
        for r in _rows(c, "SELECT id, received_at, msg_text FROM acars_messages ORDER BY id DESC LIMIT 5000")
        if (_iso_epoch(r["received_at"]) or 0) >= now - 3600]), [])
    sig += _try("comms", lambda: nd.comms_signals(read_restrictions(c, now, nd.COMMS_WINDOW_S), now), [])
    dep_tr = _try("trailing", lambda: _trailing(c, DEP_KIND, now, min_days=TRAILING_MIN_DAYS), None)
    arr_tr = _try("trailing", lambda: _trailing(c, ARR_KIND, now, min_days=TRAILING_MIN_DAYS), None)
    sig += nd.collapse_signal(dep, dep_tr, arr, arr_tr, now)

    def _stdds():
        from common import stdds_ismc
        ev = [(r["occurred_at"], r["facility"], r["state"]) for r in _rows(
            c, "SELECT occurred_at, facility, state FROM nas_infra_errors WHERE source = 'stdds_link' "
               "AND last_report_at >= ?", (now - 15 * 60,))]
        return nd.stdds_failed_signal(stdds_ismc.failed_facilities_signal(ev, now))
    sig += _try("stdds", _stdds, [])

    def _tbfm():
        from common import tbfm_infra
        return nd.tbfm_manual_signal(tbfm_infra.manual_surge(tbfm_infra.recent_changes(now - 15 * 60), now))
    sig += _try("tbfm", _tbfm, [])

    health, beats = _try("feed_state", lambda: read_feed_health(c, now), ({}, {}))
    sig += nd.swim_pause_signal(beats, now)

    def _eram():
        recent = [dict(r, at=r.get("source_time") or r["received_at"]) for r in _rows(
            c, "SELECT facility, field, new_state, source_time, received_at FROM nas_status_transitions "
               "WHERE source = 'eram_status' AND received_at >= ?", (now - 15 * 60,))]
        hist = [dict(r, at=r.get("source_time") or r["received_at"]) for r in _rows(
            c, "SELECT facility, field, new_state, source_time, received_at FROM nas_status_transitions "
               "WHERE source = 'eram_status' AND received_at >= ? AND received_at < ? "
               "AND (field <> 'operationalNativeStatus_140a' OR new_state = 'INA')",
            (now - nd.BASELINE_DAYS * 86400, now - 15 * 60))]
        oldest = c.execute("SELECT MIN(received_at) AS m FROM nas_status_transitions WHERE source = 'eram_status'"
                           ).fetchone()
        m = (dict(oldest) or {}).get("m")
        span = (now - float(m)) / 86400 if m else 0.0
        hist = [h for h in hist if nd.ERAM_EVENT_FIELDS.get(h["field"], False) is not False]
        return nd.eram_signals(recent, hist, span)
    sig += _try("eram", _eram, [])
    sig += nd.breadth_signal(esc, now)
    sig += _try("ops_plan", lambda: ops_plan_signals(c, now), [])
    sig += _try("tripwire_candidates", lambda: tripwire_candidate_signals(now), [])

    nd.gate(sig, health, read_failover(), read_load_tier())
    picture = {"sites": sites, "levels": {k: v[1] for k, v in levels.items()}, "baselines": bases,
               "escalation": esc, "departures": dep, "arrivals": arr, "departures_trailing": dep_tr,
               "arrivals_trailing": arr_tr, "feed_health": health, **notes}
    return sig, picture


def run(now: float | None = None, push: bool = True) -> dict:
    """One tripwire pass. Returns the report (also written beside the other sentinels' reports)."""
    from common import db
    now = time.time() if now is None else now
    gs = read_gs_report()
    pushed: list[str] = []
    with db.conn() as c:
        _ensure(c)
        signals, picture = collect(c, now, gs)
        open_ev = c.execute("SELECT id, level, opened_at, last_signal_at FROM nas_disruption_events "
                            "WHERE closed_at IS NULL").fetchone()
        open_ev = dict(open_ev) if open_ev else None
        fresh = [s for s in signals if _insert_signal(c, s, open_ev["id"] if open_ev else None)]
        if push:
            pushed += _try_tmi_pushes(fresh)
        last_q = max((s.at for s in signals if s.level and not s.our_feed), default=None)
        d = nd.decide(open_ev, fresh, now, last_q)
        facilities = sorted({f for s in fresh for f in (s.detail.get("facilities") or s.detail.get("centres")
                                                        or s.detail.get("airports") or [])})
        text = picture_sentence(picture, now)
        if d["action"] == "open":
            c.execute("INSERT INTO nas_disruption_events (level, opened_at, triggers, summary, last_signal_at) "
                      "VALUES (?, ?, ?, ?, ?)", (d["level"], now, ",".join(d["triggers"]), text, now))
            eid = dict(c.execute("SELECT id FROM nas_disruption_events WHERE closed_at IS NULL").fetchone())["id"]
            c.execute("UPDATE nas_disruption_signals SET event_id = ? WHERE event_id IS NULL AND at >= ?",
                      (eid, now - 3600))
            if push:
                pushed += push_event(f"nasinfra_{d['level']}_open", eid, d["level"],
                                     f"{', '.join(d['triggers'])}. {text}", facilities, len(fresh))
            open_ev = {"id": eid, "level": d["level"]}
        elif d["action"] == "upgrade":
            c.execute("UPDATE nas_disruption_events SET level = ?, last_signal_at = ? WHERE id = ?",
                      (d["level"], now, open_ev["id"]))
            if push:
                pushed += push_event("nasinfra_national_open", open_ev["id"], "national",
                                     f"Upgraded to NATIONAL: {', '.join(d['triggers'])}. {text}", facilities, len(fresh))
        elif d["action"] == "close":
            c.execute("UPDATE nas_disruption_events SET closed_at = ? WHERE id = ?", (d["closed_at"], open_ev["id"]))
            if push:
                pushed += push_event("nasinfra_recovery", open_ev["id"], open_ev["level"],
                                     f"No qualifying signal for {nd.EVENT_QUIET_CLOSE_S // 60} min as of "
                                     f"{nd.fmt_utc_et(now)}. {text}", [], 0)
            open_ev = None
        elif d.get("touch") and open_ev:
            c.execute("UPDATE nas_disruption_events SET last_signal_at = ? WHERE id = ?", (now, open_ev["id"]))
        eps = _rows(c, "SELECT id, source, facility, system, state, occurred_at, n_reports, episode_key "
                       "FROM nas_infra_errors WHERE pushed_at IS NULL ORDER BY occurred_at LIMIT ?",
                    (EPISODE_PUSH_BATCH,))
    for s in fresh:                                       # ERAM outside its window = a recorded episode
        if s.trigger == "eram_status" and not s.our_feed:
            record_episode("eram_status", s.detail["centre"], s.detail["field"], s.detail["state"], s.at,
                           {"no_baseline": s.detail.get("no_baseline")})
    if push:
        pushed += _try_flow_pushes(now)
    ep_pushed = 0
    for ep in eps:
        if push and push_episode(ep):
            ep_pushed += 1
    if eps:
        with db.conn() as c:
            for ep in eps:
                c.execute("UPDATE nas_infra_errors SET pushed_at = ? WHERE id = ?", (now, ep["id"]))
    wayback = _try_wayback(fresh, now) if push else {"enabled": False}
    report = {"generated": nd.fmt_utc_et(now), "generated_epoch": now, "summary": text,
              "airac_night": nd.airac_night(now), "decision": d,
              "signals": [{"trigger": s.trigger, "key": s.key, "level": s.level, "our_feed": s.our_feed,
                           "fresh": s in fresh, "detail": s.detail} for s in signals],
              "open_event": open_ev, "pushed": pushed, "episodes_seen": len(eps), "episodes_pushed": ep_pushed,
              "wayback": wayback,
              **{k: v for k, v in picture.items() if k != "baselines"},
              "baselines": {k: (v and {kk: round(vv, 2) for kk, vv in v.items()}) for k, v in picture["baselines"].items()}}
    try:
        from common import platform_sentinels as ps
        ps.write_report(NAME, report)
    except Exception as e:   # noqa: BLE001
        log.warning("nas_infra: report not written (%s)", type(e).__name__)
    return report


_KIND_LABEL = {"link": "STDDS links failed", "tbfm": "TBFM interfaces went down", "centre": "ERAM centres changed state",
               "eq": "equipment restrictions were issued", "release": "TBFM release changes to MANUAL"}


def picture_sentence(picture: dict, now: float) -> str:
    """The one plain sentence for the broadest kind right now (section 7)."""
    sites = picture.get("sites") or {}
    kind = max(nd.KINDS, key=lambda k: len(sites.get(k) or []))
    if not sites.get(kind):
        return f"No NAS infrastructure failures in the last 30 min as of {nd.fmt_utc_et(now)}."
    return nd.summary_sentence(_KIND_LABEL[kind], sites[kind], (picture.get("baselines") or {}).get(kind), now)


# ---------------------------------------------------------------------------------------------- retention

def _prune(table: str) -> int:
    from common import db
    cutoff = time.time() - RETENTION_DAYS[table] * 86400
    with db.conn() as c:
        if table not in ("nas_status_transitions", "tbfm_release_changes", "tbfm_release_plans"):
            _ensure(c)
        cur = c.execute(f"DELETE FROM {table} WHERE {_TIME_COL[table]} < ?", (cutoff,))   # noqa: S608 -- fixed names
        return cur.rowcount or 0


def prune_nas_tripwire() -> int:
    """retention_prune job: the 0103 tables plus nas_status_transitions (0097) and the 11.2 change / plan tables
    (0101), each at its spec retention. A table that does not exist yet is skipped."""
    total = 0
    for t in RETENTION_DAYS:
        try:
            total += _prune(t)
        except Exception as e:   # noqa: BLE001
            log.warning("nas_infra: prune %s skipped (%s)", t, type(e).__name__)
    return total
