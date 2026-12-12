"""common/stdds_ismc.py -- STDDS ISMC decoding and judgement, pure logic (2026-12-12, NAS disruption tripwire
spec v4 section 11.1; operator-approved under the code freeze). No I/O: ingest/parsers/ismc_parser.py stores.

What arrives on our STDDS queue (census samples 12-10..12-12):
  - Service status (AS/IS/SS/TS): roots ending in "ServiceStatus" (AirportDataServiceStatus,
    SurfaceMovementEventServiceStatus, TerminalAutomationInformationServiceStatus, TowerDepartureEventServiceStatus)
    with a message rollup <serviceStatus> and one element per link whose tag ends in "Link" (starsLink, rvrLink,
    asdexLink, tdlsLink, ...; never a fixed family list): name, linkStatus, linkMode and per-connection
    connectionStatus / connectionState (Active/Standby: the only view of an A/B failover) / connectionMode.
    STARS links are named by TRACON (Y90_STARS), the others by airport ICAO (KVNY_TDLS, KLAX_ASDE-X), ASSC sites
    as asdexLink (PANC_ASSC); the placement key is the part before the last "_".
  - LS events: AssetMonitorMessage with severity, eventTime, facilityIdent and OMI_EVENT_TITLE
    ("SCT KVNY_TDLS FAILED"). AssetMessage messageType=Heartbeat is the STDDS heartbeat.
  - DS: STDDSStatus, ~130 KB (peer), one per site every ~120 s: DRS:messageFreq:<svc>:<stream>:<target> meters
    (count, mean, m1, m5, m15) and a ring buffer of the site's last ~200 log lines under systemEvents
    ("2026-12-11T23:44:42Z,ExternalLinkStatus:KSAN_RVR Link Status: FAILED (KSAN_RVR)").
  - TAStatus: per-TRACON TAIS mode/errCode.

Link up is not data flowing (peer: an ASDE-X feed stopped while ISMC said Normal), so the DS meters are judged:
  - on COUNTS only, never m1 (it decays for an hour after a stop and drops on quiet nights);
  - each stream's role is learned per UTC hour (dead / sporadic / traffic-following / steady); only a stream
    that normally advances at this hour (steady) is judged;
  - frozen = a judged stream flat for FROZEN_PUBS publications in a row while another meter in the same DS
    advanced in that publication; recovered after RECOVER_PUBS advancing publications;
  - "could not tell" (no meters, a counter reset, too little history, nothing else advanced) never alerts.

National signal (spec section 4): STDDS links FAILED at FAILED_FACILITIES_MIN or more facilities within
FAILED_WINDOW_S. Pure function only; push wiring is the alerting phase (with the own-feed gate, section 5).
"""
from __future__ import annotations

import hashlib
import json
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

FROZEN_PUBS = 3
RECOVER_PUBS = 2
ROLE_MIN_PUBS = 12            # publications at this UTC hour before a stream's role is trusted (~6 days at 2/h)
STEADY_RATIO = 0.9
SPORADIC_RATIO = 0.5
FAILED_FACILITIES_MIN = 6
FAILED_WINDOW_S = 15 * 60
EPISODE_BUCKET_S = 30 * 60

ISMC_ROOT_SUFFIXES = ("ServiceStatus",)
ISMC_ROOTS = frozenset({"STDDSStatus", "AssetMessage", "AssetMonitorMessage", "TAStatus"})
_ROOT_RE = re.compile(rb"<(?![?!])(?:[\w.-]+:)?([\w.-]+)")
_METER_PREFIX = "DRS:messageFreq:"
_LOG_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z),\s*([^:]+):\s*(.*)$")
_LOG_LINK_RE = re.compile(r"\(([A-Z0-9][\w-]*_[\w-]+)\)\s*$")
_LOG_STATE_RE = re.compile(r"Status:\s*([A-Z]+)")
_STATE_WORDS = ("FAILED", "NORMAL", "DEGRADED", "UNAVAILABLE", "AVAILABLE", "OFFLINE", "ONLINE", "UNKNOWN")


