"""tests/common/test_term_resolver_20261221.py -- the one term resolver (2026-12-21): altLabels resolve to the
preferred concept, exactMatch is followed, short capital forms need their capitals, ambiguity is skipped, and the
glossary-only index (the runner's) loads from the tracked files."""
from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "src"))

from common import term_resolver as tr  # noqa: E402


def _idx():
    data = {
        "acronyms": [{"term": "ETX", "expansion": "Example Term Expansion", "definition": "A test acronym.",
                      "scope": "platform", "aliases": []}],
        "platform": [
            {"term": "second brain", "expansion": "second brain", "definition": "The knowledge system.",
             "scope": "platform", "aliases": []},
            {"term": "Jarvis", "expansion": "Jarvis", "definition": "The name for the second brain.",
             "scope": "platform", "aliases": ["Jarvis's notebook"]},
            {"term": "relay", "expansion": "operator relay", "definition": "One reviewed shell block.",
             "scope": "platform", "aliases": []},
        ],
    }
    idx = tr.TermIndex.from_glossary(data)
    idx.apply_exact_matches({"matches": [{"from": "platform:Jarvis", "match": "exactMatch",
                                          "to": "platform:second brain"}]}, tr.ref_to_id)
    return idx


def test_alias_resolves_to_the_preferred_concept():
    hits = tr.resolve_terms("What is in Jarvis's notebook today?", _idx())
    assert [(h.text, h.term.id) for h in hits] == [("Jarvis's notebook", "platform-second-brain")]


def test_longest_match_first_and_each_concept_once():
    hits = tr.resolve_terms("Jarvis, the second brain, and Jarvis again", _idx())
    assert [h.term.id for h in hits] == ["platform-second-brain"]


def test_short_capital_forms_need_their_capitals():
    idx = _idx()
    assert [h.term.id for h in tr.resolve_terms("the ETX value", idx)] == ["acronym-etx"]
    assert tr.resolve_terms("the etx value", idx) == []
    assert [h.term.id for h in tr.resolve_terms("an example term expansion here", idx)] == ["acronym-etx"]


def test_ambiguous_form_is_skipped():
    idx = _idx()
    idx.add(tr.Term(id="other", scheme="domain", pref_label="relay"), ["relay"])
    assert tr.resolve_terms("the relay", idx) == []


def test_ref_to_id_and_concept_id():
    assert tr.ref_to_id("platform:Jarvis") == "platform-jarvis"
    assert tr.ref_to_id("acronyms:ADS-B") == "acronym-ads-b"
    assert tr.ref_to_id("sb:entity_swim") == "entity_swim"


def test_term_lines_and_the_tracked_glossary_index():
    lines = tr.term_lines("Ask Jarvis", _idx())
    assert lines == ["Glossary: Jarvis = second brain: The knowledge system."]
    real = tr.glossary_index()          # the tracked src/common files, as the runner reads them
    hits = tr.resolve_terms("What does Jarvis hold on the TFR?", real)
    assert [h.term.id for h in hits] == ["platform-second-brain", "acronym-tfr"]
    assert tr.resolve_terms("et cetera, was it", real) == []
