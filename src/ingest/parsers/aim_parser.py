"""
ingest.parsers.aim_parser — FAA FNS AIM NOTAM parser (AIXM 5.1 BasicMessage).

FNS delivers AIXM 5.1 AIXMBasicMessage XML over Solace AMQP. Structure:

  message:AIXMBasicMessage
    message:hasMember
      event:Event
        event:timeSlice > event:EventTimeSlice
          event:textNOTAM > event:NOTAM   ← NOTAM payload
          event:extension > fnse:EventExtension  ← ICAO loc + classification
    message:hasMember
      aixm:AirportHeliport   ← airport reference, ignored

Storage/alert routing:
  Permanent watch set : DC_STATIONS (KDCA, KIAD, KBWI, KFDK, KHEF, KJYO, KGAI)
  Transient watch set : K[A-Z]{3} codes in today's runsheet trip locations,
                        minus permanent set (non-DC origin/dest airports)
  DC-region ARTCCs    : ZDC, ZNY, ZID, ZTL, ZOB -- any NOTAM (FDC or NOTAM-D)
                        affecting one of these FIRs is always stored, not just
                        alerted (see DC_REGION_ARTCCS)
  FDC elsewhere       : stored nationwide only if it reads as a major
                        event/closure/airshow/VIP TFR (CFR 91.137/141/143/145,
                        99.7, or matching keywords -- see
                        _is_national_significant). Routine FDC noise from
                        outside the DC region is dropped at write time.
  VIP (POTUS/VP/AF1/AF2/Marine One) : always stored + alerted, nationwide,
                        regardless of facility.
  US Antarctic        : every US Antarctic station is stored (keep class,
                        never alerted by itself) -- is_us_antarctic(),
                        operator 2026-10-20.
  Dedup               : forward-only, keyed on notam_id with a full
                        content hash (classification + effective window +
                        text) -- an unchanged NOTAM never re-alerts, an
                        amendment under the same ID re-alerts immediately
                        (2026-09-03 redesign; was a 24h re-fire window on
                        a hash of just the ID)
  Alert routing (refined 2026-08-03): VIP -> hot-alerts priority=5.
                        Flight-restriction NOTAMs (TFRs, restricted/
                        prohibited airspace) -> fdps-alerts/fdps-<zone>
                        priority=4, fired on first occurrence (not
                        escalation-gated -- a lone TFR is itself
                        alert-worthy). Everything else in the watch set
                        (IAP/ASDE-X/other NOTAM-D content) -> nas-alerts
                        priority=3, plus aim_fns-alerts/aim_fns-<zone>
                        (escalation-gated, see shared.sector_coalesce).

NOTAM ID: "{location}/{year}/{number}" e.g. "PSG/2026/081"
Effective timestamps: YYYYMMDDHHmm compact (12-digit UTC) e.g. "202606152335"
"""
from __future__ import annotations

import json
import logging
import re
import time
from datetime import datetime, timezone

import xml.etree.ElementTree as ET

from common import db
from common.ntfy_push import send as ntfy_send
from common.push_dedup import PushDedup, content_hash
from ingest import config as ingest_config
from ingest.parsers.geo_filter import is_core_airport, passes_geo_filter  # noqa: F401 -- is_core_airport kept for callers/tests

log = logging.getLogger("ingest.parsers.aim")

_NS = {
    "message": "http://www.aixm.aero/schema/5.1/message",
    "event":   "http://www.aixm.aero/schema/5.1/event",
    "aixm":    "http://www.aixm.aero/schema/5.1",
    "fnse":    "http://www.aixm.aero/schema/5.1/extensions/FAA/FNSE",
    "gml":     "http://www.opengis.net/gml/3.2",
}

# Permanent watch set — mirrors DC_STATIONS in metar.py
_PERMANENT_AIRPORTS: frozenset[str] = frozenset({
    "KDCA", "KIAD", "KBWI", "KFDK", "KHEF", "KJYO", "KGAI",
})

_ICAO_RE = re.compile(r"\b(K[A-Z]{3})\b")
# 2026-09-03 (forward-only push_dedup redesign): dedup_secs no longer forces
# a daily re-push -- under the old semantics every active NOTAM that kept
# getting rebroadcast re-alerted once per 24h for its entire life (1,300+
# live entries in pusher-notam-dedup.json, i.e. 1,300+ re-alerts per day at
# steady state). Now an unchanged NOTAM alerts exactly once and only a
# genuine amendment (see _fire_notam_alert's content hash) re-alerts.
# dedup_secs=86400 is retained so the eviction/retention horizon stays at
# the proven 10x = 10 days (any longer and the full-file rewrite per alert
# regrows toward the 328KB problem the 2026-08-26 C-21 fix addressed; a
# NOTAM rebroadcast unchanged past 10 days re-alerts once, which is still
# 10x quieter than the old daily repeat).
_DEDUP_TTL = 86400
_NOTAM_DEDUP = PushDedup("notam", dedup_secs=_DEDUP_TTL)

