"""
second_brain.semantic.pilot -- the council pilot (pipeline stages 5 to 6, 2026-12-21): councils,
contributions, findings and their sb:Check marks as triples of the OWL core (core.ttl).

READ-ONLY against the vault. It runs one SELECT over the vault index (vault_notes_fulltext), the same
index the semantic compile reads, for the contribution files under Series/contributions/council-*/.
It writes one Turtle file on the shared data volume (atomic replace) and never writes the vault, the
index or any semantic_* table.

WHAT IT EXTRACTS, AND THE RULES (deterministic, no model):
  * Council       one per task council-<id>.
  * Contribution  one per file: its front matter through the Dublin Core / PROV-O mapping
                  (metadata.front_matter_triples), with sb:partOfCouncil. When the indexed text has no
                  front matter, account, task and time come from the path
                  (contributions/<task>/<account>/<UTC stamp>-<slug>.md).
  * Finding       one per row of a markdown table that has a status column (a header that names
                  "result" or "status"). Its key (sb:findingKey) is the section code of the heading above
                  the table (A1, B1, C1) or the heading slug, plus "#" and the row number when the table
                  has a "#" column, else the first cell text. The same key in two runs is the same
                  finding re-checked.
  * Source        each URL in a column whose header names "source", "evidence" or "authority"
                  (sb:checkedAgainst).
  * Check         one per finding whose status cell carries a mark of the check-status scheme
                  (ontology.json check_status). One mark gives that concept. Two different marks in one
                  cell give PARTLY CHANGED, and so does a PARTLY mark. The date checked is the first date
                  in the cell, else the contribution date.
  * Derivation    a contribution prov:wasDerivedFrom another contribution of the same council when its
                  text names that file's UTC stamp (the convention of combined reviews: "Fresh audit
                  (model B), 20260101T000000Z").

The front matter of every extracted contribution is also checked against the shapes
(metadata.validate_front_matter); the counts go into the summary, nothing is refused.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from dataclasses import dataclass, field

from common import turtle_lite as tl
from second_brain.semantic import metadata as md

PILOT_DIR = os.environ.get("SEMANTIC_PILOT_DIR", "/var/lib/corporatetraveldc/semantic/pilot")
PILOT_TTL = "councils.ttl"
PILOT_SUMMARY = "councils-summary.json"
PATH_PATTERN = "%/contributions/council-%"

_PATH_RE = re.compile(r"/contributions/(?P<task>council-(?P<cid>[a-z0-9][a-z0-9-]{0,62}))/(?P<account>[a-z0-9][a-z0-9-]{0,63})/"
                      r"(?P<stamp>\d{8}T\d{6}Z)-(?P<slug>[^/]*)\.md$")
_STAMP_RE = re.compile(r"\b(\d{8}T\d{6}Z)\b")
_HEADING_RE = re.compile(r"^(#{2,4})\s+(.*\S)\s*$")
_SECTION_CODE_RE = re.compile(r"^([A-Z]\d{1,2})\b")
_DATE_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")
_URL_RE = re.compile(r"https?://[^\s|,<>\"'`{}\\^]+")
_SEP_RE = re.compile(r"^\|?\s*:?-{3,}")

# mark text -> check-status concept id, longest and most specific first
MARKS = (
    ("COULD NOT RE-CHECK", "check_could_not_recheck"),
    ("PARTLY CHANGED", "check_partly_changed"),
    ("PARTLY TRUE", "check_partly_changed"),
    ("NO CHANGE IS NEEDED", "check_still_true"),
    ("STILL TRUE", "check_still_true"),
    ("CHANGED", "check_changed"),
)
_MARK_RE = re.compile(r"(?<![A-Z-])(?:" + "|".join(re.escape(m) for m, _ in MARKS) + r")(?![A-Z])")
_MARK_ID = dict(MARKS)


@dataclass
class Row:
    key: str
    label: str
    status_cell: str
    sources: list[str] = field(default_factory=list)


@dataclass
class PilotResult:
    councils: dict[str, dict] = field(default_factory=dict)
    contributions: int = 0
    findings: int = 0
    checks: int = 0
    sources: int = 0
    derivations: int = 0
    shape_violations: int = 0
    contributions_with_violations: int = 0
    triples: list[tuple[str, str, str]] = field(default_factory=list)


def _cells(line: str) -> list[str]:
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        s = s[:-1]
    return [c.strip() for c in re.split(r"(?<!\\)\|", s)]


def _slug(text: str, limit: int = 60) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")[:limit].strip("-") or "x"


def _plain(text: str) -> str:
    return re.sub(r"[*`]", "", text or "").strip()


def mark_of(cell: str) -> str | None:
    """The check-status concept id a status cell carries, by the rules in the module docstring."""
    found = {_MARK_ID[m.group(0)] for m in _MARK_RE.finditer(cell or "")}
    if not found:
        return None
    if len(found) == 1:
        return found.pop()
    return "check_partly_changed"


def table_rows(text: str) -> list[Row]:
    """Rows of every markdown table that has a status column, keyed by section and row."""
    lines = (text or "").splitlines()
    out: list[Row] = []
    section = "body"
    i = 0
    while i < len(lines):
        line = lines[i]
        h = _HEADING_RE.match(line)
        if h:
            title = _plain(h.group(2))
            code = _SECTION_CODE_RE.match(title)
            section = code.group(1) if code else _slug(title, 40)
            i += 1
            continue
        if line.lstrip().startswith("|") and i + 1 < len(lines) and _SEP_RE.match(lines[i + 1].strip()):
            header = [_plain(c).lower() for c in _cells(line)]
            status_col = next((n for n, c in enumerate(header) if "result" in c or "status" in c), None)
            src_cols = [n for n, c in enumerate(header) if any(w in c for w in ("source", "evidence", "authority"))]
            num_col = 0 if header and header[0] in ("#", "no", "no.") else None
            label_col = next((n for n in range(len(header))
                              if n != num_col and n != status_col and n not in src_cols), 0)
            i += 2
            while i < len(lines) and lines[i].lstrip().startswith("|"):
                if status_col is not None:
                    cells = _cells(lines[i])
                    if len(cells) > status_col:
                        label = _plain(cells[label_col]) if label_col < len(cells) else ""
                        rk = _plain(cells[num_col]) if num_col is not None else _slug(label)
                        srcs = []
                        for n in src_cols:
                            if n < len(cells):
                                srcs += [u.rstrip(".);:") for u in _URL_RE.findall(cells[n])]
                        out.append(Row(key=f"{section}#{rk}", label=label[:200],
                                       status_cell=cells[status_col], sources=sorted(set(srcs))))
                i += 1
            continue
        i += 1
    return out


def _source_node(url: str) -> str:
    return "sb:source-" + hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]


def _iri(url: str) -> str | None:
    return f"<{url}>" if re.fullmatch(r"https?://[^\s<>\"{}|\\^`]+", url) else None


def extract_rows(rows, councils: set[str] | None = None, check_status: dict | None = None) -> PilotResult:
    """rows: (path, content) pairs. councils: council ids to keep (None = every council)."""
    res = PilotResult()
    t = res.triples
    files = []
    for path, content in rows:
        m = _PATH_RE.search(path or "")
        if not m or (councils and m.group("cid") not in councils):
            continue
        files.append((path, content or "", m))
    files.sort(key=lambda f: (f[2].group("cid"), f[2].group("stamp"), f[2].group("account"), f[0]))
    stamps: dict[tuple[str, str], str] = {}
    for path, _content, m in files:
        stamps[(m.group("cid"), m.group("stamp"))] = md.contribution_node(m.group("task"), m.group("account"),
                                                                          m.group("stamp"))
    seen_sources: set[str] = set()
    for path, content, m in files:
        cid, task, account, stamp = m.group("cid"), m.group("task"), m.group("account"), m.group("stamp")
        fields, body = md.parse_front_matter(content)
        if not fields:
            fields = {"account": [account], "task": [task],
                      "submitted_at": [f"{stamp[0:4]}-{stamp[4:6]}-{stamp[6:8]}T{stamp[9:11]}:{stamp[11:13]}:{stamp[13:15]}Z"]}
        else:
            violations = md.validate_front_matter(fields, "contribution")
            res.shape_violations += len(violations)
            res.contributions_with_violations += 1 if violations else 0
        cnode = stamps[(cid, stamp)]
        t += md.front_matter_triples(fields, cnode, "contribution", vault_path=path)
        council = md.council_node(cid)
        t += [(council, "a", "sb:Council"), (council, "a", "prov:Activity"),
              (council, "rdfs:label", tl.lit(f"council {cid}", None)),
              (cnode, "sb:partOfCouncil", council)]
        res.councils.setdefault(cid, {"contributions": 0, "findings": 0, "checks": 0})
        res.councils[cid]["contributions"] += 1
        res.contributions += 1
        anode, _cls = md.account_node(account)
        created = (fields.get("submitted_at") or [""])[0]
        for other in sorted(set(_STAMP_RE.findall(body))):
            onode = stamps.get((cid, other))
            if onode and onode != cnode:
                t.append((cnode, "prov:wasDerivedFrom", onode))
                res.derivations += 1
        keys_seen: set[str] = set()
        for row in table_rows(body):
            if row.key in keys_seen:
                continue
            keys_seen.add(row.key)
            fnode = f"{cnode.replace('sb:contribution-', 'sb:finding-')}-{tl.local_name(row.key, 60)}"
            t += [(fnode, "a", "sb:Finding"), (fnode, "a", "prov:Entity"),
                  (fnode, "sb:findingKey", tl.lit(row.key, None)),
                  (fnode, "sb:statedIn", cnode)]
            if row.label:
                t.append((fnode, "rdfs:label", tl.lit(row.label, None)))
            res.findings += 1
            res.councils[cid]["findings"] += 1
            for url in row.sources:
                iri = _iri(url)
                if not iri:
                    continue
                snode = _source_node(url)
                t.append((fnode, "sb:checkedAgainst", snode))
                if snode not in seen_sources:
                    seen_sources.add(snode)
                    t += [(snode, "a", "sb:Source"), (snode, "a", "prov:Entity"), (snode, "rdfs:seeAlso", iri)]
            mark = mark_of(row.status_cell)
            if not mark:
                continue
            knode = fnode.replace("sb:finding-", "sb:check-")
            dm = _DATE_RE.search(row.status_cell)
            day = dm.group(1) if dm else created[:10]
            t += [(knode, "a", "sb:Check"), (knode, "a", "prov:Activity"),
                  (knode, "sb:checkOf", fnode), (knode, "sb:checkStatus", f"sb:{mark}"),
                  (knode, "sb:reportedIn", cnode), (knode, "prov:wasAssociatedWith", anode)]
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", day or ""):
                t.append((knode, "dct:date", tl.lit(day, None, "xsd:date")))
            res.checks += 1
            res.councils[cid]["checks"] += 1
    res.sources = len(seen_sources)
    for c in (check_status or {}).get("concepts", []):
        node = f"sb:{c['id']}"
        t += [(node, "a", "skos:Concept"), (node, "skos:inScheme", "sb:scheme-check-status"),
              (node, "skos:prefLabel", tl.lit(c["pref_label"]))]
        if c.get("broader"):
            t.append((node, "skos:broader", f"sb:{c['broader']}"))
    return res


def extract(conn, councils: set[str] | None = None, check_status: dict | None = None) -> PilotResult:
    """One read-only SELECT over the vault index. The LIKE pattern is a parameter (no literal % in SQL)."""
    cur = conn.execute("SELECT path, content FROM vault_notes_fulltext WHERE path LIKE ?", (PATH_PATTERN,))
    rows = [(r["path"], r["content"]) for r in cur.fetchall()]
    return extract_rows(rows, councils, check_status)


def to_turtle(res: PilotResult, version: str = "") -> str:
    header = ["# Council pilot (second_brain.semantic.pilot). Generated from the vault index, read-only.",
              f"# Semantic layer version {version}. Vocabulary: core.ttl and the one governed scheme.",
              "# Do not hand-edit; the next compile replaces this file."]
    return md.triples_to_turtle(res.triples, header=header)


def summary(res: PilotResult) -> dict:
    return {"councils": res.councils, "contributions": res.contributions, "findings": res.findings,
            "checks": res.checks, "sources": res.sources, "derivations": res.derivations,
            "triples": len(set(res.triples)), "shape_violations": res.shape_violations,
            "contributions_with_violations": res.contributions_with_violations}


def _atomic_write(path: str, text: str) -> None:
    d = os.path.dirname(path)
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, prefix="." + os.path.basename(path) + ".")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def run_pilot(councils: set[str] | None = None, out_dir: str | None = None, db_path: str | None = None) -> dict:
    """Extract, write councils.ttl and councils-summary.json, return the summary with the paths."""
    from second_brain.semantic.compile import _connect
    from second_brain.semantic.model import load
    m = load()
    with _connect(db_path) as conn:
        res = extract(conn, councils, m.raw.get("check_status"))
    out_dir = out_dir or PILOT_DIR
    ttl = to_turtle(res, m.version)
    tl.parse(ttl)    # refuse to publish a file the reader cannot read back
    _atomic_write(os.path.join(out_dir, PILOT_TTL), ttl)
    s = summary(res)
    s["version"] = m.version
    _atomic_write(os.path.join(out_dir, PILOT_SUMMARY), json.dumps(s, indent=1, sort_keys=True) + "\n")
    s["paths"] = {"turtle": os.path.join(out_dir, PILOT_TTL), "summary": os.path.join(out_dir, PILOT_SUMMARY)}
    return s
