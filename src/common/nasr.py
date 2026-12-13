"""common/nasr.py -- FAA NASR 28-day subscription reference data for NAS tripwire placement (spec v4 section 8;
cadence section 10.3; 2026-12-13, approved under the code freeze).

What it keeps (pg_schema/0104_nasr_reference.sql; ensure_tables() is the SQLite twin for tests):
  nasr_airports          NASR id, ICAO id, name, position, responsible ARTCC, approach-control provider
  nasr_tracon_airports   TRACON -> the airports whose approach-control provider it is (drawn as their convex hull)
  nasr_artcc_boundaries  ARTCC boundary rings (point sequence per altitude stratum)
  nasr_cycles            one row per loaded cycle: effective date, source URL, sha256 of the zip, counts

Cadence (operator decision 10.3: "more frequently than monthly, but definitely monthly"): a daily light read of the
subscription index page; the cycle's CSV zip is downloaded only when the current effective date differs from the
stored cycle, and a full refresh happens at least once per 28-day AIRAC cycle because every cycle has a new date.

Fail closed: a download error, a zip without the required files, a required column missing or counts below the
sanity floors raise NasrError, and nothing is written -- the previous cycle stays whole (one transaction per load).

Checked 2026-12-13 against a live cycle (26 Nov 2026): the index page's dated links ("NASR_Subscription/YYYY-MM-DD"),
the per-dataset zips (<D>_<Mon>_<YYYY>_APT_CSV.zip, _ATC_CSV.zip, _ARB_CSV.zip; there is no combined CSV zip) and the
column names (APT_BASE.csv ARPT_ID / ICAO_ID / ARPT_NAME / LAT_DECIMAL / LONG_DECIMAL / RESP_ARTCC_ID; ATC_BASE.csv
FACILITY_ID / APCH_P_PROVIDER; ARB_SEG.csv LOCATION_ID / ALTITUDE / POINT_SEQ / LAT_DECIMAL / LONG_DECIMAL). That cycle
parsed to about 19.5k airports, 233 approach providers and 51 boundaries. A future layout change fails closed with
the missing names in the error.
"""
from __future__ import annotations

import csv
import datetime as dt
import hashlib
import io
import logging
import re
import time
import zipfile
from typing import Callable

log = logging.getLogger(__name__)

INDEX_URL = "https://www.faa.gov/air_traffic/flight_info/aeronav/aero_data/NASR_Subscription/"
# FAA publishes one zip per dataset (checked 2026-12-13 against the 26 Nov 2026 cycle page): <D>_<Mon>_<YYYY>_APT_CSV.zip,
# ..._ATC_CSV.zip, ..._ARB_CSV.zip. There is no combined CSV zip. Columns were checked against the same cycle.
CSV_URL = "https://nfdc.faa.gov/webContent/28DaySub/extra/{day:02d}_{mon}_{year}_{kind}_CSV.zip"
CSV_KINDS = ("APT", "ATC", "ARB")
_DATE_LINK_RE = re.compile(r"NASR_Subscription/(\d{4}-\d{2}-\d{2})")
MIN_AIRPORTS = 1000          # a real cycle has many thousands; fewer means a truncated or wrong file
MIN_BOUNDARY_ARTCCS = 15     # the CONUS centres alone exceed this

APT_REQUIRED = ("ARPT_ID", "LAT_DECIMAL", "LONG_DECIMAL")
ATC_REQUIRED = ("FACILITY_ID", "APCH_P_PROVIDER")
ARB_REQUIRED = ("LOCATION_ID", "POINT_SEQ", "LAT_DECIMAL", "LONG_DECIMAL")


class NasrError(RuntimeError):
    """The cycle could not be loaded; the previous cycle is kept."""


# ---------------------------------------------------------------------------------------------- schema (SQLite twin)

