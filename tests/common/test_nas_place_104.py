"""NAS map placement (spec v4 section 8; 2026-12-13): every infra_locate rule, the convex hull, severity, and the
unplaced fallback. All airport, TRACON and centre ids here are made up (digits in the codes keep them synthetic)."""
from __future__ import annotations

from common import nas_place as npl

A1 = {"nasr_id": "Q9A", "icao_id": "KQ9A", "name": "Synthetic One", "lat": 10.0, "lon": -70.0}
A2 = {"nasr_id": "Q9B", "icao_id": "KQ9B", "name": "Synthetic Two", "lat": 10.5, "lon": -70.5}
A3 = {"nasr_id": "Q9C", "icao_id": "KQ9C", "name": "Synthetic Three", "lat": 11.0, "lon": -70.0}
REF = {"airports": {"Q9A": A1, "KQ9A": A1, "Q9B": A2, "KQ9B": A2, "Q9C": A3, "KQ9C": A3},
       "tracons": {"Q9T": [A1, A2, A3], "Q8T": [A1]},
       "boundaries": {"ZQ9": [(9.0, -72.0), (12.0, -72.0), (12.0, -68.0), (9.0, -68.0)]}, "cycle": "2026-01-01"}


def test_rvr_and_tdls_go_to_the_airport_with_and_without_the_k():
    p = npl.infra_locate({"source": "stdds_link", "facility": "KQ9A", "system": "KQ9A_RVR"}, REF)
    assert [(x["kind"], x["id"]) for x in p] == [("airport", "Q9A")]
    p = npl.infra_locate({"source": "stdds_link", "facility": "Q9B", "system": "Q9B_TDLS"}, REF)
    assert [(x["kind"], x["id"]) for x in p] == [("airport", "Q9B")]
    assert p[0]["geometry"] == {"type": "Point", "coordinates": [-70.5, 10.5]}


def test_stars_is_the_tracon_hull_else_the_airport():
    p = npl.infra_locate({"source": "stdds_link", "facility": "Q9T", "system": "Q9T_STARS"}, REF)
    assert p[0]["kind"] == "tracon" and p[0]["geometry"]["type"] == "Polygon" and p[0]["airports"] == 3
    ring = p[0]["geometry"]["coordinates"][0]
    assert ring[0] == ring[-1] and len(ring) == 4
    one = npl.infra_locate({"source": "stdds_link", "facility": "Q8T", "system": "Q8T_STARS"}, REF)
    assert one[0]["kind"] == "tracon" and one[0]["geometry"]["type"] == "Point"
    alone = npl.infra_locate({"source": "stdds_link", "facility": "KQ9C", "system": "KQ9C_STARS"}, REF)
    assert [(x["kind"], x["id"]) for x in alone] == [("airport", "Q9C")]


def test_tbfm_star_interface_is_that_facility_others_the_centre():
    p = npl.infra_locate({"source": "tbfm_iface", "facility": "ZQ9", "system": "STAR:Q9T"}, REF)
    assert (p[0]["kind"], p[0]["id"]) == ("tracon", "Q9T")
    p = npl.infra_locate({"source": "tbfm_iface", "facility": "ZQ9", "system": "WXIF:W01"}, REF)
    assert (p[0]["kind"], p[0]["id"]) == ("centre", "ZQ9")
    assert p[0]["geometry"]["coordinates"][0][0] == p[0]["geometry"]["coordinates"][0][-1]


def test_restrictions_name_airports_else_the_issuing_facility():
    p = npl.infra_locate({"source": "tfms_restriction", "facility": "ZQ9", "system": "restriction",
                          "airports": ["KQ9A", "Q9B"]}, REF)
    assert sorted(x["id"] for x in p) == ["Q9A", "Q9B"]
    p = npl.infra_locate({"source": "tfms_restriction", "facility": "ZQ9", "system": "restriction",
                          "airports": ["ALL"]}, REF)
    assert [(x["kind"], x["id"]) for x in p] == [("centre", "ZQ9")]


def test_eram_fdps_heartbeat_are_the_centre_boundary():
    for src in ("eram_status", "fdps", "centre_heartbeat"):
        p = npl.infra_locate({"source": src, "facility": "ZQ9", "system": "x"}, REF)
        assert [(x["kind"], x["id"]) for x in p] == [("centre", "ZQ9")]


def test_unplaceable_returns_nothing_so_the_caller_lists_it():
    assert npl.infra_locate({"source": "stdds_link", "facility": "KQ7Z", "system": "KQ7Z_RVR"}, REF) == []
    assert npl.infra_locate({"source": "eram_status", "facility": "ZQ7", "system": "x"}, REF) == []
    assert npl.infra_locate({"source": "something_new", "facility": "ZQ9", "system": "x"}, REF) == []
    assert npl.infra_locate({"source": "stdds_link", "facility": "KQ9A", "system": "KQ9A_RVR"},
                            {"airports": {}, "tracons": {}, "boundaries": {}}) == []


def test_severity_and_hull():
    assert [npl.severity(s) for s in ("FAILED", "DN", "DEGRADED", "NORMAL", None)] == ["red", "red", "amber", "grey", "grey"]
    hull = npl.convex_hull([(0, 0), (2, 0), (1, 1), (2, 2), (0, 2), (1, 0.5)])
    assert sorted(hull) == [(0, 0), (0, 2), (2, 0), (2, 2)]
