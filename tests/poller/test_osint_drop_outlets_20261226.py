"""2026-12-26 (operator): the market-intel scope fix. Stock-content outlets are dropped for every scope, and a query
term that starts with "-" excludes an item. Stored items from a dropped outlet are deleted."""
from __future__ import annotations

import os

os.environ.setdefault("DISPATCH_DB_BACKEND", "sqlite")

from poller.skills import osint_monitor as om  # noqa: E402


class FakeDB:
    def __init__(self, terms):
        self.terms, self.saved, self.deleted = terms, [], []

    def osint_get_scopes(self, enabled_only=True):
        return [{"id": 1, "label": "scope", "scope_type": "market_intel", "query_terms": self.terms,
                 "feed_urls": "https://example.invalid/feed", "push_threshold": "CRITICAL"}]

    def osint_prune_items(self, days):
        return 0

    def osint_delete_items_by_outlet(self, outlets, hosts):
        self.deleted.append((tuple(outlets), tuple(hosts)))
        return 0

    def osint_item_exists(self, h):
        return False

    def osint_save_item(self, **kw):
        self.saved.append(kw["title"])
        return True


ITEMS = [
    {"title": "Chauffeur demand rises - Kalkine Media", "url": "https://news.google.com/a1",
     "summary": "chauffeur", "source_name": "chauffeur - Google News"},
    {"title": "Chauffeur firm shares jump on ASX", "url": "https://example.invalid/2", "summary": "chauffeur",
     "source_name": "Example Wire"},
    {"title": "Chauffeur price target raised", "url": "https://example.invalid/3", "summary": "chauffeur",
     "source_name": "Example Wire"},
    {"title": "Chauffeur market note", "url": "https://www.tradingview.com/news/4", "summary": "chauffeur",
     "source_name": "Example Wire"},
    {"title": "Chauffeur trade show opens", "url": "https://example.invalid/5", "summary": "chauffeur",
     "source_name": "Example Wire"},
]


def run(monkeypatch, terms):
    fake = FakeDB(terms)
    monkeypatch.setattr(om, "db", fake)
    monkeypatch.setattr(om, "LLAMA_BASE_URL", "")
    monkeypatch.setattr(om, "_fetch_feed", lambda url: ITEMS)
    monkeypatch.setattr(om, "log_usage", lambda *a, **k: None)
    om.main()
    return fake


def test_dropped_outlets_and_excluded_terms_never_reach_the_store(monkeypatch):
    fake = run(monkeypatch, 'chauffeur, -ASX, -"price target"')
    assert fake.saved == ["Chauffeur trade show opens"]
    assert fake.deleted and "kalkine media" in fake.deleted[0][0]


def test_without_exclusions_only_the_drop_list_applies(monkeypatch):
    fake = run(monkeypatch, "chauffeur")
    assert fake.saved == ["Chauffeur firm shares jump on ASX", "Chauffeur price target raised",
                          "Chauffeur trade show opens"]


def test_split_terms_keeps_phrases_and_strips_quotes():
    assert om._split_terms(["chief of staff", ' -"price target" ', "-ASX", "-", ""]) == \
        (["chief of staff"], ["price target", "ASX"])


def test_drop_matches_outlet_name_or_host_case_ignored():
    assert om._dropped_outlet("Simply Wall St", "https://example.invalid/x")
    assert om._dropped_outlet("Someone", "https://www.kalkine.com.au/news/x")
    assert not om._dropped_outlet("Skift", "https://skift.com/x")


def test_db_delete_by_outlet_with_nothing_to_match_writes_nothing():
    from common import db
    assert db.osint_delete_items_by_outlet([], ()) == 0
