"""2026-12-19: the in-browser graph locked up phones and laptops.

Measured cause: the seed packed every node into a ring under 800 px across. At 6,778 nodes all of them sat in the same
four 500 px grid cells, so each layout tick checked all 22.97 million pairs (about 1 s per tick on the box) for about 966
ticks, on the main thread, and the draw loop then repainted about 19,000 edges every frame for ever. These tests hold
the four fixes: the area-sized seed, the layout time budget, drawing on demand, and the device-pixel cap."""
from __future__ import annotations

import math
import re
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HTML = (ROOT / "src/second_brain/knowledge_graph/viz_template.html").read_text()
SCRIPT = re.findall(r"<script>(.*?)</script>", HTML, re.S)[-1]


def _pair_checks(points, cell=500):
    cells = Counter((math.floor(x / cell), math.floor(y / cell)) for x, y in points)
    return sum(n * sum(cells.get((cx + ox, cy + oy), 0) for ox in (-1, 0, 1) for oy in (-1, 0, 1))
               for (cx, cy), n in cells.items()) // 2


def test_seed_spreads_nodes_so_the_grid_works():
    n = 6778
    assert "Math.sqrt(N / Math.PI) * springLen" in SCRIPT and "2.399963" in SCRIPT
    r = max(400, math.sqrt(n / math.pi) * 70)
    pts = [(math.cos(k * 2.399963) * r * math.sqrt((k + 0.5) / n), math.sin(k * 2.399963) * r * math.sqrt((k + 0.5) / n))
           for k in range(n)]
    assert _pair_checks(pts) < n * (n - 1) // 2 / 10          # at least 10x fewer than all pairs (about 17x)


def test_layout_has_a_time_budget():
    assert "SIM_BUDGET_MS" in SCRIPT and "simSpent >= simBudget" in SCRIPT
    assert re.search(r"simSpent \+= performance\.now\(\) - t0", SCRIPT)


def test_draws_on_demand_not_every_frame():
    assert "requestAnimationFrame(draw)" not in SCRIPT
    assert SCRIPT.count("requestAnimationFrame(") == 1             # only requestDraw() schedules a frame
    assert "if (moving) requestDraw();" in SCRIPT


def test_edges_are_batched_and_pixels_capped():
    assert "new Path2D()" in SCRIPT and "ctx.stroke(g.path)" in SCRIPT
    assert "Math.min(window.devicePixelRatio || 1, 2)" in SCRIPT
    assert "devicePixelRatio, 0" not in SCRIPT
