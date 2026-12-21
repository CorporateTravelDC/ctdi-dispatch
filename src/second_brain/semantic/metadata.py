"""
second_brain.semantic.metadata -- pipeline stage 2: the metadata schema of contributions and notes, on
standards (2026-12-21).

Front matter is mapped to Dublin Core Terms (dct:) and PROV-O (prov:), plus bibo:status for the draft
mark. shapes.ttl beside this file holds the same rules as SHACL shapes (sb:ContributionShape,
sb:NoteShape); it is the specification. validate_front_matter() below is the runtime check: a small
hand-written twin of those shapes, because pyshacl and rdflib are in no image and pyshacl costs far
more than this check on the Pi (measured, docs/SECOND_BRAIN_ONTOLOGY_2026-12-21.md, "Load"). A test
reads shapes.ttl and requires that every property path it names is in FRONT_MATTER_MAP and that the
cardinalities agree, so the two cannot drift apart without a failure.

At contribute time the check is NON-BLOCKING (src/web/main.py): a violation is logged and counted, and
the write goes on. CONTRIBUTION_SHAPES_BLOCKING=1 makes a violation refuse the write (422) later, when
the operator decides.

MAPPING (contribution front matter, written by common.governance.render_contribution):

  field              property                               value
  account            dct:creator, prov:wasAttributedTo      sb:account-<account>; a ctdc-agent-* account
                                                            is a prov:SoftwareAgent, any other a prov:Person
  task               dct:isPartOf                           sb:task-<task>
                     sb:partOfCouncil (council tasks only)  sb:council-<id>
  title              dct:title                              string, at most 200 characters
  content_sha256     dct:identifier                         "sha256:<64 hex>"
  submitted_at       dct:created, prov:generatedAtTime      xsd:dateTime, UTC with Z
  status             bibo:status                            bibo status draft (agents never publish)
  request_signature  (not exported)                         a session trace, not metadata about the work
  (vault path)       dct:bibliographicCitation              the vault-relative path, where the file is

Optional fields, for contributions and notes (none is written today; the shapes accept them):
  source             dct:source                             a URL or a citation string
  subject / tags     dct:subject                            sb concepts, resolved through the scheme
  supersedes         sb:supersedes (= dct:replaces)         the path or id of the older item
  is_replaced_by     dct:isReplacedBy                       the path or id of the newer item
  derived_from       prov:wasDerivedFrom                    the path or id of the input
"""
from __future__ import annotations

import hashlib
import logging
import re
import threading
from dataclasses import dataclass

from common import turtle_lite as tl

log = logging.getLogger(__name__)

PREFIXES = {
    "sb": "https://example.com/ns/second-brain/",
    "dct": "http://purl.org/dc/terms/",
    "prov": "http://www.w3.org/ns/prov#",
    "bibo": "http://purl.org/ontology/bibo/",
    "xsd": "http://www.w3.org/2001/XMLSchema#",
    "rdfs": "http://www.w3.org/2000/01/rdf-schema#",
    "skos": "http://www.w3.org/2004/02/skos/core#",
    "owl": "http://www.w3.org/2002/07/owl#",
    "sh": "http://www.w3.org/ns/shacl#",
}
BIBO_DRAFT = "<http://purl.org/ontology/bibo/status/draft>"

# front-matter field -> (properties, min count, max count). The SHACL shapes must agree (test).
FRONT_MATTER_MAP: dict[str, dict] = {
    "contribution": {
        "account": (("dct:creator", "prov:wasAttributedTo"), 1, 1),
        "task": (("dct:isPartOf",), 1, 1),
        "title": (("dct:title",), 1, 1),
        "content_sha256": (("dct:identifier",), 1, 1),
        "submitted_at": (("dct:created", "prov:generatedAtTime"), 1, 1),
        "status": (("bibo:status",), 1, 1),
        "source": (("dct:source",), 0, None),
        "subject": (("dct:subject",), 0, None),
        "supersedes": (("sb:supersedes",), 0, None),
        "is_replaced_by": (("dct:isReplacedBy",), 0, None),
        "derived_from": (("prov:wasDerivedFrom",), 0, None),
    },
    "note": {
        "title": (("dct:title",), 0, 1),
        "created": (("dct:created",), 0, 1),
        "source": (("dct:source",), 0, None),
        "subject": (("dct:subject",), 0, None),
        "supersedes": (("sb:supersedes",), 0, None),
        "is_replaced_by": (("dct:isReplacedBy",), 0, None),
        "derived_from": (("prov:wasDerivedFrom",), 0, None),
    },
}
NOT_EXPORTED = ("request_signature",)

