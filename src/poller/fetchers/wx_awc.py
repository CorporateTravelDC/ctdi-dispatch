"""poller.fetchers.wx_awc -- METAR, SPECI and TAF reports for every US station from the AviationWeather.gov cache
files (operator 2026-12-26).

Why: ops_plan R6 checks each stated cause against the hub's METAR and TAF (common.cause_check), and wx_reports was
filled only from NWWS (ingest.nwws_wx). After the 12-26 land no NWWS weather report reached the table in the first
hour; the NWWS product census (ingest.nwws, feed "nwws") measures what NWWS really sends. This fetcher is the second
source, so R6 never depends on one feed: the same table, the same insert-once key (airport, kind, issued_at), so a
report that arrives from both sources is one row.

Source: the bulk cache files the AviationWeather.gov data API publishes for bulk users (one download each, about
250-320 KB gzipped, refreshed about every minute), instead of one request per station:
  metars.cache.csv.gz   raw_text, station_id, observation_time, ...
  tafs.cache.xml.gz     <TAF> raw_text, station_id, issue_time, valid_time_from, valid_time_to
Scope: every US station (K..., Alaska and the Pacific P..., Puerto Rico and the US Virgin Islands TJ.../TI...).
The cache is worldwide; other stations are skipped. The raw text is stored from the station on ("METAR", "SPECI",
"TAF", "AMD", "COR" leaders dropped), the same form the NWWS parser stores.

Switch: WX_AWC_ENABLED ("1" on). The code and the tracked config ship 0; the deployment turns it on after the
land (standing rule 2026-12-24). Off: run() returns at once and writes nothing, not even feed_state.
Feed state: "wx_awc" (default stale threshold). Interval: poller.main FETCH_SCHEDULE (600 s).
"""
from __future__ import annotations

import csv
import datetime as dt
import gzip
import io
import logging
import os
import time
import xml.etree.ElementTree as ET

import requests

log = logging.getLogger(__name__)

FEED = "wx_awc"
METAR_URL = "https://aviationweather.gov/data/cache/metars.cache.csv.gz"
TAF_URL = "https://aviationweather.gov/data/cache/tafs.cache.xml.gz"
TIMEOUT_S = 30
MAX_BYTES = 8 * 1024 * 1024            # a gzipped cache file is about 0.3 MB; refuse anything far larger
US_PREFIXES = ("K", "PA", "PB", "PF", "PG", "PH", "PJ", "PK", "PM", "PO", "PP", "PW", "TJ", "TI")
_LEADERS = ("METAR", "SPECI", "TAF", "AMD", "COR", "RTD")


def enabled() -> bool:
    return (os.environ.get("WX_AWC_ENABLED") or "0").strip() == "1"


def _us(station: str | None) -> bool:
    s = (station or "").strip().upper()
    return len(s) == 4 and s.isalnum() and s.startswith(US_PREFIXES)


def _iso(text: str | None) -> str | None:
    """'2026-01-02T03:04:00.000Z' or '...:00Z' -> 'YYYY-MM-DDTHH:MM:SSZ' (UTC); None when unreadable."""
    if not text:
        return None
    try:
        d = dt.datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=dt.timezone.utc)
    return d.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _strip_leaders(raw: str) -> tuple[str, bool]:
    """Drop the report leaders; True when the report was marked SPECI."""
    toks = " ".join((raw or "").split()).split(" ")
    speci = False
    while toks and toks[0].upper() in _LEADERS:
        speci = speci or toks[0].upper() == "SPECI"
        toks = toks[1:]
    return " ".join(toks), speci


def parse_metars(csv_text: str) -> list[dict]:
    """Pure. The cache CSV (header row first) -> wx_reports rows for US stations."""
    out: list[dict] = []
    for rec in csv.DictReader(io.StringIO(csv_text)):
        station = (rec.get("station_id") or "").strip().upper()
        if not _us(station):
            continue
        issued = _iso(rec.get("observation_time"))
        raw, speci = _strip_leaders(rec.get("raw_text") or "")
        if not issued or not raw.startswith(station):
            continue
        out.append({"airport": station, "kind": "SPECI" if speci else "METAR", "issued_at": issued,
                    "valid_from": None, "valid_to": None, "raw": raw})
    return out


def parse_tafs(xml_text: str) -> list[dict]:
    """Pure. The cache XML (<response><data><TAF>...) -> wx_reports rows for US stations."""
    out: list[dict] = []
    root = ET.fromstring(xml_text)
    for taf in root.iter("TAF"):
        station = (taf.findtext("station_id") or "").strip().upper()
        if not _us(station):
            continue
        issued = _iso(taf.findtext("issue_time"))
        raw, _ = _strip_leaders(taf.findtext("raw_text") or "")
        if not issued or not raw.startswith(station):
            continue
        out.append({"airport": station, "kind": "TAF", "issued_at": issued,
                    "valid_from": _iso(taf.findtext("valid_time_from")),
                    "valid_to": _iso(taf.findtext("valid_time_to")), "raw": raw})
    return out


def _get(url: str) -> str:
    r = requests.get(url, timeout=TIMEOUT_S, stream=True)
    r.raise_for_status()
    body = r.raw.read(MAX_BYTES + 1, decode_content=False)
    if len(body) > MAX_BYTES:
        raise ValueError(f"cache file larger than {MAX_BYTES} bytes")
    data = gzip.decompress(body)
    if data[:2] == b"\x1f\x8b":          # served with Content-Encoding: gzip on top of the .gz file
        data = gzip.decompress(data)
    return data.decode("utf-8", "replace")


def run() -> dict:
    if not enabled():
        return {"skipped": "WX_AWC_ENABLED is not 1"}
    from common import db
    from ingest import nwws_wx
    fetched_at = time.time()
    try:
        rows = parse_metars(_get(METAR_URL)) + parse_tafs(_get(TAF_URL))
        stored = nwws_wx.store(rows, now=fetched_at) if rows else 0
        db.upsert_feed(FEED, fetched_at, error=None, payload_hash=None)
        log.info("wx_awc: %d US reports read, %d new", len(rows), stored)
        return {"count": len(rows), "stored": stored}
    except Exception as e:   # noqa: BLE001 -- one failed fetch is recorded, never raised into the scheduler
        msg = f"{type(e).__name__}: {str(e)[:160]}"
        log.error("wx_awc: fetch failed (%s)", msg)
        try:
            db.upsert_feed(FEED, fetched_at, error=msg, keep_fetched_at=True)
        except Exception:   # noqa: BLE001
            pass
        return {"error": msg}
