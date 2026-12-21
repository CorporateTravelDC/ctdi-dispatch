"""
second_brain.semantic.shapes_backtest -- backtest the front-matter shapes against the whole vault, and the
shadow report that says when a rule is ready to block (2026-12-21b).

Operator question (2026-12-21): before the shapes check blocks anything, run it against everything that is
already in the vault, to see which rules work and which would refuse a good write. Then shorten the log-only
(shadow) period before blocking.

    python3 -m second_brain.semantic --shapes-backtest [--since YYYY-MM-DD] [--out DIR] [--no-fetch]
    python3 -m second_brain.semantic --shapes-shadow-report [--days N] [--out DIR]

READ-ONLY. The backtest runs one SELECT over the vault index (vault_documents LEFT JOIN vault_notes_fulltext,
every .md path), the same index and access path as pilot.py. A file whose text is not in the index is then
read from the vault over WebDAV with a GET (never a write), after the SELECT has ended, at most --max-fetch
files. It writes two files to the semantic data volume (--out, default SHAPES_BACKTEST_DIR or
/var/lib/corporatetraveldc/semantic/shapes-backtest): shapes-backtest.json and shapes-backtest.md.

WHAT IS CHECKED. A path of the form .../contributions/<task>/<account>/<UTC stamp>-<slug>.md is a
contribution (sb:ContributionShape). Every other .md file is a note (sb:NoteShape). Each one goes through
metadata.validate_front_matter. The hash rule is checked against the body in the file. The route writes the
body with its trailing newlines trimmed to one, so the backtest accepts the hash of the body with zero to
four trailing newlines.

PRIVACY. The reports hold counts, rule ids, field names, value CLASSES, account ids, task ids, months and
the top-level vault folder of a note. They never hold a value, a title, note text or a full path.

VALUE CLASSES (value_class below; the value itself never leaves the function):
  missing, empty, duplicate, too_long, mismatch (hash), not_draft,
  pattern: uppercase, underscore_or_dot, path_chars, hex_wrong_length, uppercase_hex, prefixed, non_hex, other
  dates:   date_only, datetime_no_seconds, datetime_no_zone, datetime_offset, datetime_space, slash_date,
           epoch, other

THE VERDICT CLASSIFIER (deterministic; one pass over the failures; no model):
  1. Each failure is LEGACY or a DEFECT, by the first line that matches:
       min + missing, and the item has no front matter at all   LEGACY no_front_matter (the route always
                                                                writes front matter, so the route never
                                                                sees this case)
       min + missing, and the item is dated before 2026-10-05   LEGACY predates_schema (render_contribution
                                                                and all its fields arrived together in
                                                                ecfe4f24, 2026-10-05)
       contribution.title.min + empty                           LEGACY empty_title_allowed_by_route (the
                                                                route's title defaults to "")
       a date or datetime check + a recognised date class       LEGACY older_date_format
       anything else                                            DEFECT
  2. The verdict of a rule: CLEAN when it has 0 failures, NOISY when every failure is LEGACY, REAL when
     one or more failures are DEFECTS.
  Only CLEAN contribution rules go in the suggested blocking value. A NOISY rule would refuse an old
  format that the route itself still writes or accepted, so it stays log-only until the shadow report
  shows it READY. A REAL rule needs the defects reviewed first.

THE READY RULE (shadow_report below): a contribution rule is READY to block when
  * the shadow log has N consecutive evidence days (default 3) with 0 violations of that rule. An evidence
    day is a UTC day with one or more checked contributions. A day with no contribution is not evidence: it
    neither counts nor breaks the run. The run ends at the newest evidence day. AND
  * the newest backtest marks the rule CLEAN or NOISY (NOISY = explained by the backtest).
  The report prints the READY list and the exact CONTRIBUTION_SHAPES_BLOCKING value: the READY rules plus
  the rules that block now.
"""
from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import time
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

from second_brain.semantic import metadata as md

log = logging.getLogger(__name__)

BACKTEST_DIR_DEFAULT = "/var/lib/corporatetraveldc/semantic/shapes-backtest"
REPORT_JSON = "shapes-backtest.json"
REPORT_MD = "shapes-backtest.md"
FRONT_MATTER_SINCE = "2026-10-05"      # ecfe4f24: render_contribution and every contribution field
DEFAULT_READY_DAYS = 3
DEFAULT_MAX_FETCH = 5000
TOP_SIGNATURES = 10
BUSINESS_ROOT = "corporatetraveldc/"