def _local(tag) -> str:
    return tag.rsplit("}", 1)[-1].rsplit(":", 1)[-1] if isinstance(tag, str) else ""


def root_local_name(payload: bytes) -> str:
    m = _ROOT_RE.search(payload[:600] if isinstance(payload, (bytes, bytearray)) else b"")
    return m.group(1).decode("ascii", "replace") if m else ""


def is_ismc(payload: bytes) -> bool:
    """Cheap classifier on the root's local name (first bytes only)."""
    root = root_local_name(payload)
    return root in ISMC_ROOTS or root.endswith(ISMC_ROOT_SUFFIXES)


def iso_epoch(v: str | None) -> float | None:
    if not v:
        return None
    try:
        return datetime.fromisoformat(v.strip().replace("Z", "+00:00")).astimezone(timezone.utc).timestamp()
    except ValueError:
        return None


def placement(link: str) -> str:
    """Placement key of a link name: the TRACON for STARS (Y90_STARS -> Y90), the airport for the others
    (KVNY_TDLS -> KVNY, KLAX_ASDE-X -> KLAX, PANC_ASSC -> PANC)."""
    return link.rsplit("_", 1)[0] if "_" in link else link


def family_of(tag: str, link: str) -> str:
    """STARS / RVR / ASDE-X / TDLS / ASSC / ... from the link name's suffix, else the element tag."""
    if "_" in link:
        return link.rsplit("_", 1)[1].upper()
    base = tag[:-4] if tag.lower().endswith("link") else tag
    return base.upper() or "LINK"


def _child_text(el: ET.Element, name: str) -> str | None:
    for c in el:
        if _local(c.tag) == name:
            return (c.text or "").strip() or None
    return None


def decode_service_status(payload: bytes) -> dict | None:
    """{service, service_status, links: [{link, family, facility, link_status, link_mode, connections,
    content_hash}]} or None when the root is not a *ServiceStatus."""
    try:
        root = ET.fromstring(payload)
    except ET.ParseError:
        return None
    service = _local(root.tag)
    if not service.endswith(ISMC_ROOT_SUFFIXES):
        return None
    links = []
    for el in root.iter():
        tag = _local(el.tag)
        if not tag.endswith("Link") or tag.endswith("Links"):
            continue
        name = _child_text(el, "name")
        if not name:
            continue
        conns = []
        for c in el.iter():
            if _local(c.tag) != "connection":
                continue
            conns.append({k: _child_text(c, k) for k in
                          ("name", "connectionStatus", "connectionState", "connectionMode")})
        rec = {"link": name, "family": family_of(tag, name), "facility": placement(name),
               "link_status": _child_text(el, "linkStatus"), "link_mode": _child_text(el, "linkMode"),
               "connections": sorted(conns, key=lambda x: x.get("name") or "")}
        rec["content_hash"] = hashlib.sha256(json.dumps(
            [rec["link_status"], rec["link_mode"], rec["connections"]], sort_keys=True).encode()).hexdigest()[:32]
        links.append(rec)
    return {"service": service, "service_status": _child_text(root, "serviceStatus"), "links": links}


def link_values(rec: dict) -> dict:
    """The fields stored as transitions for one link (status, mode, and each connection's three fields)."""
    vals = {"linkStatus": rec.get("link_status"), "linkMode": rec.get("link_mode")}
    for c in rec.get("connections") or []:
        n = c.get("name")
        if not n:
            continue
        for k in ("connectionStatus", "connectionState", "connectionMode"):
            vals[f"{n}:{k}"] = c.get(k)
    return vals


