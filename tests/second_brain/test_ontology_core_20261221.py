"""tests/second_brain/test_ontology_core_20261221.py -- stage 5 (2026-12-21): the OWL core loads, and passes the
checks that need no reasoner: every sb: term it uses is declared (here or in the merged scheme), every domain and
range is a declared class, disjointness is stated where the platform rules make it sound, and every custom element
has a label, a comment and a justification (Talisman's rule)."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "src"))

from common import turtle_lite as tl  # noqa: E402
from second_brain.semantic import export as E  # noqa: E402
from second_brain.semantic.scheme import load_scheme  # noqa: E402

SB = "https://example.com/ns/second-brain/"
OWL = "http://www.w3.org/2002/07/owl#"
RDFS = "http://www.w3.org/2000/01/rdf-schema#"
TYPE = tl.RDF + "type"
CLASSES = ("Council", "Contribution", "Finding", "Source", "Check", "Relay", "Decision", "Publication")
PROPERTIES = ("checkedAgainst", "checkStatus", "supersedes", "decidedBy", "partOfCouncil",
              "checkOf", "reportedIn", "statedIn", "findingKey")


@pytest.fixture(scope="module")
def core():
    triples, prefixes = tl.parse((REPO / "src/second_brain/semantic/core.ttl").read_text(encoding="utf-8"))
    return triples, prefixes


def _types(triples, s):
    return {o for ss, p, o in triples if ss == s and p == TYPE}


def test_core_declares_every_required_class_and_property(core):
    triples, _ = core
    for c in CLASSES:
        assert OWL + "Class" in _types(triples, SB + c), c
    for p in PROPERTIES:
        assert _types(triples, SB + p) & {OWL + "ObjectProperty", OWL + "DatatypeProperty"}, p
    assert (SB + "Check", RDFS + "subClassOf", "http://www.w3.org/ns/prov#Activity") in triples


def test_every_custom_element_is_labelled_commented_and_justified(core):
    triples, _ = core
    custom = {s for s, p, o in triples if isinstance(s, str) and s.startswith(SB) and p == TYPE
              and o in (OWL + "Class", OWL + "ObjectProperty", OWL + "DatatypeProperty", OWL + "AnnotationProperty")}
    assert len(custom) >= len(CLASSES) + len(PROPERTIES)
    for s in custom:
        have = {p for ss, p, _o in triples if ss == s}
        assert {RDFS + "label", RDFS + "comment", SB + "justification"} <= have, s


def test_domain_and_range_use_declared_classes(core):
    triples, _ = core
    declared = {s for s, p, o in triples if p == TYPE and o == OWL + "Class"}
    declared |= {tl.XSD + "string"}
    for s, p, o in triples:
        if p in (RDFS + "domain", RDFS + "range"):
            assert o in declared, (s, p, o)
    rng = {s: o for s, p, o in triples if p == RDFS + "range"}
    dom = {s: o for s, p, o in triples if p == RDFS + "domain"}
    assert (dom[SB + "checkedAgainst"], rng[SB + "checkedAgainst"]) == (SB + "Finding", SB + "Source")
    assert dom[SB + "checkStatus"] == SB + "Check"


def test_no_undeclared_terms(core):
    """Every sb: and external IRI used as a class, a property or a type is declared in the core, or (for the
    check-status concepts) in the merged scheme export."""
    triples, _ = core
    declared = {s for s, p, _o in triples if p == TYPE}
    scheme = load_scheme()
    merged, _ = tl.parse(E.to_turtle(scheme.model, scheme))
    declared |= {s for s, p, _o in merged if p == TYPE}
    builtin = (OWL, RDFS, tl.RDF, tl.XSD)
    for s, p, o in triples:
        if not p.startswith(builtin):
            assert p in declared, f"undeclared property {p}"
        if p == TYPE and not o.startswith(builtin):
            assert o in declared, f"undeclared class {o}"
        if p in (RDFS + "subClassOf", RDFS + "subPropertyOf", OWL + "equivalentProperty"):
            assert o in declared, f"undeclared super term {o}"
    assert SB + "scheme-check-status" in declared


def test_disjointness_is_stated_where_sound(core):
    triples, _ = core
    groups = []
    for s, p, o in triples:
        if p == TYPE and o == OWL + "AllDisjointClasses":
            head = next(oo for ss, pp, oo in triples if ss == s and pp == OWL + "members")
            groups.append(set(tl.collection(triples, head)))
    assert {SB + "Council", SB + "Check", SB + "Relay"} in groups
    assert {SB + "Contribution", SB + "Decision", SB + "Publication"} in groups
    for g in groups:
        assert not ({SB + "Finding", SB + "Source"} <= g), "a finding can be checked against a contribution"


def test_commitment_statement_is_present(core):
    triples, _ = core
    onto = [s for s, p, o in triples if p == TYPE and o == OWL + "Ontology"]
    assert len(onto) == 1
    desc = next(o.value for s, p, o in triples if s == onto[0] and p == "http://purl.org/dc/terms/description")
    assert desc.startswith("Ontological commitment.") and "Only the operator publishes." in desc


def test_turtle_lite_reads_labelled_blank_nodes():
    triples, _ = tl.parse('@prefix x: <http://example.com/> .\n_:n1 x:p _:n2 .\n_:n2 x:p "v" .\n')
    assert triples[0] == ("_:ln1", "http://example.com/p", "_:ln2") and triples[1][2] == tl.Literal("v")


def test_turtle_lite_refuses_what_it_does_not_understand():
    with pytest.raises(tl.TurtleError):
        tl.parse("@base <http://example.com/> .\n")
    with pytest.raises(tl.TurtleError):
        tl.parse("x:a x:b x:c .\n")              # undeclared prefix
    with pytest.raises(tl.TurtleError):
        tl.parse('@prefix x: <http://example.com/> .\nx:a x:b """long""" .\n')
