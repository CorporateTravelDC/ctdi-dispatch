"""2026-12-16: the geometric edges come from a time sweep plus a spatial grid in place of the all-pairs loop.

The old loop is kept here verbatim as the reference; the new rows must be the same rows in the same order.
Synthetic facts only: Q-prefixed identifiers, coordinates near 0,0 and near 60 N, no real place or flight.
"""
from __future__ import annotations

import os
import random
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
os.environ.setdefault("NEXTCLOUD_ADMIN_USER", "corporatetraveldc")

from second_brain.semantic import compile as sc  # noqa: E402


def _old_edge_rows(facts, radius_km):
    n = len(facts)
    for i in range(n):
        path_i, type_i, id_i, dt_i, _e, lat_i, lon_i, _s, _t = facts[i]
        for j in range(i + 1, n):
            path_j, type_j, id_j, dt_j, _e2, lat_j, lon_j, _s2, _t2 = facts[j]
            if path_i == path_j:
                continue
            if type_i == type_j and id_i == id_j:
                continue
            time_delta_min = abs((dt_i - dt_j).total_seconds()) / 60.0
            time_ok = time_delta_min <= sc.GEO_TIME_WINDOW_MIN
            distance_km = None
            space_ok = False
            if lat_i is not None and lat_j is not None:
                distance_km = sc._haversine_km(lat_i, lon_i, lat_j, lon_j)
                space_ok = distance_km <= radius_km
            if not time_ok and not space_ok:
                continue
            matched = "both" if (time_ok and space_ok) else ("space_only" if space_ok else "time_only")
            dist_str = f"{distance_km:.2f}" if distance_km is not None else ""
            ev_fwd = (f"self={type_i}:{id_i};target={type_j}:{id_j};distance_km={dist_str};"
                      f"time_delta_min={time_delta_min:.1f};method=haversine;matched={matched}")
            ev_rev = (f"self={type_j}:{id_j};target={type_i}:{id_i};distance_km={dist_str};"
                      f"time_delta_min={time_delta_min:.1f};method=haversine;matched={matched}")
            yield (path_i, "proximate_to", path_j, ev_fwd, "geometric")
            yield (path_j, "proximate_to", path_i, ev_rev, "geometric")


def _facts(seed, n, base_lat):
    rnd = random.Random(seed)
    t0 = datetime(2026, 11, 1, tzinfo=timezone.utc)
    out = []
    for k in range(n):
        dt = t0 + timedelta(minutes=rnd.choice([0, 5, 29, 30, 31, 45, 90]) + rnd.randrange(0, 600) * 15)
        if rnd.random() < 0.25:
            lat = lon = None
        else:
            lat = base_lat + rnd.uniform(-0.6, 0.6)
            lon = rnd.uniform(-0.8, 0.8)
        ident = f"QQQ{rnd.randrange(1, 9)}"
        out.append((f"n{rnd.randrange(0, n // 2 + 1)}.md", rnd.choice(["flight", "train", "vessel"]), ident,
                    dt, dt.timestamp(), lat, lon, "fixture" if lat is not None else None, dt.isoformat()))
    return out


def test_same_rows_in_the_same_order_as_the_all_pairs_loop():
    for seed, n, base_lat in ((1, 300, 0.0), (2, 400, 60.0), (3, 50, 0.0), (4, 0, 0.0), (5, 1, 0.0)):
        facts = _facts(seed, n, base_lat)
        for radius in (25.0, 1.0, 80.0):
            assert list(sc._geometry_edge_rows(facts, radius)) == list(_old_edge_rows(facts, radius)), (seed, radius)


def test_time_window_boundary_and_space_boundary_are_kept():
    t = datetime(2026, 11, 2, 12, 0, tzinfo=timezone.utc)
    facts = [
        ("a.md", "flight", "QQQ1", t, t.timestamp(), None, None, None, ""),
        ("b.md", "flight", "QQQ2", t + timedelta(minutes=30), 0.0, None, None, None, ""),   # exactly at the window
        ("c.md", "flight", "QQQ3", t + timedelta(days=3), 0.0, 0.0, 0.0, "fixture", ""),
        ("d.md", "flight", "QQQ4", t + timedelta(days=9), 0.0, 0.0, 0.2246, "fixture", ""),  # ~25.0 km east
    ]
    assert list(sc._geometry_edge_rows(facts, 25.0)) == list(_old_edge_rows(facts, 25.0))
    assert any(r[0] == "a.md" and r[2] == "b.md" for r in sc._geometry_edge_rows(facts, 25.0))


def test_viewer_repulsion_is_gridded_and_matches_its_cutoff():
    html = (ROOT / "src/second_brain/knowledge_graph/viz_template.html").read_text()
    tick = html.split("function tick() {", 1)[1].split("\nfunction ", 1)[0]
    assert "for (let j = i + 1; j < N; j++)" not in tick              # the all-pairs loop is gone
    assert "const CELL = 500" in tick and "d2 > 250000" in tick       # 500 px cell == the 500 px cutoff
    assert "document.hidden" in tick
