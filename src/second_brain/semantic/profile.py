"""
second_brain.semantic.profile -- the application profile of the one governed scheme (operator 2026-12-31).

Why: Jessica Talisman, The Ontology Show Ep 2 (https://youtu.be/LOv38GaknYw):
  * 32:48-36:00  an application profile governs the mappings in a multi-system environment. It holds the
                 crosswalks, the vocabularies and shapes in use, the functional requirements (declared early,
                 like competency questions) and the user, literary and organisational warrants.
  * 39:14-40:16  competency questions become queries and evals, and each one names its retrieval type
                 (lookup, subsumption, traversal, inference).
  * 53:56-56:00  SHACL needs governance: 300 constraints that nobody could call live or dead.

profile.json is the profile. This module:
  * validate()        holds the profile to the code: every rule of metadata.RULES has a lifecycle entry and
                      no entry names a rule that does not exist; every node shape of shapes.ttl is listed;
                      every prefix of core.ttl and shapes.ttl is a declared vocabulary; every competency
                      question names a known requirement and retrieval type; every requirement is used.
  * inactive_rules()  the rule ids whose status is deprecated or retired. metadata.blocking_rules() removes
                      them, so only an active rule can refuse a contribution. Any error here gives the empty
                      set: a broken profile never stops a rule from blocking (fail safe = keep blocking).
  * stale()           every rule, shape and question whose last review is older than review.cadence_days.
  * run_competency()  runs each competency question as an offline check against the shipped files
                      (FR-7: no network). "runtime" questions are listed, not run.
  * report()          all of the above, for python3 -m second_brain.semantic --profile-report.

Inference here is application logic over the core's axioms (transitive rdfs:subClassOf and
owl:AllDisjointClasses). No reasoner runs on the box (docs/SECOND_BRAIN_ONTOLOGY_2026-12-21.md).
Imports nothing that needs credentials, like model.py and scheme.py.
"""
from __future__ import annotations

import json
import logging
import os
import re
from datetime import date, datetime, timezone
from functools import lru_cache

log = logging.getLogger(__name__)

_PKG = os.path.dirname(os.path.abspath(__file__))
PROFILE_PATH = os.path.join(_PKG, "profile.json")
CORE_TTL = os.path.join(_PKG, "core.ttl")
SHAPES_TTL = os.path.join(_PKG, "shapes.ttl")
STATUSES = ("active", "deprecated", "retired")
RETRIEVAL = ("lookup", "subsumption", "traversal", "inference")
CHECK_KINDS = ("resolve", "narrower", "top", "disjoint", "subclass", "external", "blocking", "offline", "runtime")

OWL = "http://www.w3.org/2002/07/owl#"
RDF = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"
RDFS = "http://www.w3.org/2000/01/rdf-schema#"
SH = "http://www.w3.org/ns/shacl#"
_PREFIX_RE = re.compile(r"^@prefix\s+([A-Za-z][\w-]*)?:\s*<([^>]+)>", re.M)


@lru_cache(maxsize=4)
def _read(path: str, mtime: float) -> dict:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def load_profile(path: str | None = None) -> dict:
    p = path or PROFILE_PATH
    return _read(p, os.path.getmtime(p))


def inactive_rules(profile: dict | None = None) -> frozenset[str]:
    """Rule ids that never refuse a write (status deprecated or retired). Empty on any error."""
    try:
        prof = profile if profile is not None else load_profile()
        return frozenset(rid for rid, e in (prof.get("rules") or {}).items()
                         if isinstance(e, dict) and e.get("status") in ("deprecated", "retired"))
    except Exception as exc:  # noqa: BLE001 -- fail safe: a broken profile keeps every rule blocking
        log.warning("application profile unreadable (%s); no rule is made inactive", type(exc).__name__)
        return frozenset()


def _prefixes(path: str) -> dict[str, str]:
    with open(path, encoding="utf-8") as f:
        return {(m.group(1) or ""): m.group(2) for m in _PREFIX_RE.finditer(f.read())}


def _date(s: str) -> date | None:
    try:
        return date.fromisoformat(str(s))
    except ValueError:
        return None


