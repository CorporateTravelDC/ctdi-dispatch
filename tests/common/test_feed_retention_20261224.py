"""Parse, log, then discard, with must-send before discard (operator 2026-12-24): common.feed_retention, the backup
confirmation (scripts/backup/feed_spool_confirm.py), proton_sync's must-send list, the tier file builder
(scripts/airport-priority-build.py) and the tier-aware gates in input_gate, ops_brief and db. Placeholders only
(docs/SYNTHETIC_FIXTURES.md): QAA stands in for the tier-1 (DC metro) airport, QBB is learned, QCC is top_into_dc,
QDD is national; QQQ1nn are callsigns. Every value is made up."""
from __future__ import annotations

import calendar
import gzip
import importlib.util
import json
import time
from pathlib import Path

import pytest

from common import airport_priority as ap
from common import db
from common import feed_retention as fr

REPO = Path(__file__).resolve().parents[2]
NOW = calendar.timegm((2026, 12, 24, 12, 0, 0))
OLD = "2026-12-22T05:10:00Z"          # older than the 24 h window at NOW
NEW = "2026-12-24T11:10:00Z"          # inside it


def _load(rel: str, name: str):
    spec = importlib.util.spec_from_file_location(name, REPO / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(autouse=True)
def tier_one(monkeypatch):
    """QAA is the tier-1 airport in every set that names the DC airports."""
    from common import gate_assignments as ga
    monkeypatch.setattr(ap, "DC_METRO", frozenset({"QAA"}))
    monkeypatch.setattr(ga, "DC_AIRPORTS", frozenset({"QAA"}))
    monkeypatch.setattr(db, "_DC_AREA_AIRPORTS", ("KQAA", "QAA"))
    monkeypatch.setattr(db, "_SMES_AIRPORTS", frozenset({"KQAA"}))
    monkeypatch.setattr(db, "SURFACE_EVENT_LOG_AIRPORTS", frozenset({"KQAA"}))
    monkeypatch.setattr(ap, "watched", lambda now=None: (frozenset(), frozenset()))


def tiers(tmp_path, monkeypatch, learned=(), top=()):
    p = tmp_path / "tiers.json"
    p.write_text(json.dumps({"stamp": {"generated": "2026-12-24T00:00:00Z", "source": "test",
                                       "sha256": ap.stamp(learned, top)},
                             "learned": list(learned), "top_into_dc": list(top)}))
    monkeypatch.setenv("AIRPORT_PRIORITY_FILE", str(p))
    monkeypatch.setattr(ap, "watched", lambda now=None: (frozenset(), frozenset()))


@pytest.fixture
def raw(monkeypatch, tmp_path):
    """One raw test feed on its own SQLite table, with rows for national, tier-1, top and watched cases."""
    spec = fr.RawFeed("t_raw", "received_at", ("id",), "callsign", "destination_airport", "TST_RAW_WINDOW_HOURS")
    monkeypatch.setattr(fr, "RAW_FEEDS", {"tst": spec})
    monkeypatch.setattr(fr, "load_bar", lambda: 30.0)
    monkeypatch.setattr(fr, "kept_callsigns", lambda: frozenset({"QQQ190"}))
    monkeypatch.setattr(fr, "PURGE_PAUSE_S", 0)
    tiers(tmp_path, monkeypatch, top=["QCC"])
    with db.conn() as c:
        c.execute("CREATE TABLE IF NOT EXISTS t_raw (id INTEGER PRIMARY KEY, airport TEXT NOT NULL, callsign TEXT, "
                  "destination_airport TEXT, body TEXT, received_at TEXT NOT NULL)")
        rows = [(1, "KQDD", "QQQ101", "KQBB", "a", OLD), (2, "KQDD", "QQQ102", None, "b", OLD),
                (3, "KQAA", "QQQ103", None, "c", OLD), (4, "KQCC", "QQQ104", None, "d", OLD),
                (5, "KQDD", "QQQ190", None, "e", OLD), (6, "KQDD", "QQQ105", "KQAA", "f", OLD),
                (7, "KQDD", "QQQ106", None, "g", NEW)]
        for r in rows:
            c.execute("INSERT INTO t_raw VALUES (?, ?, ?, ?, ?, ?)", r)
    return spec


def ids() -> list[int]:
    with db.conn() as c:
        return sorted(dict(r)["id"] for r in c.execute("SELECT id FROM t_raw").fetchall())


def refs() -> list[dict]:
    with db.conn() as c:
        return [dict(r) for r in c.execute(f"SELECT * FROM {fr.REFS_TABLE} ORDER BY id").fetchall()]


def low(*_a):
    return (1.0, 1.0, 1.0)


def confirm(rel: str, sha: str) -> None:
    (fr.SPOOL_DIR / fr.CONFIRM_NAME).write_text(json.dumps({"files": {rel: {
        "sha256": sha, "borg_archive": "ctdi-20261224T030000Z", "proton_upload": "seq:9 hash:q"}}}))


def test_spool_writes_national_rows_and_deletes_nothing(raw):
    out = fr.spool("tst", now=NOW, loadavg=low)
    assert out["hours"] == 1 and out["rows"] == 2 and out["stopped"] is None
    assert ids() == [1, 2, 3, 4, 5, 6, 7]                          # nothing deleted before confirmation
    f = fr.spool_path("tst", "20261222T05Z")
    lines = [json.loads(l) for l in gzip.open(f, "rt")]
    assert lines[0]["_spool"]["rows"] == 2 and sorted(l["id"] for l in lines[1:]) == [1, 2]
    r = refs()
    assert len(r) == 1 and r[0]["airport"] == "KQDD" and r[0]["row_count"] == 2 and r[0]["status"] == "spooled"
    assert r[0]["key_first"] == "1" and r[0]["key_last"] == "2" and len(r[0]["sha256"]) == 64
    assert fr.spool("tst", now=NOW, loadavg=low)["hours"] == 0      # an hour is spooled once


def test_release_holds_without_confirmation_and_on_a_hash_mismatch(raw):
    fr.spool("tst", now=NOW, loadavg=low)
    assert fr.release("tst", now=NOW, loadavg=low)["held"] == 1 and ids() == [1, 2, 3, 4, 5, 6, 7]
    confirm("tst/tst-20261222T05Z.jsonl.gz", "0" * 64)
    assert fr.release("tst", now=NOW, loadavg=low)["held"] == 1 and ids() == [1, 2, 3, 4, 5, 6, 7]


def test_release_deletes_only_after_both_confirmations_and_keeps_tiers_and_watches(raw):
    fr.spool("tst", now=NOW, loadavg=low)
    f = fr.spool_path("tst", "20261222T05Z")
    (fr.SPOOL_DIR / fr.CONFIRM_NAME).write_text(json.dumps({"files": {"tst/tst-20261222T05Z.jsonl.gz": {
        "sha256": fr._sha256_file(f), "borg_archive": "ctdi-20261224T030000Z"}}}))     # Borg only
    assert fr.release("tst", now=NOW, loadavg=low)["held"] == 1 and len(ids()) == 7
    confirm("tst/tst-20261222T05Z.jsonl.gz", fr._sha256_file(f))
    out = fr.release("tst", now=NOW, loadavg=low)
    assert out["files"] == 1 and out["deleted"] == 2 and not f.exists()
    assert ids() == [3, 4, 5, 6, 7]       # tier 1, top_into_dc, watched callsign, tier-1 destination, in window
    r = refs()[0]
    assert r["status"] == "released" and r["borg_archive"] == "ctdi-20261224T030000Z" and r["proton_upload"]


def test_release_stops_on_load_and_spool_stops_on_load_and_disk(raw, monkeypatch):
    high = lambda *_a: (99.0, 1.0, 1.0)   # noqa: E731
    assert fr.spool("tst", now=NOW, loadavg=high)["stopped"] == "load" and not refs()
    monkeypatch.setattr(fr, "free_gb", lambda path=None: 0.1)
    assert fr.spool("tst", now=NOW, loadavg=low)["stopped"] == "disk"
    monkeypatch.setattr(fr, "free_gb", lambda path=None: 100.0)
    fr.spool("tst", now=NOW, loadavg=low)
    f = fr.spool_path("tst", "20261222T05Z")
    confirm("tst/tst-20261222T05Z.jsonl.gz", fr._sha256_file(f))
    assert fr.release("tst", now=NOW, loadavg=high)["stopped"] == "load" and len(ids()) == 7


def test_hold_alert_fires_at_the_limit_once(raw, monkeypatch):
    monkeypatch.setattr(fr, "free_gb", lambda path=None: 100.0)
    fr.spool("tst", now=NOW, loadavg=low)
    sent = []
    send = lambda topic, msg, **k: sent.append((topic, k["title"])) or True   # noqa: E731
    monkeypatch.setattr(fr, "_HOLD_DEDUP", None)
    monkeypatch.setattr("common.push_dedup.PushDedup.should_push", lambda self, k, c, hot=False: not sent)
    monkeypatch.setattr("common.push_dedup.PushDedup.record", lambda self, k, c: None)
    assert fr.hold_alerts(now=time.time(), send=send) == [] and sent == []
    monkeypatch.setattr(fr, "SPOOL_MAX_MB", 0.0)
    assert fr.hold_alerts(now=time.time(), send=send) and sent == [("ops-health", "Feed spool held")]
    fr.hold_alerts(now=time.time(), send=send)
    assert len(sent) == 1


def test_window_knob_and_minute_counts(monkeypatch):
    monkeypatch.setenv("ASDEX_RAW_WINDOW_HOURS", "6")
    assert fr.window_hours("asdex") == 6.0
    monkeypatch.setenv("ASDEX_RAW_WINDOW_HOURS", "bad")
    assert fr.window_hours("asdex") == 24.0
    fr._COUNTS.clear()
    fr.count("asdex", "KQDD", 3, now=NOW)
    fr.count("asdex", "KQDD", 2, now=NOW + 1)
    fr.flush(now=NOW + 2)
    with db.conn() as c:
        r = dict(c.execute(f"SELECT * FROM {fr.FEED_COUNTS_TABLE}").fetchone())
    assert (r["airport"], r["minute"], r["messages"], r["records"]) == ("KQDD", "2026-12-24T12:00:00Z", 2, 5)


# -- the backup confirmation ---------------------------------------------------------------------------------------
@pytest.fixture
def confirm_mod():
    return _load("scripts/backup/feed_spool_confirm.py", "feed_spool_confirm")


def _e(seq, kind, **data):
    return {"seq": seq, "kind": kind, "entry_hash": f"h{seq}", "data": data}


MT = calendar.timegm((2026, 12, 24, 1, 0, 0))     # spool file written 01:00Z


def test_confirm_holds_without_an_archive_and_on_local_only(confirm_mod):
    files = {"tst/a.jsonl.gz": MT}
    before = [_e(1, "backup", archive={"name": "ctdi-20261224T003000Z"}, borg_warnings=False)]
    assert confirm_mod.decide(files, before)[1] == {"tst/a.jsonl.gz": "no_archive_yet"}
    led = [_e(1, "backup", archive={"name": "ctdi-20261224T030000Z"}, borg_warnings=False),
           _e(2, "sync", ok=False, held="unsigned", local_only=True)]
    assert confirm_mod.decide(files, led)[1] == {"tst/a.jsonl.gz": "local_only"}
    led[1] = _e(2, "sync", ok=False, exit=4)
    assert confirm_mod.decide(files, led)[1] == {"tst/a.jsonl.gz": "sync_failed"}


def test_confirm_needs_borg_and_a_later_verified_proton_upload(confirm_mod):
    files = {"tst/a.jsonl.gz": MT}
    led = [_e(1, "sync", ok=True, verified=True),
           _e(2, "backup", archive={"name": "ctdi-20261224T030000Z"}, borg_warnings=False),
           _e(3, "sync", ok=True, target="rclone:q")]
    conf, held = confirm_mod.decide(files, led)
    assert conf == {} and held == {"tst/a.jsonl.gz": "sync_unverified"}
    assert "tst/a.jsonl.gz" in confirm_mod.decide(files, led, accept_unverified=True)[0]
    led.append(_e(4, "sync", ok=True, verified=True, target="/q"))
    conf, held = confirm_mod.decide(files, led)
    assert conf["tst/a.jsonl.gz"]["borg_archive"] == "ctdi-20261224T030000Z"
    assert conf["tst/a.jsonl.gz"]["proton_upload"] == "seq:4 hash:h4" and held == {}


def test_confirm_borg_warning_blocks_unless_borg_list_shows_the_file(confirm_mod):
    files = {"tst/a.jsonl.gz": MT}
    led = [_e(1, "backup", archive={"name": "ctdi-20261224T030000Z"}, borg_warnings=True),
           _e(2, "sync", ok=True, verified=True)]
    assert confirm_mod.decide(files, led)[1] == {"tst/a.jsonl.gz": "no_archive_yet"}
    listed = {"ctdi-20261224T030000Z": {"tst/a.jsonl.gz"}}
    assert "tst/a.jsonl.gz" in confirm_mod.decide(files, led, listed=listed)[0]
    assert confirm_mod.decide(files, led, listed={"ctdi-20261224T030000Z": set()})[0] == {}


# -- proton_sync must-send -----------------------------------------------------------------------------------------
def test_proton_sync_sends_must_send_segments_first_and_meta_last(tmp_path):
    ps = _load("scripts/backup/proton_sync.py", "proton_sync_t")
    todo = sorted(["data/0/1", "data/0/2", "data/1/9", "index.9", "hints.9"], key=ps.order_key)
    lst = tmp_path / "must.list"
    lst.write_text("data/1/9\nindex.9\n")
    must = ps.read_must_send(str(lst))
    assert ps.must_send_first(todo, must) == ["data/1/9", "data/0/1", "data/0/2", "hints.9", "index.9"]
    assert ps.read_must_send(str(tmp_path / "missing")) == set()


# -- the tier file builder (item 12) -------------------------------------------------------------------------------
def test_builder_writes_the_stamped_file_airport_priority_reads(tmp_path, monkeypatch):
    b = _load("scripts/airport-priority-build.py", "airport_priority_build")
    with db.conn() as c:
        c.execute("CREATE TABLE IF NOT EXISTS flight_movements (gufi TEXT, phase TEXT, at REAL, origin TEXT, "
                  "destination TEXT, recorded_at REAL)")
        for i, (o, d) in enumerate([("KQBB", "KQAA"), ("KQBB", "QAA"), ("KQCC", "KQAA"), ("KQAA", "KQAA"),
                                    ("KQDD", "KQCC")]):
            c.execute("INSERT INTO flight_movements VALUES (?, 'arr', 1, ?, ?, 1)", (f"g{i}", o, d))
        c.execute("CREATE TABLE IF NOT EXISTS watchlist_entries (id TEXT, entry_type TEXT, origin TEXT, "
                  "destination TEXT)")
        c.execute("CREATE TABLE IF NOT EXISTS watchlist_history (entry_id TEXT, entry_type TEXT, event_detail TEXT)")
        c.execute("INSERT INTO watchlist_entries VALUES ('w1', 'flight', 'KQDD', 'KQAA')")
        c.execute("INSERT INTO watchlist_history VALUES ('w0', 'flight', ?)", (json.dumps({"destination": "QDD"}),))
        c.execute("INSERT INTO watchlist_history VALUES ('w2', 'flight', ?)", (json.dumps({"airport": "KQCC"}),))
        top, lrn = b.top_into_dc(c), b.learned(c)
    assert top == ["QBB", "QCC"]                                       # ranked; tier 1 and non-DC arrivals left out
    assert lrn == ["QDD"]                                              # 2 distinct watches; QCC only 1; QAA tier 1
    out = tmp_path / "ap.json"
    b.write(b.document(lrn, top), out)
    monkeypatch.setenv("AIRPORT_PRIORITY_FILE", str(out))
    monkeypatch.setattr(ap, "watched", lambda now=None: (frozenset(), frozenset()))
    assert ap.tier_for("KQDD") == "learned" and ap.tier_for("QBB") == "top_into_dc"
    assert ap.ordered()["top_into_dc"] == ["QBB", "QCC"]


# -- input_gate, ops_brief, db (items 8-10) ------------------------------------------------------------------------
def test_dc_nas_key_follows_tiers_one_to_three(tmp_path, monkeypatch):
    from common import input_gate as ig
    progs = [{"type": "GDP", "facility": "KQCC"}, {"type": "GS", "facility": "QDD"}, {"type": "GS", "facility": "QAA"}]
    assert ig.dc_nas_key(progs) == [["GS", "QAA"]]                    # missing tier file: the tier-1 set
    tiers(tmp_path, monkeypatch, top=["QCC"])
    assert ig.dc_nas_key(progs) == [["GDP", "QCC"], ["GS", "QAA"]]


def test_ops_brief_metar_list_from_tiers_with_cap_and_fallback(tmp_path, monkeypatch):
    from poller.skills import ops_brief as ob
    assert ob.hub_airports() == ob.HUB_AIRPORTS
    tiers(tmp_path, monkeypatch, learned=["QBB"], top=["QCC", "QDD", "QBB"])
    assert ob.hub_airports() == "KQAA,KQBB,KQCC,KQDD"                  # tier order, then rank; no repeats
    assert ob.hub_airports(max_n=2) == "KQAA,KQBB"
    assert "ids=KQAA,KQBB,KQCC,KQDD&" in ob.metar_url()


def test_db_lookup_and_smes_coverage_and_event_log_follow_tiers(tmp_path, monkeypatch):
    assert db._plan_lookup_airports() == ("KQAA", "QAA")
    tiers(tmp_path, monkeypatch, learned=["QBB"], top=["QCC"])
    assert {"QBB", "KQBB"} <= set(db._plan_lookup_airports()) and "KQCC" not in db._plan_lookup_airports()
    monkeypatch.setattr(db, "_smes_seen_airports", lambda: frozenset({"KQCC", "KQDD"}))
    assert db._smes_covers("QAA") and db._smes_covers("QCC")
    assert not db._smes_covers("QBB")                                 # tier 2 without ASDE-X: airline times count
    assert not db._smes_covers("QDD")                                 # national: not covered, even with ASDE-X
    assert db._surface_event_log_in_scope("KQCC") and not db._surface_event_log_in_scope("KQDD")
