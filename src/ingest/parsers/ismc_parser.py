"""ingest.parsers.ismc_parser -- STDDS ISMC store (2026-12-12, NAS disruption tripwire spec v4 section 11.1;
operator-approved under the code freeze). Decoding and judgement are pure, in common/stdds_ismc.py.

Before this module, smes_parser.py skipped AssetMessage/AssetMonitorMessage, the *ServiceStatus shapes,
STDDSStatus and TAStatus "by design (low value)": they fell through _handle_stdds_message and were dropped.
They now go here first (a root-name check on the first bytes) and are stored:

  - Service status -> stdds_ismc_links (pg_schema/0102), one row per link, upserted. A verbatim repeat (~98%)
    only bumps last_seen/seen_count in memory, flushed at most every LINK_FLUSH_S per link. A changed link
    writes its transitions (status, mode, each connection's status/state/mode) to nas_status_transitions,
    source 'stdds_link'; the message rollup goes there as source 'stdds_service'.
  - LS events (AssetMonitorMessage) -> nas_status_transitions, source 'stdds_ls', facility = the reporting
    facility, field 'ls:<link>', with the spec-section-3 episode key (source|facility|link|30-min bucket) in
    detail: nas_infra_errors (a later migration) folds them into episodes. Heartbeats are counted, not stored.
  - DS (STDDSStatus) -> the meters are judged per site (common.stdds_ismc.judge_publication); verdict changes
    into or out of 'frozen' go to nas_status_transitions (source 'stdds_flow'). Meter state and the per-UTC-hour
    role history live in memory and are flushed to stdds_ds_meters / stdds_ds_meter_hours every DS_FLUSH_S per
    site (a restart re-learns one publication). The site ring buffer's log lines go to nas_status_transitions
    (source 'stdds_log'), de-duplicated on (site, event time, text) above a per-site watermark.
  - TAStatus -> nas_status_transitions, source 'stdds_tais' (mode, errCode per TRACON).

No alerting here. The 6+-facilities signal is common.stdds_ismc.failed_facilities_signal; recent_link_events()
feeds it. The own-feed gate (spec section 5) and the agreement check against our own DCA/IAD/BWI SMES flow
belong to the alerting phase. No subscription is widened: this decodes what already arrives.
"""
from __future__ import annotations

import json
import logging
import threading
import time

from common import nas_status
from common import stdds_ismc as ismc
from ingest import census as _census

log = logging.getLogger(__name__)

LINK_FLUSH_S = 300
DS_FLUSH_S = 600
HOLD_FLAT_PUBS = 30                     # ~1 h of DS at one per ~120 s
DETAIL_MAX_CHARS = 2000

_lock = threading.Lock()
_links: dict[str, dict] = {}            # link -> {"hash", "pending", "last_seen", "flushed_at"}
_links_seeded = False
_ds: dict[str, dict] = {}               # site -> {"meters": {...}, "hours": {(meter, hour): [pubs, adv]},
                                        #          "held": {meter: flat pubs not yet in hours}, "flushed_at", "seeded"}
_log_mark: dict[str, float] = {}        # site -> newest stored ring-buffer event time


def _ensure(c) -> None:
    from common import db_backend
    nas_status._ensure(c)
    if db_backend.backend() == "postgres":
        return                                           # pg_schema/0102_stdds_ismc.sql
    c.execute("""CREATE TABLE IF NOT EXISTS stdds_ismc_links (link TEXT PRIMARY KEY, family TEXT NOT NULL,
        facility TEXT NOT NULL, service TEXT NOT NULL, service_status TEXT, link_status TEXT, link_mode TEXT,
        connections TEXT, content_hash TEXT NOT NULL, first_seen REAL NOT NULL, last_seen REAL NOT NULL,
        changed_at REAL NOT NULL, seen_count INTEGER NOT NULL DEFAULT 1)""")
    c.execute("""CREATE TABLE IF NOT EXISTS stdds_ds_meters (site TEXT NOT NULL, meter TEXT NOT NULL,
        count_value REAL, flat_runs INTEGER NOT NULL DEFAULT 0, advancing_runs INTEGER NOT NULL DEFAULT 0,
        verdict TEXT NOT NULL DEFAULT 'unknown', updated_at REAL NOT NULL, PRIMARY KEY (site, meter))""")
    c.execute("""CREATE TABLE IF NOT EXISTS stdds_ds_meter_hours (site TEXT NOT NULL, meter TEXT NOT NULL,
        utc_hour INTEGER NOT NULL, pubs INTEGER NOT NULL DEFAULT 0, advancing INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (site, meter, utc_hour))""")


