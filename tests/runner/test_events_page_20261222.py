"""2026-12-22: the runner Events page (one tile per event series) and its proxy path.

The page reads GET /api/v1/events through the runner proxy, which adds the Tier-1 token for a trusted caller only.
/events is the page, and the older panel view moved to /events/feed."""
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent.parent.parent / "src"))

from starlette.requests import Request  # noqa: E402

from runner import main as runner_main  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
PAGE = (ROOT / "src/runner/frontend/src/components/EventsPage.jsx").read_text()
APP = (ROOT / "src/runner/frontend/src/App.jsx").read_text()


def _req():
    return Request({"type": "http", "headers": [], "method": "GET", "path": "/api/dispatch/api/v1/events",
                    "client": ("127.0.0.1", 12345)})


def test_the_events_path_is_trusted_origin_only():
    assert "api/v1/events" in runner_main._TIER1_PATHS_TRUSTED_ORIGIN_ONLY
    assert "api/v1/events" not in runner_main._TIER1_PATHS
    with patch.object(runner_main, "RUNNER_ENRICHED_TOKEN", "fixture-token"):
        assert runner_main._dispatch_proxy_headers(_req(), "api/v1/events").get("Authorization") == "Bearer fixture-token"
    with patch.object(runner_main, "RUNNER_ENRICHED_TOKEN", "fixture-token"), \
         patch.object(runner_main, "_is_trusted", lambda request: False):
        assert "Authorization" not in runner_main._dispatch_proxy_headers(_req(), "api/v1/events")


def test_the_routes():
    assert '<Route path="/events" element={<EventsPage />} />' in APP
    assert '<Route path="/events/feed" element={<EventIntelView />} />' in APP


def test_the_page_reads_the_tiles_and_shows_each_part():
    assert "/api/dispatch/api/v1/events?" in PAGE
    for part in ("evt-timeline", "Related intel", "Our articles", "RSS grabs", "MoM", "QoQ", "YoY", "Highlight"):
        assert part in PAGE, part
    assert "throw new Error(`HTTP ${r.status}`)" in PAGE and 'role="alert"' in PAGE
    for stage in ("save_the_date", "registration_open", "agenda", "speakers", "venue", "date_change", "post_event"):
        assert stage in PAGE
