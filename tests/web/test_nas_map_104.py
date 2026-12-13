"""GET /api/v1/nas/infra-map (spec v4 section 8; 2026-12-13): tier 1, hours capped at 7 days, an invalid end is a
422, places with folded lines and unusual labels, an unplaceable item listed under `unplaced`, vs_normal and the
one-sentence summary. Facility ids are made up; no aircraft identifier appears anywhere."""
from __future__ import annotations

import datetime as dt
import time

from fastapi.testclient import TestClient

from common import nas_infra, nas_map, nasr
from common import nas_disruption as nd

A1 = {"nasr_id": "Q9A", "icao_id": "KQ9A", "name": "Synthetic One", "lat": 10.0, "lon": -70.0}
REF = {"airports": {"Q9A": A1, "KQ9A": A1}, "tracons": {},
       "boundaries": {"ZQ9": [(9.0, -72.0), (12.0, -72.0), (12.0, -68.0)]}, "cycle": "2026-01-22"}


def _init():
    from common import db
    db.init_db_all() if hasattr(db, "init_db_all") else db.init_db()
    with db.conn() as c:
        nas_infra._ensure(c)
        for t in ("nas_infra_errors", "nas_disruption_signals", "nas_disruption_events", "nas_breadth_samples"):
            c.execute(f"DELETE FROM {t}")


def test_places_lines_unplaced_and_labels():
    _init()
    now = time.time()
    nas_infra.record_episode("stdds_link", "KQ9A", "KQ9A_RVR", "FAILED", now - 1800)
    nas_infra.record_episode("stdds_link", "KQ9A", "KQ9A_RVR", "FAILED", now - 1700)      # same bucket: folded
    nas_infra.record_episode("tbfm_iface", "ZQ9", "WXIF:W01", "DN", now - 900)
    nas_infra.record_episode("stdds_link", "KQ7Z", "KQ7Z_TDLS", "FAILED", now - 600)      # no reference row
    out = nas_map.build_map(24, None, ref=REF)
    places = {(p["kind"], p["id"]): p for p in out["places"]}
    assert set(places) == {("airport", "Q9A"), ("centre", "ZQ9")}
    rvr = places[("airport", "Q9A")]
    assert rvr["severity"] == "red" and rvr["lines"][0]["reports"] == 2 and rvr["unusual"] == "no_baseline"
    assert [u["facility"] for u in out["unplaced"]] == ["KQ7Z"]
    assert set(out["vs_normal"]["kinds"]) == set(nd.KINDS) and out["vs_normal"]["baseline"] == "no_baseline"
    assert out["summary"].endswith(".") and "ET)" in out["summary"]
    assert out["reference_cycle"] == "2026-01-22" and out["window"]["hours"] == 24


def test_unusual_label_once_28_days_exist():
    _init()
    now = time.time()
    nas_infra.record_episode("stdds_link", "KQ9A", "KQ9A_RVR", "FAILED", now - 40 * 86400)   # history anchor
    nas_infra.record_episode("stdds_link", "KQ9A", "KQ9A_RVR", "FAILED", now - 1800)
    out = nas_map.build_map(24, None, ref=REF)
    assert out["places"][0]["unusual"] == "new" and out["vs_normal"]["kinds"]["link"]["level"] == "normal"


def test_window_end_never_after_now_and_hours_capped():
    _init()
    out = nas_map.build_map(10_000, time.time() + 86400, ref=REF)
    assert out["window"]["hours"] == nas_map.MAX_HOURS
    end = dt.datetime.fromisoformat(out["window"]["end"].replace("Z", "+00:00")).timestamp()
    assert end <= time.time() + 1


def _app():
    from fastapi import FastAPI
    from web.routes import nas_map as route
    app = FastAPI()
    app.include_router(route.router)       # the router alone: web.main pulls in optional streaming deps
    return app


def test_route_tier_limits_and_bad_end(monkeypatch):
    from auth.auth import Tier, resolve_tier
    from web.routes import nas_map as route
    reg = [r for r in route.router.routes if getattr(r, "path", "") == "/api/v1/nas/infra-map"]
    assert len(reg) == 1 and reg[0].methods == {"GET"}
    cells = [c.cell_contents for dep in reg[0].dependant.dependencies
             for c in (getattr(dep.call, "__closure__", None) or ())]
    assert [c for c in cells if isinstance(c, Tier)] == [Tier.T1]
    _init()
    monkeypatch.setattr(nasr, "load_reference", lambda force=False: REF)
    app = _app()
    app.dependency_overrides[resolve_tier] = lambda: Tier.T1
    cl = TestClient(app)
    assert cl.get("/api/v1/nas/infra-map?hours=24").status_code == 200
    assert cl.get("/api/v1/nas/infra-map?hours=169").status_code == 422
    assert cl.get("/api/v1/nas/infra-map?end=not-a-time").status_code == 422
    assert cl.get("/api/v1/nas/infra-map?hours=6&end=2026-01-01T12:00:00Z").json()["window"]["hours"] == 6
    app.dependency_overrides[resolve_tier] = lambda: Tier.T0
    assert TestClient(app).get("/api/v1/nas/infra-map").status_code == 403


def test_main_registers_the_router():
    from pathlib import Path
    src = (Path(__file__).resolve().parents[2] / "src/web/main.py").read_text()
    assert "from web.routes.nas_map import router as nas_map_router" in src
    assert "app.include_router(nas_map_router)" in src


def test_unplaced_alert_only_when_growing():
    from poller.skills import faa_nasr_pull as job
    assert job.unplaced_alert(5, None, time.time(), push=False) is False
    assert job.unplaced_alert(5, 5, time.time(), push=False) is False
    assert job.unplaced_alert(6, 5, time.time(), push=False) is True
    assert job.unplaced_alert(0, 0, time.time(), push=False) is False
