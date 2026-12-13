"""common/nas_map.py -- the NAS infrastructure map answer (spec v4 section 8, GET /api/v1/nas/infra-map; 2026-12-13).

build_map(hours, end) reads the 0103 / 11.1 / 11.2 stores and the NASR reference data and returns:
  places     one group per place (airport point, TRACON hull or centre boundary): lines folded by
             category / title / text with every timestamp, the worst severity, and the place's unusual label
             against its own 28 days (new / unusual / raised / usual, +1 smoothing; "no_baseline" before 28 days)
  unplaced   items no rule could place -- listed, never dropped
  national   tripwire signals with no place (advisories, NOTAMs, ATIS, triggers) and any event in the window
  vs_normal  per kind: sites now, the 28-day percentiles at this hour and the level; the drop / recovery
             transitions of the last 3 hours
  summary    the one plain sentence (UTC with ET beside it)
Facility data only: no aircraft identifier is read or returned.
"""
from __future__ import annotations

import datetime as dt
import time

from common import nas_disruption as nd
from common import nas_infra as ni
from common import nas_place as npl
from common import nasr

MAX_HOURS = 168
DROPS_WINDOW_S = 3 * 3600
DROPS_MAX = 200
HISTORY_ROWS_MAX = 20000
SEV_RANK = {"grey": 0, "amber": 1, "red": 2}


