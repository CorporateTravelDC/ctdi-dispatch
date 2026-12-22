"""
tests/shared/test_milestone_sources_20261221.py -- per-watch milestone source filter
(operator 2026-12-21: a commuter flight number reused on several legs needs milestone pushes
from TBFM only, for one leg).

Covers common/milestone_sources.py, the milestone_sources field of POST
/api/v1/watchlist/flights and /flights/batch, its storage (db.upsert_watchlist_entry,
db.get_watchlist_entries, init_db_v54 = pg_schema/0108), the filter in
shared.watchlist.watchlist_event_hit, and the pusher's landed push.
Synthetic identities only (docs/SYNTHETIC_FIXTURES.md): QQQ123, UAL9999, hex 000001, N000TS.
"""
from __future__ import annotations

import asyncio
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent.parent / "src"))

from common import db  # noqa: E402
from common import milestone_sources as ms  # noqa: E402

REPO = Path(__file__).resolve().parents[2]


def _iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture
def route(monkeypatch):
    db.init_db_all()
    import web.routes.watchlist as wl_route
    monkeypatch.setattr(wl_route, "_fire_ntfy_dual", lambda **k: None)
    import shared.watchlist as wl
    monkeypatch.setattr(wl, "seed_departure_phase_from_tfms", lambda entry: None, raising=False)
    from shared import pending_identity
    monkeypatch.setattr(pending_identity, "queued_push", lambda *a, **k: None)
    yield wl_route
    with db.conn() as c:
        c.execute("DELETE FROM watchlist_entries WHERE added_by = 'test-ms'")


def _add(wl_route, **body):
    from auth.auth import Tier
    body.setdefault("added_by", "test-ms")
    resp = asyncio.run(wl_route.add_flight_watchlist(
        wl_route.FlightWatchlistRequest(**body), tier=Tier.ADMIN))
    return json.loads(resp.body)


def _stored(entry_id):
    return next(e for e in db.get_watchlist_entries(entry_type="flight") if e["id"] == entry_id)


# ── the module ──────────────────────────────────────────────────────────────

def test_normalize_encode_decode():
    assert ms.normalize(None) is None
    assert ms.normalize([]) is None
    assert ms.normalize(["all"]) is None
    assert ms.normalize(["TBFM", " tfms ", "tbfm"]) == ["tbfm", "tfms"]
    with pytest.raises(ValueError):
        ms.normalize(["fids"])                    # boards never give milestones
    with pytest.raises(ValueError):
        ms.normalize(["all", "tbfm"])
    assert ms.encode(["tbfm"]) == "tbfm" and ms.encode(None) == "all"
    assert ms.decode("tbfm,tfms") == ["tbfm", "tfms"]
    assert ms.decode("all") is None and ms.decode(None) is None and ms.decode("") is None


def test_classification_of_milestones_and_non_milestones():
    assert ms.milestone_source("tbfm_sequenced", {}) == "tbfm"
    assert ms.milestone_source("oooi_on", {"source": "tfms_airline"}) == "tfms"
    assert ms.milestone_source("oooi_off", {"source": "acars"}) == "acars"
    assert ms.milestone_source("oooi_in", {"source": "something-new"}) == "unknown"
    # FDPS details carry the FDPS message code in "source"; the kind decides
    assert ms.milestone_source("fdps_on", {"source": "HV"}) == "fdps"
    assert ms.milestone_source("fdps_th_meterfix_approach", {"source": "TH"}) == "fdps"
    assert ms.milestone_source("smes_oooi", {}) == "stdds"
    assert ms.milestone_source("watchlist_proximity", {"source": "ultrafeeder"}) == "adsb"
    assert ms.milestone_source("acars_on", {"source": "acars"}) == "acars"
    for kind in ("identity_queued", "identity_resolved", "identity_expired_no_plan", "fdps_cancelled",
                 "diversion", "acars_diversion", "tfms_edct", "fdps_tail_change", "departure_overdue",
                 "gate_assignment", "inbound_late_beyond_turn"):
        assert ms.milestone_source(kind, {"source": "tfms_airline"}) is None, kind


# ── the push filter in watchlist_event_hit ──────────────────────────────────

