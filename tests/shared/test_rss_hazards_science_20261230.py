"""2026-12-30 (operator): two new RSS tabs.

natural_hazards holds Stefan Burns, Stefan Burns Clips and The Field Report. science_engineering is a general tab named
for the core genre of its first channel, Smarter Every Day. Each tab has an ontology concept that observes it, and a
spoken or typed name for it folds into the existing tab instead of making a second one.
"""
import json
import re
from pathlib import Path

from shared import rss_catalog

ROOT = Path(__file__).resolve().parents[2]
YOUTUBE = re.compile(r"https://www\.youtube\.com/feeds/videos\.xml\?channel_id=UC[A-Za-z0-9_-]{22}")
NEW = {
    "natural_hazards": {"Stefan Burns (YouTube)", "Stefan Burns Clips (YouTube)", "The Field Report (YouTube)"},
    "science_engineering": {"Smarter Every Day (YouTube)"},
}


def test_new_tabs_hold_the_requested_channels():
    for tab, names in NEW.items():
        feeds = rss_catalog._RSS_CATALOG[tab]
        assert {f["name"] for f in feeds} == names
        assert all(YOUTUBE.fullmatch(f["url"]) for f in feeds)


def test_new_feeds_reach_the_second_brain_pool_once(monkeypatch):
    monkeypatch.setattr(rss_catalog, "load_user_feeds", lambda: [])
    urls = rss_catalog.all_feed_urls()
    for tab in NEW:
        for f in rss_catalog._RSS_CATALOG[tab]:
            assert urls.count(f["url"]) == 1


def test_tab_labels_come_from_the_genre_key(monkeypatch):
    monkeypatch.setattr(rss_catalog, "load_user_categories", lambda: [])
    labels = {c["id"]: c["label"] for c in rss_catalog.list_all_categories({})}
    assert labels["natural_hazards"] == "Natural Hazards"
    assert labels["science_engineering"] == "Science Engineering"


def test_spoken_names_fold_into_the_new_tabs():
    for said, tab in [("Earthquakes", "natural_hazards"), ("natural hazards", "natural_hazards"),
                      ("volcano", "natural_hazards"), ("Science", "science_engineering"),
                      ("engineering", "science_engineering")]:
        assert rss_catalog.canonical_concept(said) == tab
    assert rss_catalog.canonical_concept("energy") == "energy_transition"


def test_no_alias_names_two_tabs():
    seen = {}
    for tab, aliases in rss_catalog._CONCEPT_ALIASES.items():
        for a in aliases:
            assert a not in seen, (a, seen.get(a), tab)
            seen[a] = tab


def test_each_new_tab_has_an_ontology_concept():
    o = json.loads((ROOT / "src/second_brain/semantic/ontology.json").read_text())
    by_id = {c["id"]: c for c in o["concepts"]}
    for tab in NEW:
        c = by_id[tab]
        assert c["facet"] == "domain"
        assert c["observed_as"]["rss_category"] == tab
        assert all(r in by_id for r in c["related"])
