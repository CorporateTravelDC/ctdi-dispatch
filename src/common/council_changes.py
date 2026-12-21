"""common/council_changes.py -- "what changed between run A and run B of council X", answered from the
council pilot triples (pilot/councils.ttl on the shared data volume), not from free text (2026-12-21).

Pure Python over the triples (common.turtle_lite), stdlib only, because the runner image copies
src/common/ and nothing else from src/. A run is one contribution of the council that reports checks;
runs are ordered by their creation time (dct:created). Two runs are compared finding by finding on
sb:findingKey: the same key in both runs is the same finding re-checked.

  load_pilot(path)                       -> Pilot (raises OSError / TurtleError)
  Pilot.runs(council_id)                 -> the runs with checks, oldest first
  Pilot.compare(council_id, a=None, b=None)
                                         -> the change report; default b = newest run, a = the run before it
  ask_lines(message, pilot)              -> fact lines for the Ask bar, or [] when the message does not ask
                                            what changed in a council

Rules kept from the council provenance rules: a CHANGED mark is a change, never a refutation; the
report counts marks per run and lists status changes by key; nothing is inferred for a key that one
run does not have.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field

from common import turtle_lite as tl

PILOT_TTL = os.environ.get("SEMANTIC_PILOT_TTL", "/var/lib/corporatetraveldc/semantic/pilot/councils.ttl")
SB = "https://example.com/ns/second-brain/"
RDF_TYPE = tl.RDF + "type"
DCT = "http://purl.org/dc/terms/"
SKOS = "http://www.w3.org/2004/02/skos/core#"
RDFS = "http://www.w3.org/2000/01/rdf-schema#"

_ASK_RE = re.compile(r"\bcouncil[\s:#-]*(?:council-)?([0-9a-f]{6,16})\b", re.I)
_CHANGE_RE = re.compile(r"\b(chang\w*|differ\w*|new since|since the last|what'?s new|re-?check\w*|moved)\b", re.I)


@dataclass
class Run:
    node: str
    account: str
    created: str
    title: str
    checks: dict[str, str] = field(default_factory=dict)     # finding key -> status label

    def counts(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for v in self.checks.values():
            out[v] = out.get(v, 0) + 1
        return dict(sorted(out.items()))


class Pilot:
    def __init__(self, triples):
        self.by_s: dict[str, list[tuple[str, object]]] = {}
        for s, p, o in triples:
            self.by_s.setdefault(s, []).append((p, o))
        self.labels = {s: o.value for s, p, o in triples
                       if p == SKOS + "prefLabel" and isinstance(o, tl.Literal)}
        self.council_of: dict[str, str] = {}
        for s, p, o in triples:
            if p == SB + "partOfCouncil" and isinstance(o, str):
                self.council_of[s] = o
        self._checks = [s for s, p, o in triples if p == RDF_TYPE and o == SB + "Check"]

    def _one(self, s: str, p: str):
        for pp, o in self.by_s.get(s, ()):
            if pp == p:
                return o
        return None

    def _text(self, s: str, p: str) -> str:
        o = self._one(s, p)
        return o.value if isinstance(o, tl.Literal) else (o or "")

    def councils(self) -> list[str]:
        return sorted({c[len(SB + "council-"):] for c in self.council_of.values()})

    def runs(self, council_id: str) -> list[Run]:
        council = SB + "council-" + council_id
        runs: dict[str, Run] = {}
        for k in self._checks:
            contrib = self._one(k, SB + "reportedIn")
            if not isinstance(contrib, str) or self.council_of.get(contrib) != council:
                continue
            finding = self._one(k, SB + "checkOf")
            key = self._text(finding, SB + "findingKey") if isinstance(finding, str) else ""
            status = self._one(k, SB + "checkStatus")
            label = self.labels.get(status, (status or "").rsplit("/", 1)[-1])
            if contrib not in runs:
                creator = self._one(contrib, DCT + "creator") or ""
                runs[contrib] = Run(node=contrib,
                                    account=self._text(creator, RDFS + "label") if creator else "",
                                    created=self._text(contrib, DCT + "created"),
                                    title=self._text(contrib, DCT + "title"))
            if key:
                runs[contrib].checks[key] = label
        return sorted(runs.values(), key=lambda r: (r.created, r.node))

    def compare(self, council_id: str, a: Run | None = None, b: Run | None = None) -> dict:
        runs = self.runs(council_id)
        if b is None:
            b = runs[-1] if runs else None
        if a is None and b is not None:
            before = [r for r in runs if (r.created, r.node) < (b.created, b.node)]
            a = before[-1] if before else None
        out = {"council": council_id, "runs": len(runs), "a": a, "b": b,
               "changes": [], "only_a": [], "only_b": [], "matched": 0}
        if a is None or b is None:
            return out
        for key in sorted(set(a.checks) | set(b.checks)):
            if key in a.checks and key in b.checks:
                out["matched"] += 1
                if a.checks[key] != b.checks[key]:
                    out["changes"].append((key, a.checks[key], b.checks[key]))
            elif key in a.checks:
                out["only_a"].append(key)
            else:
                out["only_b"].append(key)
        return out


def load_pilot(path: str | None = None) -> Pilot:
    with open(path or PILOT_TTL, encoding="utf-8") as f:
        triples, _ = tl.parse(f.read())
    return Pilot(triples)


def _fmt_counts(run: Run) -> str:
    return ", ".join(f"{k} {v}" for k, v in run.counts().items()) or "no marks"


def _fmt_run(run: Run) -> str:
    return f"{run.created or '?'} ({run.account or '?'})"


def report_lines(rep: dict, limit: int = 6) -> list[str]:
    cid, a, b = rep["council"], rep["a"], rep["b"]
    if b is None:
        return [f"Council {cid}: no run with check marks in the pilot data."]
    lines = [f"Council {cid}: {rep['runs']} run(s) with check marks. Newest run {_fmt_run(b)}: {_fmt_counts(b)}."]
    if a is None:
        lines.append(f"Council {cid}: only one run has marks, so there is nothing to compare it with.")
        return lines
    lines.append(f"Council {cid}: compared with the run before it, {_fmt_run(a)} ({_fmt_counts(a)}): "
                 f"{rep['matched']} finding(s) in both, {len(rep['changes'])} status change(s), "
                 f"{len(rep['only_b'])} only in the newer run, {len(rep['only_a'])} only in the older run.")
    for key, was, now in rep["changes"][:limit]:
        lines.append(f"Council {cid}: finding {key}: {was} -> {now}.")
    if len(rep["changes"]) > limit:
        lines.append(f"Council {cid}: {len(rep['changes']) - limit} more status change(s) not listed.")
    lines.append("A CHANGED mark records a change at the source, not a refutation of the earlier finding.")
    return lines


def wants_council_changes(message: str) -> str | None:
    """The council id when the message asks what changed in a council, else None."""
    m = _ASK_RE.search(message or "")
    if m and _CHANGE_RE.search(message or ""):
        return m.group(1).lower()
    return None


def ask_lines(message: str, pilot: Pilot | None) -> list[str]:
    cid = wants_council_changes(message)
    if not cid:
        return []
    if pilot is None:
        return [f"Council {cid}: the council pilot data is not available on this box yet."]
    if cid not in pilot.councils():
        known = [c for c in pilot.councils() if c.startswith(cid)]
        if len(known) != 1:
            return [f"Council {cid}: not in the council pilot data."]
        cid = known[0]
    return report_lines(pilot.compare(cid))
