"""
ingest.parsers.itws_parser — FAA ITWS (Integrated Terminal Weather System) NMS parser.

ITWS delivers processed terminal weather products for DCA, IAD, and BWI:
  - PRECIP     : precipitation type, rate, forecast (0-60 min)
  - WIND_SHEAR : wind shear alerts at runway thresholds
  - MICROBURST : microburst alerts (short-duration wind shear, high severity)
  - LIGHTNING  : lightning strike counts and proximity alerts
  - CEILING    : terminal ceiling and visibility reports (METARs already cover this
                 but ITWS adds forecast confidence)

ITWS data is NOT available via REST — NMS is the only source. It augments rather
than replaces the METAR REST feed. Heartbeat key: "itws".

Severity scale (FAA ITWS convention):
  1-2 = light, 3-4 = moderate, 5-6 = severe

--- REAL SCHEMA, confirmed 2026-07-20 ---
Root is a flat, non-namespaced structure, nothing like the guessed
itwsProduct/weatherAlert/precipAlert/etc tags:

  <itws_msg>
    <packet_header>
      <packet_header_msgno>...</packet_header_msgno>
      <packet_header_product>...</packet_header_product>
    </packet_header>
    <product_header>
      <product_header_msg_id>
        <product_msg_id>...</product_msg_id>
        <product_msg_name>Microburst ATIS Product</product_msg_name>  <- key routing field
      </product_header_msg_id>
      <product_header_airports>ORD</product_header_airports>
      <product_header_source_id>ORD</product_header_source_id>
      ...
    </product_header>
    <!-- body varies entirely by product_msg_name, see taxonomy below -->
  </itws_msg>

Confirmed real product_msg_name values across two sampling rounds (25+
distinct products, not the 5-value PRECIP/WIND_SHEAR/MICROBURST/LIGHTNING/
CEILING taxonomy originally guessed):

  Likely-simple, alert-style (small payloads, ~3KB, probably a normal-
  effort parse once field names inside the body are confirmed):
    Microburst ATIS Product, Wind Shear ATIS Product,
    Tornado Alert Product, Tornado Detections Product,
    Terminal Weather Text Normal Product, Hazard Text Long Range Product,
    SM SEP Long Range Product, SM SEP 5nm Product,
    Configured Alerts Product, AP Status

  Heavy / raster-style (large payloads, several KB to 600+KB, carry
  gridded/compressed data -- e.g. Precipitation Long Range Product's
  920x920 run-length-encoded radar grid): STASH candidates, need real
  decode work, not a quick tag mapping:
    Precipitation Long Range Product, Precipitation 5nm Product,
    AP Indicated Precipitation Product, Forecast Image Product (up to
    645KB observed), Forecast Contour Product (up to 108KB observed),
    Forecast Accuracy Product

This is meaningfully more heterogeneous than TFMS turned out to be (no
single RSTR-style quick win found) -- 13+ distinct product shapes with no
common body structure, several of them large binary-ish raster payloads.
Scoped as its own multi-product rewrite for the dedicated session: sort
by simple-vs-heavy first, implement the simple alert-style ones, stash
the raster ones same as FDPS's 4.2 legacy and TFMS's APTC/GADV.
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
import xml.etree.ElementTree as ET

from ingest import census as _census
from datetime import datetime, timezone

from common import db
from common.push_dedup import PushDedup
from shared.watchlist import _fire_ntfy_dual  # noqa: F401 -- kept for callers and tests; ITWS no longer pushes wx-alerts (2026-12-26)

log = logging.getLogger("ingest.parsers.itws")

# One-shot full-message debug capture -- 2026-07-20, same technique that
# confirmed tbfm_parser.py's real schema. This parser's tag guesses
# (itwsProduct/weatherAlert/precipAlert/windShearAlert/etc.) have never been
# validated against a real captured message -- the only visibility so far is
# a 300-byte raw-prefix log when nothing parses, which isn't enough to map a
# real schema. Capture is self-limited to _DEBUG_SAMPLE_MAX writes for the
# life of the process; cap is higher than tbfm/tfms since ITWS only covers
# 3 airports and terminal-weather products may be much less frequent.
_DEBUG_SAMPLE_DIR = "/var/lib/corporatetraveldc/itws_debug"
_DEBUG_SAMPLE_MAX = 15
_debug_sample_count = 0


def _maybe_capture_debug_sample(xml_bytes: bytes) -> None:
    global _debug_sample_count
    if _debug_sample_count >= _DEBUG_SAMPLE_MAX:
        return
    try:
        os.makedirs(_DEBUG_SAMPLE_DIR, exist_ok=True)
        path = f"{_DEBUG_SAMPLE_DIR}/sample_{_debug_sample_count}.xml"
        with open(path, "wb") as f:
            f.write(xml_bytes)
        _debug_sample_count += 1
        log.info("itws: wrote debug sample %s (%d bytes)", path, len(xml_bytes))
    except Exception as e:
        log.warning("itws: debug sample capture failed: %s", e)


# Parse-failure capture -- 2026-07-20, added after a real (non-fatal, caught)
# "not well-formed (invalid token)" error was seen post-sanitize on a live
# message. None of the 15 generic samples reproduced it (cap was already
# full by the time that message arrived), so this bypasses the generic cap
# entirely and captures ANY message that fails to parse, unconditionally,
# to catch the exact bytes next time it recurs.
_PARSE_FAILURE_DIR = "/var/lib/corporatetraveldc/itws_debug_parsefail"
_PARSE_FAILURE_MAX = 10
_parse_failure_count = 0


def _capture_parse_failure_sample(xml_bytes: bytes, error: str) -> None:
    global _parse_failure_count
    if _parse_failure_count >= _PARSE_FAILURE_MAX:
        return
    try:
        os.makedirs(_PARSE_FAILURE_DIR, exist_ok=True)
        path = f"{_PARSE_FAILURE_DIR}/failure_{_parse_failure_count}.xml"
        with open(path, "wb") as f:
            f.write(xml_bytes)
        with open(f"{path}.error.txt", "w") as f:
            f.write(error)
        _parse_failure_count += 1
        log.info("itws: wrote parse-failure sample %s (%d bytes, error=%s)",
                  path, len(xml_bytes), error)
    except Exception as e:
        log.warning("itws: parse-failure sample capture failed: %s", e)

_ITWS_NS = {
    "itws": "http://www.faa.aero/itws/1.0",
    "wx":   "http://www.faa.aero/wx/1.0",
}

# DC-area site codes -- ITWS turned out to be a NATIONWIDE feed (real
# captures show sites outside DC in product_header_airports), not scoped to
# DCA/IAD/BWI as originally assumed. All three DC-area sites happen to have
# 3-letter IATA codes identical to their ICAO minus the K (DCA, IAD, BWI),
# so plain 3-letter equality works without needing a lookup table.
# 2026-12-24 (operator: nationwide parsers): no longer a gate. Every site is parsed and stored (itws_alerts and
# the recorded products); pushes go only to tiers 1-3 (common.airport_priority.ALERT_TIERS). The raw
# per-generation rows (itws_forecast_accuracy) of a national site leave the database only through
# common.feed_retention (spool, Borg + Proton confirmation, then delete). Kept as the tier-1 reference set.
ITWS_AIRPORTS = frozenset({"KDCA", "KIAD", "KBWI"})


def itws_alerts_for(airport: str | None) -> bool:
    """2026-12-24: True when an ITWS push may go out for this site: tiers 1-3 only (dc_metro, learned with the
    active watches' airports, top_into_dc). A national site is stored, never pushed."""
    if airport in ITWS_AIRPORTS:
        return True
    try:
        from common import airport_priority as ap
        return ap.in_priority(airport)
    except Exception:   # noqa: BLE001
        return False

# Severity threshold above which we fire an ntfy alert (used by the legacy
# alert-shaped path below; per-product handlers mostly decide their own
# fire/no-fire condition directly, since ITWS severity isn't a single
# consistent field across product types the way it was originally guessed).
ITWS_ALERT_SEVERITY = 4

_PRODUCT_TYPES = frozenset({
    "PRECIP", "WIND_SHEAR", "MICROBURST", "LIGHTNING", "CEILING",
    # Aliases in some ITWS schemas
    "PRECIPITATION", "WINDSHEAR", "MICRO_BURST",
})

_PRODUCT_CANONICAL = {
    "PRECIPITATION": "PRECIP",
    "WINDSHEAR": "WIND_SHEAR",
    "MICRO_BURST": "MICROBURST",
}

# ── Real product dispatcher, 2026-07-20 3pm session ─────────────────────────
# Confirmed real root: itws_msg > product_header > product_header_msg_id >
# product_msg_name (routing key) + product_header_airports (3-letter site).
# 15 real captures so far, all "quiet" baseline states (no active hazard in
# any sample) -- field names below are confirmed structurally, but the
# ACTIVE/non-zero shape of each product has not been directly observed yet.
# Trigger conditions are inferred from field naming (count>0, non-OFF status,
# non-negative ETI) rather than confirmed against a real positive case.

# One sample captured per never-before-seen product_msg_name, bypassing the
# generic _DEBUG_SAMPLE_MAX cap -- lets new product variants get captured
# for later analysis without needing another manual debugging pass.
_PRODUCT_SAMPLE_DIR = "/var/lib/corporatetraveldc/itws_debug_by_product"
_PRODUCT_SAMPLE_TOTAL_MAX = 60
_seen_product_names: set[str] = set()
_product_sample_count = 0


def _maybe_capture_product_sample(xml_bytes: bytes, product_name: str) -> None:
    global _product_sample_count
    if product_name in _seen_product_names or _product_sample_count >= _PRODUCT_SAMPLE_TOTAL_MAX:
        return
    # 2026-11-27 (SWIM_PARSER_SPEC step 0, item 4): 0700 directory, 0600 file, census redaction.
    try:
        safe_name = "".join(c if c.isalnum() else "_" for c in product_name)[:60]
        path = _census.write_private_capture(_PRODUCT_SAMPLE_DIR, f"{safe_name}.xml", xml_bytes)
        if path is None:
            return
        _seen_product_names.add(product_name)
        _product_sample_count += 1
        log.info("itws: wrote first-seen sample for product %r -> %s", product_name, path)
    except Exception as e:
        log.warning("itws: product sample capture failed: %s", e)


def _find30(elem: ET.Element | None, tag: str) -> ET.Element | None:
    """First direct child matching local tag name (ITWS body is unnamespaced)."""
    if elem is None:
        return None
    return elem.find(tag)


def _child_text(elem: ET.Element | None, tag: str) -> str | None:
    child = _find30(elem, tag)
    return (child.text or "").strip() or None if child is not None and child.text else None


def _norm_airport(code: str | None) -> str | None:
    if not code:
        return None
    code = code.upper().strip()
    if len(code) == 3:
        code = "K" + code
    return code


# 2026-12-26 (operator: "new SWIM feed message types ... tornadoes, gust fronts"): the TRACON-wide products (Tornado
# Detections, Gust Front and Microburst TRACON Map, the precipitation and forecast grids) carry
# product_header_airports "000" and name their ITWS site in product_header_itws_sites only (census samples
# 12-25/26). The DC airport gate dropped every one of them before the census could count it, so they looked new
# once the parsers went nationwide on 12-25. The site key is then the ITWS site: an all-letter airport site gets
# the K prefix like every other airport here; a TRACON id (letters and digits, or one of the all-letter TRACON ids
# below) is kept as sent, so a TRACON is never shown as an airport.
_ALPHA_TRACON_IDS = frozenset({"PCT", "NCT", "SCT"})


def _site_key(airports: str | None, sites: str | None) -> str | None:
    """The airports field when it names one, else the ITWS site. A 4-letter code is kept; a 3-letter airport code
    gets the K prefix; a TRACON id is kept as sent (12-26 samples also carry TRACON ids in the airports field)."""
    code = (airports or "").strip().upper()
    if not code.strip("0"):
        code = (sites or "").strip().upper()
    if not code:
        return None
    if len(code) == 3 and (not code.isalpha() or code in _ALPHA_TRACON_IDS):
        return code
    return _norm_airport(code)


def _handle_atis_pmsg(body: ET.Element, label: str) -> tuple[int, str] | None:
    """atis_pmsg: pmsg_status (OFF when quiet), pmsg_timer (minutes).
    Shared by Microburst ATIS and Wind Shear ATIS -- same body shape,
    confirmed for Microburst directly, inferred for Wind Shear by product
    family naming convention (not yet directly sampled)."""
    pmsg = _find30(body, "atis_pmsg")
    if pmsg is None:
        return None
    status = _child_text(pmsg, "pmsg_status") or "OFF"
    timer = _child_text(pmsg, "pmsg_timer") or "0"
    if status.upper() == "OFF":
        return (0, f"{label}: OFF")
    return (5, f"{label}: {status} ({timer} min)")


def _handle_microburst_atis(body: ET.Element) -> tuple[int, str] | None:
    return _handle_atis_pmsg(body, "Microburst ATIS")


def _handle_wind_shear_atis(body: ET.Element) -> tuple[int, str] | None:
    return _handle_atis_pmsg(body, "Wind Shear ATIS")


def _handle_hazard_text(body: ET.Element) -> tuple[int, str] | None:
    """haz_text: ht_num_cells (0 = clear). Real per-cell hazard detail
    fields not observed yet (all captures had count=0) -- only the count
    is used for now."""
    haz = _find30(body, "haz_text")
    if haz is None:
        return None
    n_str = _child_text(haz, "ht_num_cells") or "0"
    try:
        n = int(n_str)
    except ValueError:
        n = 0
    if n <= 0:
        return (0, "Hazard text: no active cells")
    return (4, f"Hazard text: {n} active hazard cell(s)")


def _handle_sm_sep(body: ET.Element) -> tuple[int, str] | None:
    """sm_sep: sm_num_storms (0 = clear), sm_latitude/sm_longitude/sm_rotation."""
    sm = _find30(body, "sm_sep")
    if sm is None:
        return None
    n_str = _child_text(sm, "sm_num_storms") or "0"
    try:
        n = int(n_str)
    except ValueError:
        n = 0
    if n <= 0:
        return (0, "Storm cells: none tracked")
    lat = _child_text(sm, "sm_latitude") or "?"
    lon = _child_text(sm, "sm_longitude") or "?"
    return (4, f"Storm cells: {n} tracked near {lat},{lon}")


def _handle_ap_status(body: ET.Element) -> tuple[int, str] | None:
    """ap_status: aps_radar/apsr_data[*]/apsd_results (0 = no precip
    detected at that reflectivity threshold)."""
    ap = _find30(body, "ap_status")
    if ap is None:
        return None
    max_results = 0
    for radar in ap.findall("aps_radar"):
        for data in radar.findall("apsr_data"):
            r_str = _child_text(data, "apsd_results") or "0"
            try:
                r = int(r_str)
            except ValueError:
                r = 0
            max_results = max(max_results, r)
    if max_results <= 0:
        return (0, "AP precip status: clear")
    return (3, f"AP precip status: results={max_results}")


def _handle_gust_front_eti(body: ET.Element) -> tuple[int, str] | None:
    """gf_eti: gf_eti_near (bool), gf_eti_minutes (-1 = none pending),
    gf_eti_horizon (lookout window, minutes)."""
    gf = _find30(body, "gf_eti")
    if gf is None:
        return None
    near = (_child_text(gf, "gf_eti_near") or "0") == "1"
    mins_str = _child_text(gf, "gf_eti_minutes") or "-1"
    try:
        mins = int(mins_str)
    except ValueError:
        mins = -1
    if not near or mins < 0:
        return (0, "Gust front: none pending")
    return (4, f"Gust front: ETI {mins} min")


def _handle_terminal_weather_graphics(body: ET.Element) -> tuple[int, str] | None:
    """twp_graphics_product -- IMPLEMENTED 2026-07-21. Confirmed real
    structure via itws_debug_by_product/Terminal_Weather_Graphics_Product.xml:
        twp_graphics_product > twp_airport, twp_time, twp_map_range,
                                twp_legend, twp_graphics (free-text summary,
                                e.g. "NO STORMS WITHIN 15NM" when quiet)
    ITWS renders its own natural-language summary line here rather than a
    structured count/threshold field. "NO STORMS" prefix is the only
    confirmed quiet state; anything else is surfaced verbatim at moderate
    severity rather than further parsed, since no active-state sample has
    been observed yet.
    """
    twp = _find30(body, "twp_graphics_product")
    if twp is None:
        return None
    graphics_text = _child_text(twp, "twp_graphics") or ""
    graphics_text = " ".join(graphics_text.split())
    if not graphics_text:
        return None
    if graphics_text.upper().startswith("NO STORMS"):
        return (0, f"Terminal weather graphics: {graphics_text}")
    return (3, f"Terminal weather graphics: {graphics_text}")


def _handle_runway_configuration(body: ET.Element) -> tuple[int, str] | None:
    """Runway Configuration Product -- IMPLEMENTED 2026-08-30 (SWIM audit
    blind sweep). Confirmed real structure via
    itws_debug_by_product/Runway_Configuration_Product.xml (captured
    2026-08-30, PCT site, airport IAD):
        rwy_config > rc_ap_id (airport), rc_config_name (e.g.
                     "IAD-19L-19C-12" -- the ACTIVE runway configuration),
                     rc_rbdt_location > rc_rbdt > rc_rbdt_line* (ribbon
                     display line status -- not extracted, display detail)
    This product was hitting the unrecognized-product log path and being
    dropped, despite being exactly the "which runways are active right
    now" signal several other consumers here want (per-runway RVR
    preference, arrival-runway ETA context). Stored as a severity-0
    current-state row (itws_alerts is keyed (airport, product_type), so
    the latest config is always queryable); never fires a push on its own
    -- an operator alert on config CHANGE is deliberately left for a later
    pass once enough history confirms how often configs legitimately flip.
    """
    rc = _find30(body, "rwy_config")
    if rc is None:
        return None
    config_name = _child_text(rc, "rc_config_name")
    if not config_name:
        return None
    return (0, f"Active runway configuration: {config_name}")


def _handle_terminal_weather_text(body: ET.Element) -> tuple[int, str] | None:
    """Terminal Weather Text Normal/Special Product -- IMPLEMENTED
    2026-08-30 (SWIM audit blind sweep). Confirmed real structure via
    itws_debug_by_product/Terminal_Weather_Text_{Normal,Special}_Product.xml
    (both PCT-site, IAD/DCA -- DC-local, tiny payloads):
        twx_text_prod > twx_msg_type, twx_size, twx_text (free text, e.g.
            "KIAD 1249 ITWS TERMINAL WX -NO STORM WITHIN 15NM"     [Normal]
            "KDCA WSA CANC 21"                                     [Special]
    The module docstring's earlier "named-but-never-captured" note for the
    Normal product is now stale -- both products have real captures and
    the Special variant was never even in _KNOWN_UNHANDLED_PRODUCTS, so it
    was logging as unrecognized on every arrival. Same shape as
    _handle_terminal_weather_graphics: ITWS renders its own summary line;
    "NO STORM" prefix marks the quiet state, anything else is surfaced
    verbatim at severity 3 (recorded/queryable, below the push threshold
    of 4 -- the ATIS/microburst/gust-front products remain the push-worthy
    hazard channel; this is corroborating context, not a new alarm)."""
    twx = _find30(body, "twx_text_prod")
    if twx is None:
        return None
    text = " ".join((_child_text(twx, "twx_text") or "").split())
    if not text:
        return None
    if "NO STORM" in text.upper():
        return (0, f"Terminal weather text: {text}")
    return (3, f"Terminal weather text: {text}")


def _handle_tornado_alert(body: ET.Element) -> tuple[int, str] | None:
    """tornado_alert -- IMPLEMENTED 2026-07-21. Confirmed real structure
    via itws_debug_by_product/Tornado_Alert_Product.xml:
        tornado_alert > trnal_exists_flag (0/1), trnal_radius (nm),
                         trnal_message (raw NWS warning text, e.g. "TORNADO")
    Previously stashed as unhandled alongside the genuine raster/heavy
    products -- this one is neither: it's a tiny flag+radius+text payload,
    and a tornado warning is unambiguously the highest-value, most
    actionable severe-weather signal ITWS carries for ground-transport
    dispatch. Fires at severity 6 (top of the documented 1-6 scale) when
    trnal_exists_flag=1, distinct from every other ITWS product handled
    here which tops out at 4-5.
    """
    tor = _find30(body, "tornado_alert")
    if tor is None:
        return None
    exists = (_child_text(tor, "trnal_exists_flag") or "0") == "1"
    if not exists:
        return (0, "Tornado alert: none active")
    radius = _child_text(tor, "trnal_radius") or "?"
    message = _child_text(tor, "trnal_message") or "TORNADO"
    return (6, f"TORNADO ALERT: {message} within {radius}nm")


# Exact product_msg_name -> (body_container_tag, handler). body_container_tag
# is informational only (handlers find their own container); kept for
# readability of what's implemented vs stubbed.
# ── Recorded products, 2026-11-27 (docs/SWIM_PARSER_SPEC.md, "ITWS") ────────
# Forecast Accuracy, Configured Alerts, Precipitation 5nm and Wind Profile were in
# _KNOWN_UNHANDLED_PRODUCTS and dropped on every arrival (census, 7 days to 11-26: 5,841 / 23,318 / 8,448 /
# 5,877 DC-airport messages). Structure confirmed against the census's redacted samples of 11-25..11-27.
# Each one keeps a current-state summary row in itws_alerts like the other products (severity 0 or 3 here:
# none of them pushes on its own; the ATIS and alert products stay the push path) AND writes its own table:
#   Forecast Accuracy  -> itws_forecast_accuracy, one row per (airport, generation time), insert-once
#   Configured Alerts  -> itws_runway_alerts, latest state per (airport, alert region), write on change
#   Precipitation 5nm  -> itws_wx_hourly, hourly maxima per airport; the grid is decoded in memory and
#                         NEVER stored (only its level histogram)
#   Wind Profile       -> itws_wind_profiles, latest profile per (airport, location), write on change
# All times are the product's own epoch fields as UTC ISO; repeat checks key on the generation time and the
# alert region, never on arrival time (glossary logic rules).

def _epoch_iso(text: str | None) -> str | None:
    """ITWS *_seconds fields are Unix epoch seconds (unit="epoch_time"); returned as UTC ISO-8601."""
    try:
        return datetime.fromtimestamp(int(float(text)), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _num(elem: ET.Element | None, tag: str) -> float | None:
    t = _child_text(elem, tag)
    try:
        return float(t) if t is not None else None
    except ValueError:
        return None


def _int(elem: ET.Element | None, tag: str) -> int | None:
    v = _num(elem, tag)
    return int(v) if v is not None else None


def _generation_time(root: ET.Element) -> str | None:
    return _epoch_iso(_child_text(_find30(root, "product_header"), "product_header_generation_time_seconds"))


_FCA_FIELDS = ("fca_sa30", "fca_sa60", "fca_sr30", "fca_sr60", "fca_wa30", "fca_wa60", "fca_wr30", "fca_wr60")


def _record_forecast_accuracy(root: ET.Element, airport: str):
    """forecast_accuracy > fca_{sa,sr,wa,wr}{30,60}: the eight 30/60-minute forecast scores per generation."""
    fca = _find30(root, "forecast_accuracy")
    gen = _generation_time(root)
    if fca is None or gen is None:
        return None
    scores = {f[4:]: _num(fca, f) for f in _FCA_FIELDS}
    row = {"airport": airport, "generation_time": gen, **scores}
    shown = " ".join(f"{k}={v:g}" for k, v in scores.items() if v is not None)
    return 0, f"Forecast accuracy: {shown or 'no scores'}", {"forecast_accuracy": [row]}


def _record_configured_alerts(root: ET.Element, airport: str):
    """configured_alert: airport wind, radar/LLWAS impairment, and per runway region a ca_rwy_alert (type,
    value, first/last location, LLWAS wind). ca_ra_type is empty when the region has no alert (every quiet
    sample); the alert codes themselves have not been seen live yet, so they are stored as sent."""
    ca = _find30(root, "configured_alert")
    if ca is None:
        return None
    common = {
        "airport": airport,
        "rwy_config": _child_text(ca, "ca_rwy_name"),
        "alert_time": _epoch_iso(_child_text(ca, "ca_seconds")),
        "valid_until": _epoch_iso(_child_text(ca, "ca_rwy_valid_seconds")),
        "radar_impaired": _int(ca, "ca_radar_impaired"),
        "llwas_impaired": _int(ca, "ca_llwas_impaired"),
        "wind_dir": _num(ca, "ca_aw_wind_dir"),
        "wind_kt": _num(ca, "ca_aw_wind_speed"),
        "gust_kt": _num(ca, "ca_aw_gust_speed"),
    }
    rows, active = [], []
    for ra in ca.findall("ca_rwy_alert"):
        region = _child_text(ra, "ca_ra_region_id")
        if not region:
            continue
        a_type = _child_text(ra, "ca_ra_type")
        rows.append({**common, "region_id": region, "alert_type": a_type,
                     "value_kt": _num(ra, "ca_ra_value"),
                     "first_loc": _child_text(ra, "ca_ra_first_loc"), "last_loc": _child_text(ra, "ca_ra_last_loc"),
                     "llwas_dir": _num(ra, "ca_ra_llwas_wind_dir"), "llwas_kt": _num(ra, "ca_ra_llwas_wind_speed")})
        if a_type:
            active.append(f"{region} {a_type}")
    flags = [n for n, k in (("radar impaired", "radar_impaired"), ("LLWAS impaired", "llwas_impaired")) if common[k]]
    suffix = f" ({', '.join(flags)})" if flags else ""
    if active:
        return 3, f"{len(active)} runway alert(s): {', '.join(active)}{suffix}", {"runway_alerts": rows}
    return 0, f"No runway alerts in {len(rows)} region(s){suffix}", {"runway_alerts": rows}


_NEAR_FIELD_M = 2.5 * 1852.0          # the inner half of the 5 nm product grid


def _decode_rle_counts(encoded: str, nrows: int, ncols: int, dx: float, dy: float) -> dict | None:
    """prcp_grid_compressed with prcp_grid_compression_encoding_scheme "Simple Run-Length Encoding":
    space-separated "level,count" pairs that must cover exactly nrows x ncols cells (checked; a mismatch
    returns None). Cells are counted in row-major order to find the near field around the grid centre.
    Returns level -> cell count for the whole grid and for the near field. Nothing else is kept."""
    whole: dict[int, int] = {}
    near: dict[int, int] = {}
    cx, cy = (ncols - 1) / 2.0, (nrows - 1) / 2.0
    idx, total = 0, nrows * ncols
    for tok in encoded.split():
        try:
            lv_s, n_s = tok.split(",")
            lv, n = int(lv_s), int(n_s)
        except ValueError:
            return None
        if n < 0 or idx + n > total:
            return None
        whole[lv] = whole.get(lv, 0) + n
        for k in range(idx, idx + n):
            r, c = divmod(k, ncols)
            if ((c - cx) * dx) ** 2 + ((r - cy) * dy) ** 2 <= _NEAR_FIELD_M ** 2:
                near[lv] = near.get(lv, 0) + 1
        idx += n
    return {"whole": whole, "near": near} if idx == total else None


def _record_precipitation(root: ET.Element, airport: str):
    """precip > prcp_nws_levels > prcp_grid_compressed: decoded in memory to NWS-level counts (1-6); the
    bad-value and no-coverage codes the product declares are counted separately, never as precipitation.
    Every packet of a 2-packet message carries the full 75x75 grid (census samples, 11-25..11-27), so each
    packet decodes on its own; the hourly writer keys on the generation time, so a repeat counts once."""
    p = _find30(root, "precip")
    lv = _find30(p, "prcp_nws_levels")
    gen = _generation_time(root)
    if p is None or lv is None or gen is None:
        return None
    scheme = _child_text(lv, "prcp_grid_compression_encoding_scheme") or ""
    nrows, ncols = _int(p, "prcp_nrows"), _int(p, "prcp_ncols")
    dx, dy = _num(p, "prcp_dx"), _num(p, "prcp_dy")
    nlevels = _int(p, "prcp_nlevels") or 1
    if scheme.lower() != "simple run-length encoding" or not nrows or not ncols or not dx or not dy or nlevels != 1:
        log.debug("itws: precipitation grid not decoded (scheme=%r rows=%s cols=%s levels=%s)",
                  scheme, nrows, ncols, nlevels)
        return 0, "Precipitation grid in an unsupported encoding (not decoded)", {}
    counts = _decode_rle_counts(_child_text(lv, "prcp_grid_compressed") or "", nrows, ncols, dx, dy)
    if counts is None:
        log.debug("itws: precipitation grid does not cover %dx%d cells; skipped", nrows, ncols)
        return 0, "Precipitation grid malformed (not decoded)", {}
    bad, nocov = _int(p, "prcp_bad_value"), _int(p, "prcp_no_coverage")

    def wx(d: dict[int, int]) -> dict[int, int]:
        return {k: v for k, v in d.items() if 1 <= k <= 6 and k not in (bad, nocov)}

    w, n = wx(counts["whole"]), wx(counts["near"])
    max_level = max(w, default=0)
    near_max = max(n, default=0)
    heavy = sum(v for k, v in w.items() if k >= 3)
    unusable = sum(v for k, v in counts["whole"].items() if k in (bad, nocov))
    row = {"airport": airport, "generation_time": gen, "max_level": max_level, "near_max_level": near_max,
           "heavy_cells": heavy, "unusable_cells": unusable, "cells": nrows * ncols}
    sev = 3 if near_max >= 5 else 0
    hist = " ".join(f"L{k}={w[k]}" for k in sorted(w)) or "none"
    return sev, (f"Precipitation within 5 nm: max NWS level {max_level} (within 2.5 nm: {near_max}); "
                 f"cells {hist}; {unusable} without usable data"), {"wx_hourly": [row]}


def _record_wind_profile(root: ET.Element, airport: str):
    """wind_profile > tw_profile* (twpro_loc_name, grid row/col) > tw_profile_line* (twln_altitude ft,
    twln_direction deg, twln_speed kt, twln_quality). Latest profile per location, written on change."""
    wp = _find30(root, "wind_profile")
    gen = _generation_time(root)
    if wp is None or gen is None:
        return None
    rows, strongest = [], None
    for prof in wp.findall("tw_profile"):
        loc = _child_text(prof, "twpro_loc_name")
        if not loc:
            continue
        lines = []
        for ln in prof.findall("tw_profile_line"):
            alt, spd = _num(ln, "twln_altitude"), _num(ln, "twln_speed")
            lines.append({"alt_ft": alt, "dir_deg": _num(ln, "twln_direction"), "kt": spd,
                          "quality": _child_text(ln, "twln_quality")})
            if spd is not None and (strongest is None or spd > strongest[0]):
                strongest = (spd, alt, loc)
        rows.append({"airport": airport, "location": loc, "generation_time": gen,
                     "grid_row": _int(prof, "twpro_sd_row"), "grid_col": _int(prof, "twpro_sd_col"),
                     "levels_json": json.dumps(lines, sort_keys=True)})
    if not rows:
        return None
    top = f"; strongest {strongest[0]:g} kt at {strongest[1]:g} ft ({strongest[2]})" if strongest and strongest[1] is not None else ""
    return 0, f"Wind profiles at {len(rows)} location(s){top}", {"wind_profiles": rows}


# ── TRACON hazard maps and the grid summaries, 2026-12-26 ───────────────────────────────────────────────────
# Structure from the census samples of 12-25/26 (every TRACON-scope product carries airports "000"; see
# _site_key). Detections are stored one row each in itws_detections (insert-once per site, product,
# generation time, radar and detection), only when there is one: a quiet map costs only its itws_alerts summary.
# Positions stay in the product's own frame (metres east/north of the map origin, before the map rotation): the
# range from the origin does not depend on the rotation, so it is the only derived distance. Severity stays at 3
# or below: the ATIS, ETI and Tornado Alert products remain the push path; these maps record and corroborate.
_NM_M = 1852.0


def _range_nm(x: float | None, y: float | None) -> float | None:
    if x is None or y is None:
        return None
    return round(((x * x + y * y) ** 0.5) / _NM_M, 1)


def _origin(elem: ET.Element | None, prefix: str) -> tuple[float | None, float | None]:
    lat, lon = _num(elem, f"{prefix}_latitude"), _num(elem, f"{prefix}_longitude")
    return (round(lat / 1e6, 6) if lat is not None else None, round(lon / 1e6, 6) if lon is not None else None)


def _flat(elem: ET.Element) -> dict:
    """Every leaf under elem as tag -> text (first value per tag), for structures not yet seen live."""
    out: dict = {}
    for e in elem.iter():
        if e is elem or len(e):
            continue
        tag = e.tag.split("}")[-1]
        if tag not in out and (e.text or "").strip():
            out[tag] = e.text.strip()
    return out


def _record_tornado_detections(root: ET.Element, airport: str):
    """tornado_det > trn_ntornadoes, trn_dets_present, trn_tvs_seconds (radar TVS volume time). Every sample so far
    is quiet, so a detection's own element is not known yet: each child element of tornado_det that is not one
    of the counters is stored as sent (fields_json), and the full message is kept as a sample for the typed parser."""
    td = _find30(root, "tornado_det")
    gen = _generation_time(root)
    if td is None or gen is None:
        return None
    n = _int(td, "trn_ntornadoes") or 0
    present = (_child_text(td, "trn_dets_present") or "0") != "0"
    if not n and not present:
        return 0, "Tornado detections (radar TVS): none", {}
    rows = []
    for i, child in enumerate(e for e in td if len(e)):
        rows.append({"site": airport, "product": "tornado", "generation_time": gen, "radar": None,
                     "det_key": str(i), "kind": "detection", "value_kt": None, "radius_m": None,
                     "range_nm": None, "forecasts": None, "fields_json": json.dumps(_flat(child), sort_keys=True)})
    if not rows:
        rows.append({"site": airport, "product": "tornado", "generation_time": gen, "radar": None, "det_key": "0",
                     "kind": "detection", "value_kt": None, "radius_m": None, "range_nm": None, "forecasts": None,
                     "fields_json": json.dumps(_flat(td), sort_keys=True)})
    return 3, f"Tornado detections (radar TVS): {max(n, len(rows))}", {"detections": rows, "keep_sample": True}


def _record_gust_front_map(root: ET.Element, airport: str):
    """gft_map > gft_radar* (gft_rdr_id, gft_rdr_num_detections) > gft_detection* (gft_det_id, gft_det_ws_hazard kt,
    gft_det_num_forecasts, gft_segment_points with gft_seg_first_point_x/y in metres)."""
    gm = _find30(root, "gft_map")
    gen = _generation_time(root)
    if gm is None or gen is None:
        return None
    lat, lon = _origin(gm, "gft")
    rows, radars = [], []
    for rdr in gm.findall("gft_radar"):
        rid = _child_text(rdr, "gft_rdr_id")
        radars.append(rid or "?")
        for det in rdr.findall("gft_detection"):
            seg = det.find("gft_segment_points")
            x, y = _num(seg, "gft_seg_first_point_x"), _num(seg, "gft_seg_first_point_y")
            rows.append({"site": airport, "product": "gust_front", "generation_time": gen, "radar": rid,
                         "det_key": _child_text(det, "gft_det_id") or str(len(rows)), "kind": "detection",
                         "value_kt": _num(det, "gft_det_ws_hazard"), "radius_m": None, "range_nm": _range_nm(x, y),
                         "forecasts": _int(det, "gft_det_num_forecasts"),
                         "fields_json": json.dumps({"origin_lat": lat, "origin_lon": lon, "first_x_m": x,
                                                    "first_y_m": y, "points": _int(det, "gft_det_num_seg_points")},
                                                   sort_keys=True)})
    if not rows:
        return 0, f"Gust fronts: none ({', '.join(radars) or 'no radar'})", {}
    kt = max((r["value_kt"] for r in rows if r["value_kt"] is not None), default=None)
    near = min((r["range_nm"] for r in rows if r["range_nm"] is not None), default=None)
    parts = [f"{len(rows)} gust front(s)"]
    if kt is not None:
        parts.append(f"wind shift up to {kt:g} kt")
    if near is not None:
        parts.append(f"nearest {near:g} nm from the map origin")
    return 3, f"Gust fronts: {', '.join(parts)} ({', '.join(radars)})", {"detections": rows}


def _record_microburst_map(root: ET.Element, airport: str):
    """mbt_map > mbt_radar* (mbt_radar_id, mbt_radar_available, mbt_num_detections, mbt_num_predictions) >
    mbt_detection* (mbt_det_x1/y1/x2/y2 m, mbt_det_radius m, mbt_det_max_velocity_loss kt). A prediction's element
    has not been seen live: it is stored as sent (fields_json) like a tornado detection."""
    mm = _find30(root, "mbt_map")
    gen = _generation_time(root)
    if mm is None or gen is None:
        return None
    lat, lon = _origin(mm, "mbt")
    rows, down, radars = [], [], []
    for rdr in mm.findall("mbt_radar"):
        rid = _child_text(rdr, "mbt_radar_id")
        radars.append(rid or "?")
        if (_child_text(rdr, "mbt_radar_available") or "1") == "0":
            down.append(rid or "?")
        for i, det in enumerate(rdr.findall("mbt_detection")):
            xs = [_num(det, t) for t in ("mbt_det_x1", "mbt_det_x2")]
            ys = [_num(det, t) for t in ("mbt_det_y1", "mbt_det_y2")]
            cx = sum(xs) / 2 if None not in xs else None
            cy = sum(ys) / 2 if None not in ys else None
            rows.append({"site": airport, "product": "microburst", "generation_time": gen, "radar": rid,
                         "det_key": f"d{i}", "kind": "detection", "value_kt": _num(det, "mbt_det_max_velocity_loss"),
                         "radius_m": _num(det, "mbt_det_radius"), "range_nm": _range_nm(cx, cy), "forecasts": None,
                         "fields_json": json.dumps({"origin_lat": lat, "origin_lon": lon, "x1_m": xs[0],
                                                    "y1_m": ys[0], "x2_m": xs[1], "y2_m": ys[1]}, sort_keys=True)})
        for i, pr in enumerate(e for e in rdr if e.tag.split("}")[-1].startswith("mbt_prediction") and len(e)):
            rows.append({"site": airport, "product": "microburst", "generation_time": gen, "radar": rid,
                         "det_key": f"p{i}", "kind": "prediction", "value_kt": None, "radius_m": None,
                         "range_nm": None, "forecasts": None, "fields_json": json.dumps(_flat(pr), sort_keys=True)})
    down_txt = f"; radar down: {', '.join(down)}" if down else ""
    dets = [r for r in rows if r["kind"] == "detection"]
    if not rows:
        return 0, f"Microbursts: none ({', '.join(radars) or 'no radar'}){down_txt}", {}
    loss = max((r["value_kt"] for r in dets if r["value_kt"] is not None), default=None)
    near = min((r["range_nm"] for r in dets if r["range_nm"] is not None), default=None)
    parts = [f"{len(dets)} microburst(s)"]
    if len(rows) > len(dets):
        parts.append(f"{len(rows) - len(dets)} predicted")
    if loss is not None:
        parts.append(f"loss up to {loss:g} kt")
    if near is not None:
        parts.append(f"nearest {near:g} nm from the map origin")
    out = {"detections": rows}
    if len(rows) > len(dets):
        out["keep_sample"] = True
    return 3, f"Microbursts: {', '.join(parts)} ({', '.join(radars)}){down_txt}", out


def _record_precip_max(root: ET.Element, airport: str, label: str):
    """precip > prcp_nws_levels > prcp_grid_max_precip_level: the product states its own maximum NWS level, so the
    TRACON (223 x 223) and Long Range (about 964 x 1196) grids are never decoded here (about 360,000 of these a day
    nationally). Summary only; severity 3 at NWS level 5 or above, like the 5 nm product."""
    p = _find30(root, "precip")
    lv = _find30(p, "prcp_nws_levels")
    if p is None or lv is None:
        return None
    mx = _int(lv, "prcp_grid_max_precip_level")
    if mx is None:
        return None
    return (3 if mx >= 5 else 0), f"{label}: max NWS level {mx}", {}


def _record_forecast_image(root: ET.Element, airport: str):
    """forecast_image > fci_spacing (s) > fci_image* > fci_grid_max_precip_level: the forecast maximum NWS level at
    each step ahead (grids not decoded)."""
    fi = _find30(root, "forecast_image")
    if fi is None:
        return None
    step = _int(fi, "fci_spacing") or 0
    levels = [_int(im, "fci_grid_max_precip_level") for im in fi.findall("fci_image")]
    if not levels:
        return None
    shown = " ".join(f"+{(i + 1) * step // 60}m:{lv if lv is not None else '?'}" for i, lv in enumerate(levels))
    top = max((lv for lv in levels if lv is not None), default=0)
    return (3 if top >= 5 else 0), f"Precipitation forecast max NWS level by step: {shown}", {}


def _record_forecast_contour(root: ET.Element, airport: str):
    """forecast_contour > fcc_num_contours > fc_con* (fccon_period s, fccon_type): contour counts per period and
    type. The contour type codes are counted as sent; their meaning is not yet confirmed."""
    fc = _find30(root, "forecast_contour")
    if fc is None:
        return None
    by: dict[tuple[int, str], int] = {}
    for con in fc.findall("fc_con"):
        key = ((_int(con, "fccon_period") or 0) // 60, _child_text(con, "fccon_type") or "?")
        by[key] = by.get(key, 0) + 1
    if not by:
        return 0, "Forecast contours: none", {}
    shown = " ".join(f"+{m}m type {t}: {n}" for (m, t), n in sorted(by.items()))
    return 0, f"Forecast contours: {shown}", {}


_RECORDING_HANDLERS: dict[str, callable] = {
    "Forecast Accuracy Product": _record_forecast_accuracy,
    "Configured Alerts Product": _record_configured_alerts,
    "Precipitation 5nm Product": _record_precipitation,
    "Wind Profile Product": _record_wind_profile,
    # 2026-12-26: out of _KNOWN_UNHANDLED_PRODUCTS (census 12-25 21Z to 12-26 23Z, all sites: 96,608 tornado
    # detection, 60,318 gust front map and 11,424 microburst map messages, and 391,224 precipitation and forecast).
    "Tornado Detections Product": _record_tornado_detections,
    "Gust Front TRACON Map Product": _record_gust_front_map,
    "Microburst TRACON Map Product": _record_microburst_map,
    "Precipitation TRACON Product": lambda r, a: _record_precip_max(r, a, "Precipitation TRACON"),
    "Precipitation Long Range Product": lambda r, a: _record_precip_max(r, a, "Precipitation long range"),
    "AP Indicated Precipitation Product": lambda r, a: _record_precip_max(r, a, "Precipitation (AP indicated)"),
    "Forecast Image Product": _record_forecast_image,
    "Forecast Contour Product": _record_forecast_contour,
}


_PRODUCT_HANDLERS: dict[str, callable] = {
    "Microburst ATIS Product": _handle_microburst_atis,
    "Wind Shear ATIS Product": _handle_wind_shear_atis,
    "Hazard Text TRACON Product": _handle_hazard_text,
    "Hazard Text Long Range Product": _handle_hazard_text,
    "SM SEP TRACON Product": _handle_sm_sep,
    "SM SEP Long Range Product": _handle_sm_sep,
    "SM SEP 5nm Product": _handle_sm_sep,
    "AP Status": _handle_ap_status,
    "Gust Front ETI Product": _handle_gust_front_eti,
    "Hazard Text 5nm Product": _handle_hazard_text,
    "Terminal Weather Graphics Product": _handle_terminal_weather_graphics,
    "Tornado Alert Product": _handle_tornado_alert,
    # 2026-08-30 SWIM-audit additions -- all three confirmed against real
    # captures in itws_debug_by_product/ (see each handler's docstring).
    # Runway Configuration and Terminal Weather Text Special were never in
    # _KNOWN_UNHANDLED_PRODUCTS either, so they were logging as
    # unrecognized and being dropped on every arrival.
    "Runway Configuration Product": _handle_runway_configuration,
    "Terminal Weather Text Normal Product": _handle_terminal_weather_text,
    "Terminal Weather Text Special Product": _handle_terminal_weather_text,
}

# Confirmed-live but intentionally not handled yet -- raster/heavy payloads
# (Precipitation TRACON/Long Range/5nm, AP Indicated Precipitation, Forecast
# Image/Contour/Accuracy, Gust Front TRACON Map) need real grid-decode work,
# not a quick tag mapping. Wind Profile Product (confirmed real 2026-07-21,
# 8-altitude-band wind soundings per site) is raw instrument data with no
# alert threshold -- same "not a quick tag mapping" bucket, not a hazard
# feed. Configured Alerts Product (confirmed real) is a per-runway LLWAS/
# ribbon-display grid, several nested repeating groups -- genuine future
# work, not a registration gap. Tornado Detections Product and Terminal
# Weather Text Normal Product remain named-but-never-captured.
# Tornado Alert Product and Hazard Text 5nm Product moved OUT of this set
# 2026-07-21 -- both turned out to be simple confirmed-real payloads, now
# in _PRODUCT_HANDLERS (see _handle_tornado_alert, _handle_hazard_text).
# 2026-11-27: Precipitation 5nm, Forecast Accuracy, Wind Profile and Configured Alerts moved OUT of this
# set into _RECORDING_HANDLERS (see "Recorded products" above).
# 2026-12-26: the last seven moved OUT into _RECORDING_HANDLERS (TRACON hazard maps and grid summaries). The set
# is empty now; it stays for the next product ITWS adds.
_KNOWN_UNHANDLED_PRODUCTS = frozenset({
    # "Terminal Weather Text Normal Product" moved OUT of this set
    # 2026-08-30 -- real captures landed for both the Normal and Special
    # text variants (tiny DC-local free-text payloads, nothing like the
    # raster products this set exists for) and both now have a real
    # handler, alongside the newly-recognized Runway Configuration
    # Product. See _handle_terminal_weather_text /
    # _handle_runway_configuration.
})


def _txt(elem: ET.Element | None, *tags: str) -> str | None:
    cur = elem
    for tag in tags:
        if cur is None:
            return None
        found = cur.find(tag)
        if found is None:
            for uri in _ITWS_NS.values():
                found = cur.find(f"{{{uri}}}{tag}")
                if found is not None:
                    break
        cur = found
    return (cur.text or "").strip() or None if cur is not None else None


def _parse_time(ts: str | None) -> str | None:
    if not ts:
        return None
    ts = ts.strip()
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return ts


def _sanitize_xml(xml_bytes: bytes) -> bytes:
    """Strip illegal XML 1.0 characters that ITWS occasionally emits, and
    escape stray unescaped '<' characters found in text content.

    Legal XML 1.0 char ranges (spec 2.2): #x9 | #xA | #xD | [#x20-#xD7FF] |
    [#xE000-#xFFFD] | [#x10000-#x10FFFF]. The character class below used to
    have literal Unicode characters pasted in where \\uXXXX escapes belonged,
    which silently excluded the entire #xE000-#xFFFD range (private-use +
    most CJK/symbol blocks) from the *allowed* set -- legitimate characters
    in that range were stripped as if illegal, while a stray literal '-' and
    U+FFFD were individually whitelisted instead of used as range bounds.
    Fixed with explicit escapes (regression, 2026-07-19).

    Second issue found 2026-07-20 via _capture_parse_failure_sample: some
    ITWS text fields (e.g. <ca_rib_rbdt_id>FR1Y<</ca_rib_rbdt_id>) carry a
    raw, un-escaped '<' inside element text -- a structural well-formedness
    violation, not an illegal-character-range one, so the fix above didn't
    (and couldn't) catch it. Any '<' not immediately followed by a valid
    tag-start character (letter, '/', '?', '!') is almost certainly stray
    data, not markup, so it gets escaped to &lt; before parsing. Confirmed
    against the real captured failure sample (failure_0.xml) -- parses
    clean after this fix.
    """
    import re
    text = xml_bytes.decode("utf-8", errors="replace")
    # Remove characters outside the legal XML 1.0 character set
    text = re.sub(
        r"[^\x09\x0A\x0D\x20-\uD7FF\uE000-\uFFFD\U00010000-\U0010FFFF]",
        "", text,
    )
    # Escape stray '<' that isn't the start of a real tag/PI/comment/decl.
    text = re.sub(r"<(?![a-zA-Z/?!])", "&lt;", text)
    return text.encode("utf-8")


def parse_itws_message(xml_bytes: bytes) -> list[dict]:
    """
    Parse an ITWS NMS XML message using the real confirmed schema
    (itws_msg > product_header > product_msg_name routing key).

    Returns list of alert dicts: {airport, product_type, severity, detail,
    valid_time, expires_time, raw_json}. Every site (2026-12-24: nationwide;
    pushes are tiered in check_itws_alerts, see itws_alerts_for).

    Every product currently in _PRODUCT_HANDLERS returns a result even when
    quiet (severity 0, "clear"/"none" detail) -- this keeps itws_alerts
    populated with current conditions at all times, not just during active
    hazards, same pattern as SMES's continuous surface_tracks. check_itws_alerts
    below decides whether a given severity actually fires an ntfy push.
    """
    if not xml_bytes:
        return []
    _maybe_capture_debug_sample(xml_bytes)
    try:
        root = ET.fromstring(_sanitize_xml(xml_bytes))
    except ET.ParseError as e:
        log.warning("itws: XML parse error: %s", e)
        _capture_parse_failure_sample(xml_bytes, str(e))
        return []

    if root.tag != "itws_msg":
        return []

    product_header = _find30(root, "product_header")
    if product_header is None:
        return []

    msg_id_elem = _find30(product_header, "product_header_msg_id")
    product_name = _child_text(msg_id_elem, "product_msg_name") if msg_id_elem is not None else None
    if not product_name:
        return []

    airport = _site_key(_child_text(product_header, "product_header_airports"),
                        _child_text(product_header, "product_header_itws_sites"))
    if not airport:
        return []
    # 2026-12-24: ITWS_SCOPE=priority is the load fallback: only tiers 1-3 are parsed (measured 12-24: about 1.9
    # million ITWS messages a day nationwide, and the precipitation products decode a run-length grid each).
    # Default "all" (the operator's nationwide rule).
    if os.environ.get("ITWS_SCOPE", "all").strip().lower() == "priority" and not itws_alerts_for(airport):
        return []
    try:
        from common import feed_retention
        feed_retention.count("itws", airport, 1)
    except Exception:   # noqa: BLE001
        pass

    handler = _PRODUCT_HANDLERS.get(product_name)
    recorder = _RECORDING_HANDLERS.get(product_name)
    handled = handler is not None or recorder is not None
    _census.record("itws", product_name, handled,
                   sample=xml_bytes if not handled else None)
    if not handled:
        if product_name not in _KNOWN_UNHANDLED_PRODUCTS:
            log.info("itws: unrecognized product_msg_name %r at %s", product_name, airport)
        _maybe_capture_product_sample(xml_bytes, product_name)
        return []

    records: dict = {}
    if recorder is not None:
        result = recorder(root, airport)
        if result is None:
            return []
        severity, detail, records = result
        if records.pop("keep_sample", False):
            # 2026-12-26: a detection whose element has not been seen live yet: keep one full message (redacted,
            # 0600, once per product per process) so the typed parser is built on real structure.
            _maybe_capture_product_sample(xml_bytes, f"{product_name} with detections")
    else:
        result = handler(root)
        if result is None:
            return []
        severity, detail = result

    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    payload = {
        "airport": airport,
        "product_type": product_name,
        "severity": severity,
        "detail": detail,
        "valid_time": now,
        "expires_time": None,
        "source": "swim_itws",
    }
    out = {**payload, "raw_json": json.dumps(payload)}
    if records:
        out["records"] = records          # product tables; not part of raw_json or the itws_alerts row
    return [out]


def _parse_itws_message_legacy_guess(xml_bytes: bytes) -> list[dict]:
    """Original tag-guessing implementation -- itwsProduct/weatherAlert/etc
    tags never matched anything real (root is actually itws_msg, confirmed
    2026-07-20). Always returned []. Kept for reference only, not called.
    """
    try:
        root = ET.fromstring(_sanitize_xml(xml_bytes))
    except ET.ParseError:
        return []

    alerts: list[dict] = []
    raw_xml = xml_bytes.decode("utf-8", errors="replace")

    _ALERT_TAGS = {
        "itwsProduct", "weatherAlert", "terminalWeather",
        "precipAlert", "windShearAlert", "microburstAlert", "lightningAlert",
        "itwsAlert", "itwsData",
    }

    for elem in root.iter():
        local = elem.tag.split("}")[-1]
        if local in _ALERT_TAGS:
            alert = _parse_single_alert(elem, raw_xml)
            if alert and alert["airport"] in ITWS_AIRPORTS:
                alerts.append(alert)

    return alerts


def _parse_single_alert(elem: ET.Element, raw_xml: str) -> dict | None:
    airport = (
        _txt(elem, "airport") or
        _txt(elem, "facility") or
        _txt(elem, "icao")
    )
    if not airport:
        return None

    # Normalise airport — add K prefix if needed
    airport = airport.upper()
    if len(airport) == 3:
        airport = "K" + airport

    raw_type = (
        _txt(elem, "productType") or
        _txt(elem, "alertType") or
        _txt(elem, "type") or
        elem.tag.split("}")[-1].upper()
    )
    product_type = _PRODUCT_CANONICAL.get(
        (raw_type or "").upper(), (raw_type or "UNKNOWN").upper()
    )

    sev_raw = _txt(elem, "severity") or _txt(elem, "level") or _txt(elem, "intensity")
    severity: int | None = None
    if sev_raw:
        try:
            severity = int(float(sev_raw))
        except (ValueError, TypeError):
            pass

    detail = (
        _txt(elem, "detail") or
        _txt(elem, "description") or
        _txt(elem, "alertText") or
        _txt(elem, "text")
    )

    valid_time = _parse_time(
        _txt(elem, "validTime") or _txt(elem, "startTime") or _txt(elem, "issueTime")
    ) or datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")

    expires_time = _parse_time(
        _txt(elem, "expiresTime") or _txt(elem, "endTime") or _txt(elem, "expireTime")
    )

    payload = {
        "airport": airport,
        "product_type": product_type,
        "severity": severity,
        "detail": detail,
        "valid_time": valid_time,
        "expires_time": expires_time,
        "source": "swim_itws",
    }

    return {**payload, "raw_json": json.dumps(payload)}


def write_itws_alerts(alerts: list[dict]) -> int:
    """Upsert ITWS alerts into itws_alerts table. Returns count written."""
    written = 0
    for a in alerts:
        try:
            db.upsert_itws_alert(
                airport=a["airport"],
                product_type=a["product_type"],
                severity=a.get("severity"),
                detail=a.get("detail"),
                valid_time=a["valid_time"],
                expires_time=a.get("expires_time"),
                raw_json=a["raw_json"],
            )
            written += 1
        except Exception as e:
            log.error("itws: db write error for %s/%s: %s",
                      a.get("airport"), a.get("product_type"), e)
        if a.get("records"):
            _write_product_records(a["records"])
    return written


_RECORD_WRITERS = {
    "forecast_accuracy": "add_itws_forecast_accuracy",
    "runway_alerts": "upsert_itws_runway_alerts",
    "wx_hourly": "add_itws_wx_hourly",
    "wind_profiles": "upsert_itws_wind_profiles",
    "detections": "add_itws_detections",
}


def _write_product_records(records: dict) -> None:
    """2026-11-27: the recorded products' own tables (see "Recorded products"). One call per table per
    message; a failure is logged and never blocks the itws_alerts row."""
    for kind, rows in records.items():
        if not rows or kind not in _RECORD_WRITERS:
            continue
        try:
            getattr(db, _RECORD_WRITERS[kind])(rows)
        except Exception as e:
            log.error("itws: db write error for %s (%d row(s)): %s", kind, len(rows), e)


# 2026-07-28: ITWS re-broadcasts its current product state on essentially
# every SWIM message for as long as the underlying condition holds (same
# hazard-cell count, same storm position, etc.), not just on a state
# change -- confirmed live: the same "N active hazard cell(s)" detail was
# firing an identical ntfy push roughly every 2 minutes for a single
# ongoing condition. There was no dedup here at all, unlike every other
# push path in this codebase (landing pushes, TFR enrichment, etc.) which
# all use PushDedup. Suppression window is intentionally shorter than the
# 1h default used elsewhere -- aviation weather hazards can escalate on a
# timescale where an hour of silence on a still-active severe alert is too
# long, but 2 minutes is far too chatty. 20 minutes re-fires periodically
# on a persisting hazard without spamming every SWIM tick, and any real
# content change (new severity, new detail text) fires immediately
# regardless of the window via PushDedup's content-hash comparison.
#
# 2026-09-03 (forward-only push_dedup redesign): DELIBERATELY kept on the
# explicit PERIODIC api (should_push_periodic), not migrated to
# forward-only like the rest of the SWIM parsers. This is the one SWIM
# alert class where the paragraph above's safety reasoning still holds: a
# severity>=4 hazard (microburst/gust front/LLWS at a tracked airport)
# that persists UNCHANGED for an hour genuinely warrants a 20-min
# still-active reminder -- silence until the storm text happens to change
# is the wrong direction for weather an operator may be dispatching into.
# Flag to the operator: if the 20-min repeats on long-lived unchanged
# ITWS conditions are unwanted after all, this is a one-word change
# (should_push_periodic -> should_push).
#
# 2026-12-26 (operator): SUPERSEDED. The 20-min still-active reminder and the
# text hash are gone. check_itws_alerts now uses the episode gate below
# (get_raw/set_raw on this same state file, keys "ep:<airport>:<family>").
_itws_dedup = PushDedup("itws-alerts", dedup_secs=1200)  # 20 min


# ── Episode gate (operator 2026-12-26) ──────────────────────────────────────
# The old gate hashed the alert text. The ATIS text holds the countdown
# ("Wind Shear ATIS: WS ALERT (17 min)"), the gust front text holds its ETI
# and the storm cell text holds a position that moves with each scan. So each
# tick of a countdown was a new hash and a new push, and each push also went
# to the escalation tracker in sector_coalesce as one more event. The gate
# below keys each alert to an episode for one airport and one product family.
# A second push in the same episode goes out only for an escalation. The
# families are: atis (microburst + wind shear), gust_front, storms (SM SEP +
# hazard text, all three ranges). A second push needs one of:
#   - a higher severity, or a closer product range (Long Range < TRACON < 5nm),
#   - a new ATIS status (for example a microburst after a wind shear),
#   - a countdown that resets to the episode's peak or higher
#     (20, 19, ... 3, then 20 again = a new event; 17 after 20 = no push),
#   - a cell or hazard count above the episode's peak.
# An episode ends when every active product in it reports clear for
# ITWS_EPISODE_OFF_HOLD_SECS,
# or when no active report arrives for ITWS_EPISODE_IDLE_SECS. The next active
# report after that is a new episode and pushes once. There is no still-active
# reminder: the operator asked for one push per countdown peak.
ITWS_EPISODE_OFF_HOLD_SECS = 180      # clear must hold 3 min; a one-scan flicker is the same episode
ITWS_EPISODE_IDLE_SECS = 1800         # no active report for 30 min: the episode is over
_ITWS_EPISODE_TOUCH_SECS = 300        # refresh last_seen on disk at most once per 5 min per slot

# product -> (family, range rank, magnitude kind)
_ITWS_FAMILY: dict[str, tuple[str, int, str]] = {
    "Microburst ATIS Product": ("atis", 2, "countdown"),
    "Wind Shear ATIS Product": ("atis", 2, "countdown"),
    "Gust Front ETI Product": ("gust_front", 2, "countdown"),
    "SM SEP Long Range Product": ("storms", 1, "count"),
    "SM SEP TRACON Product": ("storms", 2, "count"),
    "SM SEP 5nm Product": ("storms", 3, "count"),
    "Hazard Text Long Range Product": ("storms", 1, "count"),
    "Hazard Text TRACON Product": ("storms", 2, "count"),
    "Hazard Text 5nm Product": ("storms", 3, "count"),
}

_RE_ATIS = re.compile(r":\s*(?P<status>.+?)\s*\((?P<mag>-?\d+) min\)\s*$")
_RE_ETI = re.compile(r"ETI (?P<mag>-?\d+) min")
_RE_COUNT = re.compile(r":\s*(?P<mag>\d+) (?:tracked|active)")


def _itws_episode_fields(product_type: str, detail: str) -> tuple[str, int, str, str, int | None]:
    """(family, rank, kind, status, magnitude) for one alert. The status and the
    magnitude come out of the detail text, so the countdown minutes and the cell
    position never reach the episode key."""
    family, rank, kind = _ITWS_FAMILY.get(product_type, (product_type, 2, "none"))
    status, mag = "", None
    m = None
    if family == "atis":
        m = _RE_ATIS.search(detail)
        if m:
            status = m.group("status").upper()
    elif family == "gust_front":
        m = _RE_ETI.search(detail)
    elif kind == "count":
        m = _RE_COUNT.search(detail)
    if m:
        mag = int(m.group("mag"))
    if kind == "none":
        status = detail                     # an unmapped product keeps its old text key
    return family, rank, kind, status, mag


def _itws_episode_decide(ep: dict, a: dict, now: float) -> tuple[bool, dict, str]:
    """Pure decision: (fire, new_episode_record, reason). `ep` is the stored record
    for this airport and family ({} when none). Nothing here writes or pushes."""
    product_type = a["product_type"]
    sev = a.get("severity") or 0
    family, rank, kind, status, mag = _itws_episode_fields(product_type, a.get("detail") or product_type)
    off_since = ep.get("off_since")
    idle = now - (ep.get("last_seen") or 0) >= ITWS_EPISODE_IDLE_SECS
    ended = (not ep.get("open")) or idle or (off_since is not None and now - off_since >= ITWS_EPISODE_OFF_HOLD_SECS)
    if ended:
        rec = {"open": True, "first_seen": now, "last_seen": now, "max_sev": sev, "max_rank": rank,
               "statuses": [status] if status else [], "peak": {}, "last": {},
               "active": [product_type]}
        if mag is not None:
            rec["peak"][product_type] = mag
            rec["last"][product_type] = mag
        return True, rec, "new episode"
    rec = {**ep, "off_since": None, "last_seen": now,
           "statuses": list(ep.get("statuses") or []),
           "peak": dict(ep.get("peak") or {}), "last": dict(ep.get("last") or {}),
           "active": sorted(set(ep.get("active") or []) | {product_type})}
    reasons = []
    if sev > (ep.get("max_sev") or 0):
        reasons.append(f"severity {ep.get('max_sev')} -> {sev}")
        rec["max_sev"] = sev
    if rank > (ep.get("max_rank") or 0):
        reasons.append("closer range")
        rec["max_rank"] = rank
    if status and status not in rec["statuses"]:
        rec["statuses"].append(status)
        if family == "atis" or kind == "none":
            reasons.append(f"new status {status}")
    if mag is not None:
        peak = rec["peak"].get(product_type)
        last = rec["last"].get(product_type)
        if kind == "countdown":
            if peak is None:
                reasons.append(f"{product_type} countdown {mag} min")
            elif mag >= peak and last is not None and mag > last:
                reasons.append(f"countdown reset to {mag} min (peak {peak})")
            rec["peak"][product_type] = mag if peak is None else max(peak, mag)
        elif kind == "count":
            if peak is not None and mag > peak:
                reasons.append(f"count {peak} -> {mag}")
            rec["peak"][product_type] = mag if peak is None else max(peak, mag)
        rec["last"][product_type] = mag
    if reasons:
        return True, rec, "; ".join(reasons)
    return False, rec, ""


_RE_CELL = re.compile(r"near (?P<lat>-?\d+(?:\.\d+)?),(?P<lon>-?\d+(?:\.\d+)?)")


def _itws_cell_point(detail: str) -> tuple[float, float] | None:
    """The storm cell position from an SM SEP detail, when ITWS gives it in decimal degrees."""
    m = _RE_CELL.search(detail or "")
    if not m:
        return None
    lat, lon = float(m.group("lat")), float(m.group("lon"))
    return (lat, lon) if -90 <= lat <= 90 and -180 <= lon <= 180 else None


def _itws_episode_core(ep: dict) -> dict:
    """The fields that change a decision. last_seen alone is refreshed on the touch interval."""
    return {k: ep.get(k) for k in ("open", "first_seen", "off_since", "max_sev", "max_rank",
                                    "statuses", "peak", "last", "active")}


def _itws_episode_clear(ep: dict, product_type: str, now: float) -> dict | None:
    """A clear report from one product. The off hold starts only when every product
    that was active in the episode reports clear (a quiet Long Range scan does not
    end a TRACON storm). None = nothing to write."""
    active = set(ep.get("active") or [])
    if not ep.get("open") or product_type not in active:
        return None
    active.discard(product_type)
    rec = {**ep, "active": sorted(active)}
    if not active and ep.get("off_since") is None:
        rec["off_since"] = now
    return rec


def check_itws_alerts(alerts: list[dict]) -> None:
    """Fire ntfy for high-severity ITWS alerts (severity >= 4) once per episode
    and again only on an escalation (see the episode gate above).

    Topics (2026-12-26): "itws-alerts" and "itws-<zone>" only, through
    shared.sector_coalesce.fire_family_alert. The direct "wx-alerts" push is
    removed: wx-alerts carries the NWS warnings. When an NWS warning covers
    the airport or the ITWS cell, the push adds a line that names it."""
    now = time.time()
    for a in alerts:
        airport = a.get("airport")
        product_type = a.get("product_type")
        if not airport or not product_type or not itws_alerts_for(airport):
            continue          # 2026-12-24: a national site is stored, not pushed
        sev = a.get("severity") or 0
        family = _ITWS_FAMILY.get(product_type, (product_type,))[0]
        slot = f"ep:{airport}:{family}"
        ep = _itws_dedup.get_raw(slot)
        if sev <= 0:
            cleared = _itws_episode_clear(ep, product_type, now)
            if cleared is not None:
                _itws_dedup.set_raw(slot, cleared)
            continue
        if sev < ITWS_ALERT_SEVERITY:
            continue
        fire, rec, reason = _itws_episode_decide(ep, a, now)
        if not fire:
            if (_itws_episode_core(rec) != _itws_episode_core(ep)
                    or now - (ep.get("last_seen") or 0) >= _ITWS_EPISODE_TOUCH_SECS):
                _itws_dedup.set_raw(slot, rec)
            log.debug("itws: same episode %s, no escalation", slot)
            continue
        detail = a.get("detail") or product_type
        link = ""
        try:
            from shared import wx_crosslink
            link = wx_crosslink.nws_line_for_itws(airport, _itws_cell_point(detail), now)
        except Exception as e:   # noqa: BLE001 -- a missing link never stops the push
            log.debug("itws: NWS cross-link unavailable: %s", e)
        if link:
            detail = f"{detail}\n{link}"
        title = f"ITWS {product_type} — {airport} (sev {sev})"
        dispatch = f"{airport}: {product_type} severity {sev} ({reason})"
        _itws_dedup.set_raw(slot, rec)    # before the push: a failed push never re-fires each tick
        # 2026-12-26 (operator): ITWS is FAA content and goes to its own topics only. wx-alerts carries the NWS
        # warnings (ingest.nws_warnings). The episode gate above already decided that this is worth a push, so
        # the family push no longer waits for a burst (escalating_only=False): every itws topic stands alone.
        try:
            from shared.sector_coalesce import fire_family_alert
            fire_family_alert("itws", "itws", airport, title, detail, dispatch, base_priority=4,
                              escalating_only=False)
        except Exception as e:
            log.error("itws: family-alert fire failed for %s/%s: %s", airport, product_type, e)