def validate(profile: dict | None = None) -> list[str]:
    """Problems that make the profile disagree with the code. Empty means it agrees."""
    from second_brain.semantic import metadata as md
    prof = profile if profile is not None else load_profile()
    out: list[str] = []
    rules = prof.get("rules") or {}
    for rid in sorted(set(md.RULES) - set(rules)):
        out.append(f"rule {rid} has no lifecycle entry")
    for rid in sorted(set(rules) - set(md.RULES)):
        out.append(f"lifecycle entry {rid} names no rule")
    frs = {f["id"] for f in prof.get("functional_requirements") or []}
    used: set[str] = set()
    for kind, table in (("rule", rules), ("shape", prof.get("shapes") or {})):
        for key, e in table.items():
            if e.get("status") not in STATUSES:
                out.append(f"{kind} {key}: status {e.get('status')!r} is not one of {STATUSES}")
            for f in ("since", "reviewed"):
                if _date(e.get(f, "")) is None:
                    out.append(f"{kind} {key}: {f} is not a date")
            if not (e.get("why") or "").strip():
                out.append(f"{kind} {key}: no reason (why)")
            if kind == "rule":
                if e.get("requirement") not in frs:
                    out.append(f"rule {key}: requirement {e.get('requirement')!r} is not declared")
                used.add(e.get("requirement"))
    with open(SHAPES_TTL, encoding="utf-8") as f:
        shapes_text = f.read()
    node_shapes = set(re.findall(r"^(sb:\w+)\s+a\s+sh:NodeShape", shapes_text, re.M))
    listed = set((prof.get("shapes") or {}).keys())
    for s in sorted(node_shapes - listed):
        out.append(f"node shape {s} is not in the profile")
    for s in sorted(listed - node_shapes):
        out.append(f"profile shape {s} is not in shapes.ttl")
    for d, e in (prof.get("documents") or {}).items():
        if e.get("shape") not in node_shapes:
            out.append(f"document {d}: shape {e.get('shape')!r} is not in shapes.ttl")
    declared = {v["prefix"]: v["namespace"] for v in prof.get("vocabularies") or []}
    for path in (CORE_TTL, SHAPES_TTL):
        for pre, ns in _prefixes(path).items():
            if pre and pre not in declared:
                out.append(f"{os.path.basename(path)} uses prefix {pre}: that the profile does not declare")
            elif pre and declared[pre] != ns:
                out.append(f"{os.path.basename(path)} prefix {pre}: is {ns}, the profile says {declared[pre]}")
    seen = set()
    for q in prof.get("competency_questions") or []:
        qid = q.get("id")
        if qid in seen:
            out.append(f"competency question {qid} is listed twice")
        seen.add(qid)
        if q.get("retrieval") not in RETRIEVAL:
            out.append(f"{qid}: retrieval {q.get('retrieval')!r} is not one of {RETRIEVAL}")
        if q.get("requirement") not in frs:
            out.append(f"{qid}: requirement {q.get('requirement')!r} is not declared")
        used.add(q.get("requirement"))
        if (q.get("check") or {}).get("kind") not in CHECK_KINDS:
            out.append(f"{qid}: check kind {(q.get('check') or {}).get('kind')!r} is unknown")
        if _date(q.get("reviewed", "")) is None:
            out.append(f"{qid}: reviewed is not a date")
    for f in sorted(frs - used):
        out.append(f"requirement {f} is used by no rule and no competency question")
    for w in ("user", "literary", "organisational"):
        if not ((prof.get("warrants") or {}).get(w) or "").strip():
            out.append(f"warrant {w} is missing")
    return out


def stale(profile: dict | None = None, today: date | None = None) -> list[tuple[str, str, str]]:
    """(kind, id, reviewed) for every item whose review is older than the cadence."""
    prof = profile if profile is not None else load_profile()
    today = today or datetime.now(timezone.utc).date()
    days = int((prof.get("review") or {}).get("cadence_days", 92))
    out = []
    items = [("rule", k, e) for k, e in (prof.get("rules") or {}).items()]
    items += [("shape", k, e) for k, e in (prof.get("shapes") or {}).items()]
    items += [("question", q.get("id"), q) for q in prof.get("competency_questions") or []]
    for kind, key, e in items:
        d = _date(e.get("reviewed", ""))
        if d is None or (today - d).days > days:
            out.append((kind, key, str(e.get("reviewed"))))
    return out


# ── the core's axioms, for the inference questions ────────────────────────────────────────────────
@lru_cache(maxsize=2)
def _core(mtime: float):
    from common import turtle_lite as tl
    with open(CORE_TTL, encoding="utf-8") as f:
        triples, prefixes = tl.parse(f.read())
    sup: dict[str, set[str]] = {}
    for s, p, o in triples:
        if p == RDFS + "subClassOf":
            sup.setdefault(s, set()).add(o)
    groups = []
    for s, p, o in triples:
        if p == RDF + "type" and o == OWL + "AllDisjointClasses":
            head = next(oo for ss, pp, oo in triples if ss == s and pp == OWL + "members")
            groups.append(frozenset(tl.collection(triples, head)))
    return sup, groups, prefixes