@pytest.fixture
def hit_env(monkeypatch):
    db.init_db_all()
    import shared.watchlist as wl
    sent = []
    monkeypatch.setattr(wl, "_fire_ntfy_dual", lambda topic, title, detail, dispatch, prio: sent.append(title))
    now = datetime.now(timezone.utc)

    def make(entry_id, sources):
        entry = {"id": entry_id, "entry_type": "flight", "tier": "transient", "identifier": "QQQ123",
                 "origin": "KAAA", "destination": "KBBB", "route_name": None, "scheduled_departure": None,
                 "scheduled_arrival": None, "auto_remove_at": _iso(now + timedelta(hours=6)),
                 "added_at": _iso(now), "added_by": "test-ms", "notes": None, "hex_id": "000001",
                 "registration": "N000TS", "last_event_at": None, "last_event_summary": None,
                 "milestone_sources": sources}
        db.upsert_watchlist_entry(entry)
        return entry_id
    yield wl, sent, make
    with db.conn() as c:
        c.execute("DELETE FROM watchlist_entries WHERE added_by = 'test-ms'")
        c.execute("DELETE FROM watchlist_history WHERE entry_id LIKE 'wl-ms-test-%'")


def _history(entry_id):
    return db.get_watchlist_history(entry_id=entry_id, limit=50)


def test_default_watch_is_unchanged_every_source_pushes(hit_env):
    wl, sent, make = hit_env
    eid = make("wl-ms-test-default", None)
    assert _stored(eid)["milestone_sources"] is None
    wl.watchlist_event_hit(eid, "QQQ123 ON -- TFMS airline time",
                           {"watchlist_trigger": "oooi_on", "phase": "on", "source": "tfms_airline"}, 5)
    assert len(sent) == 1


def test_tbfm_only_suppresses_a_non_tbfm_milestone_and_records_it(hit_env):
    wl, sent, make = hit_env
    eid = make("wl-ms-test-tbfm-a", ["tbfm"])
    wl.watchlist_event_hit(eid, "QQQ123 ON -- TFMS airline time",
                           {"watchlist_trigger": "oooi_on", "phase": "on", "source": "tfms_airline"}, 5)
    wl.watchlist_event_hit(eid, "QQQ123 landed (FDPS HV)",
                           {"watchlist_trigger": "fdps_on", "source": "HV"}, 3)
    assert sent == []
    rows = _history(eid)
    assert len(rows) == 2 and {r["ntfy_fired"] for r in rows} == {2}
    detail = rows[0]["event_detail"]
    detail = json.loads(detail) if isinstance(detail, str) else detail
    assert detail["milestone_filter"]["allowed"] == ["tbfm"]


def test_tbfm_only_passes_a_tbfm_milestone(hit_env):
    wl, sent, make = hit_env
    eid = make("wl-ms-test-tbfm-b", ["tbfm"])
    # a runway-kind TBFM row: the push policy pushes a usable runway ETA (a bare meter-fix time is never an arrival)
    eta = _iso(datetime.now(timezone.utc) + timedelta(minutes=40))
    wl.watchlist_event_hit(eid, "QQQ123 TBFM: sequenced",
                           {"watchlist_trigger": "tbfm_sequenced", "meter_fix": "FIXAA", "eta_fix": "RWY",
                            "eta": eta, "eta_kind": "rwy", "eta_source": "tbfm"}, 3)
    assert len(sent) == 1
    detail = _history(eid)[0]["event_detail"]
    detail = json.loads(detail) if isinstance(detail, str) else detail
    assert "milestone_filter" not in detail


def test_tbfm_only_never_filters_identity_or_alerts(hit_env):
    wl, sent, make = hit_env
    eid = make("wl-ms-test-tbfm-c", ["tbfm"])
    wl.watchlist_event_hit(eid, "QQQ123 cancelled (FDPS CL)", {"watchlist_trigger": "fdps_cl"}, 4)
    wl.watchlist_event_hit(eid, "QQQ123 IDENTITY CONFIRMED",
                           {"watchlist_trigger": "identity_resolved", "hex_id": "000001", "source": "fdps"}, 3)
    assert len(sent) == 2


# ── storage: refresh, binding, batch, read-back ─────────────────────────────

def test_field_persists_through_refresh_and_resets_with_all(route):
    out = _add(route, identifier="QQQ123", origin="KAAA", destination="KBBB", hex_id="000001",
               milestone_sources=["TBFM"])
    assert out["milestone_sources"] == ["tbfm"]
    again = _add(route, identifier="QQQ123", origin="KAAA", destination="KBBB", hex_id="000001")
    assert again["id"] == out["id"] and again["milestone_sources"] == ["tbfm"]
    assert _stored(out["id"])["milestone_sources"] == ["tbfm"]
    reset = _add(route, identifier="QQQ123", origin="KAAA", destination="KBBB", hex_id="000001",
                 milestone_sources=["all"])
    assert reset["milestone_sources"] is None and _stored(out["id"])["milestone_sources"] is None


