"""poller.fetchers.wx_awc and the NWWS store fixes (2026-12-26): the second weather source for wx_reports.

SYNTHETIC stations only: QQAA and QQAB are placeholders (Q prefixes are not allocated in the US); the tests add
"QQ" to the accepted prefixes, and a station outside them shows the filter. No test reaches the network."""
from __future__ import annotations

import datetime as dt
import threading

import pytest

from ingest import census
from ingest import nwws_wx as wx
from poller.fetchers import wx_awc as awc

NOW = dt.datetime(2026, 12, 26, 23, 10, tzinfo=dt.timezone.utc).timestamp()

CSV = """raw_text,station_id,observation_time,latitude,longitude
"QQAA 262252Z 18007KT 10SM FEW150 06/M01 A3035",QQAA,2026-12-26T22:52:00.000Z,1.0,2.0
"SPECI QQAB 262307Z 24012G21KT 2SM -SN OVC008 00/M02 A2986",QQAB,2026-12-26T23:07:00.000Z,1.0,2.0
"ZZZZ 262300Z 00000KT 9999 NSC 10/05 Q1020",ZZZZ,2026-12-26T23:00:00.000Z,1.0,2.0
"QQAA bad",QQAA,not-a-time,1.0,2.0
"""

XML = """<?xml version="1.0" encoding="UTF-8"?><response><data num_results="2">
<TAF><raw_text><![CDATA[TAF AMD QQAA 262300Z 2623/2724 20011KT P6SM FEW150 FM270300 20004KT P6SM BKN150]]></raw_text>
<station_id>QQAA</station_id><issue_time>2026-12-26T23:00:00.000Z</issue_time>
<valid_time_from>2026-12-26T23:00:00.000Z</valid_time_from><valid_time_to>2026-12-28T00:00:00.000Z</valid_time_to></TAF>
<TAF><raw_text><![CDATA[TAF ZZZZ 262300Z 2700/2724 13008KT 9999 SCT030]]></raw_text><station_id>ZZZZ</station_id>
<issue_time>2026-12-26T23:00:00.000Z</issue_time></TAF>
</data></response>"""


@pytest.fixture(autouse=True)
def _qq(monkeypatch):
    from common import db
    db.init_db()                                          # feed_state, in the per-test SQLite file
    monkeypatch.setattr(awc, "US_PREFIXES", awc.US_PREFIXES + ("QQ",))


def test_metars_us_only_leaders_dropped_speci_kept():
    rows = awc.parse_metars(CSV)
    assert [(r["airport"], r["kind"], r["issued_at"]) for r in rows] == [
        ("QQAA", "METAR", "2026-12-26T22:52:00Z"), ("QQAB", "SPECI", "2026-12-26T23:07:00Z")]
    assert rows[1]["raw"].startswith("QQAB 262307Z")


def test_tafs_us_only_with_validity():
    (r,) = awc.parse_tafs(XML)
    assert (r["airport"], r["kind"], r["issued_at"], r["valid_from"], r["valid_to"]) == (
        "QQAA", "TAF", "2026-12-26T23:00:00Z", "2026-12-26T23:00:00Z", "2026-12-28T00:00:00Z")
    assert r["raw"].startswith("QQAA 262300Z 2623/2724")


def test_off_by_default_and_no_request(monkeypatch):
    monkeypatch.delenv("WX_AWC_ENABLED", raising=False)
    monkeypatch.setattr(awc.requests, "get", lambda *a, **k: pytest.fail("no request when off"))
    assert "skipped" in awc.run()


def test_on_stores_both_files_once(monkeypatch):
    monkeypatch.setenv("WX_AWC_ENABLED", "1")
    monkeypatch.setattr(awc, "_get", lambda url: CSV if url == awc.METAR_URL else XML)
    first = awc.run()
    again = awc.run()
    assert (first["count"], first["stored"]) == (3, 3)
    assert again["stored"] == 0                          # insert-once, same key as NWWS
    from common import db
    with db.conn() as c:
        state = dict(c.execute("SELECT feed_name, error FROM feed_state WHERE feed_name = 'wx_awc'").fetchone())
    assert state == {"feed_name": "wx_awc", "error": None}


def test_a_failed_fetch_is_recorded_not_raised(monkeypatch):
    monkeypatch.setenv("WX_AWC_ENABLED", "1")

    def boom(url):
        raise OSError("network down")
    monkeypatch.setattr(awc, "_get", boom)
    assert "network down" in awc.run()["error"]


def test_the_same_report_from_nwws_and_the_cache_is_one_row(monkeypatch):
    monkeypatch.setenv("WX_AWC_ENABLED", "1")
    monkeypatch.setattr(awc, "_get", lambda url: CSV if url == awc.METAR_URL else XML)
    awc.run()
    assert wx.handle("METAR", "SAUS70 QQZZ 262300\nMTRQQZ\nMETAR QQAA 262252Z 18007KT 10SM FEW150 06/M01 A3035=",
                     now=NOW) == 0


def test_nwws_framing_characters_never_join_two_reports():
    body = "\x01\n\nQQAA 262252Z 18007KT 10SM 06/M01 A3035\x03\x01\nQQAA 262250Z AUTO 18006KT 10SM 06/M02 A3035\x03"
    rows = wx.parse_reports("METAR", body, now=NOW)
    assert [r["issued_at"] for r in rows] == ["2026-12-26T22:52:00Z", "2026-12-26T22:50:00Z"]
    assert all("\x03" not in r["raw"] and "\x01" not in r["raw"] for r in rows)


def test_census_flush_thread_starts_once(monkeypatch):
    started = []

    def fake_start():
        started.append(1)
        th = threading.Thread(target=threading.Event().wait, daemon=True)
        th.start()
        return th
    monkeypatch.setattr(census, "_flush_thread", None)
    monkeypatch.setattr(census, "start_flush_thread", fake_start)
    a, b = census.ensure_flush_thread(), census.ensure_flush_thread()
    assert a is b and started == [1]
