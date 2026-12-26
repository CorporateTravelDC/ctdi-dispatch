"""NWWS METAR, SPECI and TAF store (operator 2026-12-26): nationwide, before any regional filter.

SYNTHETIC stations only: QQAA, QQAB and QQAC are placeholders (Q prefixes are not allocated in the US)."""
import datetime as dt

from ingest import nwws_wx as wx

NOW = dt.datetime(2026, 12, 26, 18, 30, tzinfo=dt.timezone.utc).timestamp()

METAR_COLLECTIVE = """SAUS70 QQZZ 261800
MTRQQZ
METAR QQAA 261753Z 27015G28KT 10SM FEW050 05/M03 A2990=
QQAB 261753Z 00000KT 1/2SM FG VV002 02/02 A3001=
SPECI QQAC 261812Z 18012KT 2SM -RA BR OVC008 07/06 A2985="""

TAF_COLLECTIVE = """FTUS80 QQZZ 261720
TAFQQZ
TAF QQAA 261720Z 2618/2724 27012KT P6SM SCT050
     FM270200 VRB03KT P6SM SKC=
TAF AMD QQAB 261745Z 2618/2718 00000KT 1SM BR OVC004="""


def test_kind_of_takes_metar_and_taf_only():
    assert wx.kind_of("MTRQQZ", "SAUS70") == "METAR"
    assert wx.kind_of("", "SPUS70") == "METAR"
    assert wx.kind_of("TAFQQZ", "FTUS80") == "TAF"
    assert wx.kind_of("SPSQQZ", "WWUS81") is None


def test_parse_metar_collective_every_report():
    rows = wx.parse_reports("METAR", METAR_COLLECTIVE, NOW)
    assert [(r["airport"], r["kind"], r["issued_at"]) for r in rows] == [
        ("QQAA", "METAR", "2026-12-26T17:53:00Z"),
        ("QQAB", "METAR", "2026-12-26T17:53:00Z"),
        ("QQAC", "SPECI", "2026-12-26T18:12:00Z")]
    assert rows[1]["raw"].startswith("QQAB 261753Z 00000KT 1/2SM FG")


def test_parse_taf_validity_and_amendment():
    rows = wx.parse_reports("TAF", TAF_COLLECTIVE, NOW)
    assert [(r["airport"], r["valid_from"], r["valid_to"]) for r in rows] == [
        ("QQAA", "2026-12-26T18:00:00Z", "2026-12-28T00:00:00Z"),
        ("QQAB", "2026-12-26T18:00:00Z", "2026-12-27T18:00:00Z")]
    assert "FM270200" in rows[0]["raw"]


def test_day_from_last_month():
    early = dt.datetime(2027, 1, 1, 0, 10, tzinfo=dt.timezone.utc).timestamp()
    rows = wx.parse_reports("METAR", "METAR QQAA 312353Z 27010KT 10SM CLR M02/M10 A3010=", early)
    assert rows[0]["issued_at"] == "2026-12-31T23:53:00Z"


def test_handle_stores_once(monkeypatch):
    from common import db                       # conftest gives each test its own SQLite file
    counted = []
    from common import feed_retention
    monkeypatch.setattr(feed_retention, "count", lambda feed, apt, n=1, now=None: counted.append((feed, apt)))
    assert wx.handle("METAR", METAR_COLLECTIVE, NOW) == 3
    assert wx.handle("METAR", METAR_COLLECTIVE, NOW) == 0          # re-delivered: insert-once
    with db.conn() as c:
        n = c.execute("SELECT COUNT(*) FROM wx_reports").fetchone()[0]
    assert n == 3 and ("nwws_wx", "QQAC") in counted


def test_handle_never_raises_on_garbage():
    assert wx.handle("METAR", "no reports here", NOW) == 0
