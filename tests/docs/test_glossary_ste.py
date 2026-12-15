"""The glossary is written in ASD-STE100 Simplified Technical English (operator 2026-12-15, docs/WRITING_STANDARD.md).

This test checks the rules that a machine can measure, for every definition and every rule's short form:
  - rule 11: a sentence has a maximum of 25 words;
  - rule 14: no semicolons;
  - rule 5: none of "via", "e.g.", "i.e.", "etc.", "utilize", "in order to".
It also checks that the standard is in every pamphlet, through the onboarding template.
"""
from __future__ import annotations

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
MAX_WORDS = 25
BANNED = re.compile(r"\b(via|utili[sz]e[sd]?|in order to)\b|\be\.g\.|\bi\.e\.|\betc\.", re.I)
# a sentence ends at ". " / "? " / "! " (or the end); a dot inside a version, a file name or an abbreviation such as
# "U.S." does not end one
_SPLIT = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9\"(])")


def _texts():
    g = yaml.safe_load((ROOT / "docs/glossary.yaml").read_text())
    for section in ("acronyms", "platform", "rules"):
        for e in g.get(section) or []:
            for field in ("definition", "short"):
                if e.get(field):
                    yield f"{section}:{e['term']}:{field}", e[field]


def _sentences(text: str) -> list[str]:
    return [s for s in _SPLIT.split(text.strip()) if s]


def test_every_sentence_is_25_words_or_fewer():
    long = [(k, len(s.split()), s) for k, t in _texts() for s in _sentences(t) if len(s.split()) > MAX_WORDS]
    assert not long, "\n".join(f"{k}: {n} words: {s}" for k, n, s in long[:20])


def test_no_semicolons():
    bad = [k for k, t in _texts() if ";" in t]
    assert not bad, bad[:20]


def test_no_banned_words():
    bad = [(k, BANNED.search(t).group(0)) for k, t in _texts() if BANNED.search(t)]
    assert not bad, bad[:20]


def test_the_standard_is_in_every_pamphlet():
    tpl = (ROOT / "scripts/agent-segmentation/onboarding-template.md").read_text()
    assert "## Writing standard: ASD-STE100" in tpl and "docs/WRITING_STANDARD.md" in tpl
    assert tpl.index("## Writing standard") < tpl.index("## Don't Do Again")
    std = (ROOT / "docs/WRITING_STANDARD.md").read_text()
    for rule in ("maximum of 25 words", "maximum of 20 words", "Do not use semicolons", "active voice"):
        assert rule in std, rule


def test_the_standard_is_written_to_its_own_rules():
    text = (ROOT / "docs/WRITING_STANDARD.md").read_text()
    prose = "\n".join(l for l in text.splitlines() if not l.startswith("#") and "`" not in l)
    assert ";" not in prose
    for para in re.split(r"\n\s*\n", prose):
        flat = " ".join(x.strip().lstrip("-0123456789. ") for x in para.splitlines())
        for s in _sentences(flat):
            assert len(s.split()) <= MAX_WORDS, s