_VIP_KEYWORDS = frozenset({
    "POTUS", "PRESIDENT", "AIR FORCE ONE", "MARINE ONE", "AIR FORCE 1",
    "AIR FORCE 2", "VPOTUS", "VICE PRESIDENT", "AIR FORCE TWO",
})
# 2026-09-27: dropped the short substring tokens "AF1"/"AF2" -- they violated
# this set's own rule (see the SAM/CRANE note below: short identifiers go in
# the word-boundary regex, not this substring set). NOTAM free text is dense
# with aviation-facility identifiers where AF1/AF2 are taxiway/stand/ramp names
# ("TWY AF1 CLSD", "STANDS AF1 THRU AF2"), each of which was substring-matching
# _is_vip_notam and routing to hot-alerts p5 -- a max-noise false VIP hit.
# No true positive is lost: real VIP TFR NOTAMs cite CFR 91.137/141/143/145 or
# 99.7 (caught by _is_national_significant / _is_flight_restriction_notam) and
# use the spelled/numeral forms above; live AF1/AF2 CALLSIGNS are matched on the
# parsed callsign field by fdps_parser.is_marine_one, not NOTAM free text.
# Also added "AIR FORCE 2" -- the numeral form was missing while "AIR FORCE 1"
# was present. A word-boundary regex would NOT have helped: taxiway "AF1" is
# itself word-bounded, so removal is the correct minimal fix, not \bAF1\b.

# 2026-09-22 (operator): VENUS / CRANE / SAM added as VIP movement
# (CRANE narrowed to the callsign form only on 2026-10-05 -- see below)
# identifiers. Deliberately NOT added to _VIP_KEYWORDS above, because that
# set is matched with a bare `kw in upper` substring test and these three are
# short enough for that to be actively wrong:
#   SAM   -> would fire on SAMPLE, SAMOA, TRANSAM, SAMSON, any "...SAM..."
#   CRANE -> would fire on CRANEBROOK and on literal crane (construction
#            obstruction) NOTAMs, which are common and are NOT VIP movement
#   VENUS -> safest of the three, kept here for consistency
# Matching them on word boundaries instead keeps the true positives and drops
# that entire false-positive class. Same failure mode as the 2026-09-21
# aircraft-type extractor bug (MAX8 from "737 MAX 8", NEW269 from "New
# 269-Foot"), where prefix-only validation let substrings through and 38,360
# bad edges had to be purged. Add future SHORT identifiers here, not above;
# multi-word phrases are safe in the substring set.
# A NUMBER IS REQUIRED (one optional space): SAM41, MCM47, VENUS 2, SAM 28000.
# 2026-10-20 (operator): the 09-22 form was `\d*`, so the bare words matched
# too -- a McMurdo Station helipad NOTAM ("...RADIUS OF MCM HELIPAD...",
# location NZWD; MCM = McMurdo) was stored and routed as VIP movement on that
# alone. Same rule as CRANE below: these are callsigns, never words.
# The number must not be a measurement either ("MCM 1.5NM", "SAM 200FT").
_VIP_CALLSIGN_RE = re.compile(
    r"\b(?:VENUS|SAM|MCM) ?\d+\b(?!\s*(?:\.\d|NM\b|FT\b|FEET\b|MSL\b|AGL\b|M\b|KM\b|SM\b))"
)

# CRANE (2026-10-05, operator: "it should only be for call signs"). CRANE is a
# CALLSIGN family -- CRANE01 / CRANE 05 / CRANE 50, the non-VIP callsigns of the
# Air Force One / Air Force Two training aircraft -- and nothing else. The
# 09-22 rule matched the WORD and only suppressed a few obstruction phrasings,
# so every "TEMPORARY CRANE 474 MSL", "TEMP CRANE 2.2NM FROM DER", "BELOTTI
# CRANE 20 TONS" (1,401 crane NOTAMs in the table on 10-05, 218 of them with a
# number after the word) still landed on hot-alerts as VIP movement.
# Now: CRANE + exactly two digits (optionally one space), word-bounded, and the
# number must not be a measurement (MSL/AGL/FT/FEET/NM/M/TON(S)/decimal), nor
# the word an obstruction (TEMP/TEMPORARY/TOWER/MOBILE/... CRANE). Bare CRANE
# never matches.
_CRANE_CALLSIGN_RE = re.compile(
    r"(?<!TEMPORARY )(?<!TEMP )(?<!TOWER )(?<!MOBILE )(?<!CONSTRUCTION )(?<!CRAWLER )(?<!LUFFING )"
    r"\bCRANE ?\d{2}\b"
    r"(?!\s*(?:\.\d|MSL\b|AGL\b|FT\b|FEET\b|NM\b|M\b|TONS?\b|T\b|'|%))"
)


