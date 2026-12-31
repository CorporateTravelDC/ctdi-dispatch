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

At contribute time (common.governance.prepare_contribution, called by the signed route in src/web/main.py
and by the agent-gateway tool) every violation is logged, counted and written to the shadow log.
CONTRIBUTION_SHAPES_BLOCKING says which violations also refuse the write (422, naming the rule ids).
2026-12-21b: progressive blocking. The value is "all" (or "1", the old form), or a comma list of rule ids
(RULES below); an unknown id is ignored and logged. 2026-12-21 (operator, after the whole-vault backtest
found all 22 rules CLEAN): unset or empty now means "all", so every rule blocks by default. "0" or "none"
blocks nothing and a narrower comma list blocks only those rules: both are the emergency roll-back.
The 22 rules are 19 contribution rules and 3 note rules; the contribute check runs the 19.

RULE IDS are <shape>.<field>.<check>, for example contribution.title.min. The checks:
  min       a required field is missing or empty
  max       more values than the shape allows
  pattern   the value does not match the pattern of the field
  length    the value is longer than the limit
  hash      content_sha256 does not match the submitted body
  datetime  not a UTC date-time with Z
  date      not a date or a date-time
  draft     the status is not draft

SHADOW LOG: every checked contribution adds one line to SHAPES_SHADOW_DIR/<UTC day>.jsonl (default
/var/lib/corporatetraveldc/semantic/shapes-shadow): the time, the rule ids that failed and the rule ids
that refused the write. Never a value, a title or a path. second_brain.semantic.shapes_backtest reads it
for the daily shadow report and the READY rule.

MAPPING (contribution front matter, written by common.governance.render_contribution):

  field              property                               value
  account            dct:creator, prov:wasAttributedTo      sb:account-<account>; a ctdc-agent-* account
                                                            is a prov:SoftwareAgent, any other a prov:Person
  task               dct:isPartOf                           sb:task-<task>
                     sb:partOfCouncil (council tasks only)  sb:council-<id>
  title              dct:title                              string, at most 200 characters; never empty
                                                            (a missing title becomes draft.<task>.<UTC stamp>)
  title_generated    (not exported)                         "true" when the platform wrote the placeholder title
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
import json
import logging
import os
import re
import threading
import time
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
NOT_EXPORTED = ("request_signature", "title_generated")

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
    rule: str = ""   # the rule id, <shape>.<field>.<check> (RULES)


@dataclass(frozen=True)
class Rule:
    id: str
    kind: str        # "contribution" or "note"
    field: str
    path: str
    check: str
    text: str


CHECKS = {
    "min": "a required field is missing or empty",
    "max": "more values than the shape allows",
    "pattern": "the value does not match the pattern of the field",
    "length": f"the value is longer than {TITLE_MAX} characters",
    "hash": "content_sha256 does not match the submitted body",
    "datetime": "not a UTC date-time with Z",
    "date": "not a date or a date-time",
    "draft": "the status is not draft",
}
# value checks beyond the counts, in the order validate_front_matter() runs them
_VALUE_CHECKS = (("contribution", "account", "pattern"), ("contribution", "task", "pattern"),
                 ("contribution", "title", "length"), ("contribution", "content_sha256", "pattern"),
                 ("contribution", "content_sha256", "hash"), ("contribution", "submitted_at", "datetime"),
                 ("contribution", "status", "draft"), ("note", "created", "date"))


def _build_rules() -> dict[str, Rule]:
    rules: dict[str, Rule] = {}
    for kind, fields in FRONT_MATTER_MAP.items():
        for name, (props, lo, hi) in fields.items():
            if lo > 0:
                rules[f"{kind}.{name}.min"] = Rule(f"{kind}.{name}.min", kind, name, props[0], "min", CHECKS["min"])
            if hi is not None:
                rules[f"{kind}.{name}.max"] = Rule(f"{kind}.{name}.max", kind, name, props[0], "max", CHECKS["max"])
    for kind, name, check in _VALUE_CHECKS:
        rid = f"{kind}.{name}.{check}"
        rules[rid] = Rule(rid, kind, name, FRONT_MATTER_MAP[kind][name][0][0], check, CHECKS[check])
    return dict(sorted(rules.items()))


