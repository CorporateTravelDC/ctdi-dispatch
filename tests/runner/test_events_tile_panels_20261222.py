"""2026-12-22: the runner Events tile reads one page per panel.

One newest-first page of 150 was filled by the two busy scopes, so the events panel showed 2 items and market
intel 10 of 43. The view now asks the feed once per panel with a scope-type filter, and the events panel drops
items published more than EVENT_MAX_AGE_DAYS ago. The runner proxy matches the path without the query, so the new
parameters keep the trusted-origin token."""
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent / "src"))

from runner import main as runner_main  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
VIEW = (ROOT / "src/runner/frontend/src/components/EventIntelView.jsx").read_text()


def test_each_panel_has_its_own_query():
    block = VIEW[VIEW.index("export const PANEL_QUERIES"):VIEW.index("export function panelUrl")]
    for key, needle in (("ep", "scope_type=${csv(EP_TYPES)}"), ("evt", "scope_type=${csv(EVT_TYPES)}"),
                        ("mkt", "scope_type=${csv(MKT_TYPES)}"), ("gen", "exclude_scope_type=")):
        assert re.search(rf"\b{key}:\s+`[^`]*{re.escape(needle)}", block), key
    assert "max_age_days=${EVENT_MAX_AGE_DAYS}" in block
    assert re.search(r"const EVENT_MAX_AGE_DAYS = \d+", VIEW)


def test_the_catch_all_excludes_every_named_group():
    assert "exclude_scope_type=${csv(new Set([...EP_TYPES, ...EVT_TYPES, ...MKT_TYPES]))}" in VIEW


def test_the_view_no_longer_reads_one_shared_page():
    assert "limit=150" not in VIEW
    assert "Promise.all(keys.map(" in VIEW and "fetch(panelUrl(k))" in VIEW


def test_the_proxy_matches_the_feed_path_without_its_query():
    assert "api/v1/osint/feed" in runner_main._TIER1_PATHS_TRUSTED_ORIGIN_ONLY
    src = (ROOT / "src/runner/main.py").read_text()
    assert 'url = f"{DISPATCH_BASE}/{path}"' in src and "params = dict(request.query_params)" in src