# ARTCCs covering the DC operating region -- any NOTAM tied to one of these
# FIRs is a must-ingest regardless of classification (Washington, New York,
# Indianapolis, Atlanta, Cleveland all border or overlap ZDC-relevant traffic).
DC_REGION_ARTCCS: frozenset[str] = frozenset({"ZDC", "ZNY", "ZID", "ZTL", "ZOB"})

# Nationwide FDC NOTAMs outside the DC region are only worth keeping if they
# read as a genuinely major event -- airshows, VIP movement, disasters,
# space launches, large-scale closures. Everything else nationwide is noise.
# FAA TFR text conventionally cites the governing CFR section, which is the
# most reliable signal; keywords are a fallback for text that doesn't.
_NATIONAL_SIGNIFICANT_CFR_RE = re.compile(r"\b91\.(137|141|143|145)\b|\b99\.7\b")
_NATIONAL_SIGNIFICANT_KEYWORDS = frozenset({
    "AIR SHOW", "AIRSHOW", "AERIAL DEMONSTRATION", "SPORTING EVENT",
    "STADIUM", "SPACE LAUNCH", "SPACEPORT", "DISASTER", "HAZARD AREA",
    "RUNWAY CLOSED", "AIRPORT CLOSED", "CLOSED INDEFINITELY",
})


def _is_national_significant(notam_text: str) -> bool:
    """True if a nationwide FDC NOTAM is a major event/closure/airshow/VIP TFR
    worth keeping outside the DC region (see module docstring)."""
    upper = (notam_text or "").upper()
    if _NATIONAL_SIGNIFICANT_CFR_RE.search(upper):
        return True
    return any(kw in upper for kw in _NATIONAL_SIGNIFICANT_KEYWORDS)


def _artcc_candidates(notam: dict) -> set[str]:
    """Collect every ARTCC/FIR-shaped code available for a parsed NOTAM."""
    cands: set[str] = set()
    for key in ("fir", "location"):
        v = (notam.get(key) or "").upper().strip()
        if v:
            cands.add(v)
    fac = (notam.get("facility") or "").upper().strip()
    if fac:
        cands.add(fac)
        # Some FNS extensions wrap ARTCC codes with a pseudo-ICAO K-prefix
        # (e.g. "KZDC" for the ZDC FIR) -- strip it so it still matches.
        if len(fac) == 4 and fac.startswith("K") and fac[1] == "Z":
            cands.add(fac[1:])
    return cands


def _in_dc_region(notam: dict) -> bool:
    """True if this NOTAM is tied to a DC-region ARTCC (must-ingest)."""
    return bool(_artcc_candidates(notam) & DC_REGION_ARTCCS)


# ── US Antarctic stations: KEEP class (operator 2026-10-20) ──────────────────
# Every US Antarctic station's NOTAMs are stored, whatever the watch set says.
# A keep class only: never VIP, never an alert by itself (an alert still needs
# one of the existing alert rules). The US Antarctic Program files its NOTAMs
# through the FAA under New Zealand-prefixed designators in the Auckland
# Oceanic FIR (NZZO; McMurdo FIR NZCM), so the test is:
#   designator NZ** (or FIR NZZO/NZCM)  AND  a position south of 60 S.
# Position, primary: any coordinate in the NOTAM text (both FAA shapes,
# "S7751.000 E16640.400" and "071756S0722331E" / "7751S16640E").
# Position, fallback (text has no coordinate): the designators seen live on
# 2026-10-20 -- NZCM (McMurdo Station), NZWD (Williams Field) and NZFX
# (Phoenix Airfield). No other designator is listed until it is seen; the
# latitude rule catches any station whose NOTAM carries a coordinate.
ANTARCTIC_MAX_LAT = -60.0
_ANTARCTIC_FIRS = frozenset({"NZZO", "NZCM"})
_US_ANTARCTIC_DESIGNATORS = frozenset({"NZCM", "NZWD", "NZFX"})
_COORD_HEMI_FIRST_RE = re.compile(r"\b([NS])(\d{2})(\d{2}(?:\.\d+)?)\s*[EW]\d{3}")
_COORD_HEMI_AFTER_RE = re.compile(r"\b(\d{2})(\d{2})(\d{2}(?:\.\d+)?)?([NS])\d{5,7}(?:\.\d+)?[EW]\b")


