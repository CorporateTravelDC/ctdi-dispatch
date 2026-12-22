"""Per-watch milestone source filter (operator 2026-12-21).

A flight watch can carry ``milestone_sources``: the source families whose
milestone pushes it wants, for example ``["tbfm"]``. The default (no value,
or ``["all"]``) is every source, which is the behaviour before this option.

A *milestone* is a movement or arrival event of the watched leg: an OOOI
phase (OUT, OFF, ON, IN), a departure or arrival message, an approach or
meter-fix approach, a local-range sighting, a landing, or a TBFM sequence
with its ETA. Everything else is NOT a milestone and is never filtered here:
identity queueing, binding and expiry, tail changes, cancellations,
diversions, EDCTs, TMIs, clearances, gates and the inbound aircraft.

The filter only decides whether a push goes to the phone. The event is still
written to the watch history (ntfy_fired=2), and the OOOI phase, the
authority gate and the watch ETA are not changed.

Logic rules that still hold under any filter:
- Only SWIM asserts OOOI. TBFM never asserts OOOI, so a TBFM-only watch gets
  no OOOI push at all; its milestones are TBFM sequence and ETA pushes.
- ADS-B never asserts ON or IN.
- A TBFM meter-fix time names its fix and is never shown as an arrival time.

Stdlib only: the web, poller, pusher and ingest images all import it.
"""
from __future__ import annotations

# Source families a caller may name. "all" alone means no filter.
FAMILIES = ("tbfm", "tfms", "fdps", "stdds", "tfdm", "acars", "adsb", "schedule")
ALL = "all"

# Milestone kinds (watchlist_trigger) whose source is fixed by the kind itself.
# FDPS details carry the FDPS message code in "source" (TH, IH, HV), so the kind decides.
_FIXED: dict[str, str] = {
    "tbfm_sequenced": "tbfm",
    "fdps_off": "fdps",
    "fdps_on": "fdps",
    "fdps_th_approach": "fdps",
    "fdps_th_meterfix_approach": "fdps",   # an FDPS position near a meter fix, not TBFM
    "tfms_ooooi": "tfms",
    "tfms_departure": "tfms",
    "tfms_arrival": "tfms",
    "tfms_track_approach": "tfms",
    "oooi_seeded_at_add": "tfms",
    "smes_oooi": "stdds",
    "oooi_in_inferred": "schedule",
    "watchlist_proximity": "adsb",
}

# Milestone kinds whose source is the detail's "source" field (the confirming source).
_FROM_DETAIL = frozenset({"oooi_out", "oooi_off", "oooi_on", "oooi_in"})

# ACARS kinds that are alerts, not milestones.
_ACARS_NOT_MILESTONE = frozenset({"acars_diversion", "acars_tfr_area"})

# A raw source label -> its family. Anything else is "unknown", which a filter never allows.
_FAMILY_OF: dict[str, str] = {
    "tbfm": "tbfm",
    "tfms": "tfms", "tfms_airline": "tfms",
    "fdps": "fdps",
    "stdds": "stdds", "smes": "stdds", "tdes": "stdds", "tdls": "stdds", "asde-x": "stdds",
    "tfdm": "tfdm",
    "acars": "acars", "vdl2": "acars", "hfdl": "acars",
    "adsb": "adsb", "ads-b": "adsb", "ultrafeeder": "adsb", "poller_sweep": "adsb",
    "airplanes_live": "adsb",
    "schedule": "schedule", "schedule_inference": "schedule",
}


def family(raw) -> str:
    """The source family of one raw source label, else "unknown"."""
    return _FAMILY_OF.get(str(raw or "").strip().lower(), "unknown")


def normalize(value) -> list[str] | None:
    """Validate a caller's value. Returns the sorted family list, or None for
    "every source" (None, an empty list, or ["all"]). Raises ValueError on an
    unknown family or on "all" mixed with a family."""
    if value is None:
        return None
    if isinstance(value, str):
        value = [v for v in value.split(",")]
    items = sorted({str(v).strip().lower() for v in value if str(v).strip()})
    if not items:
        return None
    if ALL in items:
        if len(items) > 1:
            raise ValueError("milestone_sources: 'all' cannot be combined with a source")
        return None
    bad = [v for v in items if v not in FAMILIES]
    if bad:
        raise ValueError(f"milestone_sources: unknown source(s) {bad}; allowed: {list(FAMILIES)} or ['all']")
    return items


def encode(value: list[str] | None) -> str:
    """Stored text: a comma list, or "all". Always a value, so a refresh can
    tell "not given" (keep the stored one) from "all" (reset)."""
    return ",".join(value) if value else ALL


def decode(stored) -> list[str] | None:
    """Stored text -> family list, or None for every source (NULL, "", "all")."""
    if stored is None:
        return None
    if isinstance(stored, (list, tuple)):
        items = [str(v).strip().lower() for v in stored if str(v).strip()]
    else:
        items = [v.strip().lower() for v in str(stored).split(",") if v.strip()]
    if not items or ALL in items:
        return None
    return sorted(set(items))


def milestone_source(kind: str | None, detail: dict | None) -> str | None:
    """The source family of a milestone push, or None when the push is not a milestone."""
    kind = str(kind or "")
    detail = detail or {}
    if kind in _FIXED:
        return _FIXED[kind]
    if kind in _FROM_DETAIL:
        return family(detail.get("source"))
    if kind.startswith("acars_") and kind not in _ACARS_NOT_MILESTONE:
        return "acars"
    return None


def allows(entry: dict | None, source_family: str) -> bool:
    """True when the watch takes milestone pushes from this family."""
    wanted = decode((entry or {}).get("milestone_sources"))
    return wanted is None or source_family in wanted


def suppressed(entry: dict | None, kind: str | None, detail: dict | None) -> str | None:
    """The family that a filter suppresses for this push, else None (the push goes ahead)."""
    src = milestone_source(kind, detail)
    if src is None or allows(entry, src):
        return None
    return src
