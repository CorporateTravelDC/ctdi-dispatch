"""Spec v4 (2026-12-14): the departure-collapse tripwire counts ACTUAL takeoffs and landings from TFMS departure /
arrival messages (estimated="false"), recorded for every flight before the watchlist check, instead of flight_events
rows (88% without a departure time) or the airline OOOI times (revised estimates). The trailing baseline uses new
sample kinds and needs three distinct days. Identifiers are synthetic (docs/SYNTHETIC_FIXTURES.md); airports are
the ICAO "no code" family."""
from __future__ import annotations

import datetime as dt

import pytest

from common import db
from common import flight_movements as fm
from common import nas_disruption as nd
from common import nas_infra

T = dt.datetime(2026, 11, 17, 18, 25, tzinfo=dt.timezone.utc).timestamp()


def _iso(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _reset():
    db.init_db_all() if hasattr(db, "init_db_all") else db.init_db()
    with db.conn() as c:
        fm._ensure(c)
        c.execute("DELETE FROM flight_movements")
        nas_infra._ensure(c)
        c.execute("DELETE FROM nas_breadth_samples")


def _rows():
    with db.conn() as c:
        return [dict(r) for r in c.execute("SELECT gufi, phase, at, origin, destination FROM flight_movements "
                                           "ORDER BY gufi, phase").fetchall()]


# ── recording ────────────────────────────────────────────────────────────────

def test_actual_is_kept_estimate_is_not():
    _reset()
    assert fm.record("fixture-gufi-1", "dep", _iso(T - 60), False, "zzza", "ZZZB", now=T) is True
    assert fm.record("fixture-gufi-2", "dep", _iso(T - 60), True, "ZZZA", "ZZZB", now=T) is False
    assert _rows() == [{"gufi": "fixture-gufi-1", "phase": "dep", "at": T - 60, "origin": "ZZZA", "destination": "ZZZB"}]


@pytest.mark.parametrize("gufi,phase,text", [
    (None, "dep", "2026-11-17T18:24:00Z"),           # no GUFI
    ("g", "off", "2026-11-17T18:24:00Z"),            # unknown phase
    ("g", "dep", None),                              # no time element
    ("g", "dep", "not a time"),
    ("g", "dep", "2026-11-17T19:00:00Z"),            # 35 min in the future: bad data
    ("g", "dep", "2026-11-14T18:24:00Z"),            # three days late: not news
])
def test_unusable_messages_are_skipped(gufi, phase, text):
    _reset()
    assert fm.record(gufi, phase, text, False, now=T) is False
    assert _rows() == []


def test_a_repeated_message_updates_never_double_counts():
    _reset()
    fm.record("fixture-gufi-1", "dep", _iso(T - 600), False, "ZZZA", None, now=T)
    fm.record("fixture-gufi-1", "dep", _iso(T - 540), False, None, "ZZZB", now=T)
    fm.record("fixture-gufi-1", "arr", _iso(T - 60), False, "ZZZA", "ZZZB", now=T)
    rows = _rows()
    assert [(r["phase"], r["at"]) for r in rows] == [("arr", T - 60), ("dep", T - 540)]
    assert rows[1]["origin"] == "ZZZA" and rows[1]["destination"] == "ZZZB"


def test_counts_window_and_prune():
    _reset()
    fm.record("a", "dep", _iso(T - 10 * 60), False, now=T)
    fm.record("b", "dep", _iso(T - 29 * 60), False, now=T)
    fm.record("c", "dep", _iso(T - 31 * 60), False, now=T)        # outside the 30-min window
    fm.record("d", "arr", _iso(T - 5 * 60), False, now=T)
    with db.conn() as c:
        assert fm.counts(c, T, nd.WINDOW_S) == (2, 1)
        assert nas_infra._flight_counts(c, T) == (2, 1)
        later = T + fm.RETENTION_DAYS * 86400 - 400                # cutoff T - 400 s: only d (T - 300 s) survives
        assert fm.prune(c, later) == 3
        assert fm.counts(c, later, 10 ** 9) == (0, 1)


def test_record_never_raises(monkeypatch):
    def broken():
        raise RuntimeError("synthetic database failure")
    monkeypatch.setattr(db, "conn", broken)
    assert fm.record("g", "dep", _iso(T - 60), False, now=T) is False


# ── the TFMS parser records every flight, watched or not ─────────────────────

def _msg(kind: str, time_el: str, estimated: str | None, gufi: str = "fixture-gufi-9") -> object:
    from xml.etree import ElementTree as ET
    attr = f' estimated="{estimated}"' if estimated is not None else ""
    tag = "timeOfDeparture" if kind == "departureInformation" else "timeOfArrival"
    return ET.fromstring(
        f'<fltdMessage acid="QQQ123" depArpt="ZZZA" arrArpt="ZZZB" msgType="{kind}">'
        f'<{kind}><qualifiedAircraftId><aircraftId>QQQ123</aircraftId><gufi>{gufi}</gufi>'
        f'<departurePoint><airport>ZZZA</airport></departurePoint><arrivalPoint><airport>ZZZB</airport></arrivalPoint>'
        f'</qualifiedAircraftId><{tag}{attr}>{time_el}</{tag}></{kind}></fltdMessage>')


@pytest.mark.parametrize("kind,phase", [("departureInformation", "dep"), ("arrivalInformation", "arr")])
def test_parser_records_unwatched_actuals(monkeypatch, kind, phase):
    from ingest.parsers import tfms_parser as tp
    seen = []
    monkeypatch.setattr(tp, "_match_watchlist_flight", lambda *a, **k: None)      # not a watched flight
    monkeypatch.setattr(fm, "record", lambda *a, **k: seen.append(a) or True)
    handler = tp._handle_departure_information if phase == "dep" else tp._handle_arrival_information
    handler(_msg(kind, "2026-11-17T18:24:00Z", "false"))
    handler(_msg(kind, "2026-11-17T18:40:00Z", "true"))
    assert len(seen) == 2
    assert seen[0][0] == seen[1][0]                                 # the message's own GUFI, both times
    assert [(a[1], a[2], a[3]) for a in seen] == [(phase, "2026-11-17T18:24:00Z", False),
                                                  (phase, "2026-11-17T18:40:00Z", True)]


# ── the trailing baseline ────────────────────────────────────────────────────

def _sample(kind: str, at: float, n: int):
    with db.conn() as c:
        c.execute("INSERT INTO nas_breadth_samples (kind, sampled_at, sites, site_list) VALUES (?, ?, ?, '')",
                  (kind, nd.bucket(at, 600), n))


def test_trailing_needs_three_distinct_days():
    _reset()
    for m in (-30, 0, 30):                                    # one day: three samples, still one day
        _sample(nas_infra.DEP_KIND, T - 86400 + m * 60, 100)
    with db.conn() as c:
        assert nas_infra._trailing(c, nas_infra.DEP_KIND, T, min_days=3) is None
        assert nas_infra._trailing(c, nas_infra.DEP_KIND, T) == 100
    for d in (2, 3):
        _sample(nas_infra.DEP_KIND, T - d * 86400, 70)
    with db.conn() as c:
        assert nas_infra._trailing(c, nas_infra.DEP_KIND, T, min_days=3) == pytest.approx(88.0)


def test_old_flight_events_samples_never_feed_the_new_baseline():
    _reset()
    for d in (1, 2, 3):
        _sample("departures", T - d * 86400, 100)
    with db.conn() as c:
        assert nas_infra._trailing(c, nas_infra.DEP_KIND, T, min_days=3) is None


def test_collapse_is_now_a_tfms_signal():
    s = nd.collapse_signal(10, 100, 70, 100, T)
    assert s[0].trigger == "departure_collapse" and s[0].feed == "tfms"
    nd.gate(s, {"tfms": {"stale": True}}, False, 0)
    assert s[0].our_feed is True
