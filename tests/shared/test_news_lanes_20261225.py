"""shared.news_lanes: the matcher, the collector and the GDELT reader (2026-12-25). Synthetic headlines, no network."""
from __future__ import annotations

import gzip
import json
from datetime import datetime, timedelta, timezone

import pytest

from shared import news_lanes as nl

NOW = datetime(2026, 12, 25, 18, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def files(monkeypatch, tmp_path):
    monkeypatch.setattr(nl, "ITEMS_PATH", tmp_path / "items.json")
    monkeypatch.setattr(nl, "CONTEXT_PATH", tmp_path / "ctx.json")
    monkeypatch.setattr(nl, "_cache", (0.0, {}))


def item(title, link="https://news.example.com/1", when=NOW, desc=""):
    return {"title": title, "link": link, "description": desc, "published": when.isoformat() if when else ""}


@pytest.mark.parametrize("title,desc,want", [
    ("Charter jet broker sued over refunds", "", {"industry_legal": "private_aviation_legal",
                                                  "aviation": "private_aviation_news"}),
    ("Cruise line fined over discharge", "", {"industry_legal": "maritime_legal"}),
    ("Hotel opens rooftop bar", "", {}),                                        # a sector, nothing legal
    ("Court fines operator", "The motorcoach company ran without a licence",
     {"industry_legal": "chauffeur_legal"}),                                    # the sector is in the description
    ("New rules agreed", "A hotel group was fined", {}),                        # neither word is in the title
    ("Data broker settles privacy case", "", {"compliance_governance": "privacy_governance"}),
    ("Man charged after airport shooting", "", {}),
    ("Investor alert: airline class action deadline", "", {}),
    ("Uber sends drivers to the wrong address", "", {"gig_economy": "gig_app_faults"}),
    ("Google Maps outage hits commuters", "", {"gig_economy": "gig_app_faults"}),
    ("Lyft opens an office", "GPS is not working", {"gig_economy": "gig_news"}),   # the fault is not in the headline
    ("Google Maps adds a new colour", "", {}),                                  # an app, no fault
    ("GPS satellite launched", "", {}),                                         # a fault word, no app
])
def test_match(title, desc, want):
    assert nl.match(title, desc) == want


def test_legal_news_and_our_own_compliance_frame_stay_apart():
    assert {cat for _, cat, _, legal in nl.LANES if legal} == {"industry_legal", "compliance_governance"}
    assert [lane for lane, cat, _, _ in nl.LANES if cat == "compliance_governance"] == ["privacy_governance"]


def test_one_agency_story_is_kept_once_but_filings_with_equal_titles_are_all_kept():
    c = nl.Collector(NOW)
    c.add_news(item("Cruise line fined over discharge", "https://a.example.com/1"), "A")
    c.add_news(item("Cruise line fined over discharge!", "https://b.example.com/1"), "B")
    c.add_direct(item("EXAMPLE CO: 8-K - Current report", "https://f.example.com/1"), "Filings")
    c.add_direct(item("EXAMPLE CO: 8-K - Current report", "https://f.example.com/2"), "Filings")
    assert c.new == {"maritime_legal": 1, "filings_and_courts": 2}


def test_age_undated_and_bad_links():
    c = nl.Collector(NOW)
    c.add_news(item("Cruise line fined", when=NOW - timedelta(days=8)), "A")
    c.add_news(item("Cruise ship detained", link="javascript:alert(1)"), "A")
    c.add_news({**item("Cruise line sued"), "published": "sometime"}, "A")
    assert c.items == []
    c.add_news(item("Cruise line fined", when=None), "A")                       # undated: the time we first saw it
    c.add_news(item("Yacht seized in port", "https://a.example.com/2", NOW + timedelta(days=9)), "A")
    c.add_direct(item("Opinion", "https://c.example.com/1", NOW - timedelta(days=30)), "Courts")
    assert [i["published"] for i in c.items] == ["2026-12-25T18:00:00Z"] * 2 + ["2026-11-25T18:00:00Z"]


def test_the_per_run_limit_is_counted():
    c = nl.Collector(NOW)
    for n in range(nl.MAX_NEW_PER_LANE + 3):
        c.add_news(item(f"Cruise line number {n} fined", f"https://a.example.com/{n}"), "A")
    assert c.new["maritime_legal"] == nl.MAX_NEW_PER_LANE and c.dropped == {"maritime_legal": 3}


def test_a_second_run_keeps_the_items_and_their_filed_state():
    c = nl.Collector(NOW)
    c.add_news(item("Cruise line fined"), "A")
    c.unfiled()[0]["filed"] = True
    c.save()
    again = nl.Collector(NOW + timedelta(hours=2))
    again.add_news(item("Cruise line fined"), "A")
    assert again.new == {} and again.unfiled() == [] and len(again.items) == 1


def _gz(*rows) -> bytes:
    return gzip.compress(b"\n".join(json.dumps(r).encode() if isinstance(r, dict) else r for r in rows))


ROW = {"date": "2026-12-25T15:00:00.000Z", "url": "https://a.example.com/g", "title": "Cruise line fined", "lang": "en",
       "outletName": "Example Daily", "desc": ""}


def test_gdelt_reads_each_minute_up_to_the_lag_and_goes_on_from_there():
    asked = []

    def get(url):
        asked.append(url)
        return (200, _gz(ROW, {**ROW, "lang": "ko", "url": "https://a.example.com/k"}, b"{broken")) \
            if url.endswith("20261225150000.gal.json.gz") else (404, b"")
    c = nl.Collector(NOW)
    note = c.read_gdelt(get, deadline=10, clock=lambda: 0)
    assert len(asked) == 121 and "1 files" in note and "1 English titles" in note
    assert c.doc["gdelt_next"] == "202612251601"               # 18:00 less two hours, plus the next minute
    assert c.items[0]["source"] == "Example Daily" and c.items[0]["via"] == "gdelt"
    c.save()
    asked.clear()
    later = nl.Collector(NOW + timedelta(minutes=5))
    later.read_gdelt(get, 10, clock=lambda: 0)
    assert [u[-27:-12] for u in asked] and len(asked) == 5


def test_gdelt_stops_on_an_error_or_the_deadline_and_says_what_it_skipped():
    c = nl.Collector(NOW)
    c.doc["gdelt_next"] = "202612250000"
    note = c.read_gdelt(lambda u: (503, b""), 10, clock=lambda: 0)
    assert "skipped 600 min of backlog" in note and "stopped on HTTP 503" in note
    assert c.doc["gdelt_next"] == "202612251000"               # the failed minute is asked for again
    c.read_gdelt(lambda u: pytest.fail("past the deadline"), 10, clock=lambda: 11)
    assert c._gdelt_file(b"not gzip") == 0


def test_promoted_terms_widen_their_category_and_are_literal():
    nl.save_context({"travel_trends": [{"id": "x", "terms": ["coach carrier", "a.b*", "abc"]}],
                     "industry_legal": [{"id": "y", "terms": ["coach carrier"]}]})
    c = nl.Collector(NOW)
    c.add_news(item("Coach carrier adds routes"), "A")
    assert [(i["category"], i["lane"]) for i in c.items] == [("travel_trends", "spec_travel_trends")]
    c.add_news(item("Coach carrier fined", "https://a.example.com/2"), "A")
    assert "spec_industry_legal" in c.new and "abc" not in c.lanes[-1][2].pattern


def test_suggest_category():
    assert nl.suggest_category("Follow motorcoach and limousine operators") == "travel_trends"
    assert nl.suggest_category("Watch hotel lawsuits and court rulings") == "industry_legal"
    assert nl.suggest_category("Nothing of ours") == ""


def test_items_for_drops_old_items_and_names_gdelt():
    c = nl.Collector()
    c.add_news(item("Cruise line fined", when=datetime.now(timezone.utc)), "Example Daily", via="gdelt")
    c.items.append({**c.items[0], "link": "https://a.example.com/old", "published": "2026-01-01T00:00:00Z"})
    c.save()
    got = nl.items_for("industry_legal")
    assert [i["source"] for i in got] == ["Example Daily (via GDELT)"]
    assert set(got[0]) == {"title", "link", "summary", "published", "source"}