def test_unknown_source_is_a_400(route):
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as exc:
        _add(route, identifier="QQQ123", milestone_sources=["fids"])
    assert exc.value.status_code == 400


def test_field_persists_through_pending_identity_and_binding(route):
    out = _add(route, identifier="UAL9999", origin="KAAA", destination="KBBB", milestone_sources=["tbfm"])
    from shared import pending_identity
    assert out["identity_state"] == pending_identity.PENDING
    db.set_watchlist_identity(out["id"], hex_id="000001", registration="N000TS", source="fdps")
    stored = _stored(out["id"])
    assert stored["hex_id"] == "000001"
    assert pending_identity.identity_state(stored) != pending_identity.PENDING
    assert stored["milestone_sources"] == ["tbfm"]


def test_batch_add_keeps_the_field(route):
    from auth.auth import Tier
    body = route.FlightBatchRequest(entries=[
        {"identifier": "QQQ123", "hex_id": "000001", "milestone_sources": ["tbfm"], "added_by": "test-ms"},
        {"identifier": "UAL9999", "hex_id": "000002", "added_by": "test-ms"},
        {"identifier": "UAL9999", "scheduled_departure": "2026-12-22T03:00:00Z",
         "milestone_sources": ["fids"], "added_by": "test-ms"}])
    out = json.loads(asyncio.run(route.add_flight_watchlist_batch(body, tier=Tier.ADMIN)).body)
    got = {e["identifier"]: e["milestone_sources"] for e in out["added"]}
    assert got == {"QQQ123": ["tbfm"], "UAL9999": None}
    assert len(out["errors"]) == 1 and "unknown source" in out["errors"][0]


def test_list_read_back_shows_the_field(route):
    from auth.auth import Tier
    out = _add(route, identifier="QQQ123", origin="KAAA", destination="KBBB", hex_id="000001",
               milestone_sources=["tbfm"])
    resp = asyncio.run(route.list_watchlist_entries(tier=Tier.ADMIN, include=None, held=None))
    entries = {e["id"]: e for e in json.loads(resp.body)["entries"]}
    assert entries[out["id"]]["milestone_sources"] == ["tbfm"]
    assert "milestone_sources" in route._WITHHELD_KEEP


# ── the pusher's landed push ────────────────────────────────────────────────

def test_pusher_landed_push_obeys_the_filter(monkeypatch):
    import pusher.main as pm
    entries = [{"id": "e1", "identifier": "QQQ123", "entry_type": "flight", "oooi_phase": "on",
                "oooi_phase_updated_at": "x", "oooi_source": "tfms_airline", "milestone_sources": ["tbfm"]},
               {"id": "e2", "identifier": "UAL9999", "entry_type": "flight", "oooi_phase": "on",
                "oooi_phase_updated_at": "x", "oooi_source": "tfms_airline", "milestone_sources": None}]
    monkeypatch.setattr(pm.db, "get_active_watchlists", lambda: [])
    monkeypatch.setattr(pm.db, "get_watchlist_entries", lambda entry_type=None: entries)
    monkeypatch.setattr(pm, "_check_flight_landing", lambda cs, **k: "landed_poller")
    sent = []
    monkeypatch.setattr(pm, "send_ntfy", lambda **k: sent.append(k["title"]) or True)

    class _D:
        def should_push_periodic(self, *a):
            return True

        def record(self, *a):
            pass
    monkeypatch.setattr(pm, "_landing_dedup_for", lambda r: _D())
    assert pm.push_flight_watchlist_landings() == 1
    assert len(sent) == 1 and sent[0].startswith("UAL9999")


def test_migration_and_sqlite_twin_add_the_column():
    sql = (REPO / "src/common/pg_schema/0108_watch_milestone_sources.sql").read_text()
    assert "ADD COLUMN IF NOT EXISTS milestone_sources TEXT" in sql
    db.init_db_all()
    with db.conn() as c:
        cols = {r[1] for r in c.execute("PRAGMA table_info(watchlist_entries)")}
    assert "milestone_sources" in cols


def test_skill_and_docs_name_the_option():
    skill = (REPO / "skills/flight-hifi-track/SKILL.md").read_text()
    assert '"milestone_sources": ["tbfm"]' in skill
    assert "milestone_sources" in (REPO / "docs/INTEGRATION_SPEC.md").read_text()
