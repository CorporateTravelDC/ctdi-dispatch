"""2026-12-19, graph v3 stage 1: the layout is computed on the box and the browser only draws.

These tests hold the box layout (deterministic, every node placed, no overlap, the anchor rules, linear enough to run in
the build) and the viewer side (it uses the box positions with no simulation, culls to the screen, and has a switch for
each layer). All graph content here is synthetic."""
from __future__ import annotations

import importlib
import math
import re
import time
from pathlib import Path

import pytest

from second_brain.knowledge_graph import layout

ROOT = Path(__file__).resolve().parents[2]
HTML = (ROOT / "src/second_brain/knowledge_graph/viz_template.html").read_text()
SCRIPT = re.findall(r"<script>(.*?)</script>", HTML, re.S)[-1]


def _graph(n_anchor=12, per_anchor=40, loose=30):
    nodes, edges = [], []
    for a in range(n_anchor):
        kind = "hub" if a % 2 else "concept"
        nodes.append({"id": f"{kind}:a{a}", "type": kind, "subtype": "fixture"})
        for m in range(per_anchor * (a % 3 + 1)):
            nid = f"note:folder{m % 3}/a{a}-n{m}.md"
            nodes.append({"id": nid, "type": "note", "subtype": f"folder{m % 3}"})
            edges.append({"source": nid, "target": f"{kind}:a{a}", "weight": 1})
        if a:
            edges.append({"source": f"{kind}:a{a}", "target": nodes[0]["id"], "weight": 1})
    for k in range(loose):
        nodes.append({"id": f"note:loose{k % 2}/l{k}.md", "type": "note", "subtype": f"loose{k % 2}"})
    return nodes, edges


def _copy(nodes):
    return [dict(n) for n in nodes]


def test_every_node_gets_integer_positions_and_the_summary_matches():
    nodes, edges = _graph()
    summary = layout.compute_layout(nodes, edges)
    assert all(isinstance(n["x"], int) and isinstance(n["y"], int) for n in nodes)
    assert summary["computed_on"] == "box" and summary["anchors"] == 12
    assert summary["layer_clusters"] == 2 and summary["unanchored"] == 30
    xs, ys = [n["x"] for n in nodes], [n["y"] for n in nodes]
    assert summary["bounds"] == [min(xs), min(ys), max(xs), max(ys)]


def test_layout_is_deterministic():
    nodes, edges = _graph()
    a, b = _copy(nodes), _copy(nodes)
    layout.compute_layout(a, edges)
    layout.compute_layout(b, list(reversed(edges)))
    assert [(n["x"], n["y"]) for n in a] == [(n["x"], n["y"]) for n in b]


def test_no_two_nodes_overlap_and_groups_stay_apart():
    nodes, edges = _graph()
    layout.compute_layout(nodes, edges)
    pts = [(n["x"], n["y"]) for n in nodes]
    closest = min(math.dist(p, q) for i, p in enumerate(pts) for q in pts[i + 1:])
    assert closest >= 10
    # members of different anchors never sit closer than members of the same anchor
    own = {n["id"]: n["id"].split("-")[0].split("/")[-1] for n in nodes if "-n" in n["id"]}
    by = {n["id"]: n for n in nodes}
    a0 = [by[i] for i, g in own.items() if g == "a0"]
    a1 = [by[i] for i, g in own.items() if g == "a1"]
    cross = min(math.dist((p["x"], p["y"]), (q["x"], q["y"])) for p in a0 for q in a1)
    assert cross >= layout.GAP