def decode_asset(payload: bytes) -> dict | None:
    """AssetMonitorMessage -> {kind:'ls', facility, facility_type, link, system, state, severity, event_time,
    title, asset}; AssetMessage heartbeat -> {kind:'heartbeat', ...}; else None."""
    try:
        root = ET.fromstring(payload)
    except ET.ParseError:
        return None
    rname = _local(root.tag)
    if rname not in ("AssetMessage", "AssetMonitorMessage"):
        return None
    nv = {}
    vals = {}
    for el in root.iter():
        t = _local(el.tag)
        if t == "namevalue" and el.get("name"):
            nv[el.get("name")] = el.get("value")
        elif len(el) == 0 and el.text and el.text.strip():
            vals.setdefault(t, el.text.strip())
    ts = iso_epoch(vals.get("eventTime") or root.get("timestamp"))
    if rname == "AssetMessage" or (root.get("messageType") or "").lower() == "heartbeat":
        return {"kind": "heartbeat", "asset": vals.get("assetName"), "event_time": ts,
                "subcategory": nv.get("OMI_EVENT_SUBCATEGORY")}
    title = (nv.get("OMI_EVENT_TITLE") or "").strip()
    desc = (nv.get("OMI_EVENT_DESCRIPTION") or "").strip()
    words = title.split()
    state = next((w for w in reversed(words) if w.upper() in _STATE_WORDS), None)
    link = next((w for w in words if "_" in w), None)
    if not link and desc:
        link = next((w for w in desc.split() if "_" in w), None)
    facility = vals.get("facilityIdent") or (words[0] if words else None)
    if not facility or not link:
        return None
    return {"kind": "ls", "facility": facility, "facility_type": vals.get("facilityType"),
            "link": link, "system": family_of("", link), "state": (state or "UNKNOWN").upper(),
            "severity": vals.get("severity"), "event_time": ts, "title": title[:300],
            "asset": vals.get("assetName")}


def episode_key(source: str, facility: str, system: str, t: float) -> str:
    """source|facility|system|30-min bucket (spec section 3): a link flapping every 5 s is one episode."""
    return f"{source}|{facility}|{system}|{int(t // EPISODE_BUCKET_S) * EPISODE_BUCKET_S}"


def decode_tastatus(payload: bytes) -> dict | None:
    try:
        root = ET.fromstring(payload)
    except ET.ParseError:
        return None
    if _local(root.tag) != "TAStatus":
        return None
    src = _child_text(root, "src")
    if not src:
        return None
    return {"facility": src, "mode": _child_text(root, "mode"), "errCode": _child_text(root, "errCode")}


def decode_ds(payload: bytes) -> dict | None:
    """STDDSStatus -> {meters: {meter: count}, log: [(epoch, category, text, link, state)], link_details: {..},
    mw_status}. Meter key = '<svc>:<stream>:<target>' (the DRS:messageFreq: prefix dropped)."""
    try:
        root = ET.fromstring(payload)
    except ET.ParseError:
        return None
    if _local(root.tag) != "STDDSStatus":
        return None
    meters: dict[str, float] = {}
    log: list[tuple] = []
    details: dict[str, str] = {}
    mw = None
    for p in root.iter():
        if _local(p.tag) != "p":
            continue
        k = p.get("k") or ""
        if k.startswith(_METER_PREFIX):
            for c in p:
                if c.get("k") == "count":
                    try:
                        meters[k[len(_METER_PREFIX):]] = float(c.get("v"))
                    except (TypeError, ValueError):
                        pass
        elif k == "systemEvents":
            for c in p:
                m = _LOG_RE.match(c.get("v") or "")
                if not m:
                    continue
                text = m.group(3).strip()[:400]
                lm = _LOG_LINK_RE.search(text)
                sm = _LOG_STATE_RE.search(text)
                log.append((iso_epoch(m.group(1)), m.group(2).strip()[:64], text,
                            lm.group(1) if lm else None, sm.group(1) if sm else None))
        elif k == "linkStatusDetails":
            for c in p:
                if c.get("k"):
                    details[c.get("k")] = (c.get("v") or "")[:64]
        elif k == "mwStatus":
            mw = p.get("v")
    return {"meters": meters, "log": log, "link_details": details, "mw_status": mw}