def _detail(d: dict) -> str | None:
    try:
        return json.dumps(d, sort_keys=True, default=str)[:DETAIL_MAX_CHARS]
    except (TypeError, ValueError):
        return None


# -- service status -----------------------------------------------------------------------------------------

def _seed_links(c) -> None:
    global _links_seeded
    for r in c.execute("SELECT link, content_hash, last_seen FROM stdds_ismc_links").fetchall():
        r = dict(r)
        _links[r["link"]] = {"hash": r["content_hash"], "pending": 0, "last_seen": r["last_seen"],
                             "flushed_at": r["last_seen"]}
    _links_seeded = True


def store_service_status(dec: dict, now: float) -> int:
    """Upsert the links of one decoded service-status message. Returns the number of links that changed."""
    from common import db
    changed = []
    with _lock, db.conn() as c:
        _ensure(c)
        if not _links_seeded:
            _seed_links(c)
        for rec in dec["links"]:
            mem = _links.get(rec["link"])
            if mem is not None and mem["hash"] == rec["content_hash"]:
                mem["pending"] += 1
                mem["last_seen"] = now
                if now - mem["flushed_at"] >= LINK_FLUSH_S:
                    c.execute("UPDATE stdds_ismc_links SET last_seen = ?, seen_count = seen_count + ? "
                              "WHERE link = ?", (now, mem["pending"], rec["link"]))
                    mem["pending"], mem["flushed_at"] = 0, now
                continue
            c.execute("""INSERT INTO stdds_ismc_links (link, family, facility, service, service_status,
                    link_status, link_mode, connections, content_hash, first_seen, last_seen, changed_at, seen_count)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
                ON CONFLICT (link) DO UPDATE SET family = excluded.family, facility = excluded.facility,
                    service = excluded.service, service_status = excluded.service_status,
                    link_status = excluded.link_status, link_mode = excluded.link_mode,
                    connections = excluded.connections, content_hash = excluded.content_hash,
                    last_seen = excluded.last_seen, changed_at = excluded.changed_at,
                    seen_count = stdds_ismc_links.seen_count + 1 + ?""",
                      (rec["link"], rec["family"], rec["facility"], dec["service"], dec.get("service_status"),
                       rec["link_status"], rec["link_mode"], json.dumps(rec["connections"], sort_keys=True),
                       rec["content_hash"], now, now, now, (mem or {}).get("pending", 0)))
            _links[rec["link"]] = {"hash": rec["content_hash"], "pending": 0, "last_seen": now, "flushed_at": now}
            changed.append(rec)
    if dec.get("service_status"):
        nas_status.record_transitions("stdds_service", dec["service"], "STDDS",
                                      {"serviceStatus": dec["service_status"]}, received_at=now, msg_kind="SS")
    for rec in changed:
        nas_status.record_transitions("stdds_link", rec["link"], rec["family"], ismc.link_values(rec),
                                      received_at=now, msg_kind=dec["service"],
                                      detail={"facility": rec["facility"], "service": dec["service"]})
    return len(changed)


# -- LS events, TAStatus ------------------------------------------------------------------------------------

def store_ls_event(ev: dict, now: float) -> list[dict]:
    t = ev.get("event_time") or now
    return nas_status.record_transitions(
        "stdds_ls", ev["facility"], ev["system"], {f"ls:{ev['link']}": ev["state"]},
        source_time=ev.get("event_time"), received_at=now, msg_kind="LS",
        detail={"link": ev["link"], "severity": ev.get("severity"), "title": ev.get("title"),
                "asset": ev.get("asset"), "facility_type": ev.get("facility_type"),
                "episode_key": ismc.episode_key("stdds_link", ev["facility"], ev["link"], t)})


def store_tastatus(rec: dict, now: float) -> list[dict]:
    return nas_status.record_transitions("stdds_tais", rec["facility"], "TAIS",
                                         {"mode": rec.get("mode"), "errCode": rec.get("errCode")},
                                         received_at=now, msg_kind="TAStatus")


