"""2026-12-26: the 40-day backtest printed 27 days before the live advisory archive as quiet days (0 plans), and it
could not reach the 13 November anomaly day. archive-fill loads those days from the public advisory database;
backtest marks a day with no stored advisory as "no data" and takes --start.
Synthetic places only: QA7/QA8 placeholder airports, QZZ a placeholder centre. No network: pages are injected."""
from __future__ import annotations

import datetime as dt

from common import db
from common import nas_archive as na
from common import nas_infra

DAY = "2026-11-20"


def _reset():
    db.init_db_all() if hasattr(db, "init_db_all") else db.init_db()
    with db.conn() as c:
        nas_infra._ensure(c)
        c.execute("DELETE FROM nas_advisories")


def _row(n, element, title, hhmm):
    return (f'<tr> <td> <a href="/adv/adv_otherdis?adv_date=11202026&advn={n}">{n}</a> </td> <td>{element}</td> '
            f'<td>11/20/26</td> <td>{title}</td> <td>11/20/26 {hhmm}</td> </tr>')


LISTING = "<table>" + "".join([
    _row(30, "DCC", "OPERATIONS PLAN", "14:30"),
    _row(31, "QA7/QZZ", "CDM GROUND STOP", "15:10"),
    _row(32, "DCC", "VOLCANIC ACTIVITY BULLETIN - TEST", "15:20"),
    _row(33, "DCC", "NATIONWIDE GROUND STOP", "16:00"),
]) + "</table>"


def _page(text):
    return f"<html><body><PRE>{text}</PRE></body></html>"


def _fake_get(fetched):
    def get(url, dest):
        fetched.append(url)
        if "adv_list" in url:
            return LISTING
        n = int(url.rsplit("advn=", 1)[1])
        return _page(f"ATCSCC ADVZY {n:03d} DCC 11/20/2026 TEST BODY {n}")
    return get


def test_list_rows_reads_number_element_title_and_send_time():
    rows = na.list_rows(LISTING)
    assert [r["number"] for r in rows] == ["030", "031", "032", "033"]
    assert rows[1]["facilities"] == "QA7/QZZ" and rows[1]["title"] == "CDM GROUND STOP"
    assert rows[0]["sent_at"] == dt.datetime(2026, 11, 20, 14, 30, tzinfo=dt.timezone.utc).timestamp()


def test_only_plans_programs_and_national_advisories_are_fetched(tmp_path):
    _reset()
    fetched = []
    out = na.archive_fill(DAY, DAY, tmp_path, get=_fake_get(fetched))
    assert out[0]["listed"] == 4 and out[0]["wanted"] == 3 and out[0]["stored"] == 3
    assert not any("advn=32" in u for u in fetched)              # the bulletin is never fetched
    with db.conn() as c:
        got = {r["advisory_number"]: dict(r) for r in c.execute(
            "SELECT advisory_number, facilities, title, received_at FROM nas_advisories").fetchall()}
    assert set(got) == {"030", "031", "033"} and got["031"]["facilities"] == "QA7/QZZ"
    t0, t1 = na._day_bounds(DAY)
    assert all(t0 <= r["received_at"] < t1 for r in got.values())


def test_a_rerun_and_an_already_stored_number_are_skipped(tmp_path):
    _reset()
    t0, _ = na._day_bounds(DAY)
    assert nas_infra.store_advisory("031", "QA7", "CDM GROUND STOP (LIVE TITLE)", "live body", t0 + 3600)
    na.archive_fill(DAY, DAY, tmp_path, get=_fake_get([]))
    out = na.archive_fill(DAY, DAY, tmp_path, get=_fake_get([]))
    assert out[0]["stored"] == 0 and out[0]["present"] == 3
    with db.conn() as c:
        n = c.execute("SELECT COUNT(*) AS n FROM nas_advisories WHERE advisory_number = '031'").fetchone()
    assert dict(n)["n"] == 1                                       # no second copy of a live advisory


def test_a_failed_list_fetch_is_reported_not_raised(tmp_path):
    _reset()
    def get(url, dest):
        raise OSError("synthetic")
    out = na.archive_fill(DAY, DAY, tmp_path, get=get)
    assert out[0]["error"].startswith("list fetch failed")


def test_polite_get_reads_a_saved_page_without_a_request(tmp_path):
    dest = tmp_path / DAY / "adv_list.html"
    dest.parent.mkdir(parents=True)
    dest.write_bytes(LISTING.encode())
    def opener(*a, **k):
        raise AssertionError("no request for a saved page")
    assert na._polite_get("https://example.invalid/x", dest, 0, opener=opener) == LISTING


def test_backtest_marks_no_data_days_and_takes_a_start_day(capsys):
    _reset()
    t0, _ = na._day_bounds("2026-11-22")
    assert nas_infra.store_advisory("010", "DCC", "CDM GROUND STOP", "body", t0 + 3600)
    today = na._day_bounds("2026-11-23")[0] + 3600
    rows = na.backtest(today=today, start_day="2026-11-20")
    assert [r["day"] for r in rows] == ["2026-11-20", "2026-11-21", "2026-11-22", "2026-11-23"]
    assert [r["advisories"] for r in rows] == [0, 0, 1, 0]