def _iso(ts: float | None) -> str | None:
    if ts is None:
        return None
    return dt.datetime.fromtimestamp(float(ts), dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _items(c, start: float, end: float) -> list[dict]:
    out = []
    for r in ni._rows(c, "SELECT source, facility, system, state, occurred_at, last_report_at, n_reports, detail "
                         "FROM nas_infra_errors WHERE last_report_at >= ? AND occurred_at <= ? "
                         "ORDER BY occurred_at", (start, end)):
        d = ni._loads(r.get("detail"))
        out.append({"source": r["source"], "facility": r["facility"], "system": r["system"], "state": r.get("state"),
                    "first": r["occurred_at"], "last": r["last_report_at"], "n": r.get("n_reports") or 1,
                    "title": d.get("title") or r["system"]})
    for r in ni._rows(c, "SELECT facility, field, new_state, received_at FROM nas_status_transitions "
                         "WHERE source = 'eram_status' AND received_at >= ? AND received_at <= ?", (start, end)):
        want = nd.ERAM_EVENT_FIELDS.get(r["field"], False)
        st = (r.get("new_state") or "").upper()
        if want is False or (want is not None and st not in want):
            continue
        out.append({"source": "eram_status", "facility": r["facility"], "system": r["field"], "state": st,
                    "first": r["received_at"], "last": r["received_at"], "n": 1, "title": r["field"]})
    for r in ni.read_restrictions(c, end, end - start):
        if not (start <= r["start"] <= end):
            continue
        if not (nd.COMMS_REASON_RX.search(r["reason"]) or r["reason"].upper().startswith("EQ")):
            continue
        out.append({"source": "tfms_restriction", "facility": r["facility"], "system": "restriction",
                    "state": "RESTRICTED", "first": r["start"], "last": r["start"], "n": 1,
                    "title": r["reason"][:80], "airports": r.get("airports") or []})
    return out


def _fold(items: list[dict]) -> list[dict]:
    lines: dict[tuple, dict] = {}
    for it in items:
        key = (it["source"], it["title"], it.get("state") or "")
        ln = lines.setdefault(key, {"category": it["source"], "title": it["title"], "text": it.get("state"),
                                    "severity": npl.severity(it.get("state")), "times": [], "reports": 0})
        ln["times"].append(_iso(it["first"]))
        ln["reports"] += int(it.get("n") or 1)
    for ln in lines.values():
        ln["times"] = sorted(set(t for t in ln["times"] if t))
    return sorted(lines.values(), key=lambda x: (-SEV_RANK[x["severity"]], x["category"], x["title"]))


def _prior_counts(c, start: float, ref: dict) -> tuple[dict[str, int], float | None]:
    """Episodes per place over the BASELINE_DAYS before the window, and the oldest episode on record."""
    counts: dict[str, int] = {}
    oldest_rows = ni._rows(c, "SELECT MIN(occurred_at) AS t FROM nas_infra_errors")
    oldest = oldest_rows[0]["t"] if oldest_rows and oldest_rows[0].get("t") is not None else None
    rows = ni._rows(c, "SELECT source, facility, system FROM nas_infra_errors WHERE occurred_at >= ? "
                       "AND occurred_at < ? LIMIT ?", (start - nd.BASELINE_DAYS * 86400, start, HISTORY_ROWS_MAX))
    for r in rows:
        for p in npl.infra_locate(dict(r), ref):
            k = f"{p['kind']}:{p['id']}"
            counts[k] = counts.get(k, 0) + 1
    return counts, oldest


def _vs_normal(c, end: float) -> tuple[dict, dict]:
    sites = ni._breadth_sites(c, end)
    kinds, baselines = {}, {}
    for kind in nd.KINDS:
        samples = [(r["sampled_at"], int(r["sites"])) for r in ni._rows(
            c, "SELECT sampled_at, sites FROM nas_breadth_samples WHERE kind = ? AND sampled_at >= ? "
               "AND sampled_at < ?", (kind, end - (nd.BASELINE_DAYS + 1) * 86400, end))]
        oldest = ni._rows(c, "SELECT MIN(sampled_at) AS t FROM nas_breadth_samples WHERE kind = ?", (kind,))
        oldest_t = oldest[0]["t"] if oldest and oldest[0].get("t") is not None else None
        base = nd.baseline(samples, end, oldest_t)
        baselines[kind] = base
        n = len(sites.get(kind) or [])
        kinds[kind] = {"sites": n, "site_list": (sites.get(kind) or [])[:50], "level": nd.level_for(n, base),
                       "baseline": base, "label": ni._KIND_LABEL.get(kind, kind)}
    return kinds, {"sites": sites, "baselines": baselines}


def _drops(c, end: float) -> list[dict]:
    out = []
    for r in ni._rows(c, "SELECT source, facility, system, field, prev_state, new_state, received_at "
                         "FROM nas_status_transitions WHERE received_at >= ? AND received_at <= ? "
                         "ORDER BY received_at DESC LIMIT ?", (end - DROPS_WINDOW_S, end, DROPS_MAX * 4)):
        new, prev = (r.get("new_state") or "").upper(), (r.get("prev_state") or "").upper()
        if new in ni.FAILURE_STATES or new in npl.DOWN_STATES:
            kind = "drop"
        elif prev in ni.FAILURE_STATES or prev in npl.DOWN_STATES:
            kind = "recovery"
        else:
            continue
        out.append({"kind": kind, "source": r["source"], "facility": r["facility"], "system": r["system"],
                    "field": r["field"], "from": prev or None, "to": new or None, "at": _iso(r["received_at"])})
        if len(out) >= DROPS_MAX:
            break
    return out


def _national(c, start: float, end: float) -> dict:
    sig = [{"trigger": r["trigger"], "key": r["signal_key"], "level": r.get("level"), "at": _iso(r["at"])}
           for r in ni._rows(c, "SELECT trigger, signal_key, level, at FROM nas_disruption_signals WHERE at >= ? "
                                "AND at <= ? AND our_feed = 0 ORDER BY at DESC LIMIT 200", (start, end))]
    ev = [{"id": r["id"], "level": r["level"], "opened_at": _iso(r["opened_at"]), "closed_at": _iso(r.get("closed_at")),
           "summary": r.get("summary")}
          for r in ni._rows(c, "SELECT id, level, opened_at, closed_at, summary FROM nas_disruption_events "
                               "WHERE opened_at <= ? AND (closed_at IS NULL OR closed_at >= ?) ORDER BY opened_at",
                            (end, start))]
    return {"signals": sig, "events": ev}


def build_map(hours: int = 24, end: float | None = None, ref: dict | None = None) -> dict:
    now = time.time()
    hours = max(1, min(int(hours), MAX_HOURS))
    end = min(float(end), now) if end is not None else now
    start = end - hours * 3600
    ref = ref if ref is not None else nasr.load_reference()
    from common import db
    from common import nas_status, tbfm_infra
    with db.conn() as c:
        ni._ensure(c)
        nas_status._ensure(c)            # SQLite twins only; no-ops on Postgres
        tbfm_infra._ensure(c)
        items = _items(c, start, end)
        prior, oldest = _prior_counts(c, start, ref)
        kinds, picture = _vs_normal(c, end)
        drops = _drops(c, end)
        national = _national(c, start, end)
    have_baseline = oldest is not None and end - oldest >= nd.BASELINE_DAYS * 86400
    groups: dict[str, dict] = {}
    by_place: dict[str, list[dict]] = {}
    unplaced = []
    for it in items:
        places = npl.infra_locate(it, ref)
        if not places:
            unplaced.append({"source": it["source"], "facility": it["facility"], "system": it["system"],
                             "state": it.get("state"), "first": _iso(it["first"]), "last": _iso(it["last"])})
            continue
        for p in places:
            k = f"{p['kind']}:{p['id']}"
            groups.setdefault(k, p)
            by_place.setdefault(k, []).append(it)
    out_places = []
    for k, p in groups.items():
        lines = _fold(by_place[k])
        sev = max((ln["severity"] for ln in lines), key=lambda s: SEV_RANK[s])
        label = nd.place_level(len(by_place[k]), prior.get(k, 0)) if have_baseline else "no_baseline"
        out_places.append({**p, "severity": sev, "unusual": label, "items": len(by_place[k]), "lines": lines})
    out_places.sort(key=lambda x: (-SEV_RANK[x["severity"]], x["kind"], x["id"]))
    return {
        "window": {"start": _iso(start), "end": _iso(end), "hours": hours},
        "generated_at": _iso(now),
        "reference_cycle": ref.get("cycle"),
        "summary": ni.picture_sentence(picture, end),
        "places": out_places,
        "unplaced": unplaced,
        "national": national,
        "vs_normal": {"kinds": kinds, "transitions_3h": drops, "baseline": "ok" if have_baseline else "no_baseline"},
    }


def unplaced_count(hours: int = 24, end: float | None = None) -> int:
    return len(build_map(hours, end).get("unplaced") or [])