# -- DS -----------------------------------------------------------------------------------------------------

def site_of(dest: str | None, dec: dict) -> str:
    """The DS site: the JMS destination (spec 11.0) when we have it, else a stable key from the meters' own
    placement set (each site's DS carries its own airports' and TRACONs' meters)."""
    if dest:
        return _census.dest_kind(dest)[:120]
    facs = sorted({ismc.target_facility(ismc.meter_target(m)[2]) for m in dec["meters"]})
    return "ds:" + ",".join(facs)[:116] if facs else "ds:?"


def _seed_site(c, site: str, st: dict) -> None:
    for r in c.execute("SELECT meter, count_value, flat_runs, advancing_runs, verdict FROM stdds_ds_meters "
                       "WHERE site = ?", (site,)).fetchall():
        r = dict(r)
        st["meters"][r["meter"]] = {"count": r["count_value"], "flat_runs": r["flat_runs"],
                                    "advancing_runs": r["advancing_runs"], "verdict": r["verdict"]}
    for r in c.execute("SELECT meter, utc_hour, pubs, advancing FROM stdds_ds_meter_hours WHERE site = ?",
                       (site,)).fetchall():
        r = dict(r)
        st["hours"][(r["meter"], int(r["utc_hour"]))] = [int(r["pubs"]), int(r["advancing"])]
    row = c.execute("SELECT MAX(source_time) AS t FROM nas_status_transitions WHERE source = 'stdds_log' "
                    "AND msg_kind = ?", ("DS:" + site,)).fetchone()
    if row is not None and dict(row).get("t") is not None:
        _log_mark[site] = float(dict(row)["t"])
    st["seeded"] = True


def _flush_site(c, site: str, st: dict, now: float) -> None:
    c.executemany("""INSERT INTO stdds_ds_meters (site, meter, count_value, flat_runs, advancing_runs, verdict,
            updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (site, meter) DO UPDATE SET count_value = excluded.count_value,
            flat_runs = excluded.flat_runs, advancing_runs = excluded.advancing_runs,
            verdict = excluded.verdict, updated_at = excluded.updated_at""",
                  [(site, m, v.get("count"), v.get("flat_runs", 0), v.get("advancing_runs", 0),
                    v.get("verdict", "unknown"), now) for m, v in st["meters"].items()])
    c.executemany("""INSERT INTO stdds_ds_meter_hours (site, meter, utc_hour, pubs, advancing)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT (site, meter, utc_hour) DO UPDATE SET pubs = excluded.pubs, advancing = excluded.advancing""",
                  [(site, m, h, v[0], v[1]) for (m, h), v in st["hours"].items()])
    st["flushed_at"] = now


def store_ds(dec: dict, dest: str | None, now: float) -> dict:
    """Judge one DS publication and store its effects. Returns {"site", "frozen", "recovered", "log_lines"}."""
    from common import db
    site = site_of(dest, dec)
    hour = int(time.gmtime(now).tm_hour)
    out = {"site": site, "frozen": [], "recovered": [], "log_lines": 0}
    with _lock, db.conn() as c:
        _ensure(c)
        st = _ds.setdefault(site, {"meters": {}, "hours": {}, "held": {}, "flushed_at": now, "seeded": False})
        if not st["seeded"]:
            _seed_site(c, site, st)
        roles = {}
        for m in dec["meters"]:
            pubs, adv = st["hours"].get((m, hour), [0, 0])
            roles[m] = ismc.stream_role(pubs, adv)
        new, changed = ismc.judge_publication(st["meters"], dec["meters"], roles)
        for m, v in new.items():
            # A flat run is held back from the role history until it ends (or passes HOLD_FLAT_PUBS): otherwise
            # a stream that stops lowers its own "steady" ratio and drops out of judging before it can be frozen.
            a = v.pop("advanced", None)
            held = st["held"].get(m, 0)
            h = st["hours"].setdefault((m, hour), [0, 0])
            if a is True:
                h[0] += held + 1
                h[1] += 1
                st["held"][m] = 0
            elif a is False:
                held += 1
                if held > HOLD_FLAT_PUBS:
                    h[0] += held
                    held = 0
                st["held"][m] = held
        st["meters"].update(new)
        if now - st["flushed_at"] >= DS_FLUSH_S:
            _flush_site(c, site, st, now)
        mark = _log_mark.get(site)
        lines = [ln for ln in dec["log"] if ln[0] is not None and (mark is None or ln[0] >= mark)]
        for t, cat, text, link, state in lines:
            c.execute("""INSERT INTO nas_status_transitions (source, facility, system, field, prev_state, new_state,
                    change_kind, msg_kind, source_time, received_at, detail, transition_key)
                VALUES ('stdds_log', ?, ?, 'log', NULL, ?, 'log', ?, ?, ?, ?, ?)
                ON CONFLICT (transition_key) DO NOTHING""",
                      (link or site, cat, (state or text)[:500], "DS:" + site, t, now,
                       _detail({"text": text, "site": site}),
                       f"stdds_log|{site}|{t:.3f}|{text}"[:1000]))
        if lines:
            _log_mark[site] = max(ln[0] for ln in lines)
        out["log_lines"] = len(lines)
    for m, (old_v, new_v) in changed.items():
        svc, stream, target = ismc.meter_target(m)
        nas_status.record_transitions("stdds_flow", ismc.target_facility(target) or site, svc, {m: new_v},
                                      received_at=now, msg_kind="DS", detail={"site": site, "target": target,
                                                                              "stream": stream, "was": old_v})
        (out["frozen"] if new_v == "frozen" else out["recovered"]).append(m)
    return out


