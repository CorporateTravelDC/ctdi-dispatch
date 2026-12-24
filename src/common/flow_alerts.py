"""common.flow_alerts -- ground stops, ground delay programs and EDCT counts NATIONWIDE on the TFMS flow alerts
(operator 2026-12-24: "a GDP, GS, and EDCT detector nationwide that goes into its own flow management alerts").

Run by the NAS tripwire pass (common.nas_infra.run, every 10 min, host-side), never by the SWIM ingest, so nothing
here can slow or stop ingest. It reads what the TFMS ingest already stores nationwide (SWIM_STORAGE_SCOPE=national):
  * nas_programs           active GS and GDP rows, one program per type and airport (TFMS rows win over REST rows)
  * tfms_param_delay_stats TFMS's own ACTUAL GDP/AFP delay statistics per control element: affected flights (the
                           flights holding an EDCT) and the average and maximum delay. One row per element, so the
                           count never needs one push per flight. Per-flight EDCT pushes stay for watched flights
                           only (aviation/tfms_edct in the TFMS ingest, unchanged).
Pushes go to the TFMS flow alerts topic (TOPIC), vertical nas, loud by the airport's tier (common.airport_priority,
operator 2026-12-24: nationwide awareness with a priority tier on top):
  * dc_metro and learned (high, p4; an active watch's airports count as learned): program_new for a new program,
    program_status_high for each change and the end, edct_element_high for EDCTs. Sent at once, quiet window or not.
  * top_into_dc (elevated, p3, one push each) and national (normal, p3, AGGREGATED: two or more due at once go as
    one flow_digest push): program_status for the start, each change and the end, edct_element for EDCTs.
  * a change = end time moved (program_end_move_min), average delay moved (program_delay_step_min), cause changed,
    or a new program id. EDCTs per control element: when they start, and when the count or the average or maximum
    delay rises past its step (THRESHOLDS edct_*), at most one per element per edct_min_gap_min; edct_element_end
    when the element has no current ACTUAL statistics.
  * NAS_PROGRAM_PUSH_SCOPE=watched pushes only the dc_metro, learned and top_into_dc tiers; the default is all.
Quiet windows (21:00-22:00 and 05:00-06:00 ET, common.reconcile_alert.in_quiet_window) hold every tier below high;
held notices are sent by the first pass after the window, never dropped. More than flow_digest_over top_into_dc
notices at once also go as one digest. The first pass with no state records what is already active and sends one
"on" notice instead of a push per program.
State: ~/.local/state/ctdc/flow-alerts.json (FLOW_ALERT_STATE overrides; tests use a tmp file).
Outside record (2026-12-24, operator): each run() puts its GS/GDP starts and changes in LAST_EVENTS. The tripwire pass
gives them to common.wayback_save after every push is sent. A later notice for the same program (a change or the end)
cites the snapshot URLs in its detail ("outside_refs") and in its message. The first push never waits for a save.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path

from common import airport_priority as ap

log = logging.getLogger(__name__)

TOPIC = "tfms-alerts"
VERTICAL = "nas"
KIND_WATCHED_NEW = "program_new"
KIND_STATUS = "program_status"
KIND_EDCT = "edct_element"
KIND_EDCT_END = "edct_element_end"
KIND_DIGEST = "flow_digest"
KIND_STATUS_HIGH = "program_status_high"
KIND_EDCT_HIGH = "edct_element_high"
PROGRAM_TYPES = ("GS", "GDP")
EDCT_TYPES = ("GDP", "AFP")
TFMS_SOURCES = ("tfms", "swim_tfms")
NAMES = {"GS": "Ground stop", "GDP": "Ground delay program"}

SENDER = None          # tests: a callable(notice) -> bool replaces ntfy
LAST_EVENTS: list[dict] = []   # the GS/GDP starts and changes of the last run(), for common.wayback_save
REFS_WINDOW_S = 86400  # a later notice cites outside records of the same program from this period only


def _status_kind(tier: str) -> str:
    return KIND_STATUS_HIGH if tier in ap.HIGH else KIND_STATUS


def _edct_kind(tier: str) -> str:
    return KIND_EDCT_HIGH if tier in ap.HIGH else KIND_EDCT


def _th(name: str) -> float:
    from common import push_policy_registry as reg
    return reg.threshold(VERTICAL, name)


def push_scope() -> str:
    v = os.environ.get("NAS_PROGRAM_PUSH_SCOPE", "all").strip().lower()
    return "watched" if v == "watched" else "all"


def _state_path() -> Path:
    return Path(os.environ.get("FLOW_ALERT_STATE", str(Path.home() / ".local/state/ctdc/flow-alerts.json")))


def _load() -> dict | None:
    try:
        v = json.loads(_state_path().read_text())
        return v if isinstance(v, dict) else None
    except (OSError, ValueError):
        return None


def _save(st: dict) -> None:
    p = _state_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, sort_keys=True))
    tmp.replace(p)


def _num(v) -> float | None:
    try:
        if v is None or str(v).strip() in ("", "None"):
            return None
        return float(v)
    except (TypeError, ValueError):
        return None


def _epoch(v) -> float | None:
    n = _num(v)
    if n is not None:
        return n
    try:
        d = datetime.fromisoformat(str(v).strip().replace("Z", "+00:00"))
        return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp()
    except (TypeError, ValueError):
        return None


def _airport(fac: str) -> str:
    f = (fac or "").strip().upper()
    return f[1:] if len(f) == 4 and f.startswith("K") else f


def read_programs(rows: list[dict]) -> dict[str, dict]:
    """Active GS/GDP rows -> {"GS:QAA": program}. ACTUAL only (a PLANNED/proposed program is not pushed)."""
    out: dict[str, dict] = {}
    for r in rows:
        typ = str(r.get("type") or "").upper()
        fac = _airport(r.get("facility") or "")
        if typ not in PROGRAM_TYPES or not fac:
            continue
        try:
            raw = json.loads(r.get("raw_json") or "{}")
            raw = raw if isinstance(raw, dict) else {}
        except (TypeError, ValueError):
            raw = {}
        if str(raw.get("status") or "ACTIVE").upper() == "PLANNED":
            continue
        p = {"key": f"{typ}:{fac}", "type": typ, "facility": fac, "program_id": str(r.get("program_id") or ""),
             "start": _epoch(raw.get("start_time")), "end": _epoch(raw.get("end_time")),
             "avg": _num(raw.get("avg_delay_minutes")), "max": _num(raw.get("max_delay_minutes")),
             "reason": str(raw.get("reason") or "").strip()[:80], "centre": str(raw.get("center") or "").upper(),
             "tfms": str(r.get("source") or "").lower() in TFMS_SOURCES, "at": _num(r.get("fetched_at")) or 0.0}
        old = out.get(p["key"])
        if old is None or (p["tfms"], p["at"]) > (old["tfms"], old["at"]):
            out[p["key"]] = p
    return out


def read_edct(rows: list[dict] | None, now: float) -> dict[str, dict] | None:
    """ACTUAL GDP/AFP delay statistics -> {element: {count, avg, max}}; None when the table could not be read (then
    no EDCT notice is sent, and no element is called ended)."""
    if rows is None:
        return None
    stale = _th("edct_stale_min") * 60
    out: dict[str, dict] = {}
    for r in rows:
        if str(r.get("tmi_state") or "").upper() != "ACTUAL":
            continue
        if str(r.get("parameters_type") or "").upper() not in EDCT_TYPES:
            continue
        el = _airport(r.get("elem_name") or "")
        seen = _epoch(r.get("last_seen"))
        end = _epoch(r.get("cumulative_end_time")) or _epoch(r.get("event_end_time"))
        n = int(_num(r.get("affected_flights")) or 0)
        if not el or seen is None or now - seen > stale or (end is not None and end < now) or n <= 0:
            continue
        cur = {"count": n, "avg": round(_num(r.get("avg_delay_after_min")) or 0.0),
               "max": round(_num(r.get("max_delay_after_min")) or 0.0)}
        old = out.get(el)
        if old is None or cur["count"] > old["count"]:
            out[el] = cur
    return out


def _sig(p: dict) -> dict:
    return {k: p.get(k) for k in ("program_id", "end", "avg", "reason")}


def _changed(old: dict, p: dict) -> list[str]:
    why = []
    if old.get("program_id") != p["program_id"]:
        why.append("revised")
    if old.get("end") and p["end"] and abs(p["end"] - old["end"]) >= _th("program_end_move_min") * 60:
        why.append("end time moved")
    if old.get("avg") is not None and p["avg"] is not None and abs(p["avg"] - old["avg"]) >= _th("program_delay_step_min"):
        why.append("average delay moved")
    if old.get("reason") and p["reason"] and old["reason"] != p["reason"]:
        why.append("cause changed")
    return why


def _fmt(ts: float | None) -> str:
    from common import nas_disruption as nd
    return nd.fmt_utc_et(ts) if ts else "?"


def _edct_text(e: dict | None) -> str:
    return f"EDCTs: {e['count']} flights, avg {e['avg']} min, max {e['max']} min" if e else ""


def _program_message(p: dict, state: str, why: list[str], e: dict | None, now: float) -> tuple[str, str]:
    name = NAMES.get(p["type"], p["type"])
    title = {"new": f"{p['type']} {p['facility']}: new", "changed": f"{p['type']} {p['facility']}: updated",
             "ended": f"{p['type']} {p['facility']}: ended"}[state]
    if state == "ended":
        return title, f"{name} at {p['facility']} is no longer active as of {_fmt(now)}."
    parts = [f"{name} at {p['facility']}" + (f" ({p['centre']})" if p.get("centre") else "")]
    if p.get("end"):
        parts.append(f"until {_fmt(p['end'])}")
    if p.get("avg") is not None:
        parts.append(f"avg delay {round(p['avg'])} min" + (f", max {round(p['max'])}" if p.get("max") is not None else ""))
    if p.get("reason"):
        parts.append(p["reason"].title())
    if why:
        parts.append("; ".join(why))
    if e:
        parts.append(_edct_text(e))
    return title, ". ".join(parts)[:400]


def _notice(kind: str, title: str, message: str, priority: int, entity: str, detail: dict, tier: str) -> dict:
    return {"kind": kind, "title": title[:80], "message": message, "priority": priority, "entity": entity,
            "detail": detail, "tier": tier}


def _send(n: dict) -> bool:
    if SENDER:
        return bool(SENDER(n))
    from common import ntfy_push
    return bool(ntfy_push.send(TOPIC, n["message"][:1000], title=n["title"][:80], priority=n.get("priority", 3),
                               kind=n["kind"], vertical=VERTICAL, entity=n.get("entity"), detail=n.get("detail")))


def _quiet(now: float) -> bool:
    from common import reconcile_alert
    return reconcile_alert.in_quiet_window(now)


def _digest(batch: list[dict], what: str) -> dict:
    body = "\n".join(f"{n['title']}: {n['message']}" for n in batch)
    return _notice(KIND_DIGEST, f"Flow alerts: {len(batch)} {what}", body[:3900], ap.priority_for("national"),
                   "digest", {"digest": hashlib.sha256(body.encode()).hexdigest()[:16]}, "national")


def _deliver(st: dict, due: list[dict], now: float) -> list[str]:
    """High tiers (dc_metro, learned) go at once, quiet window or not. top_into_dc and national are held in a quiet
    window, else sent with every held one: top_into_dc one by one, national as ONE digest when two or more are due
    (aggregated), and top_into_dc too when more than flow_digest_over are due. A failed send is kept for next pass."""
    out: list[str] = []
    held = st.setdefault("held", [])
    later = []
    for n in due:
        if n["tier"] in ap.HIGH:
            ok = _send(n)
            out.append(f"{n['kind']}:{n['entity']}:{'sent' if ok else 'held'}")
            if not ok:
                held.append(n)
        else:
            later.append(n)
    if _quiet(now):
        held.extend(later)
        out += [f"{n['kind']}:{n['entity']}:held" for n in later]
        return out
    batch, st["held"] = held + later, []
    hi = [n for n in batch if n["tier"] in ap.HIGH]                       # failed high sends from earlier passes
    mid = [n for n in batch if n["tier"] == "top_into_dc"]
    low = [n for n in batch if n["tier"] not in ap.HIGH and n["tier"] != "top_into_dc"]
    groups: list[tuple[list[dict], dict | None]] = [([n], None) for n in hi]
    if len(mid) > _th("flow_digest_over"):
        groups.append((mid, _digest(mid, "changes near the top routes into DC")))
    else:
        groups += [([n], None) for n in mid]
    if len(low) >= 2:
        groups.append((low, _digest(low, "changes nationwide")))
    else:
        groups += [([n], None) for n in low]
    for members, dg in groups:
        n = dg or members[0]
        ok = _send(n)
        out.append(f"{n['kind']}:{len(members) if dg else n['entity']}:{'sent' if ok else 'held'}")
        if not ok:
            st["held"].extend(members)
    return out


def run(program_rows: list[dict] | None, edct_rows: list[dict] | None, now: float,
        watched: set[str]) -> list[str]:
    """One pass. program_rows None = nas_programs could not be read (nothing is called ended). Returns what went out."""
    LAST_EVENTS.clear()
    progs = read_programs(program_rows) if program_rows is not None else None
    edct = read_edct(edct_rows, now)
    st = _load()
    first = st is None
    st = st or {}
    st.setdefault("programs", {})
    st.setdefault("edct", {})
    only_ours = push_scope() == "watched"
    watched = {_airport(a) for a in watched}

    def tier(fac: str) -> str | None:
        t = ap.tier_for(fac, watched)
        return None if (only_ours and t == "national") else t

    if first:
        for k, p in (progs or {}).items():
            st["programs"][k] = _sig(p)
        for el, e in (edct or {}).items():
            st["edct"][el] = {**e, "since": now, "pushed_at": now, "step": 0}
        gs = sum(1 for p in (progs or {}).values() if p["type"] == "GS")
        gdp = sum(1 for p in (progs or {}).values() if p["type"] == "GDP")
        n = _notice(KIND_DIGEST, "Flow alerts nationwide: on",
                    f"Active now: {gs} ground stop(s), {gdp} ground delay program(s), {len(edct or {})} element(s) "
                    f"with EDCTs. From here, each start, change and end is pushed.", 3, "seed",
                    {"digest": f"seed:{int(now)}"}, "national")
        out = _deliver(st, [n], now)
        _save(st)
        return out

    due: list[dict] = []
    folded: set[str] = set()
    if progs is not None:
        for k, p in progs.items():
            t = tier(p["facility"])
            old = st["programs"].get(k)
            st["programs"][k] = _sig(p)
            if t is None:
                continue
            e = (edct or {}).get(p["facility"]) if p["type"] == "GDP" else None
            if old is None:
                title, msg = _program_message(p, "new", [], e, now)
                kind = KIND_WATCHED_NEW if t in ap.HIGH else KIND_STATUS
                due.append(_notice(kind, title, msg, ap.priority_for(t), k,
                                   {"program_id": p["program_id"] or k, "state": "new"}, t))
                _event(k, "new", p["program_id"] or k)
                if e:
                    folded.add(p["facility"])
            else:
                why = _changed(old, p)
                if why:
                    title, msg = _program_message(p, "changed", why, e, now)
                    sig = hashlib.sha256(json.dumps(_sig(p), sort_keys=True).encode()).hexdigest()[:12]
                    due.append(_notice(_status_kind(t), title, msg, ap.priority_for(t), k,
                                       {"program_id": p["program_id"] or k, "state": "changed", "sig": sig}, t))
                    _event(k, "changed", f"{p['program_id'] or k}:{sig}")
        for k in [k for k in st["programs"] if k not in progs]:
            old = st["programs"].pop(k)
            typ, fac = k.split(":", 1)
            t = tier(fac)
            if t is None:
                continue
            title, msg = _program_message({"type": typ, "facility": fac}, "ended", [], None, now)
            due.append(_notice(_status_kind(t), title, msg, ap.priority_for(t), k,
                               {"program_id": old.get("program_id") or k, "state": "ended"}, t))

    if edct is not None:
        gap = _th("edct_min_gap_min") * 60
        for el, e in edct.items():
            rec = st["edct"].get(el)
            t = tier(el)
            if rec is None:
                st["edct"][el] = {**e, "since": now, "pushed_at": now, "step": 0}
                if t is None or el in folded:
                    continue
                due.append(_notice(_edct_kind(t), f"EDCTs at {el}", f"EDCTs issued at {el}. {_edct_text(e)}.",
                                   ap.priority_for(t), el, {"element": el, "episode": str(int(now)), "step": "0"}, t))
                continue
            rise = (e["count"] >= rec["count"] + _th("edct_count_step")
                    or e["avg"] >= rec["avg"] + _th("edct_avg_step_min")
                    or e["max"] >= rec["max"] + _th("edct_max_step_min"))
            if not rise or now - rec.get("pushed_at", 0) < gap:
                continue
            step = int(rec.get("step", 0)) + 1
            st["edct"][el] = {**e, "since": rec["since"], "pushed_at": now, "step": step}
            if t is None:
                continue
            due.append(_notice(_edct_kind(t), f"EDCTs at {el}: rising",
                               f"EDCTs at {el} up from {rec['count']} flights (avg {rec['avg']}, max {rec['max']}). "
                               f"{_edct_text(e)}.", ap.priority_for(t), el,
                               {"element": el, "episode": str(int(rec["since"])), "step": str(step)}, t))
        for el in [el for el in st["edct"] if el not in edct]:
            rec = st["edct"].pop(el)
            t = tier(el)
            if t is None:
                continue
            due.append(_notice(KIND_EDCT_END, f"EDCTs at {el}: ended",
                               f"No current EDCT program statistics for {el} as of {_fmt(now)}.", 2, el,
                               {"element": el, "episode": str(int(rec.get("since", now)))}, t))

    _cite_outside_refs(due, now)
    out = _deliver(st, due, now)
    _save(st)
    return out


def _event(key: str, state: str, ident: str) -> None:
    """One GS/GDP start or change for common.wayback_save: its event key, its entity and the public FAA pages."""
    from common import wayback_save
    LAST_EVENTS.append({"event_key": f"flow:{key}:{state}:{ident}"[:200], "entity": f"flow:{key}",
                        "urls": wayback_save.urls_for_program()})


def _cite_outside_refs(due: list[dict], now: float) -> None:
    """A change or an end of a program cites the snapshot URLs that earlier events of the same program got (common.
    wayback_save, last REFS_WINDOW_S). A start cites nothing. "outside_refs" is a noise key for the push policy, so a
    citation never changes a notice's identity. Never raises."""
    try:
        from common import wayback_save
        for n in due:
            if n.get("detail", {}).get("state") not in ("changed", "ended") or ":" not in str(n.get("entity")):
                continue
            refs = wayback_save.refs_for_entity(f"flow:{n['entity']}", since=now - REFS_WINDOW_S)
            if refs:
                n["detail"]["outside_refs"] = refs[-3:]
                n["message"] = f"{n['message']} Public record: {refs[-1]}"
    except Exception as e:   # noqa: BLE001
        log.warning("flow_alerts: outside refs not read (%s)", type(e).__name__)
