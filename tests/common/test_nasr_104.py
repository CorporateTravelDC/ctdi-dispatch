"""NASR reference data (spec v4 section 8, cadence 10.3; 2026-12-13): the index read picks the cycle in force, an
unchanged cycle downloads nothing, a changed one loads in one transaction, and any parse failure keeps the previous
cycle. Every id, name and position here is made up."""
from __future__ import annotations

import datetime as dt
import io
import zipfile

import pytest

from common import nasr

FLOORS = {"min_airports": 1, "min_boundary_artccs": 1}


def _init():
    from common import db
    db.init_db_all() if hasattr(db, "init_db_all") else db.init_db()
    with db.conn() as c:
        nasr.ensure_tables(c)
        for t in ("nasr_cycles", "nasr_airports", "nasr_tracon_airports", "nasr_artcc_boundaries"):
            c.execute(f"DELETE FROM {t}")
    nasr._REF_CACHE.update(at=0.0, ref=None)


def _zip(apt_cols=("ARPT_ID", "ICAO_ID", "ARPT_NAME", "LAT_DECIMAL", "LONG_DECIMAL", "RESP_ARTCC_ID"), extra_apt=()):
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        rows = [",".join(apt_cols),
                *[",".join(r) for r in (("Q9A", "KQ9A", "SYNTHETIC ONE", "10.0", "-70.0", "ZQ9"),
                                        ("Q9B", "KQ9B", "SYNTHETIC TWO", "10.5", "-70.5", "ZQ9"),
                                        *extra_apt)]]
        z.writestr("CSV/APT_BASE.csv", "\n".join(rows) + "\n")
        z.writestr("CSV/ATC_BASE.csv", "FACILITY_ID,FACILITY_TYPE,APCH_P_PROVIDER\nQ9A,ATCT,Q9T\nQ9B,ATCT,Q9T\n")
        z.writestr("CSV/ARB_SEG.csv", "LOCATION_ID,ALTITUDE,POINT_SEQ,LAT_DECIMAL,LONG_DECIMAL\n"
                   "ZQ9,LOW,1,9.0,-72.0\nZQ9,LOW,2,12.0,-72.0\nZQ9,LOW,3,12.0,-68.0\nZQ9,HIGH,1,8.0,-73.0\n")
    return b.getvalue()


INDEX = ('<a href="/air_traffic/flight_info/aeronav/aero_data/NASR_Subscription/2026-01-22">Current</a>'
         '<a href="/air_traffic/flight_info/aeronav/aero_data/NASR_Subscription/2026-02-19">Preview</a>')


def test_index_picks_the_cycle_in_force_not_the_preview():
    eff, url = nasr.current_cycle_from_index(INDEX, dt.date(2026, 2, 1))
    assert eff == "2026-01-22" and url.endswith("/22_Jan_2026_{kind}_CSV.zip")
    assert nasr.current_cycle_from_index(INDEX, dt.date(2026, 2, 19))[0] == "2026-02-19"
    with pytest.raises(nasr.NasrError):
        nasr.current_cycle_from_index("<html>moved</html>", dt.date(2026, 2, 1))


def test_parse_maps_airports_tracons_and_boundaries():
    p = nasr.parse_zip(_zip(), **FLOORS)
    assert {a["nasr_id"] for a in p["airports"]} == {"Q9A", "Q9B"}
    assert sorted(p["tracons"]["Q9T"]) == ["Q9A", "Q9B"]
    assert len(p["boundaries"][("ZQ9", "LOW")]) == 3


@pytest.mark.parametrize("bad", ["missing_column", "not_a_zip", "below_floor"])
def test_parse_failure_raises(bad):
    if bad == "missing_column":
        with pytest.raises(nasr.NasrError, match="LAT_DECIMAL"):
            nasr.parse_zip(_zip(apt_cols=("ARPT_ID", "ICAO_ID", "ARPT_NAME", "LATITUDE", "LONG_DECIMAL",
                                          "RESP_ARTCC_ID")), **FLOORS)
    elif bad == "not_a_zip":
        with pytest.raises(nasr.NasrError):
            nasr.parse_zip(b"not a zip", **FLOORS)
    else:
        with pytest.raises(nasr.NasrError, match="refusing"):
            nasr.parse_zip(_zip())                                   # real floors: two airports are not a cycle


def test_unchanged_cycle_downloads_nothing_changed_refreshes_parse_error_keeps_previous():
    _init()
    calls = {"zip": 0}

    def text(url):
        return INDEX

    def good(url):
        calls["zip"] += 1
        return _zip()
    today = dt.date(2026, 2, 1)
    r = nasr.check_and_refresh(text, good, today=today, **FLOORS)
    assert r["changed"] is True and r["airports"] == 2 and calls["zip"] == 3
    r = nasr.check_and_refresh(text, good, today=today, **FLOORS)
    assert r == {"changed": False, "cycle": "2026-01-22"} and calls["zip"] == 3     # unchanged: no download
    with pytest.raises(nasr.NasrError):
        nasr.check_and_refresh(text, lambda url: b"broken", today=dt.date(2026, 2, 20), **FLOORS)
    ref = nasr.load_reference(force=True)
    assert ref["cycle"] == "2026-01-22" and "Q9A" in ref["airports"] and "KQ9A" in ref["airports"]
    assert [a["nasr_id"] for a in ref["tracons"]["Q9T"]] and len(ref["boundaries"]["ZQ9"]) == 3   # LOW ring


def test_dry_run_reports_without_downloading():
    _init()
    r = nasr.check_and_refresh(lambda u: INDEX, lambda u: (_ for _ in ()).throw(AssertionError("downloaded")),
                               today=dt.date(2026, 2, 1), dry_run=True)
    assert r["changed"] is None and r["would_download"].endswith("_{kind}_CSV.zip")


def test_cycle_zip_combines_the_three_per_dataset_downloads():
    # FAA serves APT, ATC and ARB as separate zips; each contributes only its own members.
    asked = []
    def fetch(url):
        asked.append(url.rsplit("/", 1)[-1])
        return _zip()
    combined = nasr.fetch_cycle_zip("https://example.invalid/22_Jan_2026_{kind}_CSV.zip", fetch)
    import zipfile as _z, io as _io
    names = sorted(_z.ZipFile(_io.BytesIO(combined)).namelist())
    assert asked == ["22_Jan_2026_APT_CSV.zip", "22_Jan_2026_ATC_CSV.zip", "22_Jan_2026_ARB_CSV.zip"]
    assert names == ["APT_BASE.csv", "ARB_SEG.csv", "ATC_BASE.csv"]