def _text_latitudes(text: str) -> list[float]:
    lats: list[float] = []
    up = (text or "").upper()
    for h, d, m in _COORD_HEMI_FIRST_RE.findall(up):
        lat = int(d) + float(m) / 60
        lats.append(-lat if h == "S" else lat)
    for d, m, s, h in _COORD_HEMI_AFTER_RE.findall(up):
        lat = int(d) + int(m) / 60 + (float(s) / 3600 if s else 0)
        lats.append(-lat if h == "S" else lat)
    return lats


def is_us_antarctic(notam: dict) -> bool:
    """True for a NOTAM at a US Antarctic station (keep class, see above)."""
    desig = {(notam.get(k) or "").upper().strip() for k in ("facility", "location", "icao")} - {""}
    fir = (notam.get("fir") or "").upper().strip()
    if not (any(d.startswith("NZ") for d in desig) or fir in _ANTARCTIC_FIRS):
        return False
    lats = _text_latitudes(notam.get("text_body", "")) + _text_latitudes(notam.get("raw_text", ""))
    if lats:
        return any(lat <= ANTARCTIC_MAX_LAT for lat in lats)
    return bool(desig & _US_ANTARCTIC_DESIGNATORS)


def _get_facility_filter() -> frozenset[str]:
    """
    Returns the effective facility alert set: permanent DC airports + any extras
    from NOTAM_FACILITY_FILTER. Called per-batch so env changes take effect on
    ingest restart without a code rebuild.
    """
    cfg = ingest_config.NotamConfig()
    extra = frozenset(f.upper() for f in cfg.facility_filter if f.strip())
    return _PERMANENT_AIRPORTS | extra | _priority_airports()


def _priority_airports() -> frozenset[str]:
    """2026-12-24 (operator: nationwide parsers): the tier 1-3 airports (common.airport_priority: dc_metro,
    learned with the active watches' airports, top_into_dc) join the watch set in the K form this parser matches.
    The extra DC fields above stay. Without the tier file this is the DC metro set only. Never raises."""
    try:
        from common import airport_priority as ap
        codes = ap.priority_codes() | ap.watched()[0]
        return frozenset(ap.icao(c) for c in codes if c)
    except Exception:   # noqa: BLE001
        return frozenset()


# ── TFR authority priority (2026-10-05, operator) ─────────────────────────────
# "Place all of them in the sweep": every TFR citing one of the FAA's
# special-use flight-restriction authorities is ALERTED, nationwide, at:
#   14 CFR 91.141 (presidential / VIP movement)              -> 5 everywhere
#   14 CFR 91.143 (space operations)                         -> 5 everywhere
#   14 CFR 99.7 / 49 USC 40103(b)(3) (National Defense
#     Airspace, special security instructions)               -> 5 everywhere
#   14 CFR 91.137 (disaster / hazard / relief, e.g. a hurricane
#     response TFR)                                          -> HOME 5, MONITOR 4, else 3
#   14 CFR 91.145 (aerial demonstrations / major sporting
#     events)                                                -> HOME 5, MONITOR 4, else 3
# HOME = the operator's air traffic control zone(s), NOTAM_HOME_ARTCCS;
# MONITOR = other centers whose hubs matter, NOTAM_MONITOR_ARTCCS -- the
# Amtrak core-vs-watched pattern. Both are per-deployment settings in
# dispatch.env with NO built-in default (unset = no such zone). Matched against the NOTAM's FIR/location/facility like _in_dc_region.
# A NOTAM citing several authorities takes the highest priority.
_TFR_AUTHORITY_RES = (
    ("91.137", re.compile(r"\b91\.137\b")),
    ("91.141", re.compile(r"\b91\.141\b")),
    ("91.143", re.compile(r"\b91\.143\b")),
    ("91.145", re.compile(r"\b91\.145\b")),
    ("99.7", re.compile(r"\b99\.7\b|\b40103\s*\(\s*B\s*\)")),
)
_ZONED_AUTHORITIES = frozenset({"91.137", "91.145"})   # priority by zone: home 5 / monitor 4 / else 3


def tfr_authorities(notam_text: str) -> set[str]:
    upper = (notam_text or "").upper()
    return {name for name, rx in _TFR_AUTHORITY_RES if rx.search(upper)}


def _home_artccs() -> frozenset[str]:
    return frozenset(a.upper() for a in ingest_config.NotamConfig().home_artccs)


def _monitor_artccs() -> frozenset[str]:
    return frozenset(a.upper() for a in ingest_config.NotamConfig().monitor_artccs)


def in_home_zone(notam: dict) -> bool:
    return bool(_artcc_candidates(notam) & _home_artccs())


def notam_zone(notam: dict) -> str:
    """'home' | 'monitor' | 'other' (home wins when a NOTAM names both)."""
    cands = _artcc_candidates(notam)
    if cands & _home_artccs():
        return "home"
    if cands & _monitor_artccs():
        return "monitor"
    return "other"


