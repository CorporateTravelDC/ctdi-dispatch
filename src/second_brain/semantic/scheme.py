"""
second_brain.semantic.scheme -- the ONE governed scheme: the platform glossary and the second-brain
semantic layer as one SKOS vocabulary in the sb: namespace (operator decision 2026-12-21: the second
brain is part of the platform, so there is one scheme, not two).

DESIGN: A LOADER MERGE, NOT A FILE MERGE
----------------------------------------
Each term is still authored in exactly one place:

  docs/glossary.yaml              acronyms and platform terms (STE definitions, sources, logic rules).
                                  scripts/render-glossary.py writes src/common/glossary_scheme.json
                                  from it, beside GLOSSARY.md and the rules block.
  src/second_brain/semantic/ontology.json
                                  the seven second-brain facets (domain, genre, lifecycle, provenance,
                                  entity, derivation, linkage), agents, metrics, assignment rules.
  src/common/scheme_crosswalk.json
                                  the authored mapping links between the two (skos:exactMatch,
                                  closeMatch, broadMatch, relatedMatch, related).
  src/common/external_crosswalk.json
                                  2026-12-31: links to terms of open standards (PROV-O, DCMI Type, SKOS,
                                  PKO), written to the export. Resolution never follows them.

MergedScheme reads all three and gives one scheme: one concept scheme per facet, plus "platform" and
"acronyms". Why this design and not "glossary.yaml becomes a generated view":
  * glossary.yaml is the reviewed source of GLOSSARY.md, the persona rules block and every pamphlet,
    with comments, sources and text-lock tests. Generating it would change the authoring path of
    every one of those consumers. This design changes none of their bytes.
  * The second-brain compile (assign(), the semantic_* tables) keeps reading SemanticModel only, so
    no note gets a new concept assignment from this change. The merge is a view for export,
    resolution and the ontology, not a new input to the deterministic compile.
  * The runner and poller images copy src/, never docs/. The generated JSON in src/common/ is in the
    signed manifest and in every image, with no YAML parser needed at run time.

NO DUPLICATE CONCEPTS
---------------------
  * A concept id is unique across every scheme (glossary ids carry a "platform-" / "acronym-" prefix).
  * An exactMatch inside one scheme FOLDS: the "from" concept is not emitted; its labels become
    altLabels of the "to" concept (Jarvis and its aliases become altLabels of "second brain").
  * An exactMatch across schemes links two concepts (one per scheme, standard SKOS); term resolution
    follows it to the "to" concept.
  * Every label that a glossary concept shares with a second-brain concept must have a link in the
    crosswalk. uncovered_overlaps() lists any that do not; the scheme test requires an empty list.

Imports nothing that needs credentials, same constraint as model.py.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from functools import lru_cache

from common import term_resolver as tr
from second_brain.semantic.model import SemanticModel, load, normalize

_SRC = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
GLOSSARY_SCHEME_PATH = os.path.join(_SRC, "common", "glossary_scheme.json")
CROSSWALK_PATH = os.path.join(_SRC, "common", "scheme_crosswalk.json")
EXTERNAL_CROSSWALK_PATH = os.path.join(_SRC, "common", "external_crosswalk.json")
EXTERNAL_MATCH_TYPES = ("exactMatch", "closeMatch", "broadMatch", "narrowMatch", "relatedMatch")

GLOSSARY_SCHEMES = ("platform", "acronyms")
MATCH_TYPES = ("exactMatch", "closeMatch", "broadMatch", "narrowMatch", "relatedMatch", "related")


class SchemeError(RuntimeError):
    """A structurally invalid merge: an unknown reference, a duplicate id, a cycle. Loud on purpose."""


@dataclass
class SchemeConcept:
    id: str
    scheme: str                       # facet id, "platform" or "acronyms"
    pref_label: str
    alt_labels: list[str] = field(default_factory=list)
    definition: str = ""
    scope_note: str = ""
    broader: str | None = None
    expansion: str = ""
    glossary_scope: str = ""          # glossary entries only: aviation, platform, agents, ...
    source: dict | None = None        # glossary entries only: {cite, url} or {cite, path}
    folded: list[dict] = field(default_factory=list)   # glossary entries folded into this one
    origin: str = "ontology"          # "ontology", "lexicon" or "glossary"

    def forms(self) -> list[str]:
        out = [self.pref_label, *self.alt_labels]
        return sorted({f for f in out if f})


@dataclass(frozen=True)
class ExternalLink:
    source: str     # concept id in the merged scheme
    match: str      # one of EXTERNAL_MATCH_TYPES
    target: str     # a full IRI in a namespace of the external crosswalk
    note: str = ""


@dataclass(frozen=True)
class MatchLink:
    source: str     # concept id
    match: str      # one of MATCH_TYPES
    target: str     # concept id
    note: str = ""


class MergedScheme:
    def __init__(self, model: SemanticModel, glossary: dict, crosswalk: dict, external: dict | None = None):
        self.model = model
        self.external = external or {}
        self.external_links: list[ExternalLink] = []
        self.glossary = glossary
        self.crosswalk = crosswalk
        self.version = model.version
        self.namespace = model.namespace
        self.prefix = model.prefix
        self.concepts: dict[str, SchemeConcept] = {}
        self.links: list[MatchLink] = []
        self.folded_ids: dict[str, str] = {}      # folded glossary id -> the id it now lives in
        self._load_facets()
        self._load_glossary()
        self._load_links()
        self._validate()
        self._load_external()

    # ── loading ─────────────────────────────────────────────────────────
    def _add(self, c: SchemeConcept) -> None:
        if c.id in self.concepts:
            raise SchemeError(f"duplicate concept id across schemes: {c.id!r}")
        self.concepts[c.id] = c

    def _load_facets(self) -> None:
        for c in self.model.concepts():
            self._add(SchemeConcept(
                id=c.id, scheme=c.facet, pref_label=c.pref_label,
                alt_labels=[f for f in c.surface_forms() if f != c.pref_label],
                definition=c.definition, scope_note=c.scope_note, broader=c.broader,
                origin=c.source))

    def _load_glossary(self) -> None:
        for section in GLOSSARY_SCHEMES:
            for e in self.glossary.get(section) or []:
                alts = [str(a) for a in e.get("aliases") or []]
                exp = (e.get("expansion") or "").strip()
                if section == "acronyms" and exp and exp != e["term"]:
                    alts.append(exp)
                self._add(SchemeConcept(
                    id=tr.concept_id(section, e["term"]), scheme=section, pref_label=e["term"],
                    alt_labels=sorted(set(alts)), definition=e.get("definition") or "",
                    scope_note=f"Glossary scope: {e.get('scope')}." if e.get("scope") else "",
                    expansion=exp, glossary_scope=e.get("scope") or "", source=e.get("source"),
                    origin="glossary"))

    def _ref(self, ref: str) -> str:
        try:
            cid = tr.ref_to_id(ref)
        except ValueError as exc:
            raise SchemeError(str(exc)) from exc
        if cid not in self.concepts:
            raise SchemeError(f"crosswalk names an unknown concept: {ref!r}")
        return cid

    def _load_links(self) -> None:
        for m in self.crosswalk.get("matches") or []:
            kind = m.get("match")
            if kind not in MATCH_TYPES:
                raise SchemeError(f"unknown match type {kind!r} in {m!r}")
            a, b = self._ref(m["from"]), self._ref(m["to"])
            if a == b:
                raise SchemeError(f"a crosswalk link points at itself: {m!r}")
            ca, cb = self.concepts[a], self.concepts[b]
            if kind == "exactMatch" and ca.scheme == cb.scheme:
                # fold: no duplicate concept inside one scheme
                cb.alt_labels = sorted(set(cb.alt_labels) | set(ca.forms()))
                cb.folded.append({"id": ca.id, "pref_label": ca.pref_label, "definition": ca.definition,
                                  "source": ca.source})
                self.folded_ids[a] = b
                del self.concepts[a]
                continue
            if kind == "related" and ca.scheme != cb.scheme:
                raise SchemeError(f"'related' is for one scheme only; use relatedMatch: {m!r}")
            if kind != "related" and kind != "exactMatch" and ca.scheme == cb.scheme:
                raise SchemeError(f"{kind} links two schemes; use 'related' inside one: {m!r}")
            self.links.append(MatchLink(a, kind, b, m.get("note", "")))

    def _validate(self) -> None:
        for a, b in self.folded_ids.items():
            if b not in self.concepts:
                raise SchemeError(f"{a!r} folds into {b!r}, which was itself folded")
        pref: dict[str, str] = {}
        for link in self.links:
            if link.match == "exactMatch":
                if link.source in pref:
                    raise SchemeError(f"{link.source!r} has two preferred concepts")
                pref[link.source] = link.target
        for start in pref:
            seen, cur = {start}, pref[start]
            while cur in pref:
                if cur in seen:
                    raise SchemeError(f"exactMatch cycle through {start!r}")
                seen.add(cur)
                cur = pref[cur]

    def _load_external(self) -> None:
        """2026-12-31: links to open-standard terms (external_crosswalk.json). The source is a known concept
        (a folded id moves to the concept it lives in), the target a full IRI in a declared namespace."""
        spaces = tuple((self.external.get("namespaces") or {}).values())
        seen = set()
        for m in self.external.get("matches") or []:
            kind = m.get("match")
            if kind not in EXTERNAL_MATCH_TYPES:
                raise SchemeError(f"unknown external match type {kind!r} in {m!r}")
            try:
                cid = tr.ref_to_id(m["from"])
            except ValueError as exc:
                raise SchemeError(str(exc)) from exc
            cid = self.folded_ids.get(cid, cid)
            if cid not in self.concepts:
                raise SchemeError(f"external crosswalk names an unknown concept: {m['from']!r}")
            iri = m.get("to") or ""
            if not any(iri.startswith(ns) and len(iri) > len(ns) for ns in spaces):
                raise SchemeError(f"external target is not in a declared namespace: {iri!r}")
            if any(ch in iri for ch in ' <>"{}|^`\\'):
                raise SchemeError(f"external target is not a plain IRI: {iri!r}")
            if not (m.get("note") or "").strip():
                raise SchemeError(f"external link has no note: {m!r}")
            key = (cid, kind, iri)
            if key in seen:
                raise SchemeError(f"duplicate external link: {m!r}")
            seen.add(key)
            self.external_links.append(ExternalLink(cid, kind, iri, m["note"]))

    def external_for(self, cid: str) -> list[ExternalLink]:
        return [l for l in self.external_links if l.source == cid]

    # ── queries ─────────────────────────────────────────────────────────
    def schemes(self) -> list[dict]:
        out = [{"id": f.id, "pref_label": f.pref_label, "definition": f.definition, "origin": "ontology"}
               for f in self.model.facets()]
        out.append({"id": "platform", "pref_label": "Platform terms",
                    "definition": "The platform glossary terms (docs/glossary.yaml, platform section).",
                    "origin": "glossary"})
        out.append({"id": "acronyms", "pref_label": "Acronyms",
                    "definition": "The platform glossary acronyms (docs/glossary.yaml, acronyms section).",
                    "origin": "glossary"})
        return out

    def in_scheme(self, scheme: str) -> list[SchemeConcept]:
        return sorted((c for c in self.concepts.values() if c.scheme == scheme), key=lambda c: c.id)

    def narrower(self, cid: str) -> list[str]:
        return sorted(c.id for c in self.concepts.values() if c.broader == cid)

    def preferred_id(self, cid: str) -> str:
        cid = self.folded_ids.get(cid, cid)
        pref = {l.source: l.target for l in self.links if l.match == "exactMatch"}
        while cid in pref:
            cid = pref[cid]
        return cid

    def glossary_terms(self) -> list[tuple[str, str]]:
        """(section, term) for every glossary entry the scheme covers."""
        return [(s, e["term"]) for s in GLOSSARY_SCHEMES for e in self.glossary.get(s) or []]

    def concept_for_label(self, label: str) -> SchemeConcept | None:
        for c in self.concepts.values():
            if label == c.pref_label or label in c.alt_labels:
                return c
        return None

    def uncovered_overlaps(self) -> list[tuple[str, str, str]]:
        """(glossary concept id, second-brain concept id, shared normalized form) for every shared label
        that the crosswalk does not link. Empty means no duplicates hide in the merge."""
        linked = {frozenset((l.source, l.target)) for l in self.links}
        sb_forms: dict[str, set[str]] = {}
        for c in self.concepts.values():
            if c.origin == "glossary":
                continue
            for f in c.forms():
                sb_forms.setdefault(normalize(f), set()).add(c.id)
        out = []
        for c in self.concepts.values():
            if c.origin != "glossary":
                continue
            ids = {c.id} | {f["id"] for f in c.folded}
            for f in c.forms():
                n = normalize(f)
                for sid in sorted(sb_forms.get(n, ())):
                    if not any(frozenset((g, sid)) in linked for g in ids):
                        out.append((c.id, sid, n))
        return sorted(set(out))

    def term_index(self) -> tr.TermIndex:
        """The full index for resolve_terms(): every concept in every scheme, exactMatch followed."""
        idx = tr.TermIndex()
        for c in sorted(self.concepts.values(), key=lambda x: x.id):
            idx.add(tr.Term(id=c.id, scheme=c.scheme, pref_label=c.pref_label, definition=c.definition,
                            expansion=c.expansion, preferred=self.preferred_id(c.id)), c.forms())
        return idx

    def stats(self) -> dict:
        by: dict[str, int] = {}
        for c in self.concepts.values():
            by[c.scheme] = by.get(c.scheme, 0) + 1
        kinds: dict[str, int] = {}
        for l in self.links:
            kinds[l.match] = kinds.get(l.match, 0) + 1
        return {"version": self.version, "schemes": len(self.schemes()), "concepts": len(self.concepts),
                "concepts_by_scheme": dict(sorted(by.items())), "folded": len(self.folded_ids),
                "links": len(self.links), "links_by_type": dict(sorted(kinds.items())),
                "external_links": len(self.external_links),
                "glossary_terms": len(self.glossary_terms())}


@lru_cache(maxsize=4)
def _read_json(path: str, mtime: float) -> dict:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def load_scheme(ontology_path: str | None = None, glossary_path: str | None = None,
                crosswalk_path: str | None = None, external_path: str | None = None) -> MergedScheme:
    gp = glossary_path or GLOSSARY_SCHEME_PATH
    cp = crosswalk_path or CROSSWALK_PATH
    ep = external_path or EXTERNAL_CROSSWALK_PATH
    external = _read_json(ep, os.path.getmtime(ep)) if os.path.exists(ep) else {}
    return MergedScheme(load(ontology_path), _read_json(gp, os.path.getmtime(gp)),
                        _read_json(cp, os.path.getmtime(cp)), external)