def rule_id(kind: str, name: str, check: str) -> str:
    rid = f"{kind}.{name}.{check}"
    if rid not in RULES:
        raise KeyError(rid)
    return rid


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
        out.append(Violation(name, props[0], f"{name}: required (min {lo})", rule=f"{kind}.{name}.min"))
    if hi is not None and len(vals) > hi:
        out.append(Violation(name, props[0], f"{name}: at most {hi} value(s), got {len(vals)}",
                             rule=f"{kind}.{name}.max"))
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
                out.append(Violation("account", "dct:creator", "account: not an account name",
                                     rule="contribution.account.pattern"))
        for v in vals["task"]:
            if not TASK_RE.match(v):
                out.append(Violation("task", "dct:isPartOf", "task: must match [a-z0-9][a-z0-9-]{0,63}",
                                     rule="contribution.task.pattern"))
        for v in vals["title"]:
            if len(v) > TITLE_MAX:
                out.append(Violation("title", "dct:title", f"title: longer than {TITLE_MAX} characters",
                                     rule="contribution.title.length"))
        for v in vals["content_sha256"]:
            if not SHA_RE.match(v):
                out.append(Violation("content_sha256", "dct:identifier", "content_sha256: not 64 hex digits",
                                     rule="contribution.content_sha256.pattern"))
            elif body is not None and hashlib.sha256(body.encode("utf-8")).hexdigest() != v:
                out.append(Violation("content_sha256", "dct:identifier", "content_sha256: does not match the body",
                                     rule="contribution.content_sha256.hash"))
        for v in vals["submitted_at"]:
            if not DATETIME_RE.match(v):
                out.append(Violation("submitted_at", "dct:created", "submitted_at: not a UTC date-time with Z",
                                     rule="contribution.submitted_at.datetime"))
        for v in vals["status"]:
            if not v.startswith(STATUS_PREFIX):
                out.append(Violation("status", "bibo:status", "status: a contribution is always a draft",
                                     rule="contribution.status.draft"))
    else:
        for v in vals["created"]:
            if not DATE_OR_DATETIME_RE.match(v):
                out.append(Violation("created", "dct:created", "created: not a date or date-time",
                                     rule="note.created.date"))
    return out


RULES: dict[str, Rule] = _build_rules()
CONTRIBUTION_RULES = tuple(r for r in RULES if RULES[r].kind == "contribution")

# ── progressive blocking (2026-12-21b) ────────────────────────────────────────────────────────────
BLOCKING_ENV = "CONTRIBUTION_SHAPES_BLOCKING"
ALL = "all"
NONE = "none"
_warned_unknown: set[str] = set()


def parse_blocking(value: str | None) -> frozenset[str]:
    """The contribution rule ids that refuse a write. None / "" / "1" / "all" -> every contribution rule (the
    default since 2026-12-21); "0" / "none" -> none (emergency roll-back); else a comma list of rule ids. Unknown
    ids (and note rules, which the route never checks) are dropped and logged once each; they never widen the set."""
    v = (value or "").strip()
    if v.lower() in ("0", NONE):
        return frozenset()
    if v == "" or v.lower() in ("1", ALL):
        return frozenset(CONTRIBUTION_RULES)
    out = set()
    for part in v.split(","):
        rid = part.strip()
        if not rid:
            continue
        if rid in CONTRIBUTION_RULES:
            out.add(rid)
        elif rid not in _warned_unknown:
            _warned_unknown.add(rid)
            log.warning("metadata shapes: %s names an unknown contribution rule id; ignored", BLOCKING_ENV)
    return frozenset(out)