def tfr_priority(notam: dict) -> int | None:
    """ntfy priority for a TFR by its citing authority (table above), or None
    when the NOTAM cites none of them."""
    auths = tfr_authorities(notam.get("text_body", ""))
    if not auths:
        return None
    zoned = {"home": 5, "monitor": 4, "other": 3}[notam_zone(notam)]
    return max(zoned if a in _ZONED_AUTHORITIES else 5 for a in auths)


def _is_vip_notam(notam_text: str) -> bool:
    upper = (notam_text or "").upper()
    if any(kw in upper for kw in _VIP_KEYWORDS):
        return True
    if _VIP_CALLSIGN_RE.search(upper):
        return True
    # CRANE counts only as a callsign (CRANE01 / CRANE 05), never the word.
    if _CRANE_CALLSIGN_RE.search(upper):
        return True
    return False


# 2026-08-03 per operator: "make nas-alerts mostly iap and asde-x type
# alerts and flight restrictions in fdps-{*} or hot-alerts respectively" --
# flight-restriction NOTAMs (TFRs, restricted/prohibited airspace) are an
# airspace/zone concern, the same shape as FDPS proximity tracking, so they
# get diverted out of nas-alerts and into the fdps family instead. VIP
# flight restrictions already land on hot-alerts via _is_vip_notam (POTUS/
# AF1/Marine One TFR text always matches there first) -- this classifier
# only needs to catch the non-VIP case. Reuses
# _NATIONAL_SIGNIFICANT_CFR_RE since FAA TFR text conventionally cites the
# authorizing regulation (91.137/141/143/145, 99.7) -- same proven signal
# already used by _is_national_significant, not a new guess.
_FLIGHT_RESTRICTION_KEYWORDS = frozenset({
    "FLIGHT RESTRICTIONS", "FLT RESTRICTIONS", "FLIGHT RESTRICTED",
    "TEMPORARY FLIGHT RESTRICTION", "TFR", "PROHIBITED AREA",
    "RESTRICTED AREA", "NATIONAL DEFENSE AIRSPACE", "AIRSPACE RESTRICTED",
})


def _is_flight_restriction_notam(notam_text: str) -> bool:
    """True if NOTAM text reads as a flight-restriction/TFR (airspace
    closed or limited to specific traffic) rather than a facility/
    procedure/equipment NOTAM (IAP unavailable, ASDE-X outage, runway/
    taxiway closure, obstacle, etc -- the content nas-alerts is meant to
    carry post-2026-08-03)."""
    upper = (notam_text or "").upper()
    if _NATIONAL_SIGNIFICANT_CFR_RE.search(upper):
        return True
    return any(kw in upper for kw in _FLIGHT_RESTRICTION_KEYWORDS)


def _txt(elem: ET.Element | None, path: str) -> str | None:
    if elem is None:
        return None
    found = elem.find(path, _NS)
    if found is None:
        return None
    return (found.text or "").strip() or None


def _normalize_notam_number(number: str) -> str:
    """Strip leading zeros so the same NOTAM doesn't get two different IDs
    depending on how the source feed padded the number this delivery
    ("006" one time, "6" the next -- observed live for IIY/2026/006 vs
    IIY/2026/6, identical text and effective window, stored/alerted twice)."""
    number = (number or "").strip()
    if number.isdigit():
        return str(int(number))
    return number


def _parse_timestamp(ts: str | None) -> float | None:
    if not ts:
        return None
    ts = ts.strip()
    for fmt in (
        "%Y-%m-%dT%H:%M:%S.%fZ",
        "%Y-%m-%dT%H:%M:%SZ",
        "%Y-%m-%dT%H:%M:%S",
        "%Y%m%d%H%M",   # 12-digit YYYYMMDDHHmm e.g. "202606152335"
        "%y%m%d%H%M",   # 10-digit YYMMDDHHmm
    ):
        try:
            dt = datetime.strptime(ts, fmt)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            pass
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except ValueError:
        pass
    return None


def _get_transient_airports() -> frozenset[str]:
    """
    Extract non-permanent K[A-Z]{3} codes from today's runsheet trip locations.
    Only airport-leg trips will contain ICAO codes in their location strings.
    """
    try:
        sheet = db.get_runsheet()
        if not sheet:
            return frozenset()
        raw = sheet.get("scheduled_trips") or "[]"
        trips = json.loads(raw) if isinstance(raw, str) else raw
        found: set[str] = set()
        for trip in trips:
            for field in ("pickup_location", "dropoff_location"):
                text = trip.get(field, "") or ""
                for m in _ICAO_RE.finditer(text.upper()):
                    found.add(m.group(1))
        return frozenset(found - _PERMANENT_AIRPORTS)
    except Exception as e:
        log.debug("aim: transient airport lookup failed: %s", e)
        return frozenset()


