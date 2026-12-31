"""
second_brain.semantic.export -- render the semantic layer into the shapes each
consumer can actually eat.

One governed vocabulary, four renderings. Adding a consumer must never mean
re-authoring the vocabulary; that re-authoring is precisely how this vault
ended up with four vocabularies in the first place.

  to_json()          the resolved, denormalised model -- for other AI systems,
                     future tooling, or anything that would rather parse one
                     file than link a Python package.
  to_turtle()        SKOS/RDF. Concept schemes per facet, skos:prefLabel /
                     altLabel / broader / definition / scopeNote, plus a local
                     sb:inDomain predicate for the entity-to-domain relation
                     (which is deliberately NOT skos:broader -- an entity and a
                     domain are in different schemes, so asserting broader
                     across them would be a modelling lie that a reasoner would
                     happily propagate). Loadable by any triplestore or
                     ontology editor with no knowledge of this platform.
  to_context_pack()  token-budgeted markdown for LLMs.
  write_all()        all three to the shared data volume every container mounts.

2026-12-21 (one governed scheme): to_turtle(), to_json() and to_context_pack() take an optional
`scheme` (second_brain.semantic.scheme.MergedScheme). With it, the Turtle also carries the platform and
acronym schemes from the glossary, the crosswalk mapping links, skos:narrower and skos:hasTopConcept,
the glossary scopes as skos:Collection, the check-status scheme and the Dublin Core / PROV-O mapping of
front matter. Without it, every output is byte-for-byte what it was. write_all() passes the scheme and
also copies the OWL core (core.ttl) and the SHACL shapes (shapes.ttl) to the volume.

WHY THE CONTEXT PACK IS BUDGETED
--------------------------------
The local models are 21 dedicated corporatetraveldc-pi5-* builds, all 3.8B,
with single-model residency on one thermally-governed Pi 5. Context is the
scarcest resource on the box. The pack therefore has a hard character budget
and degrades by DROPPING WHOLE TIERS (entity concepts first, then definitions,
then non-domain facets) rather than truncating mid-sentence -- a half-cut
concept definition is worse than an absent one, because the model will still
confidently act on the fragment.

WHERE THE OUTPUTS GO
--------------------
/var/lib/corporatetraveldc/semantic/ -- the shared data volume every dispatch
container already mounts, chosen for the same reason build_graph.py writes its
live copy there: anything written into the repo tree is baked into container
images at BUILD time (Containerfile's `COPY src/ src/`) and goes stale between
rebuilds. Writing to the volume means a recompile is visible to every running
container immediately, with no rebuild and no restart.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone

from second_brain.semantic.model import SemanticModel, load

_PKG_DIR = os.path.dirname(os.path.abspath(__file__))
CORE_TTL = os.path.join(_PKG_DIR, "core.ttl")
SHAPES_TTL = os.path.join(_PKG_DIR, "shapes.ttl")
PROFILE_JSON = os.path.join(_PKG_DIR, "profile.json")

LIVE_DIR = os.environ.get("SECOND_BRAIN_SEMANTIC_DIR",
                          "/var/lib/corporatetraveldc/semantic")

# Roughly 4 chars/token. 12000 chars is ~3k tokens: comfortably inside the
# brief-class models' prompt headroom alongside their real task payload.
DEFAULT_BUDGET = 12000


def to_json(m: SemanticModel, scheme=None) -> dict:
    out = _to_json(m)
    if scheme is not None:
        out["one_scheme"] = {
            "stats": scheme.stats(),
            "schemes": scheme.schemes(),
            "glossary_concepts": [
                {"id": c.id, "scheme": c.scheme, "pref_label": c.pref_label, "alt_labels": c.alt_labels,
                 "definition": c.definition, "glossary_scope": c.glossary_scope,
                 "preferred": scheme.preferred_id(c.id), "folded": [f["id"] for f in c.folded]}
                for c in sorted(scheme.concepts.values(), key=lambda x: x.id) if c.origin == "glossary"],
            "links": [{"from": l.source, "match": l.match, "to": l.target} for l in scheme.links],
            "check_status": m.raw.get("check_status", {}),
        }
    return out


def _to_json(m: SemanticModel) -> dict:
    return {
        "version": m.version,
        "namespace": m.namespace,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "governance": m.governance,
        "problem_statement": m.problem_statement,
        "assignment_rules": m.assignment_rules,
        "consumers": m.consumers,
        "stats": m.stats(),
        "facets": [
            {"id": f.id, "pref_label": f.pref_label, "definition": f.definition,
             "scope_note": f.scope_note, "polyhierarchy": f.polyhierarchy}
            for f in m.facets()
        ],
        "concepts": [
            {"id": c.id, "facet": c.facet, "pref_label": c.pref_label,
             "definition": c.definition, "scope_note": c.scope_note,
             "broader": c.broader, "in_domain": c.in_domain,
             "related": list(c.related), "source": c.source,
             "entity_subtype": c.entity_subtype,
             "surface_forms": c.surface_forms(),
             "closure": m.closure(c.id)}
            for c in m.concepts()
        ],
        "lexicon_crosswalk": m.lexicon_crosswalk,
        "agents": [vars(a) for a in m.agents()],
        "metrics": [vars(x) for x in m.metrics()],
    }


def _ttl_escape(s: str) -> str:
    return (s or "").replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")


def to_turtle(m: SemanticModel, scheme=None) -> str:
    text = _facet_turtle(m)
    if scheme is None:
        return text
    return text + "\n".join(_scheme_turtle(m, scheme)) + "\n"


def _scheme_turtle(m: SemanticModel, scheme) -> list[str]:
    """The merged part: glossary schemes, mapping links, taxonomy statements, check status, DC/PROV mapping."""
    from common import turtle_lite as tl
    from second_brain.semantic import metadata as md
    p = m.prefix
    out = [
        "# ── one governed scheme (2026-12-21): glossary schemes, mapping links, taxonomy, check status, metadata",
        "@prefix prov: <http://www.w3.org/ns/prov#> .",
        "@prefix xsd:  <http://www.w3.org/2001/XMLSchema#> .",
        "@prefix bibo: <http://purl.org/ontology/bibo/> .",
        "@prefix rdf:  <http://www.w3.org/1999/02/22-rdf-syntax-ns#> .",
        "",
    ]
    for sc in scheme.schemes():
        if sc["origin"] != "glossary":
            continue
        out += tl.block(f"{p}:scheme-{sc['id']}", [
            ("a", "skos:ConceptScheme"), ("skos:prefLabel", tl.lit(sc["pref_label"])),
            ("dct:description", tl.lit(sc["definition"]))]) + [""]
    for c in sorted(scheme.concepts.values(), key=lambda x: x.id):
        if c.origin != "glossary":
            continue
        pairs = [("a", "skos:Concept"), ("skos:inScheme", f"{p}:scheme-{c.scheme}"),
                 ("skos:prefLabel", tl.lit(c.pref_label))]
        pairs += [("skos:altLabel", tl.lit(a)) for a in c.alt_labels if a != c.pref_label]
        if c.definition:
            pairs.append(("skos:definition", tl.lit(c.definition)))
        if c.scope_note:
            pairs.append(("skos:scopeNote", tl.lit(c.scope_note)))
        src = c.source or {}
        if src.get("cite"):
            pairs.append(("dct:bibliographicCitation", tl.lit(src["cite"], None)))
        if src.get("url"):
            pairs.append(("dct:source", f"<{src['url']}>"))
        elif src.get("path"):
            pairs.append(("dct:source", tl.lit(src["path"], None)))
        for f in c.folded:
            pairs.append(("skos:editorialNote", tl.lit(
                f"The glossary term {f['pref_label']} is folded into this concept (exactMatch in one scheme).")))
        out += tl.block(f"{p}:{c.id}", pairs) + [""]
    # taxonomy: narrower (inverse of every broader) and top concepts, for every scheme
    for c in sorted(scheme.concepts.values(), key=lambda x: x.id):
        for n in scheme.narrower(c.id):
            out.append(f"{p}:{c.id} skos:narrower {p}:{n} .")
    for sc in scheme.schemes():
        tops = [c.id for c in scheme.in_scheme(sc["id"]) if not c.broader]
        if tops:
            out += tl.block(f"{p}:scheme-{sc['id']}", [("skos:hasTopConcept", f"{p}:{t}") for t in tops])
            out += [f"{p}:{t} skos:topConceptOf {p}:scheme-{sc['id']} ." for t in tops]
    out.append("")
    # glossary scopes as collections (a view by subject area, not a hierarchy)
    scopes: dict[str, list[str]] = {}
    for c in scheme.concepts.values():
        if c.origin == "glossary" and c.glossary_scope:
            scopes.setdefault(c.glossary_scope, []).append(c.id)
    for sc_name, ids in sorted(scopes.items()):
        out += tl.block(f"{p}:collection-scope-{tl.local_name(sc_name)}", [
            ("a", "skos:Collection"), ("skos:prefLabel", tl.lit(f"Glossary scope {sc_name}"))]
            + [("skos:member", f"{p}:{i}") for i in sorted(ids)]) + [""]
    # mapping links (the authored crosswalk)
    for l in scheme.links:
        prop = "skos:related" if l.match == "related" else f"skos:{l.match}"
        out.append(f"{p}:{l.source} {prop} {p}:{l.target} .")
    out.append("")
    # 2026-12-31: links to open-standard terms (the external crosswalk), as full IRIs
    for x in getattr(scheme, "external_links", []):
        out.append(f"{p}:{x.source} skos:{x.match} <{x.target}> .")
    out.append("")
    # check status scheme
    cs = m.raw.get("check_status") or {}
    if cs.get("concepts"):
        out += tl.block(f"{p}:scheme-check-status", [
            ("a", "skos:ConceptScheme"), ("skos:prefLabel", tl.lit("Check status")),
            ("dct:description", tl.lit(cs.get("definition", "")))]
            + [("skos:hasTopConcept", f"{p}:{c['id']}") for c in cs["concepts"] if not c.get("broader")]) + [""]
        for c in cs["concepts"]:
            pairs = [("a", "skos:Concept"), ("skos:inScheme", f"{p}:scheme-check-status"),
                     ("skos:prefLabel", tl.lit(c["pref_label"]))]
            pairs += [("skos:altLabel", tl.lit(a)) for a in c.get("alt_labels", [])]
            pairs.append(("skos:definition", tl.lit(c.get("definition", ""))))
            if c.get("broader"):
                pairs.append(("skos:broader", f"{p}:{c['broader']}"))
            out += tl.block(f"{p}:{c['id']}", pairs) + [""]
    # Dublin Core / PROV-O mapping of front matter: each front-matter key is a sub-property of the standard ones
    for kind, fields in md.FRONT_MATTER_MAP.items():
        for name, (props, lo, hi) in fields.items():
            card = f"min {lo}" + (f", max {hi}" if hi is not None else "")
            out += tl.block(f"{p}:fm-{kind}-{tl.local_name(name)}", [
                ("a", "rdf:Property"), ("rdfs:label", tl.lit(f"{kind} front matter: {name}")),
                ("rdfs:comment", tl.lit(f"The front-matter key {name} of a {kind} ({card}). Its value maps to the standard properties named by rdfs:subPropertyOf."))]
                + [("rdfs:subPropertyOf", pr) for pr in props]
                + [(f"{p}:justification", tl.lit("Front matter keys are plain words. This property records which standard property each key means."))]) + [""]
    return out


def _facet_turtle(m: SemanticModel) -> str:
    ns = m.namespace
    out: list[str] = [
        "@prefix skos: <http://www.w3.org/2004/02/skos/core#> .",
        "@prefix dct:  <http://purl.org/dc/terms/> .",
        "@prefix owl:  <http://www.w3.org/2002/07/owl#> .",
        "@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .",
        f"@prefix {m.prefix}:   <{ns}> .",
        "",
        f"# Second-brain semantic layer v{m.version}",
        f"# Generated {datetime.now(timezone.utc).isoformat()} by "
        f"second_brain.semantic.export -- do not hand-edit; edit ontology.json.",
        "",
        f"{m.prefix}:inDomain a owl:ObjectProperty ;",
        '    rdfs:label "in domain" ;',
        '    rdfs:comment "Relates an entity to the business domain it belongs '
        'to. Deliberately not skos:broader: entity and domain are separate '
        'concept schemes, so a broader assertion across them would license '
        'false inferences." .',
        "",
    ]

    for f in m.facets():
        out.append(f"{m.prefix}:scheme-{f.id} a skos:ConceptScheme ;")
        out.append(f'    skos:prefLabel "{_ttl_escape(f.pref_label)}"@en ;')
        if f.definition:
            out.append(f'    dct:description "{_ttl_escape(f.definition)}"@en ;')
        if f.scope_note:
            out.append(f'    skos:scopeNote "{_ttl_escape(f.scope_note)}"@en ;')
        out[-1] = out[-1].rstrip(" ;") + " ."
        out.append("")

    for c in m.concepts():
        out.append(f"{m.prefix}:{c.id} a skos:Concept ;")
        out.append(f"    skos:inScheme {m.prefix}:scheme-{c.facet} ;")
        out.append(f'    skos:prefLabel "{_ttl_escape(c.pref_label)}"@en ;')
        for form in c.surface_forms():
            if form != c.pref_label:
                out.append(f'    skos:altLabel "{_ttl_escape(form)}"@en ;')
        if c.definition:
            out.append(f'    skos:definition "{_ttl_escape(c.definition)}"@en ;')
        if c.scope_note:
            out.append(f'    skos:scopeNote "{_ttl_escape(c.scope_note)}"@en ;')
        if c.broader:
            out.append(f"    skos:broader {m.prefix}:{c.broader} ;")
        if c.in_domain:
            out.append(f"    {m.prefix}:inDomain {m.prefix}:{c.in_domain} ;")
        for r in c.related:
            out.append(f"    skos:related {m.prefix}:{r} ;")
        if c.entity_subtype:
            out.append(f'    {m.prefix}:entitySubtype "{c.entity_subtype}" ;')
        out[-1] = out[-1].rstrip(" ;") + " ."
        out.append("")

    return "\n".join(out) + "\n"


def question_terms_block(question: str, scheme) -> list[str]:
    """2026-12-21: the words of a question resolved to preferred concepts (common.term_resolver, the same
    function the Ask bar uses). Placed in the header, so no budget tier drops it."""
    from common.term_resolver import resolve_terms
    hits = resolve_terms(question or "", scheme.term_index())
    if not hits:
        return []
    lines = ["**Terms in the question** (resolved through the one governed scheme):"]
    for h in hits:
        t = h.term
        line = f"- `{h.text}` = **{t.pref_label}** `{t.id}` ({t.scheme})"
        if t.definition:
            line += f": {t.definition}"
        lines.append(line)
    return lines + [""]


def to_context_pack(m: SemanticModel, budget: int = DEFAULT_BUDGET,
                    corpus_facts: dict | None = None, question: str | None = None,
                    scheme=None) -> str:
    """Markdown briefing that teaches any model this vault's vocabulary.

    Written for a reader with no prior knowledge of this platform, because that
    is exactly what a fresh Claude session, a new vendor's agent, and a 3.8B
    local model all are.
    """
    def domain_block(with_defs: bool) -> list[str]:
        lines = ["## Domains — what a note can be ABOUT", ""]
        for c in m.concepts(facet="domain"):
            forms = [f for f in c.surface_forms() if f != c.pref_label][:10]
            lines.append(f"### {c.pref_label}  `{c.id}`")
            if with_defs and c.definition:
                lines.append(c.definition)
            if c.broader:
                lines.append(f"- Part of: **{m.get(c.broader).pref_label}**")
            if forms:
                lines.append(f"- Also written as: {', '.join(forms)}")
            lines.append("")
        return lines

    def facet_block(fid: str, with_defs: bool) -> list[str]:
        f = m.facet(fid)
        lines = [f"## {f.pref_label} — {f.definition}", ""]
        for c in m.concepts(facet=fid):
            forms = [x for x in c.surface_forms() if x != c.pref_label][:6]
            line = f"- **{c.pref_label}** `{c.id}`"
            if forms:
                line += f" — also: {', '.join(forms)}"
            lines.append(line)
            if with_defs and c.definition:
                lines.append(f"  - {c.definition}")
        lines.append("")
        return lines

    def entity_block() -> list[str]:
        lines = ["## Tracked entities (name → domain)", ""]
        by_dom: dict[str, list[str]] = {}
        for c in m.concepts(facet="entity"):
            by_dom.setdefault(c.in_domain or "unassigned", []).append(c.pref_label)
        for dom, names in sorted(by_dom.items()):
            label = m.get(dom).pref_label if m.get(dom) else dom
            lines.append(f"- **{label}**: {', '.join(sorted(names))}")
        lines.append("")
        return lines

    header = [
        f"# Second-Brain Semantic Layer v{m.version}",
        "",
        "The controlled vocabulary for the ctdi-dispatch second-brain vault. "
        "Use it to interpret a note's tags and to choose the right words when "
        "writing one.",
        "",
        "**Why it exists.** The vault grew four independent vocabularies that "
        "name overlapping things, so the same concept appears under several "
        "spellings (`advanced_air_mobility`, `aam`, `evtol`, `vertiport`, "
        "`Advanced Air Mobility`). Every spelling below is equivalent; treat "
        "them as one concept.",
        "",
        "**How to use it.**",
        "- Reading: map any tag you see to its concept `id` here before reasoning about it.",
        "- Writing: prefer the concept `id` as the tag. Never invent a new spelling for a concept that already exists.",
        "- Facets are independent. A note carries at most one genre, one lifecycle state and one provenance, plus any number of domains and entities.",
        "",
    ]
    if corpus_facts:
        header += [
            "**Corpus facts you must not get wrong.**",
            f"- {corpus_facts.get('indexed_documents','?')} indexed documents, but only "
            f"{corpus_facts.get('curated_notes','?')} are curated notes — the rest is raw RSS intake. "
            "Quote the curated figure when describing the vault's size.",
            f"- {corpus_facts.get('triage_backlog','?')} notes are untriaged.",
            "",
        ]

    if question:
        if scheme is None:
            from second_brain.semantic.scheme import load_scheme
            scheme = load_scheme()
        header += question_terms_block(question, scheme)

    footer = [
        "## Provenance rules for anything you assert",
        "",
        "- A note tagged `auto` is model output over feed input, not verified fact. "
        "Attribute it to the producing skill, never to the platform.",
        "- A note tagged `manual` or `authored` was deliberately kept by a human — weight it higher.",
        "- A note tagged `citable` has been cleared by the operator for external use. Nothing else has.",
        "- Raw feed items are evidence, not conclusions.",
        "",
    ]

    # Degradation ladder, most complete first.
    #
    # Ordering is not "biggest block first" -- it is by how badly the reader
    # misbehaves without each part. A live test against
    # corporatetraveldc-pi5-chat at a 6000-char budget exposed the first
    # version of this ladder: it dropped the genre and provenance sections
    # before entity and definition content, so the model was asked for a genre
    # id with no genre vocabulary in front of it and answered with a DOMAIN id
    # instead (inventing `concierge_luxuryty_travel`). Meanwhile the footer
    # went on stating provenance rules for tags the model could no longer see.
    #
    # So: the facet LABEL lists for domain, genre and provenance are the last
    # things to go, because every rule in the footer is expressed in them.
    # Definitions and the entity roster are comparatively decorative -- a
    # reader can still file a note correctly without them.
    tiers = [
        # everything
        lambda: (header + domain_block(True) + facet_block("genre", True)
                 + facet_block("lifecycle", True) + facet_block("provenance", True)
                 + entity_block() + footer),
        # drop non-domain definitions
        lambda: (header + domain_block(True) + facet_block("genre", False)
                 + facet_block("lifecycle", False) + facet_block("provenance", False)
                 + entity_block() + footer),
        # drop the entity roster
        lambda: (header + domain_block(True) + facet_block("genre", False)
                 + facet_block("lifecycle", False) + facet_block("provenance", False)
                 + footer),
        # drop domain definitions -- labels and aliases still present
        lambda: (header + domain_block(False) + facet_block("genre", False)
                 + facet_block("lifecycle", False) + facet_block("provenance", False)
                 + footer),
        # drop lifecycle; keep the three facets the footer's rules refer to
        lambda: (header + domain_block(False) + facet_block("genre", False)
                 + facet_block("provenance", False) + footer),
    ]
    for build in tiers:
        text = "\n".join(build())
        if len(text) <= budget:
            return text
    # Even the smallest tier is over budget. Return it whole rather than
    # truncating: a half-cut concept list is worse than a complete small one,
    # because the reader cannot tell that anything is missing.
    return text


def write_all(out_dir: str | None = None, ontology_path: str | None = None,
              budget: int = DEFAULT_BUDGET,
              corpus_facts: dict | None = None) -> dict:
    from second_brain.semantic.scheme import load_scheme
    scheme = load_scheme(ontology_path)
    m = scheme.model
    out_dir = out_dir or LIVE_DIR
    os.makedirs(out_dir, exist_ok=True)

    paths = {}
    p = os.path.join(out_dir, "semantic_layer.json")
    with open(p, "w", encoding="utf-8") as f:
        json.dump(to_json(m, scheme), f, indent=1)
    paths["json"] = p

    p = os.path.join(out_dir, "semantic_layer.ttl")
    with open(p, "w", encoding="utf-8") as f:
        f.write(to_turtle(m, scheme))
    paths["turtle"] = p

    for name, src in (("core_ttl", CORE_TTL), ("shapes_ttl", SHAPES_TTL), ("profile_json", PROFILE_JSON)):
        p = os.path.join(out_dir, os.path.basename(src))
        with open(src, encoding="utf-8") as fi, open(p, "w", encoding="utf-8") as fo:
            fo.write(fi.read())
        paths[name] = p
    paths["scheme_stats"] = scheme.stats()

    pack = to_context_pack(m, budget=budget, corpus_facts=corpus_facts)
    p = os.path.join(out_dir, "SEMANTIC_LAYER.md")
    with open(p, "w", encoding="utf-8") as f:
        f.write(pack)
    paths["context_pack"] = p
    paths["context_pack_chars"] = len(pack)
    paths["context_pack_budget"] = budget
    return paths
