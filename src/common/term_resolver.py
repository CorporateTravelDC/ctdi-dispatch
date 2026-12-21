"""common/term_resolver.py -- resolve the words in a question to the preferred concepts of the one governed
scheme (2026-12-21, pipeline stage 6, "the ontology reasons, the model words it").

ONE function does the resolution for every caller: resolve_terms(text, index). The callers are
  * second_brain.semantic.export.to_context_pack(question=...)  -- the model's context pack, and
  * the runner's Ask bar (src/runner/main.py, behind ASK_ONTOLOGY)  -- the glossary lines in the prompt.

An index maps each surface form (prefLabel, altLabel, expansion) to a concept, and each concept to its
preferred concept (the end of its exactMatch link, second_brain.semantic.scheme). So "Jarvis" and
"Jarvis's notebook" both resolve to "second brain", and "SWIM" in a question resolves to the glossary
acronym, which the scheme prefers over the vault entity of the same name.

Pure and stdlib-only: the runner image copies src/common/ and nothing from src/second_brain/. The
default index is built from src/common/glossary_scheme.json, the tracked file that
scripts/render-glossary.py writes from docs/glossary.yaml, so it is in the signed manifest and in every
image. The full merged index (glossary plus the second-brain facets) is built by
second_brain.semantic.scheme.MergedScheme.term_index() with the same TermIndex class.

Matching rules, and why:
  * Longest match first, on whole words (1 to 5 words), left to right; a matched span is not reused.
  * A short all-capital form (up to 5 letters or digits, such as CPS, ET, NAS) matches only with the
    same capital letters. "et" in a sentence is not Eastern Time, and "was" is not a station code.
  * Other forms match without case and without punctuation (the same normalize() rule as the
    second-brain model, so "ADS-B" and "ads b" agree).
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from functools import lru_cache

_HERE = os.path.dirname(os.path.abspath(__file__))
SCHEME_JSON = os.path.join(_HERE, "glossary_scheme.json")
# Authored (not generated): the mapping links between the glossary schemes and the second-brain facets.
CROSSWALK_JSON = os.path.join(_HERE, "scheme_crosswalk.json")
MAX_WORDS = 5
_NORM_RE = re.compile(r"[^a-z0-9]")
_WORD_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9'’.\-/]*")
_SHORT_CAPS_RE = re.compile(r"^[A-Z0-9][A-Z0-9-]{0,5}$")


def normalize(s: str) -> str:
    """Same rule as second_brain.semantic.model.normalize (kept equal by a test)."""
    return _NORM_RE.sub("", (s or "").lower())


def _strict(form: str) -> bool:
    core = form.replace("-", "")
    return bool(_SHORT_CAPS_RE.match(form)) and len(core) <= 5 and any(ch.isalpha() for ch in core)


@dataclass(frozen=True)
class Term:
    id: str                 # concept id, e.g. "platform-jarvis"
    scheme: str             # "platform", "acronyms" or a facet id
    pref_label: str
    definition: str = ""
    expansion: str = ""
    preferred: str = ""     # the concept id this one resolves to (itself when empty)


@dataclass
class TermIndex:
    terms: dict[str, Term] = field(default_factory=dict)
    loose: dict[str, list[str]] = field(default_factory=dict)    # normalized form -> concept ids
    strict: dict[str, list[str]] = field(default_factory=dict)   # exact short capital form -> ids

    def add(self, term: Term, forms) -> None:
        self.terms[term.id] = term
        for f in forms:
            f = str(f or "").strip()
            if not f:
                continue
            if _strict(f):
                bucket = self.strict.setdefault(f, [])
            else:
                n = normalize(f)
                if not n:
                    continue
                bucket = self.loose.setdefault(n, [])
            if term.id not in bucket:
                bucket.append(term.id)

    def preferred(self, cid: str) -> Term:
        seen = set()
        t = self.terms[cid]
        while t.preferred and t.preferred != t.id and t.preferred in self.terms and t.id not in seen:
            seen.add(t.id)
            t = self.terms[t.preferred]
        return t

    def lookup(self, form: str) -> list[Term]:
        """Every preferred concept that `form` names, without duplicates, in a stable order."""
        ids = list(self.strict.get(form.strip(), []))
        if not ids and not _strict(form.strip()):
            ids = list(self.loose.get(normalize(form), []))
        out: list[Term] = []
        for cid in ids:
            p = self.preferred(cid)
            if p not in out:
                out.append(p)
        return sorted(out, key=lambda t: (t.scheme not in ("platform", "acronyms"), t.id))

    def apply_exact_matches(self, crosswalk: dict, ref_to_id) -> None:
        """Point each exactMatch `from` concept at its `to` concept (the preferred one). A link whose ends are
        not both in this index is skipped: the glossary-only index ignores the second-brain ends."""
        for m in crosswalk.get("matches") or []:
            if m.get("match") != "exactMatch":
                continue
            a, b = ref_to_id(m["from"]), ref_to_id(m["to"])
            if a in self.terms and b in self.terms:
                t = self.terms[a]
                self.terms[a] = Term(t.id, t.scheme, t.pref_label, t.definition, t.expansion, preferred=b)

    @classmethod
    def from_glossary(cls, data: dict) -> "TermIndex":
        idx = cls()
        for section in ("acronyms", "platform"):
            for e in data.get(section) or []:
                t = Term(id=concept_id(section, e["term"]), scheme=section, pref_label=e["term"],
                         definition=e.get("definition") or "", expansion=e.get("expansion") or "")
                forms = [e["term"], *(e.get("aliases") or [])]
                if section == "acronyms" and e.get("expansion"):
                    forms.append(e["expansion"])
                idx.add(t, forms)
        return idx


def ref_to_id(ref: str) -> str:
    """A crosswalk reference to a concept id: "platform:Jarvis" -> "platform-jarvis",
    "acronyms:SWIM" -> "acronym-swim", "sb:entity_swim" -> "entity_swim"."""
    scheme, _, name = ref.partition(":")
    if scheme in ("platform", "acronyms"):
        return concept_id(scheme, name)
    if scheme == "sb":
        return name
    raise ValueError(f"unknown crosswalk reference {ref!r}")


def concept_id(section: str, term: str) -> str:
    """The sb: local name of a glossary concept: "platform-jarvis", "acronym-ads-b". Stable, ASCII only."""
    slug = re.sub(r"[^a-z0-9]+", "-", term.lower()).strip("-") or "x"
    return ("acronym-" if section == "acronyms" else "platform-") + slug


@dataclass(frozen=True)
class Match:
    text: str        # the words as written in the question
    term: Term       # the preferred concept


def resolve_terms(text: str, index: TermIndex, limit: int = 6) -> list[Match]:
    """The preferred concepts named in `text`, in the order they appear, at most `limit`, each once.
    An ambiguous form (two preferred concepts) is skipped, never guessed."""
    words = [(m.group(0).rstrip(".-/"), m.start()) for m in _WORD_RE.finditer(text or "")]
    out: list[Match] = []
    used: set[str] = set()
    i = 0
    while i < len(words) and len(out) < limit:
        hit = None
        for n in range(min(MAX_WORDS, len(words) - i), 0, -1):
            span = " ".join(w for w, _ in words[i:i + n])
            found = index.lookup(span)
            if len(found) == 1:
                hit = (n, span, found[0])
                break
        if hit:
            n, span, term = hit
            if term.id not in used:
                used.add(term.id)
                out.append(Match(span, term))
            i += n
        else:
            i += 1
    return out


@lru_cache(maxsize=2)
def _load_json(path: str, mtime: float) -> dict:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def glossary_index(path: str | None = None, crosswalk_path: str | None = None) -> TermIndex:
    """The index over the tracked glossary scheme plus the crosswalk's glossary-to-glossary exact matches.
    Raises OSError / ValueError when a file is missing or bad; callers behind a feature flag catch that and
    carry on without term lines."""
    p = path or SCHEME_JSON
    idx = TermIndex.from_glossary(_load_json(p, os.path.getmtime(p)))
    c = crosswalk_path or CROSSWALK_JSON
    idx.apply_exact_matches(_load_json(c, os.path.getmtime(c)), ref_to_id)
    return idx


def term_lines(text: str, index: TermIndex, limit: int = 4) -> list[str]:
    """Plain lines for a model prompt: 'Glossary: Jarvis = second brain: <definition>'."""
    lines = []
    for m in resolve_terms(text, index, limit=limit):
        t = m.term
        name = t.pref_label if normalize(m.text) == normalize(t.pref_label) else f"{m.text} = {t.pref_label}"
        if t.expansion and normalize(t.expansion) != normalize(t.pref_label):
            name += f" ({t.expansion})"
        lines.append(f"Glossary: {name}: {t.definition}".rstrip(": "))
    return lines