def _fire_notam_alert(notam: dict) -> None:
    """Push ntfy alert for a NOTAM that matches the watch set.

    Routing (refined 2026-08-03 per operator: "make nas-alerts mostly iap
    and asde-x type alerts and flight restrictions in fdps-{*} or
    hot-alerts respectively"):
      VIP NOTAMs (POTUS/AF1/Marine One)       → hot-alerts, priority=5
      Flight-restriction NOTAMs (non-VIP)     → fdps-alerts/fdps-<zone>,
                                                 priority=4 -- or tfr_priority()
                                                 by citing authority (2026-10-05),
                                                 fired on FIRST
                                                 occurrence (escalating_only
                                                 =False -- a lone TFR is
                                                 itself alert-worthy, unlike
                                                 tbfm/tfms/itws/aim_fns
                                                 bursts which want to stay
                                                 quiet until escalating)
      Everything else (IAP/ASDE-X/other)      → nas-alerts, priority=3,
                                                 plus aim_fns-alerts/
                                                 aim_fns-<zone> (escalating-
                                                 only, unchanged from the
                                                 earlier 2026-08-03 rollout)
    dispatch-alerts is not used for NOTAMs.
    """
    notam_id = notam["notam_id"]
    # 2026-09-03: the content key is now a hash of the NOTAM's actual
    # meaningful content, not of notam_id (which is already the slot key,
    # so hashing it produced a constant -- fine while the 24h window did
    # the re-firing, but under forward-only semantics a constant hash
    # would have made a genuine AMENDMENT under the same NOTAM ID
    # permanently invisible). classification + effective window + full
    # text: any of those changing is a real amendment worth a fresh
    # alert; a byte-identical rebroadcast stays suppressed. Migration
    # note: existing on-disk entries store the old hash-of-ID value, so
    # each already-alerted live NOTAM re-alerts ONCE when next
    # rebroadcast (comparable to one day's worth of the old daily
    # repeats), then goes quiet for good.
    dedup_key = content_hash(
        f"{notam.get('classification')}|{notam.get('effective_start')}|"
        f"{notam.get('effective_end')}|{notam.get('text_body') or ''}"
    )
    if not _NOTAM_DEDUP.should_push(notam_id, dedup_key):
        return

    facility = notam.get("facility", "")
    classification = notam.get("classification", "NOTAM-D")
    text_body = notam.get("text_body", "")
    label = "FDC NOTAM" if classification == "FDC" else "NOTAM"

    title = f"{label} [{facility}] — {notam_id}"
    body = text_body[:400] if text_body else notam_id

    is_vip = _is_vip_notam(text_body)
    tfr_pri = None if is_vip else tfr_priority(notam)
    is_restriction = (not is_vip) and (tfr_pri is not None or _is_flight_restriction_notam(text_body))

    fired = False
    family_fired = False

    if is_vip:
        # VIP stays exclusive to hot-alerts -- same design as Marine One
        # in fdps_parser.py, never folded into a family-alerts pattern.
        fired = ntfy_send(
            topic="hot-alerts",
            message=body,
            title=title,
            priority=5,
            tags="warning,airplane",
        )
    elif is_restriction:
        # Airspace/zone concern -- route through the fdps family instead
        # of nas-alerts. escalating_only=False: a standalone TFR is itself
        # the alert, it must not wait for a burst pattern.
        #
        # 2026-08-03 (same day, follow-up): feed_name is "fdps_notam", NOT
        # "fdps" -- family stays "fdps" (same fdps-alerts/fdps-<zone>
        # topics, per the operator's original ask), but the feed_name used
        # for escalation-counting must differ. Reason: record_event()'s
        # window/prior counts are per-sector across ALL feeds sharing that
        # feed_name unless isolate=True -- if this used feed_name="fdps"
        # (same as fdps_parser.py's own proximity-tracking calls), a burst
        # of TFR NOTAMs could make fdps_parser's real proximity alerts
        # spuriously read "escalating" with no actual proximity trend, or
        # vice versa. isolate=True keeps this feed_name's event count
        # entirely independent of fdps_parser's -- no sympathetic trigger
        # in either direction -- while both still land on the same
        # fdps-alerts/fdps-<zone> topics for the operator.
        try:
            from shared.sector_coalesce import fire_family_alert
            result = fire_family_alert(
                "fdps", "fdps_notam", facility, title, body, body,
                base_priority=tfr_pri or 4, escalating_only=False, isolate=True,
            )
            family_fired = bool(result.get("fired") or result.get("zone_fired"))
        except Exception as e:
            log.error("aim: fdps family-alert fire failed for %s: %s", notam_id, e)
    else:
        # IAP/ASDE-X/other NOTAM-D content -- the nas-alerts residual bucket.
        fired = ntfy_send(
            topic="nas-alerts",
            message=body,
            title=title,
            priority=3,
            tags="warning,airplane",
        )
        try:
            from shared.sector_coalesce import fire_family_alert
            result = fire_family_alert("aim_fns", "aim_fns", facility, title, body, body, base_priority=3)
            family_fired = bool(result.get("fired") or result.get("zone_fired"))
        except Exception as e:
            log.error("aim: aim_fns family-alert fire failed for %s: %s", notam_id, e)

    if fired or family_fired:
        _NOTAM_DEDUP.record(notam_id, dedup_key)
        log.info(
            "aim: notam alert fired: %s facility=%s vip=%s restriction=%s tfr_priority=%s legacy_fired=%s family_fired=%s",
            notam_id, facility, is_vip, is_restriction, tfr_pri, fired, family_fired,
        )