def ensure_tables(c) -> None:
    from common import db_backend
    if db_backend.backend() == "postgres":
        return                                                     # pg_schema/0104_nasr_reference.sql
    c.execute("""CREATE TABLE IF NOT EXISTS nasr_cycles (effective_date TEXT PRIMARY KEY, source_url TEXT,
        sha256 TEXT NOT NULL, fetched_at REAL NOT NULL, airports INTEGER NOT NULL DEFAULT 0,
        tracons INTEGER NOT NULL DEFAULT 0, boundaries INTEGER NOT NULL DEFAULT 0)""")
    c.execute("""CREATE TABLE IF NOT EXISTS nasr_airports (nasr_id TEXT PRIMARY KEY, icao_id TEXT, name TEXT,
        lat REAL, lon REAL, artcc TEXT, approach_provider TEXT, cycle TEXT NOT NULL)""")
    c.execute("""CREATE TABLE IF NOT EXISTS nasr_tracon_airports (tracon TEXT NOT NULL, nasr_id TEXT NOT NULL,
        cycle TEXT NOT NULL, PRIMARY KEY (tracon, nasr_id))""")
    c.execute("""CREATE TABLE IF NOT EXISTS nasr_artcc_boundaries (artcc TEXT NOT NULL, altitude TEXT NOT NULL,
        point_seq INTEGER NOT NULL, lat REAL NOT NULL, lon REAL NOT NULL, cycle TEXT NOT NULL,
        PRIMARY KEY (artcc, altitude, point_seq))""")


# ---------------------------------------------------------------------------------------------- index

def current_cycle_from_index(html: str, today: dt.date) -> tuple[str, str]:
    """(effective_date ISO, CSV zip URL) for the cycle in force on `today`: the latest dated link not after today
    (a later date on the page is the preview of the next cycle). Raises NasrError when no dated link is found."""
    dates = sorted({d for d in _DATE_LINK_RE.findall(html or "")})
    current = [d for d in dates if dt.date.fromisoformat(d) <= today]
    if not current:
        raise NasrError("no current cycle link on the NASR subscription page (layout changed?)")
    d = dt.date.fromisoformat(current[-1])
    return d.isoformat(), CSV_URL.format(day=d.day, mon=d.strftime("%b"), year=d.year, kind="{kind}")


def fetch_cycle_zip(url_template: str, fetch_bytes: Callable[[str], bytes]) -> bytes:
    """Download the APT, ATC and ARB zips and combine their CSV members into one in-memory zip for parse_zip.
    Each source contributes only its own dataset's members. A download or zip error raises NasrError."""
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as dst:
        for kind in CSV_KINDS:
            try:
                src = zipfile.ZipFile(io.BytesIO(fetch_bytes(url_template.format(kind=kind))))
            except zipfile.BadZipFile as e:
                raise NasrError(f"{kind} zip unreadable: {e}") from e
            members = [n for n in src.namelist() if n.rsplit("/", 1)[-1].upper().startswith(kind + "_")]
            if not members:
                raise NasrError(f"{kind} zip has no {kind}_ members")
            for n in members:
                dst.writestr(n.rsplit("/", 1)[-1], src.read(n))
    return out.getvalue()


# ---------------------------------------------------------------------------------------------- parsing

def _member(z: zipfile.ZipFile, name: str) -> str | None:
    for n in z.namelist():
        if n.rsplit("/", 1)[-1].upper() == name:
            return n
    return None


def _rows(z: zipfile.ZipFile, name: str, required: tuple[str, ...], optional: bool = False) -> list[dict]:
    m = _member(z, name)
    if m is None:
        if optional:
            return []
        raise NasrError(f"{name} missing from the cycle zip")
    with z.open(m) as fh:
        rd = csv.DictReader(io.TextIOWrapper(fh, encoding="latin-1", newline=""))
        cols = {(h or "").strip().upper() for h in (rd.fieldnames or [])}
        missing = [c for c in required if c not in cols]
        if missing:
            if optional:
                log.warning("nasr: %s lacks %s; skipped", name, ",".join(missing))
                return []
            raise NasrError(f"{name} lacks required columns: {', '.join(missing)}")
        return [{(k or "").strip().upper(): (v or "").strip() for k, v in r.items()} for r in rd]