def stream_role(pubs: int, advancing: int) -> str:
    """Learned role of a meter at one UTC hour."""
    if pubs < ROLE_MIN_PUBS:
        return "unknown"
    if advancing == 0:
        return "dead"
    r = advancing / pubs
    if r >= STEADY_RATIO:
        return "steady"
    if r < SPORADIC_RATIO:
        return "sporadic"
    return "traffic-following"


def judge_publication(prev: dict, counts: dict, roles: dict) -> tuple[dict, dict]:
    """One DS publication for one site.

    prev:   meter -> {"count", "flat_runs", "advancing_runs", "verdict"} (stored state; may be empty)
    counts: meter -> count in this publication
    roles:  meter -> learned role at this UTC hour
    Returns (new_state, changed): new_state[meter] also carries "advanced" (True / False / None = unknown) for
    the role history; changed maps meter -> (old_verdict, new_verdict) for changes into or out of 'frozen'.
    Verdicts: 'flowing', 'frozen', 'not_judged', 'could_not_tell'."""
    advanced = {}
    for m, c in counts.items():
        p = prev.get(m)
        if p is None or p.get("count") is None:
            advanced[m] = None                       # first sight: unknown
        elif c < p["count"]:
            advanced[m] = None                       # counter reset (DS restart): unknown
        else:
            advanced[m] = c > p["count"]
    any_other = {m: any(a for n, a in advanced.items() if n != m and a) for m in counts}
    new, changed = {}, {}
    for m, c in counts.items():
        p = prev.get(m) or {}
        old_v = p.get("verdict", "unknown")
        flat = int(p.get("flat_runs") or 0)
        adv = int(p.get("advancing_runs") or 0)
        a = advanced[m]
        if a is True:
            adv, flat = adv + 1, 0
        elif a is False:
            flat, adv = flat + 1, 0
        else:
            flat, adv = 0, 0
        if roles.get(m) != "steady":
            v = "not_judged"
        elif a is None:
            v = old_v if old_v in ("frozen", "flowing") else "could_not_tell"
        elif old_v == "frozen":
            v = "flowing" if adv >= RECOVER_PUBS else "frozen"
        elif a is False and not any_other[m]:
            v = "could_not_tell"                     # nothing else moved either: the DS itself may be stale
        elif flat >= FROZEN_PUBS:
            v = "frozen"
        else:
            v = "flowing"
        new[m] = {"count": c, "flat_runs": flat, "advancing_runs": adv, "verdict": v, "advanced": a}
        if v != old_v and (v == "frozen" or old_v == "frozen"):
            changed[m] = (old_v, v)
    return new, changed


def meter_target(meter: str) -> tuple[str, str, str]:
    """'SMS:e06:KLAX_ASDE-X_A' -> (svc 'SMS', stream 'e06', target 'KLAX_ASDE-X_A')."""
    parts = meter.split(":", 2)
    while len(parts) < 3:
        parts.append("")
    return parts[0], parts[1], parts[2]


def target_facility(target: str) -> str:
    """Placement of a DS meter target, which carries the connection side: 'KLAX_ASDE-X_A' -> 'KLAX',
    'SCT_STARS_A' -> 'SCT'."""
    return target.split("_", 1)[0] if target else ""


def failed_facilities_signal(events: list[tuple[float, str, str]], now: float,
                             window_s: int = FAILED_WINDOW_S, minimum: int = FAILED_FACILITIES_MIN) -> dict | None:
    """events: (epoch, facility, state). The national STDDS signal (spec section 4): links FAILED at `minimum`
    or more distinct facilities within the last `window_s`. Returns {"facilities": [...], "count", "window_s",
    "since"} or None. A facility whose latest state in the window is NORMAL still counts (it failed in the
    window); the own-feed gate is applied by the caller (section 5)."""
    since = now - window_s
    fac = sorted({f for t, f, s in events if t is not None and since <= t <= now and (s or "").upper() == "FAILED"})
    if len(fac) < minimum:
        return None
    return {"facilities": fac, "count": len(fac), "window_s": window_s, "since": since}