def notam_year_from_issued(issued: str | None) -> str:
    """'2026-10-20T19:46:00.000Z' -> '2026'; '' when issued is missing or malformed."""
    m = re.match(r"\s*(\d{4})-\d{2}-\d{2}", issued or "")
    return m.group(1) if m else ""


def parse_aim_message(xml_bytes: bytes) -> list[dict]:
    """
    Parse an FNS AIM AIXM 5.1 message. Returns list of NOTAM dicts
    ready for write_aim_notams().
    """
    if not xml_bytes:
        return []
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as e:
        log.warning("aim: XML parse error: %s", e)
        return []

    notams: list[dict] = []

    for member in root.findall("message:hasMember", _NS):
        event = member.find("event:Event", _NS)
        if event is None:
            continue

        for ts_elem in event.findall(".//event:EventTimeSlice", _NS):
            notam_elem = ts_elem.find("event:textNOTAM/event:NOTAM", _NS)
            if notam_elem is None:
                continue

            number      = _txt(notam_elem, "event:number") or ""
            year        = _txt(notam_elem, "event:year") or ""
            location    = _txt(notam_elem, "event:location") or ""
            notam_type  = _txt(notam_elem, "event:type") or "N"
            issued      = _txt(notam_elem, "event:issued")
            text_body   = _txt(notam_elem, "event:text") or ""
            simple_text = _txt(notam_elem, ".//event:simpleText") or ""
            eff_start   = _txt(notam_elem, "event:effectiveStart")
            eff_end     = _txt(notam_elem, "event:effectiveEnd")
            fir         = _txt(notam_elem, "event:affectedFIR") or ""

            ext = ts_elem.find("event:extension/fnse:EventExtension", _NS)
            icao_loc  = _txt(ext, "fnse:icaoLocation") if ext is not None else None
            fns_class = _txt(ext, "fnse:classification") if ext is not None else "DOM"

            number = _normalize_notam_number(number)
            # 2026-10-20: FNS sends some NOTAMs with an empty <event:year>
            # (1,786 rows on 10-20, every one with number, location and
            # issued). Those fell through to the GML id ("Event_1_...") and
            # the same NOTAM was stored twice once a copy WITH the year
            # arrived. The year is the issue year, so derive it from issued.
            if not year:
                year = notam_year_from_issued(issued)
            notam_id = f"{location}/{year}/{number}" if (location and year and number) else None
            if not notam_id:
                gml_id = event.get("{http://www.opengis.net/gml/3.2}id", "")
                notam_id = gml_id or None
            if not notam_id:
                log.debug("aim: skipping NOTAM with no ID")
                continue

            full_text = simple_text or text_body
            classification = "FDC" if (fns_class or "").upper() == "FDC" else "NOTAM-D"

            notams.append({
                "notam_id":        notam_id,
                "facility":        icao_loc or location or "",
                "location":        location,
                "fir":             fir,
                "classification":  classification,
                "effective_start": _parse_timestamp(eff_start),
                "effective_end":   _parse_timestamp(eff_end),
                "text_body":       full_text,
                "raw_text":        text_body,
                "raw_json": json.dumps({
                    "notam_id":    notam_id,
                    "number":      number,
                    "year":        year,
                    "type":        notam_type,
                    "location":    location,
                    "icao":        icao_loc,
                    "fir":         fir,
                    "text":        text_body,
                    "simple_text": simple_text,
                    "issued":      issued,
                    "source":      "swim_aim",
                }),
            })

    if not notams:
        log.debug("aim: no NOTAMs parsed (root=%s)", root.tag)

    return notams


_LAST_CLEANUP = [0.0]
_CLEANUP_INTERVAL_SECS = 600  # 10 minutes -- throttle so every message batch
                               # doesn't trigger a DELETE scan