def _f(v: str) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def parse_zip(content: bytes, min_airports: int = MIN_AIRPORTS,
              min_boundary_artccs: int = MIN_BOUNDARY_ARTCCS) -> dict:
    """{'airports': [...], 'tracons': {tracon: [nasr_id]}, 'boundaries': {(artcc, altitude): [(seq, lat, lon)]}}."""
    try:
        z = zipfile.ZipFile(io.BytesIO(content))
    except zipfile.BadZipFile as e:
        raise NasrError(f"not a zip ({e})") from e
    apt = _rows(z, "APT_BASE.CSV", APT_REQUIRED)
    atc = _rows(z, "ATC_BASE.CSV", ATC_REQUIRED, optional=True)
    arb = _rows(z, "ARB_SEG.CSV", ARB_REQUIRED)
    provider = {r["FACILITY_ID"].upper(): r["APCH_P_PROVIDER"].upper() for r in atc
                if r.get("FACILITY_ID") and r.get("APCH_P_PROVIDER")}
    airports, tracons = [], {}
    for r in apt:
        nid = r["ARPT_ID"].upper()
        lat, lon = _f(r["LAT_DECIMAL"]), _f(r["LONG_DECIMAL"])
        if not nid or lat is None or lon is None:
            continue
        prov = provider.get(nid)
        airports.append({"nasr_id": nid, "icao_id": (r.get("ICAO_ID") or "").upper() or None,
                         "name": r.get("ARPT_NAME") or None, "lat": lat, "lon": lon,
                         "artcc": (r.get("RESP_ARTCC_ID") or "").upper() or None, "approach_provider": prov})
        if prov:
            tracons.setdefault(prov, []).append(nid)
    boundaries: dict[tuple[str, str], list[tuple[int, float, float]]] = {}
    for r in arb:
        lat, lon = _f(r["LAT_DECIMAL"]), _f(r["LONG_DECIMAL"])
        try:
            seq = int(float(r["POINT_SEQ"]))
        except (TypeError, ValueError):
            continue
        if lat is None or lon is None or not r["LOCATION_ID"]:
            continue
        key = (r["LOCATION_ID"].upper(), (r.get("ALTITUDE") or "ANY").upper())
        boundaries.setdefault(key, []).append((seq, lat, lon))
    if len(airports) < min_airports:
        raise NasrError(f"only {len(airports)} airports parsed (< {min_airports}); refusing the cycle")
    if len({a for a, _ in boundaries}) < min_boundary_artccs:
        raise NasrError(f"only {len({a for a, _ in boundaries})} ARTCC boundaries parsed; refusing the cycle")
    return {"airports": airports, "tracons": tracons, "boundaries": boundaries}


# ---------------------------------------------------------------------------------------------- storage

def stored_cycle(c) -> str | None:
    ensure_tables(c)
    r = c.execute("SELECT effective_date FROM nasr_cycles ORDER BY effective_date DESC LIMIT 1").fetchone()
    return (r[0] if not isinstance(r, dict) else r["effective_date"]) if r else None


def store_cycle(effective_date: str, url: str | None, sha256: str, parsed: dict, now: float | None = None) -> dict:
    """Replace the reference tables with this cycle in ONE transaction (a failure rolls back to the old cycle)."""
    from common import db
    now = time.time() if now is None else now
    with db.conn() as c:
        ensure_tables(c)
        for t in ("nasr_airports", "nasr_tracon_airports", "nasr_artcc_boundaries"):
            c.execute(f"DELETE FROM {t}")   # noqa: S608 -- fixed table names
        for a in parsed["airports"]:
            c.execute("INSERT INTO nasr_airports (nasr_id, icao_id, name, lat, lon, artcc, approach_provider, cycle) "
                      "VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (nasr_id) DO NOTHING",
                      (a["nasr_id"], a["icao_id"], a["name"], a["lat"], a["lon"], a["artcc"],
                       a["approach_provider"], effective_date))
        for tr, ids in parsed["tracons"].items():
            for nid in sorted(set(ids)):
                c.execute("INSERT INTO nasr_tracon_airports (tracon, nasr_id, cycle) VALUES (?, ?, ?) "
                          "ON CONFLICT (tracon, nasr_id) DO NOTHING", (tr, nid, effective_date))
        nb = 0
        for (artcc, alt), pts in parsed["boundaries"].items():
            for seq, lat, lon in pts:
                c.execute("INSERT INTO nasr_artcc_boundaries (artcc, altitude, point_seq, lat, lon, cycle) "
                          "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (artcc, altitude, point_seq) DO NOTHING",
                          (artcc, alt, seq, lat, lon, effective_date))
                nb += 1
        counts = {"airports": len(parsed["airports"]), "tracons": len(parsed["tracons"]),
                  "boundaries": len({a for a, _ in parsed["boundaries"]})}
        c.execute("INSERT INTO nasr_cycles (effective_date, source_url, sha256, fetched_at, airports, tracons, "
                  "boundaries) VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (effective_date) DO UPDATE SET "
                  "sha256 = excluded.sha256, fetched_at = excluded.fetched_at, airports = excluded.airports, "
                  "tracons = excluded.tracons, boundaries = excluded.boundaries",
                  (effective_date, url, sha256, now, counts["airports"], counts["tracons"], counts["boundaries"]))
    return counts


