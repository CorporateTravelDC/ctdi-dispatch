"""tests/second_brain/test_graph_typed_edges_20261221.py -- stage 6 (2026-12-21): every graph edge names its predicate
beside the untyped type and weight; typed edges come from derivation rows, the council pilot and front-matter
supersedes lines; they are added after the layout (no node moves) with their layer off at start; an ad hoc build reads
no database; and the graph build output stays off the public mirror. Synthetic paths only."""
from __future__ import annotations

import copy
import importlib
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "src"))


@pytest.fixture
def bg(monkeypatch):
    monkeypatch.setenv("NEXTCLOUD_ADMIN_USER", "fixture")
    mod = importlib.import_module("second_brain.knowledge_graph.build_graph")
    monkeypatch.setattr(mod, "_load_semantic", lambda existing, required=False, snapshot=None: ({}, []))
    return mod


PATHS = ["01-Sources/a.md", "01-Sources/b.md", "01-Sources/c.md", "03-Entities/Hub One.md"]
CONTENTS = {
    "01-Sources/a.md": "# A\n[[b]] and [[Hub One]]\n",
    "01-Sources/b.md": "# B\n",
    "01-Sources/c.md": "---\nsupersedes: a\n---\n# C\n",
    "03-Entities/Hub One.md": "# Hub One\n",
}


def test_every_edge_names_its_predicate(bg):
    g = bg.build(PATHS, CONTENTS, typed_inputs=([], []))
    preds = {(e["source"], e["target"]): e.get("predicate") for e in g["edges"]}
    assert preds[("note:01-Sources/a.md", "note:01-Sources/b.md")] == "dct:references"
    assert preds[("note:01-Sources/a.md", "note:03-Entities/Hub One.md")] == "sb:member_of_hub"
    assert all("weight" in e and "type" in e for e in g["edges"])
    assert g["meta"]["predicate_prefixes"]["prov"] == "http://www.w3.org/ns/prov#"


def test_typed_edges_from_derivations_pilot_and_front_matter(bg):
    prefix = f"{bg.webdav_client.BUSINESS_ROOT}/"
    rows = [(prefix + "01-Sources/b.md", "derives_from", "a"),
            (prefix + "01-Sources/b.md", "leans_on", "free text target"),
            (prefix + "01-Sources/a.md", "preceded_by", "b")]
    pairs = [(prefix + "01-Sources/b.md", prefix + "01-Sources/c.md")]
    g = bg.build(PATHS, CONTENTS, typed_inputs=(rows, pairs))
    typed = {(e["source"], e["target"], e["predicate"], e["rule"]) for e in g["edges"] if e["origin"] == "typed"}
    assert ("note:01-Sources/b.md", "note:01-Sources/a.md", "prov:wasDerivedFrom", "provenance_section") in typed
    assert ("note:01-Sources/b.md", "note:01-Sources/c.md", "prov:wasDerivedFrom", "council_pilot_named_input") in typed
    assert ("note:01-Sources/c.md", "note:01-Sources/a.md", "sb:supersedes", "front_matter_supersedes") in typed
    assert len(typed) == 3, "an unresolved target and a non-derivation relation give no typed edge"
    assert g["meta"]["typed_edges"] == 3
    assert g["meta"]["predicates"]["prov:wasDerivedFrom"] == 2


def test_typed_edges_do_not_move_any_node_and_start_hidden(bg):
    rows = [(f"{bg.webdav_client.BUSINESS_ROOT}/01-Sources/b.md", "derives_from", "a")]
    plain = bg.build(PATHS, copy.deepcopy(CONTENTS), typed_inputs=([], []))
    typed = bg.build(PATHS, copy.deepcopy(CONTENTS), typed_inputs=(rows, []))
    pos = lambda g: {n["id"]: (n["x"], n["y"]) for n in g["nodes"]}  # noqa: E731
    assert pos(plain) == pos(typed)
    assert typed["meta"]["layout"]["layers_off"] == [bg.TYPED_LAYER]


def test_an_ad_hoc_build_reads_no_database(bg, monkeypatch):
    def boom():
        raise AssertionError("typed inputs loaded outside the scheduled build")
    monkeypatch.setattr(bg, "_load_typed_inputs", boom)
    g = bg.build(PATHS, CONTENTS)
    rules = {e["rule"] for e in g["edges"] if e["origin"] == "typed"}
    assert rules == {"front_matter_supersedes"}, "only the note text itself gives typed edges here"


def test_viewer_names_the_typed_layer():
    html = (REPO / "src/second_brain/knowledge_graph/viz_template.html").read_text(encoding="utf-8")
    assert 'typed: "typed: derived from, supersedes (off at start)"' in html
    assert 'e.origin === "typed" ? "typed links"' in html


def test_graph_outputs_and_pilot_stay_off_the_public_mirror():
    src = (REPO / "scripts/scrub-public-tree.py").read_text(encoding="utf-8")
    assert '"src/second_brain/knowledge_graph/graph.json"' in src
    assert '"src/second_brain/knowledge_graph/vault-graph.html"' in src
    tracked = {p.name for p in (REPO / "src").rglob("*.ttl")}
    assert "councils.ttl" not in tracked and "semantic_layer.ttl" not in tracked