def _maybe_cleanup_expired() -> None:
    now = time.time()
    if now - _LAST_CLEANUP[0] < _CLEANUP_INTERVAL_SECS:
        return
    _LAST_CLEANUP[0] = now
    try:
        removed = db.cleanup_expired_notams()
        if removed:
            log.info("aim: cleanup removed %d expired/stale NOTAM row(s)", removed)
    except Exception as e:
        log.warning("aim: cleanup_expired_notams failed: %s", e)


def _absorb_event_aliases(n: dict) -> None:
    try:
        raw = json.loads(n.get("raw_json") or "{}")
    except (TypeError, ValueError):
        return
    number, issued = raw.get("number") or "", raw.get("issued") or ""
    if not (number and issued and n.get("facility")):
        return
    try:
        removed = db.delete_notam_event_aliases(n["facility"], number, issued)
        if removed:
            log.info("aim: %s absorbed %d Event_ alias row(s)", n["notam_id"], removed)
    except Exception as e:  # never fail the canonical write over the cleanup
        log.warning("aim: Event_ alias cleanup failed for %s: %s", n["notam_id"], e)


def write_aim_notams(notams: list[dict]) -> int:
    """Upsert parsed NOTAMs into the notams table and fire alerts where applicable."""
    if not notams:
        return 0

    # Build watch set once per batch (transient query is cheap but not free)
    transient = _get_transient_airports()
    facility_filter = _get_facility_filter()          # permanent DC set + NOTAM_FACILITY_FILTER
    watch_set = facility_filter | transient

    written = 0
    for n in notams:
        facility = n["facility"]
        is_fdc   = n["classification"] == "FDC"
        is_vip   = _is_vip_notam(n.get("text_body", ""))
        # DC-region-ARTCC must-ingest applies to FDC only (the operator: "on the FDC
        # thing... anything within ZDC/ZNY/ZID/ZTL/ZOB must ingest"). ZID/ZTL/
        # ZOB/ZNY each cover a huge geographic area -- applying this to routine
        # NOTAM-D too would mean every airport-level NOTAM anywhere in the
        # Midwest/Northeast becomes a must-ingest+alert item, which is not
        # what was asked and is confirmed noisy in practice.
        in_dc_region = is_fdc and _in_dc_region(n)

        # Geo/significance filter on DB writes.
        # Always store: VIP NOTAMs (POTUS/VP/AF1/AF2/Marine One, nationwide),
        # any NOTAM (FDC or NOTAM-D) whose facility is in CORE_AIRPORTS or the
        # configured watch set, and -- for FDC only -- entries tied to a
        # DC-region ARTCC or that read as a major event/closure/airshow TFR
        # nationwide.
        in_watch = facility in watch_set
        # 2026-10-24: passes_geo_filter(airport=...) == is_core_airport under the
        # default "regional" scope; under SWIM_STORAGE_SCOPE=national it is True
        # for every NOTAM, so the whole AIM_FNS feed is STORED. The alert gate
        # below is untouched on purpose: storing nationwide is the setting,
        # alerting nationwide (every NOTAM-D in the country) is noise nobody
        # asked for -- alerts stay on the watch set / DC-region / TFR rules.
        in_core  = passes_geo_filter(airport=facility)
        is_national_sig = is_fdc and _is_national_significant(n.get("text_body", ""))
        # 2026-10-20 keep class: every US Antarctic station (stored, not alerted).
        is_antarctic = is_us_antarctic(n)
        if not (is_vip or in_watch or in_core or in_dc_region or is_national_sig or is_antarctic):
            log.debug("aim: geo-filtered NOTAM %s facility=%s (not DC-region FDC, watch set, or nationally significant)",
                      n["notam_id"], facility)
            continue

        try:
            db.upsert_notam(
                notam_id=n["notam_id"],
                raw_json=n["raw_json"],
                facility=facility,
                classification=n["classification"],
                effective_start=n.get("effective_start"),
                effective_end=n.get("effective_end"),
                text_body=n["text_body"],
            )
            written += 1
            # A canonical LOC/YEAR/NUMBER arrival absorbs any GML-id ("Event_...")
            # copy of the same NOTAM stored before the year-from-issued fix.
            if not n["notam_id"].startswith("Event_"):
                _absorb_event_aliases(n)

            # Alert routing: VIP always; DC-region and watch-set NOTAMs too;
            # and (2026-10-05) every FDC TFR citing a 91.137/141/143/145 or
            # 99.7 / 40103(b) authority, nationwide, at tfr_priority().
            if is_vip or in_watch or in_dc_region or (is_fdc and tfr_priority(n) is not None):
                _fire_notam_alert(n)
            elif is_fdc:
                log.debug("aim: FDC NOTAM stored but not alerted (facility=%s not in watch set)", facility)

        except Exception as e:
            log.error("aim: db write error for %s: %s", n.get("notam_id"), e)

    _maybe_cleanup_expired()
    return written
