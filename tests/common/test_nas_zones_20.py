"""All 20 CONUS centres get a nasinfra zone topic (operator 2026-12-14), without widening the shared zone map that the
tbfm/tfms/fdps/itws/stdds families use. Synthetic facility codes only (QA1, Q90) besides the real centre identifiers."""
from common import nas_infra as ni
from shared import sector_coalesce as sc


def test_all_twenty_centres_have_topics(monkeypatch):
    monkeypatch.setattr(ni, "_nasr_centre_map", lambda: {})
    assert len(ni.CONUS_CENTRES) == 20
    topics = ni.zone_topics(list(ni.CONUS_CENTRES))
    assert len(topics) == 20
    assert "nasinfra-zatl" in topics and "nasinfra-ztl" not in topics     # the shared key for Atlanta stays
    assert "nasinfra-zab" in topics and "nasinfra-zoa" in topics


def test_shared_zones_keep_their_existing_routing(monkeypatch):
    monkeypatch.setattr(ni, "_nasr_centre_map", lambda: {})
    for fac, key in (("ZDC", "zdc"), ("KZNY", "zny"), ("ZTL", "zatl")):
        assert ni.zone_key(fac) == key
    assert sc.sector_ntfy_topic("ZAB", family="tbfm") is None             # other families unchanged


def test_airports_and_tracons_resolve_through_nasr(monkeypatch):
    monkeypatch.setattr(ni, "_nasr_centre_map", lambda: {"QA1": "ZMP", "Q90": "ZMP"})
    assert ni.zone_key("QA1") == "zmp" and ni.zone_key("Q90:LINK") == "zmp"
    assert ni.zone_key("QZZ") is None                                      # unknown: national topic only
    assert ni.zone_topics(["QA1", "ZDC", "QZZ"]) == ["nasinfra-zdc", "nasinfra-zmp"]
