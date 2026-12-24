"""sb: concepts in a note's front matter (operator 2026-12-23: every note carries its front matter, so the vocabulary
gaps close): second_brain.semantic.note_concepts and the vault writer hook. The concept ids come from the tracked
scheme (ontology.json); every other value is synthetic (docs/SYNTHETIC_FIXTURES.md)."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from second_brain.semantic import model as M  # noqa: E402
from second_brain.semantic import note_concepts as nc  # noqa: E402

DOC = '---\ntitle: "Example note"\ntags: advanced_air_mobility, example-tag\n---\n\n# Example note\n\nBody text.\n'


def test_tags_in_all_three_forms():
    assert nc.tags_of("tags:\n  - a\n  - \"b\"") == ["a", "b"]
    assert nc.tags_of('tags: ["a", "b"]') == ["a", "b"]
    assert nc.tags_of("tags: a, b") == ["a", "b"]
    assert nc.tags_of(None) == [] and nc.tags_of("title: x") == []


def test_a_tag_maps_to_its_concept_and_its_ancestors():
    got = nc.derive(DOC)
    assert "advanced_air_mobility" in got
    m = M.load()
    for anc in m.closure("advanced_air_mobility")[1:]:
        assert anc in got
    assert got == sorted(got) and len(got) <= nc.MAX_CONCEPTS


def test_path_rule_follows_observed_vault_paths():
    m = M.load()
    c = next(c for c in m.concepts() if c.observed_as.get("vault_paths"))
    frag = c.observed_as["vault_paths"][0].rstrip("*")
    doc = '---\ntitle: "Example"\n---\n\nBody.\n'
    assert c.id in nc.derive(doc, path=f"example/{frag}note.md")
    assert nc.derive(doc, path="example/elsewhere/note.md") == []


def test_ensure_adds_block_keeps_body_and_marks_inferred():
    out = nc.ensure_concepts(DOC)
    head, body = out.split("\n---\n", 1)
    assert "concepts:\n  - advanced_air_mobility" in head and head.rstrip().endswith("concepts_inferred: true")
    assert body == DOC.split("\n---\n", 1)[1]
    assert nc.ensure_concepts(out) == out                      # rerun-safe


def test_an_authors_own_concepts_and_no_front_matter_are_left_alone():
    own = '---\ntitle: "Example"\ntags: advanced_air_mobility\nconcepts:\n  - example_concept\n---\n\nBody.\n'
    assert nc.ensure_concepts(own) == own
    bare = "# Example\n\nBody.\n"
    assert nc.ensure_concepts(bare) == bare
    none = '---\ntitle: "Example"\n---\n\nBody.\n'
    assert nc.ensure_concepts(none, path="example/elsewhere/note.md") == none


def test_writer_hook_adds_concepts_and_the_setting_turns_it_off(monkeypatch):
    from second_brain import webdav_client as w
    monkeypatch.delenv("FRONTMATTER_CONCEPTS", raising=False)
    out = w._with_title("example/folder/note.md", DOC, True)
    assert "concepts_inferred: true" in out
    monkeypatch.setenv("FRONTMATTER_CONCEPTS", "0")
    assert "concepts:" not in w._with_title("example/folder/note.md", DOC, True)
    assert w._with_title("example/folder/note.md", DOC, False) == DOC
