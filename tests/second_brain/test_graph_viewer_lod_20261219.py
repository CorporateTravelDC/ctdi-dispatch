"""2026-12-19: the fitted graph looked spotty on a phone: the empty space was green and the groups were white.

Measured on a phone-sized simulation of the live graph (fitted zoom about 0.07): a node was a quarter of a pixel, so
its 2 px ring in the surface colour covered it and painted each group white, and the 18,000 concept-tag links filled
every gap with green. These tests hold the level-of-detail rules: a minimum on-screen node size, the ring only when a
node is large enough on screen, and concept-tag links only when zoomed in or for the selected node."""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HTML = (ROOT / "src/second_brain/knowledge_graph/viz_template.html").read_text()
SCRIPT = re.findall(r"<script>(.*?)</script>", HTML, re.S)[-1]


def test_lod_settings_exist():
    m = re.search(r"const MIN_NODE_PX = ([\d.]+), MIN_ANCHOR_PX = ([\d.]+), RING_MIN_PX = ([\d.]+), "
                  r"SEMANTIC_MIN_K = ([\d.]+);", SCRIPT)
    assert m
    node_px, anchor_px, ring_px, sem_k = map(float, m.groups())
    assert 0 < node_px < anchor_px < ring_px                       # rings start above both minimum sizes
    assert 0.07 < sem_k < 1                                         # hidden on a fitted phone view, shown when zoomed


def test_nodes_have_a_minimum_screen_size_and_the_ring_waits_for_it():
    assert "Math.max(radius(n), (n.type === \"note\" ? MIN_NODE_PX : MIN_ANCHOR_PX) / view.k)" in SCRIPT
    assert "if (r * view.k >= RING_MIN_PX) { ctx.lineWidth = 2 / view.k; ctx.strokeStyle = C.surface; ctx.stroke(); }" \
        in SCRIPT
    # the unconditional ring is gone
    assert "\n    ctx.lineWidth = 2 / view.k; ctx.strokeStyle = C.surface; ctx.stroke();" not in SCRIPT


def test_concept_tag_links_wait_for_zoom_or_selection():
    assert ("if (semantic && view.k < SEMANTIC_MIN_K && !(focus && (s.id === selected.id || t.id === selected.id))) "
            "continue;") in SCRIPT
    assert "dotted: semantic (shown when zoomed in)" in SCRIPT
