"""2026-12-22: GET /api/v1/osint/feed takes scope_type, exclude_scope_type and max_age_days.

The runner Events tile reads one page per panel with these. The route checks each comma list (lower-case names,
at most 10) and passes the filters to db.osint_get_feed. The route is called directly, because its T1 gate is
a dependency default. db calls are monkeypatched; no rows are real."""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent / "src"))

import web.main as web_main  # noqa: E402
from common import db  # noqa: E402


def _call(monkeypatch, **kw):
    seen = {}

    def fake_feed(**args):
        seen.update(args)
        return [{"id": 1, "story_key": "s1", "outlet": "Example"}]
    monkeypatch.setattr(db, "osint_get_feed", fake_feed)
    args = dict(scope_id=None, min_score=4, limit=60, scope_type=None, exclude_scope_type=None,
                max_age_days=None, tier=None)
    args.update(kw)
    r = asyncio.run(web_main.osint_feed(**args))
    return r.status_code, json.loads(r.body), seen


def test_the_scope_type_list_and_age_reach_the_query(monkeypatch):
    status, body, seen = _call(monkeypatch, scope_type="event", max_age_days=60)
    assert status == 200 and body["count"] == 1
    assert seen["scope_types"] == ["event"] and seen["exclude_scope_types"] is None
    assert seen["max_age_s"] == 60 * 86400


def test_the_exclude_list_reaches_the_query(monkeypatch):
    status, _, seen = _call(monkeypatch, exclude_scope_type="ep_threat, event,market_intel")
    assert status == 200
    assert seen["exclude_scope_types"] == ["ep_threat", "event", "market_intel"] and seen["scope_types"] is None


def test_no_filters_keeps_the_old_call(monkeypatch):
    status, _, seen = _call(monkeypatch)
    assert status == 200
    assert seen["scope_types"] is None and seen["exclude_scope_types"] is None and seen["max_age_s"] is None


def test_a_bad_list_is_refused(monkeypatch):
    for bad in ("Event", "event;drop", "a," * 11, "x" * 41):
        status, _, seen = _call(monkeypatch, scope_type=bad)
        assert status == 422 and seen == {}
    status, _, _ = _call(monkeypatch, exclude_scope_type="geo'")
    assert status == 422