_CONTRIB_RE = re.compile(r"(?:^|/)contributions/(?P<task>[a-z0-9][a-z0-9-]{0,63})/(?P<account>[a-z0-9][a-z0-9_-]{0,63})/"
                         r"(?P<stamp>\d{8}T\d{6}Z)-[^/]*\.md$")
_HEX_RE = re.compile(r"^[0-9a-fA-F]+$")
_DATE_CLASSES = (
    ("date_only", re.compile(r"^\d{4}-\d{2}-\d{2}$")),
    ("datetime_no_seconds", re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}Z$")),
    ("datetime_offset", re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?[+-]\d{2}:?\d{2}$")),
    ("datetime_no_zone", re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?$")),
    ("datetime_space", re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:\s?(?:Z|UTC|[+-]\d{2}:?\d{2}))?$")),
    ("slash_date", re.compile(r"^\d{1,2}/\d{1,2}/\d{2,4}$")),
    ("epoch", re.compile(r"^\d{9,11}(?:\.\d+)?$")),
)
LEGACY_DATE_CLASSES = frozenset(name for name, _ in _DATE_CLASSES)
VERDICTS = ("CLEAN", "NOISY", "REAL")


def backtest_dir() -> str:
    return os.environ.get("SHAPES_BACKTEST_DIR", BACKTEST_DIR_DEFAULT)


# ── classification ────────────────────────────────────────────────────────────────────────────────

def date_class(value: str) -> str:
    v = (value or "").strip()
    for name, rx in _DATE_CLASSES:
        if rx.match(v):
            return name
    return "other"


def value_class(rule: md.Rule, fields: dict[str, list[str]]) -> str:
    """The class of the failing value (never the value). rule is the failed rule; fields the front matter."""
    raw = fields.get(rule.field)
    vals = [v for v in (raw or []) if v != ""]
    if rule.check == "min":
        return "missing" if not raw else "empty"
    if rule.check == "max":
        return "duplicate"
    if rule.check == "length":
        return "too_long"
    if rule.check == "hash":
        return "mismatch"
    if rule.check == "draft":
        return "not_draft"
    if rule.check in ("datetime", "date"):
        bad = [v for v in vals if not (md.DATETIME_RE if rule.check == "datetime" else md.DATE_OR_DATETIME_RE).match(v)]
        return date_class(bad[0] if bad else "")
    if rule.check == "pattern":
        if rule.field == "content_sha256":
            bad = [v for v in vals if not md.SHA_RE.match(v)]
            v = bad[0] if bad else ""
            if v.lower().startswith("sha256:"):
                return "prefixed"
            if _HEX_RE.match(v):
                return "uppercase_hex" if len(v) == 64 else "hex_wrong_length"
            return "non_hex"
        rx = md.ACCOUNT_RE if rule.field == "account" else md.TASK_RE
        bad = [v for v in vals if not rx.match(v)]
        v = bad[0] if bad else ""
        if "/" in v or ".." in v:
            return "path_chars"
        if len(v) > 64:
            return "too_long"
        if any(c.isupper() for c in v):
            return "uppercase"
        if "_" in v or "." in v:
            return "underscore_or_dot"
        return "other"
    return "other"


def legacy_reason(rule: md.Rule, vclass: str, has_front_matter: bool, item_date: str | None) -> str | None:
    """The LEGACY reason of one failure, or None for a DEFECT. The table is in the module docstring."""
    if rule.check == "min" and vclass == "missing":
        if not has_front_matter:
            return "no_front_matter"
        if item_date and item_date < FRONT_MATTER_SINCE:
            return "predates_schema"
    if rule.id == "contribution.title.min" and vclass == "empty":
        return "empty_title_allowed_by_route"
    if rule.check in ("datetime", "date") and vclass in LEGACY_DATE_CLASSES:
        return "older_date_format"
    return None


def verdict(failures: int, defects: int) -> str:
    if failures == 0:
        return "CLEAN"
    return "REAL" if defects else "NOISY"


_EXPLAIN = {
    "CLEAN": "no item in the vault fails this rule; it can block at once",
    "NOISY": "every failure is an older format the route wrote or accepted; keep it log-only until READY",
    "REAL": "one or more failures look like a defect; review them before it blocks",
}


# ── items ─────────────────────────────────────────────────────────────────────────────────────────

def _iso_day(mtime) -> str | None:
    """YYYY-MM-DD from an index mtime: ISO (index_note) or an HTTP date (the WebDAV scan)."""
    if not mtime:
        return None
    s = str(mtime).strip()
    if re.match(r"^\d{4}-\d{2}-\d{2}", s):
        return s[:10]
    try:
        return parsedate_to_datetime(s).astimezone(timezone.utc).strftime("%Y-%m-%d")
    except (TypeError, ValueError, IndexError):
        return None


def _hash_ok(body: str, sha: str) -> bool:
    import hashlib
    base = (body or "").rstrip("\n")
    return any(hashlib.sha256((base + "\n" * k).encode("utf-8")).hexdigest() == sha for k in range(5))


def check_item(path: str, text: str, mtime=None) -> dict:
    """Validate one vault file. Returns kind, account, task, folder, day, has_front_matter and the failures
    as (rule id, value class, legacy reason or None). Holds no value."""
    rel = path[len(BUSINESS_ROOT):] if path.startswith(BUSINESS_ROOT) else path
    m = _CONTRIB_RE.search(rel)
    fields, body = md.parse_front_matter(text or "")
    if m:
        kind = "contribution"
        stamp = m.group("stamp")
        day = f"{stamp[0:4]}-{stamp[4:6]}-{stamp[6:8]}"
        account, task = m.group("account"), m.group("task")
        violations = md.validate_front_matter(fields, "contribution")
        shas = [v for v in fields.get("content_sha256", []) if v and md.SHA_RE.match(v)]
        if len(shas) == 1 and not _hash_ok(body, shas[0]):
            violations.append(md.Violation("content_sha256", "dct:identifier", "content_sha256: does not match the body",
                                           rule="contribution.content_sha256.hash"))
    else:
        kind = "note"
        created = [v for v in fields.get("created", []) if v]
        day = created[0][:10] if created and re.match(r"^\d{4}-\d{2}-\d{2}", created[0]) else _iso_day(mtime)
        account, task = "(note)", "(note)"
        violations = md.validate_front_matter(fields, "note")
    folder = rel.split("/", 1)[0] if "/" in rel else "(root)"
    failures = []
    for v in violations:
        rule = md.RULES[v.rule]
        vc = value_class(rule, fields)
        failures.append((v.rule, vc, legacy_reason(rule, vc, bool(fields), day)))
    return {"kind": kind, "account": account, "task": task, "folder": folder, "day": day,
            "has_front_matter": bool(fields), "failures": failures}


class Backtest:
    """Accumulates check_item() results into the report. Nothing here holds a value or a path."""

    def __init__(self, since: str | None = None):
        self.since = since
        self.sources = Counter()
        self.items = Counter()
        self.shapes = {"ContributionShape": Counter(), "NoteShape": Counter()}
        self.rule_fail = Counter()
        self.rule_legacy = Counter()
        self.rule_reasons: dict[str, Counter] = defaultdict(Counter)
        self.rule_vclass: dict[str, Counter] = defaultdict(Counter)
        self.groups = {g: defaultdict(lambda: {"items": 0, "failed": 0, "violations": 0, "rules": Counter()})
                       for g in ("by_account", "by_task", "by_month", "by_folder")}
        self.signatures = Counter()
        self.sig_legacy = Counter()

    def add(self, item: dict) -> bool:
        if self.since and (not item["day"] or item["day"] < self.since):
            self.sources["skipped_since"] += 1
            return False
        kind = item["kind"]
        shape = "ContributionShape" if kind == "contribution" else "NoteShape"
        self.items[kind] += 1
        fails = item["failures"]
        self.shapes[shape]["checked"] += 1
        self.shapes[shape]["failed" if fails else "passed"] += 1
        self.shapes[shape]["violations"] += len(fails)
        failed_rules = set()
        for rid, vc, reason in fails:
            self.rule_vclass[rid][vc] += 1
            self.signatures[(rid, md.RULES[rid].field, vc)] += 1
            if reason:
                self.sig_legacy[(rid, md.RULES[rid].field, vc)] += 1
            if rid in failed_rules:
                continue
            failed_rules.add(rid)
            self.rule_fail[rid] += 1
            if reason:
                self.rule_legacy[rid] += 1
                self.rule_reasons[rid][reason] += 1
            else:
                self.rule_reasons[rid]["defect"] += 1
        keys = {"by_account": item["account"] if kind == "contribution" else "(note)",
                "by_task": item["task"] if kind == "contribution" else "(note)",
                "by_month": (item["day"] or "")[:7] or "(undated)",
                "by_folder": item["folder"] if kind == "note" else "(contribution)"}
        for g, k in keys.items():
            row = self.groups[g][k]
            row["items"] += 1
            if fails:
                row["failed"] += 1
                row["violations"] += len(fails)
                for rid, _vc, _r in fails:
                    row["rules"][rid] += 1
        return True

    def report(self) -> dict:
        rules = {}
        for rid, r in md.RULES.items():
            checked = self.items[r.kind]
            failed = self.rule_fail[rid]
            legacy = self.rule_legacy[rid]
            v = verdict(failed, failed - legacy)
            rules[rid] = {"shape": "ContributionShape" if r.kind == "contribution" else "NoteShape",
                          "field": r.field, "path": r.path, "check": r.check, "text": r.text,
                          "checked": checked, "passed": checked - failed, "failed": failed,
                          "legacy": legacy, "defects": failed - legacy,
                          "reasons": dict(sorted(self.rule_reasons[rid].items())),
                          "value_classes": dict(sorted(self.rule_vclass[rid].items())),
                          "verdict": v, "explanation": _EXPLAIN[v]}
        verdicts = {k: sorted(r for r in rules if rules[r]["verdict"] == k) for k in VERDICTS}
        clean_contrib = [r for r in verdicts["CLEAN"] if r in md.CONTRIBUTION_RULES]
        groups = {g: {k: {"items": row["items"], "failed": row["failed"], "violations": row["violations"],
                          "rules": dict(sorted(row["rules"].items()))}
                      for k, row in sorted(rows.items())} for g, rows in self.groups.items()}
        def _cls(key, n):
            k = self.sig_legacy[key]
            return "legacy" if k == n else ("defect" if k == 0 else "mixed")
        sigs = [{"rule": key[0], "field": key[1], "value_class": key[2], "count": n, "class": _cls(key, n)}
                for key, n in sorted(self.signatures.items(), key=lambda kv: (-kv[1], kv[0]))[:TOP_SIGNATURES]]
        total_failed = sum(s["failed"] for s in self.shapes.values())
        return {
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "since": self.since,
            "front_matter_since": FRONT_MATTER_SINCE,
            "sources": dict(sorted(self.sources.items())),
            "totals": {"items": sum(self.items.values()), "contributions": self.items["contribution"],
                       "notes": self.items["note"], "passed": sum(s["passed"] for s in self.shapes.values()),
                       "failed": total_failed, "violations": sum(s["violations"] for s in self.shapes.values())},
            "shapes": {k: {"checked": v["checked"], "passed": v["passed"], "failed": v["failed"],
                           "violations": v["violations"]} for k, v in self.shapes.items()},
            "rules": rules,
            **groups,
            "top_signatures": sigs,
            "verdicts": verdicts,
            "suggested_blocking": md.blocking_value(clean_contrib),
            "suggested_blocking_rules": clean_contrib,
        }


# ── reading the vault (read-only) ─────────────────────────────────────────────────────────────────

SELECT_SQL = ("SELECT d.path AS path, d.mtime AS mtime, f.content AS content FROM vault_documents d "
              "LEFT JOIN vault_notes_fulltext f ON f.path = d.path WHERE d.path LIKE ?")


def scan_index(conn, bt: Backtest) -> list[tuple[str, str]]:
    """One SELECT over the index. Checks every row that has its text in the index; returns (path, mtime) of the
    rows that do not, for fetch_files() after the SELECT has ended."""
    from second_brain.semantic.compile import _iter_rows
    missing: list[tuple[str, str]] = []
    for row in _iter_rows(conn, SELECT_SQL, ("%.md",)):
        bt.sources["index_rows"] += 1
        if row["content"] is None:
            missing.append((row["path"], row["mtime"]))
            continue
        if bt.add(check_item(row["path"], row["content"], row["mtime"])):
            bt.sources["from_index"] += 1
    return missing


def fetch_files(missing, bt: Backtest, getter=None, max_fetch: int = DEFAULT_MAX_FETCH,
                pause_s: float = 0.02) -> None:
    """Read each file the index has no text for, over WebDAV GET (read-only). getter(path) -> bytes | None
    (default webdav_client.get). A file that would fall before --since by its path stamp is not fetched."""
    if getter is None:
        try:
            from second_brain import webdav_client
            getter = webdav_client.get
        except Exception as e:  # noqa: BLE001 -- e.g. NEXTCLOUD_ADMIN_USER unset outside the image
            log.warning("shapes backtest: no vault reader (%s); %d file(s) not read", type(e).__name__, len(missing))
            bt.sources["unreadable"] += len(missing)
            return
    fetched = 0
    for path, mtime in missing:
        m = _CONTRIB_RE.search(path)
        if bt.since and m and f"{m.group('stamp')[0:4]}-{m.group('stamp')[4:6]}-{m.group('stamp')[6:8]}" < bt.since:
            bt.sources["skipped_since"] += 1
            continue
        if fetched >= max_fetch:
            bt.sources["fetch_capped"] += 1
            continue
        fetched += 1
        try:
            raw = getter(path)
        except Exception as e:  # noqa: BLE001
            log.debug("shapes backtest: read failed (%s)", type(e).__name__)
            raw = None
        if raw is None:
            bt.sources["unreadable"] += 1
            continue
        text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
        if bt.add(check_item(path, text, mtime)):
            bt.sources["from_files"] += 1
        if pause_s:
            time.sleep(pause_s)


def summary_md(rep: dict) -> str:
    t = rep["totals"]
    lines = ["# Shapes backtest", "",
             f"Generated {rep['generated_at']} (UTC). Since: {rep['since'] or 'all time'}. Read-only: one SELECT over "
             "the vault index, then WebDAV GET for files with no indexed text.", "",
             f"- Items: {t['items']} ({t['contributions']} contributions, {t['notes']} notes). "
             f"Passed {t['passed']}, failed {t['failed']}, {t['violations']} violation(s).",
             "- Sources: " + ", ".join(f"{k} {v}" for k, v in rep["sources"].items()), ""]
    lines += ["## Shapes", "", "| Shape | Checked | Passed | Failed | Violations |", "|---|---|---|---|---|"]
    for k, v in rep["shapes"].items():
        lines.append(f"| {k} | {v['checked']} | {v['passed']} | {v['failed']} | {v['violations']} |")
    lines += ["", "## Rules", "", "| Rule | Checked | Failed | Legacy | Defects | Verdict | Reasons |",
              "|---|---|---|---|---|---|---|"]
    for rid, r in rep["rules"].items():
        reasons = ", ".join(f"{k} {n}" for k, n in r["reasons"].items()) or "-"
        lines.append(f"| `{rid}` | {r['checked']} | {r['failed']} | {r['legacy']} | {r['defects']} | "
                     f"{r['verdict']} | {reasons} |")
    lines += ["", "## Top failure signatures", "", "| Rule | Field | Value class | Count | Class |",
              "|---|---|---|---|---|"]
    for s in rep["top_signatures"]:
        lines.append(f"| `{s['rule']}` | {s['field']} | {s['value_class']} | {s['count']} | {s['class']} |")
    lines += ["", "## Verdicts", ""]
    for k in VERDICTS:
        lines.append(f"- {k} ({len(rep['verdicts'][k])}): " + (", ".join(f"`{r}`" for r in rep["verdicts"][k]) or "none"))
    lines += ["", "## Suggested blocking value (CLEAN contribution rules only)", "",
              f"    CONTRIBUTION_SHAPES_BLOCKING={rep['suggested_blocking']}", "",
              "Nothing is set by this report. NOISY rules stay log-only until the shadow report shows them READY.", ""]
    return "\n".join(lines)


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


def write_report(rep: dict, out_dir: str | None = None) -> dict:
    out_dir = out_dir or backtest_dir()
    pj, pm = os.path.join(out_dir, REPORT_JSON), os.path.join(out_dir, REPORT_MD)
    _atomic_write(pj, json.dumps(rep, indent=1, sort_keys=True) + "\n")
    _atomic_write(pm, summary_md(rep))
    return {"json": pj, "markdown": pm}


def run_backtest(since: str | None = None, out_dir: str | None = None, db_path: str | None = None,
                 fetch: bool = True, max_fetch: int = DEFAULT_MAX_FETCH, getter=None) -> dict:
    from second_brain.semantic.compile import _connect
    bt = Backtest(since)
    with _connect(db_path) as conn:
        missing = scan_index(conn, bt)
    if fetch:
        fetch_files(missing, bt, getter=getter, max_fetch=max_fetch)
    else:
        bt.sources["not_fetched"] += len(missing)
    rep = bt.report()
    rep["paths"] = write_report(rep, out_dir)
    return rep


# ── shadow report and the READY rule ──────────────────────────────────────────────────────────────

def read_shadow(shadow_dir: str | None = None, window_days: int = 30, today: date | None = None) -> dict[str, dict]:
    """{day: {"checked": n, "with_violations": n, "rules": Counter, "refused": Counter}} for the last
    window_days UTC days. Bad lines are counted under "bad_lines" and skipped."""
    d = shadow_dir or md.shadow_dir()
    today = today or datetime.now(timezone.utc).date()
    first = today - timedelta(days=window_days - 1)
    days: dict[str, dict] = {}
    try:
        names = sorted(os.listdir(d))
    except OSError:
        return days
    for name in names:
        m = re.fullmatch(r"(\d{4}-\d{2}-\d{2})\.jsonl", name)
        if not m or not (first.isoformat() <= m.group(1) <= today.isoformat()):
            continue
        row = days.setdefault(m.group(1), {"checked": 0, "with_violations": 0, "rules": Counter(),
                                          "refused": Counter(), "bad_lines": 0})
        try:
            with open(os.path.join(d, name), encoding="utf-8") as f:
                for line in f:
                    try:
                        rec = json.loads(line)
                        rules = [r for r in rec.get("rules", []) if isinstance(r, str)]
                        refused = [r for r in rec.get("refused", []) if isinstance(r, str)]
                    except (ValueError, AttributeError):
                        row["bad_lines"] += 1
                        continue
                    row["checked"] += 1
                    row["with_violations"] += 1 if rules else 0
                    row["rules"].update(rules)
                    row["refused"].update(refused)
        except OSError:
            continue
    return days


def load_backtest(out_dir: str | None = None) -> dict | None:
    try:
        with open(os.path.join(out_dir or backtest_dir(), REPORT_JSON), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def readiness(days: dict[str, dict], backtest: dict | None, n_days: int = DEFAULT_READY_DAYS,
              current: frozenset[str] | None = None) -> dict:
    """The READY rule (module docstring). Returns per-rule streaks and verdicts, the READY list and the value."""
    evidence = sorted(d for d, row in days.items() if row["checked"] > 0)
    current = md.blocking_rules() if current is None else current
    out = {}
    for rid in md.CONTRIBUTION_RULES:
        streak = 0
        for d in reversed(evidence):
            if days[d]["rules"].get(rid, 0):
                break
            streak += 1
        bv = ((backtest or {}).get("rules") or {}).get(rid, {}).get("verdict", "UNKNOWN")
        ready = streak >= n_days and bv in ("CLEAN", "NOISY")
        out[rid] = {"streak_days": streak, "backtest": bv, "ready": ready, "blocking_now": rid in current,
                    "violations_in_window": sum(days[d]["rules"].get(rid, 0) for d in days)}
    ready = sorted(r for r, v in out.items() if v["ready"])
    return {"n_days": n_days, "evidence_days": len(evidence), "rules": out, "ready": ready,
            "blocking_now": sorted(current), "env_value": md.blocking_value(set(ready) | set(current))}


def shadow_report(n_days: int = DEFAULT_READY_DAYS, window_days: int = 30, out_dir: str | None = None,
                  shadow_dir: str | None = None, today: date | None = None) -> dict:
    days = read_shadow(shadow_dir, window_days, today)
    rd = readiness(days, load_backtest(out_dir), n_days)
    rd["daily"] = {d: {"checked": r["checked"], "with_violations": r["with_violations"],
                       "rules": dict(sorted(r["rules"].items())), "refused": dict(sorted(r["refused"].items()))}
                   for d, r in sorted(days.items())}
    rd["window_days"] = window_days
    return rd