ACCOUNT_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
TASK_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")      # same rule as common.governance._TASK_RE
SHA_RE = re.compile(r"^[0-9a-f]{64}$")
DATETIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z$")
DATE_OR_DATETIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(?:T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)?$")
TITLE_MAX = 200
STATUS_PREFIX = "draft"
_FM_RE = re.compile(r"\A---\n(.*?)\n---\n?", re.S)


@dataclass(frozen=True)
class Violation:
    field: str
    path: str        # the SHACL property path, e.g. "dct:title"
    message: str
    severity: str = "Violation"


def parse_front_matter(text: str) -> tuple[dict[str, list[str]], str]:
    """(fields, body). Flat `key: value` lines only, the form the platform writes; a JSON-quoted value
    (the title) is unquoted. A key may repeat; every value is kept, so a cardinality check can see it."""
    m = _FM_RE.match(text or "")
    if not m:
        return {}, text or ""
    fields: dict[str, list[str]] = {}
    for line in m.group(1).splitlines():
        if not line.strip() or line.lstrip().startswith("#") or ":" not in line:
            continue
        k, _, v = line.partition(":")
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] == '"':
            try:
                import json
                v = json.loads(v)
            except ValueError:
                v = v[1:-1]
        fields.setdefault(k.strip(), []).append(v)
    return fields, text[m.end():]


def _count(fields: dict, name: str, kind: str, out: list[Violation]) -> list[str]:
    props, lo, hi = FRONT_MATTER_MAP[kind][name]
    vals = [v for v in fields.get(name, []) if v != ""]
    if len(vals) < lo:
        out.append(Violation(name, props[0], f"{name}: required (min {lo})"))
    if hi is not None and len(vals) > hi:
        out.append(Violation(name, props[0], f"{name}: at most {hi} value(s), got {len(vals)}"))
    return vals


def validate_front_matter(fields: dict[str, list[str]], kind: str = "contribution",
                          body: str | None = None) -> list[Violation]:
    """The runtime twin of shapes.ttl. kind is "contribution" or "note". body, when given for a
    contribution, is the exact submitted content and is checked against content_sha256 (a rule SHACL core
    cannot state). The rendered file trims trailing newlines, so pass the submitted text, not the file body."""
    if kind not in FRONT_MATTER_MAP:
        raise ValueError(f"unknown kind {kind!r}")
    out: list[Violation] = []
    vals = {name: _count(fields, name, kind, out) for name in FRONT_MATTER_MAP[kind]}
    if kind == "contribution":
        for v in vals["account"]:
            if not ACCOUNT_RE.match(v):
                out.append(Violation("account", "dct:creator", "account: not an account name"))
        for v in vals["task"]:
            if not TASK_RE.match(v):
                out.append(Violation("task", "dct:isPartOf", "task: must match [a-z0-9][a-z0-9-]{0,63}"))
        for v in vals["title"]:
            if len(v) > TITLE_MAX:
                out.append(Violation("title", "dct:title", f"title: longer than {TITLE_MAX} characters"))
        for v in vals["content_sha256"]:
            if not SHA_RE.match(v):
                out.append(Violation("content_sha256", "dct:identifier", "content_sha256: not 64 hex digits"))
            elif body is not None and hashlib.sha256(body.encode("utf-8")).hexdigest() != v:
                out.append(Violation("content_sha256", "dct:identifier", "content_sha256: does not match the body"))
        for v in vals["submitted_at"]:
            if not DATETIME_RE.match(v):
                out.append(Violation("submitted_at", "dct:created", "submitted_at: not a UTC date-time with Z"))
        for v in vals["status"]:
            if not v.startswith(STATUS_PREFIX):
                out.append(Violation("status", "bibo:status", "status: a contribution is always a draft"))
    else:
        for v in vals["created"]:
            if not DATE_OR_DATETIME_RE.match(v):
                out.append(Violation("created", "dct:created", "created: not a date or date-time"))
    return out


# ── counters (non-blocking contribute-time validation) ────────────────────────────────────────────
_LOCK = threading.Lock()
COUNTS = {"checked": 0, "with_violations": 0, "violations": 0}


def record(violations: list[Violation], where: str) -> None:
    """Count and log a validation result. Logs field names and messages only, never values."""
    with _LOCK:
        COUNTS["checked"] += 1
        if violations:
            COUNTS["with_violations"] += 1
            COUNTS["violations"] += len(violations)
    if violations:
        log.warning("metadata shapes: %s: %d violation(s): %s (totals %s)", where, len(violations),
                    "; ".join(v.message for v in violations), dict(COUNTS))