def test_a_note_joins_its_strongest_anchor_and_a_tie_goes_to_the_more_specific_one():
    nodes = [{"id": "concept:broad", "type": "concept"}, {"id": "concept:narrow", "type": "concept"},
             {"id": "hub:entity", "type": "hub"}]
    edges = []
    for k in range(20):                                   # the broad concept has many links
        nodes.append({"id": f"note:bulk{k}.md", "type": "note"})
        edges.append({"source": f"note:bulk{k}.md", "target": "concept:broad", "weight": 1})
    nodes += [{"id": "note:tie.md", "type": "note"}, {"id": "note:strong.md", "type": "note"}]
    edges += [{"source": "note:tie.md", "target": "concept:broad", "weight": 1},
              {"source": "note:tie.md", "target": "concept:narrow", "weight": 1},
              {"source": "note:strong.md", "target": "concept:broad", "weight": 1},
              {"source": "note:strong.md", "target": "hub:entity", "weight": 3}]
    layout.compute_layout(nodes, edges)
    by = {n["id"]: n for n in nodes}

    def nearest(nid):
        anchors = ("concept:broad", "concept:narrow", "hub:entity")
        return min(anchors, key=lambda a: math.dist((by[nid]["x"], by[nid]["y"]), (by[a]["x"], by[a]["y"])))

    assert nearest("note:tie.md") == "concept:narrow"
    assert nearest("note:strong.md") == "hub:entity"


def test_a_note_linked_only_to_notes_joins_its_neighbours_anchor():
    nodes = [{"id": "hub:h", "type": "hub"}, {"id": "note:a.md", "type": "note"}, {"id": "note:b.md", "type": "note"}]
    edges = [{"source": "note:a.md", "target": "hub:h", "weight": 1},
             {"source": "note:b.md", "target": "note:a.md", "weight": 1}]
    summary = layout.compute_layout(nodes, edges)
    assert summary["anchored_one_hop"] == 1 and summary["unanchored"] == 0


def test_layout_is_fast_enough_for_the_build():
    nodes, edges = _graph(n_anchor=60, per_anchor=20, loose=600)       # about 3,000 nodes
    t0 = time.perf_counter()
    layout.compute_layout(nodes, edges)
    assert time.perf_counter() - t0 < 5.0


def test_build_writes_the_layout_into_graph_json(monkeypatch):
    monkeypatch.setenv("NEXTCLOUD_ADMIN_USER", "fixture")
    bg = importlib.import_module("second_brain.knowledge_graph.build_graph")
    monkeypatch.setattr(bg, "_load_semantic", lambda existing, required=False, snapshot=None: ({}, []))
    paths = ["01-Sources/a.md", "01-Sources/b.md"]
    graph = bg.build(paths, {"01-Sources/a.md": "# A\n[[b]]\n", "01-Sources/b.md": "# B\n"})
    assert graph["meta"]["layout"]["computed_on"] == "box"
    assert "seconds" in graph["meta"]["layout"]
    assert all(isinstance(n["x"], int) and isinstance(n["y"], int) for n in graph["nodes"])


def test_viewer_uses_box_positions_and_runs_no_simulation():
    assert "const PRELAID = !!(meta.layout && nodes.every(" in SCRIPT
    assert "let alpha = PRELAID ? 0 : 1;" in SCRIPT                  # tick() returns at once: no simulation
    assert "if (!PRELAID) {" in SCRIPT                                # the seed and drag-reheat are fallback only
    assert "meta.layout.bounds" in SCRIPT                             # the view fits the layout on load
    assert "minK = Math.min(0.12, view.k);" in SCRIPT and "Math.max(minK, view.k * f)" in SCRIPT


def test_viewer_culls_to_the_screen():
    assert "if (!shown(n) || !inView(n)) continue;" in SCRIPT
    assert "offSameSide(s, t)) continue;" in SCRIPT


def test_viewer_has_a_switch_for_each_layer():
    assert 'b.setAttribute("aria-pressed"' in SCRIPT
    assert '"node:" + t' in SCRIPT and '"edge:" + o' in SCRIPT
    assert "meta.layout.layers_off" in SCRIPT                        # the build sets which layers start off
    for use in ("if (!shown(n)) continue;", "shown(n) && (", "!shownEdge(e, s, t)"):
        assert use in SCRIPT                                          # pick, search and edges respect the switches
    # browser storage is optional: both places that touch it are wrapped in try/catch
    assert SCRIPT.count("localStorage.") == 3 and SCRIPT.count("} catch (_) {") == 2
