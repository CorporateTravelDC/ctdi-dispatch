"""2026-12-22: GET /api/v1/events serves the Events page tiles (common/event_series.tiles_from_db).

The route is called directly, because its T1 gate is a dependency default. tiles_from_db is monkeypatched."""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent / "src"))

import web.main as web_main  # noqa: E402
from common import event_series  # noqa: E402


def test_the_route_passes_its_filters(monkeypatch):
    seen = {}

    def fake(**kw):
        seen.update(kw)
        return [{"id": 1, "name": "Example Summit 2027"}]
    monkeypatch.setattr(event_series, "tiles_from_db", fake)
    r = asyncio.run(web_main.events_tiles(series_id=None, local=True, q="example", limit=30, tier=None))
    body = json.loads(r.body)
    assert r.status_code == 200 and body["count"] == 1 and body["tiles"][0]["id"] == 1
    assert seen == {"local_only": True, "q": "example", "limit": 30, "series_id": None}