def check_and_refresh(fetch_text: Callable[[str], str], fetch_bytes: Callable[[str], bytes],
                      today: dt.date | None = None, dry_run: bool = False, **floors) -> dict:
    """The daily check. Reads the index (light); downloads and loads only when the cycle changed. Raises NasrError
    (nothing written) on any failure. dry_run reports what would happen without downloading."""
    from common import db
    today = today or dt.datetime.now(dt.timezone.utc).date()
    eff, url = current_cycle_from_index(fetch_text(INDEX_URL), today)
    with db.conn() as c:
        have = stored_cycle(c)
    if have == eff:
        return {"changed": False, "cycle": eff}
    if dry_run:
        return {"changed": None, "cycle": eff, "stored": have, "would_download": url}
    content = fetch_cycle_zip(url, fetch_bytes)
    parsed = parse_zip(content, **floors)
    counts = store_cycle(eff, url, hashlib.sha256(content).hexdigest(), parsed)
    return {"changed": True, "cycle": eff, "previous": have, **counts}


# ---------------------------------------------------------------------------------------------- reading

_REF_CACHE: dict = {"at": 0.0, "ref": None}
REF_TTL_S = 3600


def load_reference(force: bool = False) -> dict:
    """{'airports': {id: row} keyed by NASR id AND ICAO id, 'tracons': {tracon: [row]}, 'boundaries': {artcc:
    [(lat, lon)]} (the LOW ring when present, else the first stratum), 'cycle': str|None}. Cached for an hour."""
    now = time.time()
    if not force and _REF_CACHE["ref"] is not None and now - _REF_CACHE["at"] < REF_TTL_S:
        return _REF_CACHE["ref"]
    from common import db
    ref: dict = {"airports": {}, "tracons": {}, "boundaries": {}, "cycle": None}
    try:
        with db.conn() as c:
            ensure_tables(c)
            ref["cycle"] = stored_cycle(c)
            rows = [dict(r) for r in c.execute("SELECT nasr_id, icao_id, name, lat, lon, artcc, approach_provider "
                                               "FROM nasr_airports").fetchall()]
            for r in rows:
                ref["airports"][r["nasr_id"]] = r
                if r.get("icao_id"):
                    ref["airports"].setdefault(r["icao_id"], r)
            for r in c.execute("SELECT tracon, nasr_id FROM nasr_tracon_airports").fetchall():
                r = dict(r)
                a = ref["airports"].get(r["nasr_id"])
                if a:
                    ref["tracons"].setdefault(r["tracon"], []).append(a)
            strata: dict[str, dict[str, list]] = {}
            for r in c.execute("SELECT artcc, altitude, point_seq, lat, lon FROM nasr_artcc_boundaries "
                               "ORDER BY artcc, altitude, point_seq").fetchall():
                r = dict(r)
                strata.setdefault(r["artcc"], {}).setdefault(r["altitude"], []).append((r["lat"], r["lon"]))
            for artcc, by_alt in strata.items():
                ref["boundaries"][artcc] = by_alt.get("LOW") or by_alt[sorted(by_alt)[0]]
    except Exception as e:   # noqa: BLE001 -- no reference data means everything lands in `unplaced`, never a 500
        log.warning("nasr: reference data unavailable (%s)", type(e).__name__)
    _REF_CACHE.update(at=now, ref=ref)
    return ref
