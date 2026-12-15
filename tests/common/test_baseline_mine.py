"""Baselines mined one table at a time from an archive dump (operator 2026-12-14). SYNTHETIC rows only: QQQ/UAL9999
callsigns from docs/SYNTHETIC_FIXTURES.md, ZZA/ZZB placeholder airports; the stream mimics pg_restore -a -f - output."""
from collections import Counter

from common import baseline_mine as bm

H = 1_795_060_800.0          # an hour boundary
COLS = "flight_id, airline, flight_num, origin, destination, departure_time, arrival_time, first_seen_at, updated_at"


def stream(rows):
    out = ["--", "-- PostgreSQL database dump", "SET statement_timeout = 0;", "",
           "COPY public.other_table (a) FROM stdin;", "x", "\\.",
           f"COPY public.flight_events ({COLS}) FROM stdin;"]
    for r in rows:
        out.append("\t".join("\\N" if v is None else str(v) for v in r))
    out += ["\\.", ""]
    return [l + "\n" for l in out]


def test_reads_only_the_named_table_and_columns():
    rows = list(bm.read_copy(stream([("g1", "QQQ", "123", "KZZA", "KZZB", H + 60, None, H, H)]), "flight_events"))
    assert rows == [{"airline": "QQQ", "flight_num": "123", "origin": "KZZA", "destination": "KZZB",
                     "departure_time": str(H + 60), "arrival_time": None, "first_seen_at": str(H), "updated_at": str(H)}]


def test_aggregate_counts_hours_places_and_carriers_without_identifiers():
    rows = bm.read_copy(stream([("g1", "QQQ", "123", "KZZA", "KZZB", H + 60, H + 7200, H, H),
                                ("g2", "N0", "00TS", "KZZA", None, None, None, H + 10, H + 10)]), "flight_events")
    counts, meta = bm.aggregate(rows, "flight_events")
    assert counts[("departures", "airport", "ZZA", H)] == 1
    assert counts[("arrivals", "airport", "ZZB", H + 7200)] == 1
    assert counts[("flights_first_seen", "carrier", "QQQ", H)] == 1
    assert counts[("flights_first_seen", "carrier", "other", H)] == 1       # not airline-style: folded
    assert meta["rows"] == 2 and meta["census_null_rate"]["arrival_time"] == 0.5
    assert not any("123" in str(k) or "g1" in str(k) for k in counts)


def test_top_dims_folds_the_tail():
    c = Counter({("m", "airport", f"A{i:02d}", H): 100 - i for i in range(5)})
    out = bm.top_dims(c, top=2)
    assert out[("m", "airport", "other", H)] == 98 + 97 + 96             # the three quietest folded
    assert {k[2] for k in out} == {"A00", "A01", "other"}


def test_anomaly_hour_found_and_missing_hours_count_as_zero():
    c = Counter()
    for w in range(6):                              # six weeks, the same hour each week
        c[("departures", "all", "ALL", H + w * 7 * 86400)] = 100
    c[("departures", "all", "ALL", H + 6 * 7 * 86400)] = 5       # the collapse
    found = bm.anomalies(c)
    assert any(a[3] == H + 6 * 7 * 86400 and a[6] < 0 for a in found)


def test_store_report_and_cross_links():
    counts = Counter({("departures", "all", "ALL", H): 10})
    meta = {"rows": 1, "census_null_rate": {}, "span": [H, H]}
    bm.store("flight_events", "arch-1", counts, meta, [("departures", "all", "ALL", H, 5, 100.0, -9.0)])
    bm.store("nas_programs", "arch-1", Counter({("program_gs", "airport", "ZZA", H): 3}), meta,
             [("program_gs", "all", "ALL", H + 1800, 9, 0.0, 9.0)])   # 12-15: links need the same place or both ALL
    text = bm.report()
    assert "flight_events from arch-1" in text and "Cross-links between tables (1;" in text
