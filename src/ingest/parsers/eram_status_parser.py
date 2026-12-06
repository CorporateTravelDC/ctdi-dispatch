"""ingest.parsers.eram_status_parser -- SFDPS ERAM host status (topic ERGMP) decoder (2026-11-24, NAS
disruption tripwire Phase 1; spec v4 section 11.3, operator-approved under the code freeze).

What arrives (peer design; NOT yet confirmed on our subscription -- the 11-22/23 census showed no ERGMP
destination in the top 300 per hour, and at ~15 messages a day nationally it would sit under "~other"):
  - HS, one per centre, event-driven: propSourceFacility, propSentTime, operationalNativeStatus_140a (ON2/INA),
    plannedShutdownStatus_140b, switchOverStatus_140c, meteringStatus_140d (DON/DOF), RVSMStatus_140e,
    systemTypeId_168a, CMSVersionNo_169a, CMSReleaseInformation_169b (the ERAM field numbers are kept).
  - GH, rare: free-text facility remarks (remarks_11c).

Classification (is_ergmp): the JMS destination first (a segment-insensitive "ERGMP" match), then the root
element's LOCAL name only -- the default namespace contains "flightdata", so a namespace sniff would misfile it.
Before this module, parse_fdps_message() needed a <flight> element and returned None for these: dropped, not
misfiled.

Decoding is wrapper-agnostic: a record is the smallest element whose subtree holds exactly one
propSourceFacility and at least one status/remarks field, read from child elements or attributes by local name.
That keeps it working whether a document carries one HS, a collection of them, or a namespace-qualified root.

Storage: transitions only (common/nas_status.py -> nas_status_transitions), per centre, with prev -> new,
the publisher's time and ours. Silence never means down. No alerting, escalation, map or learned windows here
(later phases). Safe when nothing ever arrives: the only per-message cost on the FDPS flight stream is
is_ergmp(), a substring test on the destination and a root-name regex on the first bytes.
"""
from __future__ import annotations

import logging
import re
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

from ingest import census as _census

log = logging.getLogger(__name__)

SOURCE = "eram_status"
SYSTEM = "ERAM"

FACILITY_FIELD = "propSourceFacility"
TIME_FIELD = "propSentTime"
HS_STATUS_FIELDS = (
    "operationalNativeStatus_140a", "plannedShutdownStatus_140b", "switchOverStatus_140c",
    "meteringStatus_140d", "RVSMStatus_140e",
)
HS_INFO_FIELDS = ("systemTypeId_168a", "CMSVersionNo_169a", "CMSReleaseInformation_169b")
HS_FIELDS = HS_STATUS_FIELDS + HS_INFO_FIELDS
GH_FIELDS = ("remarks_11c",)
VALUE_FIELDS = HS_FIELDS + GH_FIELDS
ALL_FIELDS = (FACILITY_FIELD, TIME_FIELD) + VALUE_FIELDS
_BY_LOWER = {f.lower(): f for f in ALL_FIELDS}
REMARKS_MAX_CHARS = 2000

_ROOT_RE = re.compile(rb"<(?![?!])(?:[\w.-]+:)?([\w.-]+)")
_ERGMP_ROOT_HINTS = ("ergmp", "enroutegeneralmessage")
_CENTRE_RE = re.compile(r"^K(Z[A-Z]{2})$")


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].rsplit(":", 1)[-1] if isinstance(tag, str) else ""


def root_local_name(payload: bytes) -> str:
    m = _ROOT_RE.search(payload[:2048])
    return m.group(1).decode("ascii", "replace") if m else ""


def is_ergmp(dest: str | None, payload: bytes) -> bool:
    """True when this FDPS message is ERAM host status: destination first, then the root's local name."""
    if dest and "ERGMP" in dest.upper():
        return True
    root = root_local_name(payload).lower()
    return any(h in root for h in _ERGMP_ROOT_HINTS)


def _iso_epoch(v: str | None) -> float | None:
    if not v:
        return None
    s = v.strip()
    if re.fullmatch(r"\d{9,14}(\.\d+)?", s):
        x = float(s)
        return x / 1000.0 if x > 1e11 else x             # epoch ms or s
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)             # SWIM times are UTC
    return dt.timestamp()


