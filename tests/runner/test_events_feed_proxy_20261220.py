"""2026-12-20: the Events tile was empty because the runner never sent the Tier-1 token for the item feed.

dispatch-web tier-gated GET /api/v1/osint/feed on 2026-08-24 (T1). The runner adds its token only for paths on its
lists, and osint/feed was missing, so every Events call got 403 (14 of 14 in the 12-17 to 12-20 runner log) and the
view showed an empty feed. These tests hold the fix: a trusted caller gets the token for the feed, an untrusted one
does not, and the view shows a failed call instead of hiding it."""
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent.parent.parent / "src"))

from starlette.requests import Request

from runner import main as runner_main

ROOT = Path(__file__).resolve().parents[2]
VIEW = (ROOT / "src/runner/frontend/src/components/EventIntelView.jsx").read_text()


def _req(client=("127.0.0.1", 12345), headers=None):
    enc = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    return Request({"type": "http", "headers": enc, "method": "GET",
                    "path": "/api/dispatch/api/v1/osint/feed", "client": client})


def test_the_feed_is_on_the_trusted_origin_list_beside_its_sibling():
    assert "api/v1/osint/feed" in runner_main._TIER1_PATHS_TRUSTED_ORIGIN_ONLY
    assert "api/v1/osint/scopes" in runner_main._TIER1_PATHS_TRUSTED_ORIGIN_ONLY
    assert "api/v1/osint/feed" not in runner_main._TIER1_PATHS          # never injected for untrusted callers


def test_a_trusted_caller_gets_the_token_for_the_feed():
    with patch.object(runner_main, "RUNNER_ENRICHED_TOKEN", "fixture-token"):
        h = runner_main._dispatch_proxy_headers(_req(), "api/v1/osint/feed")
    assert h.get("Authorization") == "Bearer fixture-token"


def test_an_untrusted_caller_gets_no_token_for_the_feed():
    with patch.object(runner_main, "RUNNER_ENRICHED_TOKEN", "fixture-token"), \
         patch.object(runner_main, "_is_trusted", lambda request: False):
        h = runner_main._dispatch_proxy_headers(_req(), "api/v1/osint/feed")
    assert "Authorization" not in h


def test_the_view_shows_a_failed_call_instead_of_an_empty_feed():
    assert "throw new Error(`HTTP ${r.status}`)" in VIEW
    assert "setError(" in VIEW and 'role="alert"' in VIEW
    assert "if (!res.error) next[res.k] = res.items" in VIEW            # a failed panel keeps its last good items (2026-12-22)
