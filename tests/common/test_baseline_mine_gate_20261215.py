"""Baseline miner fixes from the five-table backtest (operator 2026-12-15).

- NOTAMs: `notams` counts the hour a NOTAM first reached us (inserted_at); `notams_effective` the hour it takes effect.
  The first run read columns the table does not have and fell back to the effective start (2014 to 2027).
- Carriers: a two-letter airline code with a flight number is a carrier (ACARS stores flights that way); a US
  registration (N + a digit) never is.
- Own outages: a national hour below 10% of its usual value is our feed down; its low anomalies are dropped, and a high
  hour up to two hours after it is tagged as a possible backlog.
- Cross-links: both sides |z| >= 6, the same place or both national.
SYNTHETIC values only: placeholder airports ZZA/ZZB, the QQQ callsign family, an N0 registration."""
from __future__ import annotations

from collections import Counter

from common import baseline_mine as bm

H = 1_795_060_800.0
WEEK = 7 * 86400


def test_notams_split_received_and_effective():
    r = {"inserted_at": str(H + 120), "effective_start": str(H + 30 * 86400), "facility": "KZZA"}
    out = bm._notams(r)
    assert ("notams", "all", "ALL", H + 120) in out and ("notams", "airport", "ZZA", H + 120) in out
    assert ("notams_effective", "all", "ALL", H + 30 * 86400) in out
    assert bm.PROFILES["notams"][0] == ("inserted_at", "effective_start", "facility")


def test_two_letter_carriers_and_registrations():
    assert bm._carrier("QQQ123") == "QQQ"
    assert bm._carrier("QQ0482") == "QQ" and bm._carrier("Q90482") == "Q9" and bm._carrier("9Q123") == "9Q"
    assert bm._carrier("N0123") == "other"          # a US registration, never a carrier
    assert bm._carrier("") == "other" and bm._carrier("HELLO") == "other"


def _series(table, values):
    return [{"source_table": table, "metric": "m", "dim": "ALL", "hour_utc": h, "value": v} for h, v in values]


def test_own_outage_hours_and_the_gate():
    # the same hour of the week, five weeks: usual 100, one week near zero (our feed down)
    vals = [(H + k * WEEK, 100) for k in range(5)]
    vals[2] = (H + 2 * WEEK, 3)
    out = bm.own_outage_hours(_series("acars_messages", vals))
    assert out["acars_messages"] == {int(H + 2 * WEEK)}
    rows = [
        {"source_table": "acars_messages", "metric": "m", "dim": "ALL", "hour_utc": H + 2 * WEEK, "score": -20.0},
        {"source_table": "acars_messages", "metric": "m", "dim": "ALL", "hour_utc": H + 2 * WEEK + 3600, "score": 15.0},
        {"source_table": "acars_messages", "metric": "m", "dim": "ALL", "hour_utc": H + 4 * WEEK, "score": 15.0},
        {"source_table": "notams", "metric": "m", "dim": "ALL", "hour_utc": H + 2 * WEEK, "score": -20.0},
    ]
    g = bm.gate_anomalies(rows, out)
    assert len(g) == 3                                                 # the low hour in our own outage is gone
    assert [a["after_own_outage"] for a in g] == [True, False, False]  # the hour after it is tagged, not dropped
    assert g[2]["source_table"] == "notams"                            # another table's low hour stays


def test_thin_series_never_marks_an_outage():
    assert not bm.own_outage_hours(_series("t", [(H, 5), (H + WEEK, 0), (H + 2 * WEEK, 5)]))


def test_cross_links_need_strength_and_the_same_place():
    def a(t, dim, h, z):
        return {"source_table": t, "metric": "m", "dim": dim, "hour_utc": h, "score": z}
    rows = [a("t1", "ALL", H, 9.0), a("t2", "ALL", H + 1800, -8.0),      # both national, strong: a link
            a("t3", "ZZA", H, 9.0), a("t4", "ALL", H + 600, 9.0),        # place with national: no longer a link
            a("t5", "ZZB", H, 5.0), a("t6", "ZZB", H + 60, 9.0)]         # same place, one side weak: no link
    links = bm.cross_links(rows)
    got = {frozenset((l["a"].split(".")[0], l["b"].split(".")[0])) for l in links}
    assert got == {frozenset(p) for p in (("t1", "t2"), ("t1", "t4"), ("t2", "t4"))}


def test_reset_removes_one_table_only():
    meta = {"rows": 1, "census_null_rate": {}, "span": [H, H]}
    bm.store("notams", "arch-x", Counter({("notams", "all", "ALL", H): 4}), meta, [])
    bm.store("acars_messages", "arch-x", Counter({("acars", "all", "ALL", H): 4}), meta, [])
    assert bm.reset("notams") >= 2
    assert "acars_messages from arch-x" in bm.report() and "notams from arch-x" not in bm.report()