def _expand(curie: str, prefixes: dict[str, str]) -> str:
    pre, _, local = curie.partition(":")
    return prefixes[pre] + local if pre in prefixes else curie


def superclasses(cls_iri: str) -> set[str]:
    """Every superclass of a class by transitive rdfs:subClassOf in core.ttl."""
    sup, _g, _p = _core(os.path.getmtime(CORE_TTL))
    out, todo = set(), [cls_iri]
    while todo:
        for o in sup.get(todo.pop(), ()):
            if o not in out:
                out.add(o)
                todo.append(o)
    return out


def disjoint(a: str, b: str) -> bool:
    """True when the core makes a and b disjoint, directly or through a superclass."""
    _s, groups, _p = _core(os.path.getmtime(CORE_TTL))
    aa, bb = {a} | superclasses(a), {b} | superclasses(b)
    return any(x != y and x in g and y in g for g in groups for x in aa for y in bb)


def _run(check: dict, scheme) -> tuple[bool | None, str]:
    from common import term_resolver as tr
    from second_brain.semantic import metadata as md
    kind = check.get("kind")
    if kind == "resolve":
        got = [m.term.id for m in tr.resolve_terms(check["text"], scheme.term_index())]
        return check["expect"] in got, f"resolved {got}"
    if kind == "narrower":
        got = scheme.narrower(check["concept"])
        return set(check["expect"]) <= set(got), f"narrower {got}"
    if kind == "top":
        cur, seen = check["concept"], set()
        while scheme.concepts.get(cur) and scheme.concepts[cur].broader and cur not in seen:
            seen.add(cur)
            cur = scheme.concepts[cur].broader
        return cur == check["expect"], f"top {cur} after {len(seen)} link(s)"
    if kind in ("disjoint", "subclass"):
        _s, _g, prefixes = _core(os.path.getmtime(CORE_TTL))
        if kind == "disjoint":
            got = disjoint(_expand(check["a"], prefixes), _expand(check["b"], prefixes))
            return got is bool(check["expect"]), f"disjoint={got}"
        sups = superclasses(_expand(check["sub"], prefixes))
        want = {_expand(c, prefixes) for c in check["expect"]}
        return want <= sups, f"{len(want & sups)} of {len(want)} superclasses found"
    if kind == "external":
        got = [l.target for l in scheme.external_for(check["concept"])]
        return check["expect"] in got, f"external {got}"
    if kind == "blocking":
        active = {r for r in md.CONTRIBUTION_RULES} - inactive_rules()
        got = md.parse_blocking(None) - inactive_rules()
        return got == active, f"{len(got)} rule(s) block by default"
    if kind == "offline":
        from common import turtle_lite as tl
        with open(CORE_TTL, encoding="utf-8") as f:
            triples, _p = tl.parse(f.read())
        imports = [o for _s, p, o in triples if p == OWL + "imports"]
        return not imports, f"{len(imports)} owl:imports"
    if kind == "runtime":
        return None, f"runtime only: {check.get('command')}"
    return False, f"unknown check kind {kind!r}"


def run_competency(profile: dict | None = None, scheme=None) -> list[dict]:
    from second_brain.semantic.scheme import load_scheme
    prof = profile if profile is not None else load_profile()
    scheme = scheme or load_scheme()
    out = []
    for q in prof.get("competency_questions") or []:
        try:
            ok, detail = _run(q.get("check") or {}, scheme)
        except Exception as exc:  # noqa: BLE001 -- one broken question must not hide the others
            ok, detail = False, f"error {type(exc).__name__}: {exc}"
        out.append({"id": q.get("id"), "question": q.get("question"), "retrieval": q.get("retrieval"),
                    "ok": ok, "detail": detail})
    return out


def report(today: date | None = None) -> dict:
    prof = load_profile()
    cq = run_competency(prof)
    return {"version": prof.get("version"), "problems": validate(prof), "stale": stale(prof, today),
            "inactive_rules": sorted(inactive_rules(prof)), "competency": cq,
            "competency_failed": [c["id"] for c in cq if c["ok"] is False],
            "competency_runtime": [c["id"] for c in cq if c["ok"] is None]}