# -- entry point ----------------------------------------------------------------------------------------------

def handle(payload: bytes, dest: str | None = None, received_at: float | None = None) -> bool:
    """Decode and store one ISMC message. True when it was an ISMC shape we understood. Never raises."""
    now = time.time() if received_at is None else received_at
    root = ismc.root_local_name(payload)
    try:
        if root.endswith(ismc.ISMC_ROOT_SUFFIXES):
            dec = ismc.decode_service_status(payload)
            if dec is None:
                return False
            store_service_status(dec, now)
            return True
        if root in ("AssetMessage", "AssetMonitorMessage"):
            ev = ismc.decode_asset(payload)
            if ev is None:
                _census.sample("stdds", f"ISMC:{root}:undecoded", payload, now=now)
                return False
            if ev["kind"] == "ls":
                store_ls_event(ev, now)
            return True
        if root == "STDDSStatus":
            dec = ismc.decode_ds(payload)
            if dec is None:
                return False
            res = store_ds(dec, dest, now)
            if res["frozen"] or res["recovered"]:
                log.info("stdds ismc: DS %s frozen=%d recovered=%d", res["site"], len(res["frozen"]),
                         len(res["recovered"]))
            return True
        if root == "TAStatus":
            rec = ismc.decode_tastatus(payload)
            if rec is None:
                return False
            store_tastatus(rec, now)
            return True
    except Exception as e:                               # never into the ingest loop
        log.warning("stdds ismc: %s not stored: %s", root or "?", e)
        with _lock:
            _links.clear()
            _ds.clear()
            _log_mark.clear()
            globals()["_links_seeded"] = False
        return False
    return False


def recent_link_events(since: float) -> list[tuple[float, str, str]]:
    """(epoch, facility, state) of link transitions since `since`, for failed_facilities_signal()."""
    from common import db
    out = []
    with db.conn() as c:
        _ensure(c)
        rows = c.execute("""SELECT source, facility, field, new_state, source_time, received_at, detail
                            FROM nas_status_transitions
                            WHERE received_at >= ? AND source IN ('stdds_ls', 'stdds_link')
                              AND (field LIKE 'ls:%' OR field = 'linkStatus')""", (since,)).fetchall()
    for r in rows:
        r = dict(r)
        t = r["source_time"] if r["source_time"] is not None else r["received_at"]
        if r["source"] == "stdds_link":
            try:
                fac = (json.loads(r["detail"] or "{}") or {}).get("facility") or ismc.placement(r["facility"])
            except ValueError:
                fac = ismc.placement(r["facility"])
        else:
            fac = ismc.placement(r["field"][3:])
        out.append((t, fac, r["new_state"]))
    return out


def _reset_for_tests() -> None:
    global _links_seeded
    with _lock:
        _links.clear()
        _ds.clear()
        _log_mark.clear()
        _links_seeded = False
