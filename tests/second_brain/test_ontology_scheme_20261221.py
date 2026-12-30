"""tests/second_brain/test_ontology_scheme_20261221.py -- stage 1 to 4 of the one governed scheme (2026-12-21):
the glossary and the second-brain facets merge into one SKOS scheme with no duplicate concept, every glossary term is
present, the crosswalk links are valid, the generated glossary JSON is current, the glossary outputs and the pamphlet
text do not depend on the new JSON, and the merged Turtle export reads back."""
from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "src"))

from common import term_resolver as tr  # noqa: E402
from common import turtle_lite as tl  # noqa: E402
from second_brain.semantic import export as E  # noqa: E402
from second_brain.semantic.model import normalize  # noqa: E402
from second_brain.semantic.scheme import MATCH_TYPES, MergedScheme, SchemeError, load_scheme  # noqa: E402

SKOS = "http://www.w3.org/2004/02/skos/core#"
SB = "https://example.com/ns/second-brain/"


def _rg():
    spec = importlib.util.spec_from_file_location("render_glossary_20261221", REPO / "scripts" / "render-glossary.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def scheme():
    return load_scheme()


def test_generated_glossary_json_is_current_and_holds_only_glossary_fields():
    rg = _rg()
    data = rg.load(REPO)
    want = rg.render_scheme_json(data)
    assert (REPO / rg.SCHEME_JSON).read_text(encoding="utf-8") == want, "run scripts/render-glossary.py --write"
    js = json.loads(want)
    assert len(js["acronyms"]) == len(data["acronyms"]) and len(js["platform"]) == len(data["platform"])
    for row in js["acronyms"] + js["platform"]:
        assert set(row) == set(rg.SCHEME_FIELDS)


def test_glossary_md_rules_and_pamphlet_do_not_depend_on_the_new_output():
    """The new JSON is a third output. GLOSSARY.md, the rules block and the pamphlet render exactly as before: the
    tracked files match their renderers, and neither renderer reads the scheme JSON."""
    rg = _rg()
    data = rg.load(REPO)
    out = rg.outputs(data)
    assert set(out) == {rg.GLOSSARY_MD, rg.RULES_TXT, rg.SCHEME_JSON}
    assert (REPO / rg.GLOSSARY_MD).read_text(encoding="utf-8") == out[rg.GLOSSARY_MD]
    assert (REPO / rg.RULES_TXT).read_text(encoding="utf-8") == out[rg.RULES_TXT]
    src = (REPO / "scripts" / "render-glossary.py").read_text(encoding="utf-8")
    for fn in ("def render_markdown", "def render_rules", "def render_pamphlet"):
        body = src.split(fn, 1)[1].split("\ndef ", 1)[0]
        assert "SCHEME_JSON" not in body and "render_scheme_json" not in body, fn


def test_every_glossary_term_is_present_as_a_label(scheme):
    missing = [(s, t) for s, t in scheme.glossary_terms() if scheme.concept_for_label(t) is None]
    assert missing == []
    assert len(scheme.glossary_terms()) == len(scheme.glossary["acronyms"]) + len(scheme.glossary["platform"])


def test_no_duplicate_concepts(scheme):
    assert scheme.uncovered_overlaps() == [], "a shared label needs a link in src/common/scheme_crosswalk.json"
    ids = list(scheme.concepts)
    assert len(ids) == len(set(ids))
    # inside one scheme, no two concepts share a normalized prefLabel
    seen: dict[tuple[str, str], str] = {}
    for c in scheme.concepts.values():
        key = (c.scheme, normalize(c.pref_label))
        assert key not in seen, (c.id, seen.get(key))
        seen[key] = c.id


def test_jarvis_folds_into_second_brain(scheme):
    sb = scheme.concepts["platform-second-brain"]
    assert {"Jarvis", "Jarvis's notebook", "Jarvis notebook"} <= set(sb.alt_labels)
    assert "platform-jarvis" not in scheme.concepts
    assert scheme.preferred_id("platform-jarvis") == "platform-second-brain"
    assert scheme.preferred_id("entity_second_brain") == "platform-second-brain"


def test_exact_matches_link_entities_to_glossary_acronyms(scheme):
    links = {(l.source, l.match, l.target) for l in scheme.links}
    assert ("entity_swim", "exactMatch", "acronym-swim") in links
    assert ("acronym-cui", "broadMatch", "compliance_governance") in links
    for l in scheme.links:
        assert l.match in MATCH_TYPES and l.source in scheme.concepts and l.target in scheme.concepts


def test_crosswalk_errors_are_loud(scheme):
    bad = {"matches": [{"from": "platform:no such term", "match": "exactMatch", "to": "platform:relay"}]}
    with pytest.raises(SchemeError):
        MergedScheme(scheme.model, scheme.glossary, bad)
    cyc = {"matches": [{"from": "sb:entity_swim", "match": "exactMatch", "to": "acronyms:SWIM"},
                       {"from": "acronyms:SWIM", "match": "exactMatch", "to": "sb:entity_swim"}]}
    with pytest.raises(SchemeError):
        MergedScheme(scheme.model, scheme.glossary, cyc)
    wrong = {"matches": [{"from": "platform:relay", "match": "closeMatch", "to": "platform:preflight"}]}
    with pytest.raises(SchemeError):
        MergedScheme(scheme.model, scheme.glossary, wrong)


def test_facet_concepts_and_compile_inputs_are_unchanged(scheme):
    """The merge is a view: the model the compile reads has no glossary concept in it."""
    assert all(not c.id.startswith(("platform-", "acronym-")) for c in scheme.model.concepts())
    assert {f.id for f in scheme.model.facets()} == {
        "domain", "genre", "lifecycle", "provenance", "entity", "derivation", "linkage"}


def test_version_bump_is_minor_and_logged(scheme):
    m = scheme.model
    # 2026-12-25: 1.5.0 added industry_legal; 2026-12-26: 1.6.0 added energy_transition; 2026-12-30: 1.7.0 added natural_hazards and science_engineering. The 12-21 one-scheme entry stays in the log; the newest entry must
    # still be a logged, additive minor bump.
    assert m.version == "1.7.0"
    log = m.governance["changelog"]
    assert any(e["version"] == "1.4.0" and "Additive only" in e["change"] for e in log)
    assert log[-1]["version"] == m.version and "Additive only" in log[-1]["change"]
    assert {c["id"] for c in m.raw["check_status"]["concepts"]} == {
        "check_still_true", "check_changed", "check_partly_changed", "check_could_not_recheck"}


def test_merged_turtle_reads_back_with_all_schemes(scheme):
    ttl = E.to_turtle(scheme.model, scheme)
    triples, _ = tl.parse(ttl)
    schemes = {s for s, p, o in triples if p == tl.RDF + "type" and o == SKOS + "ConceptScheme"}
    for sid in ("scheme-platform", "scheme-acronyms", "scheme-domain", "scheme-check-status"):
        assert SB + sid in schemes
    concepts = {s for s, p, o in triples if p == tl.RDF + "type" and o == SKOS + "Concept"}
    assert len(concepts) == len(scheme.concepts) + len(scheme.model.raw["check_status"]["concepts"])
    narrower = {(s, o) for s, p, o in triples if p == SKOS + "narrower"}
    assert (SB + "aviation", SB + "advanced_air_mobility") in narrower
    assert any(p == SKOS + "exactMatch" for _s, p, _o in triples)
    assert any(p == SKOS + "member" for _s, p, _o in triples)
    props = {s for s, p, o in triples if p == "http://www.w3.org/2000/01/rdf-schema#subPropertyOf"}
    assert SB + "fm-contribution-account" in props


def test_old_turtle_is_unchanged_without_a_scheme(scheme):
    old = E.to_turtle(scheme.model)
    assert "scheme-platform" not in old and old.count(" a skos:Concept ;") == len(scheme.model.concepts())


def test_one_resolver_for_context_pack_and_index(scheme):
    pack = E.to_context_pack(scheme.model, budget=1000, question="Ask Jarvis about the relay", scheme=scheme)
    assert "**Terms in the question**" in pack and "`platform-second-brain`" in pack and "`platform-relay`" in pack
    assert tr.normalize("ADS-B") == normalize("ADS-B")
    plain = E.to_context_pack(scheme.model, budget=1000)
    assert "Terms in the question" not in plain


def test_no_identifier_shapes_in_the_new_tracked_json():
    for rel in ("src/common/scheme_crosswalk.json",):
        text = (REPO / rel).read_text(encoding="utf-8")
        assert not re.search(r"\bctdc-agent-[a-z]", text)
        assert not re.search(r"(?<![0-9.])\d{1,3}(?:\.\d{1,3}){3}(?![0-9.])", text)