def _norm_facility(v: str | None) -> str | None:
    if not v:
        return None
    s = v.strip().upper()
    m = _CENTRE_RE.match(s)
    return m.group(1) if m else (s or None)


def _own_fields(el: ET.Element) -> dict[str, str]:
    """Known fields carried by this element itself: its attributes, and itself when it is a field leaf."""
    out: dict[str, str] = {}
    for k, v in el.attrib.items():
        f = _BY_LOWER.get(_local(k).lower())
        if f and v is not None and v.strip():
            out[f] = v.strip()
    f = _BY_LOWER.get(_local(el.tag).lower())
    if f and el.text is not None and el.text.strip():
        out[f] = el.text.strip()
    return out


def _subtree_fields(el: ET.Element) -> tuple[dict[str, str], int]:
    vals: dict[str, str] = {}
    n_fac = 0
    for d in el.iter():
        own = _own_fields(d)
        if FACILITY_FIELD in own:
            n_fac += 1
        for k, v in own.items():
            vals.setdefault(k, v)
    return vals, n_fac


def decode(payload: bytes) -> list[dict]:
    """Decode every HS/GH record in an ERGMP document. Returns [] on a parse error or when none is found."""
    try:
        root = ET.fromstring(payload)
    except ET.ParseError as e:
        log.warning("eram_status: XML parse error: %s", e)
        return []
    parent = {c: p for p in root.iter() for c in p}
    units: list[ET.Element] = []
    seen: set[int] = set()
    for holder in root.iter():
        if FACILITY_FIELD not in _own_fields(holder):
            continue
        unit = None
        el = holder
        while el is not None:
            vals, n_fac = _subtree_fields(el)
            if n_fac > 1:
                break                                    # climbed into a collection of records
            unit = el
            if any(f in vals for f in VALUE_FIELDS):
                break
            el = parent.get(el)
        if unit is not None and id(unit) not in seen:
            seen.add(id(unit))
            units.append(unit)

    out: list[dict] = []
    for unit in units:
        vals, _ = _subtree_fields(unit)
        facility = _norm_facility(vals.get(FACILITY_FIELD))
        if not facility or not any(f in vals for f in VALUE_FIELDS):
            continue
        unit_name = _local(unit.tag).upper()
        if unit_name in ("HS", "GH"):
            kind = unit_name
        elif any(f in vals for f in HS_FIELDS):
            kind = "HS"
        else:
            kind = "GH"
        rec = {"kind": kind, "facility": facility, "sent_raw": vals.get(TIME_FIELD),
               "sent_at": _iso_epoch(vals.get(TIME_FIELD))}
        for f in VALUE_FIELDS:
            v = vals.get(f)
            if v is not None and f == "remarks_11c":
                v = " ".join(v.split())[:REMARKS_MAX_CHARS]
            rec[f] = v
        out.append(rec)
    return out


def handle(payload: bytes, dest: str | None = None, received_at: float | None = None) -> bool:
    """Decode an ERGMP document and store its transitions. True when at least one record was decoded
    (whether or not anything changed). Never raises."""
    from common import nas_status
    now = time.time() if received_at is None else received_at
    try:
        records = decode(payload)
    except Exception as e:
        log.warning("eram_status: decode failed: %s", e)
        records = []
    if not records:
        # counted and sampled so the next census shows an ERGMP shape we could not read
        _census.record("fdps", "ERGMP:undecoded", False, sample=payload, now=now)
        return False
    for kind in sorted({r["kind"] for r in records}):
        _census.sample("fdps", f"ERGMP:{kind}", payload, now=now)   # capped 5/type/day: the live shape
    for rec in records:
        _census.record("fdps", f"ERGMP:{rec['kind']}", True, now=now)
        values = {f: rec.get(f) for f in VALUE_FIELDS}
        detail = {k: v for k, v in rec.items() if v is not None}
        if dest:
            detail["destination"] = _census.dest_kind(dest)
        rows = nas_status.record_transitions(SOURCE, rec["facility"], SYSTEM, values,
                                             source_time=rec.get("sent_at"), received_at=now,
                                             msg_kind=rec["kind"], detail=detail)
        for r in rows:
            log.info("eram_status %s %s: %s -> %s (%s)", r["facility"], r["field"],
                     r["prev_state"], r["new_state"], r["change_kind"])
    return True
