"""2026-12-26 (operator, research lane H): energy as a whole, its seven angles, and the lean into luxury and maritime.
Synthetic headlines, no network."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from shared import news_lanes as nl

NOW = datetime(2026, 12, 26, 18, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def files(monkeypatch, tmp_path):
    monkeypatch.setattr(nl, "ITEMS_PATH", tmp_path / "items.json")
    monkeypatch.setattr(nl, "CONTEXT_PATH", tmp_path / "ctx.json")
    monkeypatch.setattr(nl, "_cache", (0.0, {}))


@pytest.mark.parametrize("title,want", [
    ("Airline signs SAF offtake with refiner", {"energy_transition": "energy_aviation"}),
    ("Hydrogen-powered aircraft completes test flight", {"energy_transition": "energy_aviation"}),
    ("Battery-electric air taxi passes range test", {"energy_transition": "energy_aviation"}),
    ("States weigh road user charges for EVs", {"energy_transition": "energy_ev"}),
    ("Data center deal adds 1 GW of nuclear power", {"energy_transition": "energy_data_centers"}),
    ("Natrium reactor gets construction permit", {"energy_transition": "energy_nuclear"}),
    ("Small modular reactors win state funding", {"energy_transition": "energy_nuclear"}),
    ("Electrolyser plant opens", {"energy_transition": "energy_hydrogen"}),
    ("Oil prices jump as Red Sea attacks force tankers to reroute",
     {"energy_transition": "energy_oil_shipping", "trains_yachts": "maritime_energy"}),
    ("Solar farm approved", {"energy_transition": "energy_renewables"}),
    ("Superyacht owners face higher fuel bills",
     {"energy_transition": "energy_oil_shipping", "concierge_luxury_travel": "luxury_energy",
      "trains_yachts": "maritime_energy"}),
    ("Cruise line delays as Suez closes",
     {"concierge_luxury_travel": "luxury_energy", "trains_yachts": "maritime_energy"}),
    ("Tesla recalls cars", {}),                                        # a company name alone is not energy news
    ("Luxury hotel opens a spa", {}),                                  # luxury with no energy or delay word
    ("Container ship sets a size record", {}),                         # shipping with no energy or delay word
])
def test_energy_lanes(title, want):
    assert nl.match(title, "") == want


def test_energy_lanes_are_not_legal_lanes_and_keep_their_order():
    energy = [lane for lane, cat, _, legal in nl.LANES if cat == "energy_transition"]
    assert energy == ["energy_aviation", "energy_ev", "energy_data_centers", "energy_nuclear", "energy_hydrogen",
                      "energy_oil_shipping", "energy_renewables"]
    assert not [lane for lane, cat, _, legal in nl.LANES if cat == "energy_transition" and legal]


def test_energy_filings_go_to_energy_transition_and_the_rest_stay_legal():
    c = nl.Collector(now=NOW)
    item = {"title": "EXAMPLE CO: 8-K - Current report", "link": "https://f.example.com/e1",
            "description": "", "published": NOW.isoformat()}
    c.add_direct(item, "SEC filings: Oklo")
    c.add_direct(dict(item, link="https://f.example.com/l1"), "SEC filings: Uber")
    got = {(i["category"], i["lane"]) for i in c.items}
    assert got == {("energy_transition", "filings"), ("industry_legal", "filings_and_courts")}
    names = {n for n, _ in nl.DIRECT_FEEDS}
    assert set(nl.DIRECT_CATEGORY) <= names                                # every routed feed exists


def test_catalog_category_concept_and_alias_agree():
    from shared import rss_catalog
    assert len(rss_catalog._RSS_CATALOG["energy_transition"]) >= 15
    assert rss_catalog.canonical_concept("SMR") == "energy_transition"
    assert rss_catalog.canonical_concept("natrum") == "energy_transition"      # speech-to-text form of Natrium
    assert rss_catalog.canonical_concept("EV tolls") == "advanced_air_mobility"  # the eVTOL mishear is unchanged