def check_contribution_doc(doc: str, content: str | None = None,
                           where: str = "workspace-contribute") -> list[Violation]:
    """Parse a rendered contribution, validate it, count and log the result. content is the exact
    submitted text (for the hash check). Never raises on content."""
    fields, _body = parse_front_matter(doc)
    v = validate_front_matter(fields, "contribution", body=content)
    record(v, where)
    return v


# ── RDF (Dublin Core Terms + PROV-O) ──────────────────────────────────────────────────────────────

def account_node(account: str) -> tuple[str, str]:
    """(node, prov class) for an account: an agent account is a prov:SoftwareAgent, the operator a prov:Person."""
    node = "sb:account-" + tl.local_name(account)
    return node, ("prov:SoftwareAgent" if account.startswith("ctdc-agent-") else "prov:Person")


def contribution_node(task: str, account: str, stamp: str) -> str:
    return "sb:contribution-" + tl.local_name(f"{task}-{account}-{stamp}", 160)


def council_node(council_id: str) -> str:
    return "sb:council-" + tl.local_name(council_id)


def front_matter_triples(fields: dict[str, list[str]], subject: str, kind: str = "contribution",
                         vault_path: str | None = None) -> list[tuple[str, str, str]]:
    """Triples (Turtle terms) for one item's front matter, by the mapping above. Values that fail
    validation are still exported as written; validation is a separate, counted step."""
    t: list[tuple[str, str, str]] = []
    t.append((subject, "a", "sb:Contribution" if kind == "contribution" else "prov:Entity"))
    if kind == "contribution":
        t.append((subject, "a", "prov:Entity"))
    def vals(name: str) -> list[str]:
        return [v for v in fields.get(name, []) if v != ""]

    for acc in vals("account"):
        node, cls = account_node(acc)
        t += [(subject, "dct:creator", node), (subject, "prov:wasAttributedTo", node),
              (node, "a", cls), (node, "rdfs:label", tl.lit(acc, None))]
    for task in vals("task"):
        t.append((subject, "dct:isPartOf", "sb:task-" + tl.local_name(task)))
        if task.startswith("council-"):
            cn = council_node(task[len("council-"):])
            t += [(subject, "sb:partOfCouncil", cn), (cn, "a", "sb:Council")]
    for title in vals("title"):
        t.append((subject, "dct:title", tl.lit(title)))
    for sha in vals("content_sha256"):
        t.append((subject, "dct:identifier", tl.lit("sha256:" + sha, None)))
    for when in vals("submitted_at") or vals("created"):
        if DATE_OR_DATETIME_RE.match(when):
            dtype = "xsd:dateTime" if "T" in when else "xsd:date"
            t.append((subject, "dct:created", tl.lit(when, None, dtype)))
            if kind == "contribution":
                t.append((subject, "prov:generatedAtTime", tl.lit(when, None, dtype)))
        else:
            t.append((subject, "dct:created", tl.lit(when, None)))
    for status in vals("status"):
        t.append((subject, "bibo:status", BIBO_DRAFT if status.startswith(STATUS_PREFIX)
                  else tl.lit(status, None)))
    for field_name, prop in (("source", "dct:source"), ("supersedes", "sb:supersedes"),
                             ("is_replaced_by", "dct:isReplacedBy"), ("derived_from", "prov:wasDerivedFrom")):
        for v in fields.get(field_name, []):
            if v:
                t.append((subject, prop, tl.lit(v, None)))
    if vault_path:
        t.append((subject, "dct:bibliographicCitation", tl.lit(vault_path, None)))
    return t


def prefix_lines(names=None) -> list[str]:
    return [f"@prefix {p}: <{PREFIXES[p]}> ." for p in (names or PREFIXES)]


def triples_to_turtle(triples: list[tuple[str, str, str]], header: list[str] | None = None) -> str:
    """Group by subject, keep first-seen order, drop exact duplicates."""
    order: list[str] = []
    by: dict[str, list[tuple[str, str]]] = {}
    seen: set[tuple[str, str, str]] = set()
    for s, p, o in triples:
        if (s, p, o) in seen:
            continue
        seen.add((s, p, o))
        if s not in by:
            order.append(s)
            by[s] = []
        by[s].append((p, o))
    lines = list(header or []) + prefix_lines() + [""]
    for s in order:
        lines += tl.block(s, by[s]) + [""]
    return "\n".join(lines).rstrip("\n") + "\n"
