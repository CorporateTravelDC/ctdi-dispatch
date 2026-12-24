"""
second_brain.semantic.note_concepts -- the sb: concepts of ONE note, for its front matter (operator 2026-12-23:
"every note to have the front matter, so it is easier and quicker to index, and the vocabulary gaps close").

The semantic compile (compile.assign) files every note in the index against the 108 concepts of the one governed
scheme (49 ontology concepts in seven facets, plus the lexicon entities). This module applies the SAME rules to a
single note's own text and path, with no database, so a note can carry its concepts in its front matter:

  tag_exact        each front-matter tag, normalised, against every concept's surface forms
  path_prefix      the vault path against each concept's observed_as.vault_paths
  ingest_method    the front matter's ingest_method against each concept's observed_as.ingest_methods
  title_entity     the lexicon patterns over the TITLE only (body matching stays retrofit_links.py's job)
  broader_closure  every ancestor of a directly assigned concept

The compile stays the authority: this is a view written into the note, marked `concepts_inferred: true`, so a
reader, an indexer or the atlas can use it without a database round trip. Deterministic: the same note and the
same scheme give the same list, sorted by concept id.
"""
from __future__ import annotations

import os
import re
from functools import lru_cache

from common import frontmatter
from second_brain.semantic import model as _model

MAX_CONCEPTS = 16


def enabled() -> bool:
    """FRONTMATTER_CONCEPTS=0|off|false turns the writer path off; anything else (or unset) leaves it on."""
    return os.environ.get("FRONTMATTER_CONCEPTS", "1").strip().lower() not in ("0", "off", "false", "no")


@lru_cache(maxsize=1)
def _index():
    m = _model.load()
    by_form: dict[str, set[str]] = {}
    path_rules: list[tuple[str, str]] = []
    ingest_rules: list[tuple[str, str]] = []
    for c in m.concepts():
        for f in c.surface_forms():
            n = _model.normalize(f)
            if n:
                by_form.setdefault(n, set()).add(c.id)
        for p in c.observed_as.get("vault_paths", []) or []:
            path_rules.append((p.rstrip("*"), c.id))
        for im in c.observed_as.get("ingest_methods", []) or []:
            ingest_rules.append((im, c.id))
    lex = []
    try:
        from second_brain.knowledge_graph.lexicon import LEXICON   # read only
        label_to_cid = {c.observed_as.get("lexicon_label"): c.id for c in m.concepts() if c.observed_as.get("lexicon_label")}
        for label, cid in m.lexicon_crosswalk.items():
            label_to_cid.setdefault(label, cid)
        lex = [(label_to_cid[label], pat) for label, _sub, pat in LEXICON if label in label_to_cid]
    except Exception:  # noqa: BLE001 -- no lexicon means no title_entity rule, never a failure
        lex = []
    return m, by_form, path_rules, ingest_rules, lex


def tags_of(fm: str | None) -> list[str]:
    """Front-matter tags in any of the three forms writers use: a block list, an inline [a, b] list, or a
    comma-separated string."""
    if not fm:
        return []
    m = re.search(r"^tags:[ \t]*\n((?:[ \t]+-[ \t]*.+\n?)+)", fm + "\n", re.M)
    if m:
        return [x.strip().strip("\"'") for x in re.findall(r"-[ \t]*(.+)", m.group(1)) if x.strip()]
    v = frontmatter.field(fm, "tags")
    if not v:
        return []
    v = v.strip()
    if v.startswith("[") and v.endswith("]"):
        v = v[1:-1]
    return [x.strip().strip("\"'") for x in v.split(",") if x.strip()]


def derive(text: str, path: str | None = None) -> list[str]:
    m, by_form, path_rules, ingest_rules, lex = _index()
    fm, _body = frontmatter.split(text or "")
    direct: set[str] = set()
    for t in tags_of(fm):
        direct |= by_form.get(_model.normalize(t), set())
    if path:
        for frag, cid in path_rules:
            if frag and frag in path:
                direct.add(cid)
    ingest = frontmatter.field(fm, "ingest_method")
    if ingest:
        for im, cid in ingest_rules:
            if im == ingest:
                direct.add(cid)
    title = frontmatter.field(fm, "title") or (frontmatter.derive_title(text, fallback=False)[0] or "")
    if title:
        for cid, pat in lex:
            if pat.search(title):
                direct.add(cid)
    out = set(direct)
    for cid in direct:
        out.update(m.closure(cid)[1:])
    return sorted(out)[:MAX_CONCEPTS]


def needs_concepts(text: str) -> bool:
    fm, _ = frontmatter.split(text or "")
    return not (fm and re.search(r"^concepts:", fm, re.M))


def ensure_concepts(text: str, path: str | None = None) -> str:
    """The note with `concepts:` in its front matter. Unchanged when it already has a `concepts:` field (an
    author's own list is never replaced), when no concept applies, or when it has no front matter block (the title
    rule makes one first). The body is never changed."""
    if not isinstance(text, str) or not needs_concepts(text):
        return text
    fm, body = frontmatter.split(text)
    if fm is None:
        return text
    cids = derive(text, path)
    if not cids:
        return text
    block = "concepts:\n" + "".join(f"  - {c}\n" for c in cids) + "concepts_inferred: true"
    return "---\n" + fm.rstrip("\n") + "\n" + block + "\n---\n" + body