def blocking_rules() -> frozenset[str]:
    """The rule ids that block now, read from the environment at each call (no restart is needed). Unset means
    every rule. 2026-12-31: a rule whose application-profile status is deprecated or retired never blocks
    (rule lifecycle, profile.json). An unreadable profile removes nothing, so every listed rule still blocks."""
    from second_brain.semantic.profile import inactive_rules
    return parse_blocking(os.getenv(BLOCKING_ENV)) - inactive_rules()


def blocking_violations(violations: list[Violation], rules: frozenset[str] | None = None) -> list[Violation]:
    """The violations that refuse the write: those whose rule id is in the blocking set."""
    rules = blocking_rules() if rules is None else rules
    return [v for v in violations if v.rule in rules]


def blocking_value(rule_ids) -> str:
    """The exact CONTRIBUTION_SHAPES_BLOCKING value for a set of rule ids ("all" when it is every rule)."""
    ids = sorted(set(rule_ids) & set(CONTRIBUTION_RULES))
    if ids and set(ids) == set(CONTRIBUTION_RULES):
        return ALL
    return ",".join(ids) if ids else "0"


# ── counters and the shadow log (contribute-time validation) ──────────────────────────────────────
_LOCK = threading.Lock()
COUNTS = {"checked": 0, "with_violations": 0, "violations": 0, "refused": 0}
SHADOW_DIR_DEFAULT = "/var/lib/corporatetraveldc/semantic/shapes-shadow"


def shadow_dir() -> str:
    return os.environ.get("SHAPES_SHADOW_DIR", SHADOW_DIR_DEFAULT)


def _shadow_append(violations: list[Violation], refused: list[Violation], now: float | None = None) -> None:
    """One JSON line per checked contribution: time and rule ids only. A failure here never blocks a write."""
    now = time.time() if now is None else now
    line = json.dumps({"t": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
                       "rules": sorted({v.rule for v in violations}),
                       "refused": sorted({v.rule for v in refused})}, separators=(",", ":")) + "\n"
    try:
        d = shadow_dir()
        os.makedirs(d, exist_ok=True)
        fd = os.open(os.path.join(d, time.strftime("%Y-%m-%d", time.gmtime(now)) + ".jsonl"),
                     os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o640)
        try:
            os.write(fd, line.encode("utf-8"))
        finally:
            os.close(fd)
    except OSError as e:
        log.warning("metadata shapes: shadow log not written (%s)", type(e).__name__)


def record(violations: list[Violation], where: str, refused: list[Violation] | None = None,
           shadow: bool = False) -> None:
    """Count and log a validation result. Logs rule ids and messages only, never values. shadow=True also
    appends the shadow-log line (the contribute route)."""
    refused = refused or []
    with _LOCK:
        COUNTS["checked"] += 1
        if violations:
            COUNTS["with_violations"] += 1
            COUNTS["violations"] += len(violations)
        if refused:
            COUNTS["refused"] += 1
    if violations:
        log.warning("metadata shapes: %s: %d violation(s): %s; refused by: %s (totals %s)", where, len(violations),
                    "; ".join(f"{v.rule}: {v.message}" for v in violations),
                    ",".join(sorted({v.rule for v in refused})) or "none", dict(COUNTS))
    if shadow:
        _shadow_append(violations, refused)


def check_contribution_doc(doc: str, content: str | None = None,
                           where: str = "workspace-contribute") -> list[Violation]:
    """Parse a rendered contribution, validate it, count and log the result, and add the shadow-log line.
    content is the exact submitted text (for the hash check). Never raises on content. Returns every
    violation; blocking_violations() picks the ones that refuse the write."""
    fields, _body = parse_front_matter(doc)
    v = validate_front_matter(fields, "contribution", body=content)
    record(v, where, refused=blocking_violations(v), shadow=True)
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
