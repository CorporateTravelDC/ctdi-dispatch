#!/usr/bin/env python3
"""Don't Do Again (operator 2026-12-10): keep the agents' repeat-mistake list current.

  scan   [--since ISO] [--logs GLOB ...] [--load-gate]
         Scan relay/warm logs against config/dont-do-again-signatures.yaml and append NEW recurrences to the
         ledger (one per entry id per log: its first matching line). Also ingests agent-filed reports from
         /srv/ctdc-handoff/dont-do-again-from-<account>/reports.jsonl (the folder's owner must be that account).
  render [--force-digest]
         Write the shared copy (the signed docs file plus a "Recurrences" section) and, once per ISO week, a short
         digest into the handoff drop, which the handoff mirror carries into the vault.
  add    --id DDA-NNN --date YYYY-MM-DD --account ACCOUNT --note TEXT
         A human- or agent-reported recurrence with no log. Written to the ledger when this account can write it,
         else to the account's own handoff report file for the next scan.
  read-first   print the 10 read-first rules (the pamphlet renderer embeds them)
  compose      print the text delivered to agents: the rendered copy when it is the signed text plus a
               "Recurrences" section, else the signed text alone

The ledger never stores matched log text: id, date (UTC, from the log name or its mtime), account (from the
folder), folder and file name, line number. Idempotent: the key is id + folder + file + line.
Paths are overridable for tests: DDA_STATE, DDA_DOCS, DDA_SIGNATURES, DDA_CONTEXT_OUT, DDA_DIGEST_DIR,
DDA_REPORTS_GLOB, DDA_REPORT_DIR, DDA_SINCE, CTDC_ACCOUNTS_FILE.
"""
from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import glob
import importlib.util
import json
import os
from pathlib import Path
import pwd
import re
import sys
import tempfile

REPO = Path(__file__).resolve().parents[1]
DOCS = Path(os.environ.get("DDA_DOCS", REPO / "docs/DONT_DO_AGAIN.md"))
SIGNATURES = Path(os.environ.get("DDA_SIGNATURES", REPO / "config/dont-do-again-signatures.yaml"))
STATE = Path(os.environ.get("DDA_STATE", "/var/lib/corporatetraveldc/dont-do-again"))
CONTEXT_OUT = Path(os.environ.get("DDA_CONTEXT_OUT", "/srv/ctdc-context/DONT_DO_AGAIN.md"))
DIGEST_DIR = Path(os.environ.get("DDA_DIGEST_DIR", "/srv/ctdc-handoff/dont-do-again-from-corporatetraveldc"))
REPORTS_GLOB = os.environ.get("DDA_REPORTS_GLOB", "/srv/ctdc-handoff/dont-do-again-from-*/reports.jsonl")
REGISTRY = Path(os.environ.get("CTDC_ACCOUNTS_FILE", "/etc/ctdc-accounts.conf"))
DEFAULT_LOGS = ["/srv/ctdc-ea/*.log", "/srv/ctdc-codex/*.log", "/srv/ctdc-handoff/*-from-*/**/*.log"]
# The list covers everything up to 2026-12-10 14:00Z and the signatures were verified ~14:30Z; older logs are
# already counted in the entries, so the first scan starts here instead of re-counting history.
DEFAULT_SINCE = os.environ.get("DDA_SINCE", "2026-12-10T14:30:00Z")
RECURRENCES_HEADING = "## Recurrences"
READ_FIRST = re.compile(r"<!-- dda:read-first:start -->\n(.*?)<!-- dda:read-first:end -->", re.S)
ID_RE = re.compile(r"DDA-\d{3}")
ACCOUNT_RE = re.compile(r"(ctdc-[a-z0-9-]+|corporatetraveldc)")
STAMP_RE = re.compile(r"(20\d{6})(?:T?(\d{4})Z?)?")
# a note is free text; refuse anything shaped like a secret or an identifier (DDA-001, DDA-024)
NOTE_REFUSE = re.compile(r"\b\d{1,3}(\.\d{1,3}){3}\b|[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-|[^\s@]+@[^\s@]+\.[a-z]{2,}"
                         r"|[A-Za-z0-9+/_-]{32,}|\b[A-Z][A-Z0-9_]{2,}=\S")
LOAD_DEFAULT, LOAD_HEADROOM, LOAD_CAP = 24.0, 6.0, 34.0


def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def parse_iso(text: str) -> dt.datetime:
    value = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    return value if value.tzinfo else value.replace(tzinfo=dt.timezone.utc)


# --- inputs ---------------------------------------------------------------------------------------------------
def load_signatures(path: Path = None) -> list[dict]:
    import yaml  # PyYAML is a pinned repo dependency (requirements.txt)
    data = yaml.safe_load(Path(path or SIGNATURES).read_text())
    entries = data["entries"]
    for e in entries:
        if not ID_RE.fullmatch(e["id"]):
            raise ValueError("bad entry id")
        e["compiled"] = [re.compile(s) for s in e.get("signatures") or []]
    return entries


def read_first(docs_text: str) -> str:
    m = READ_FIRST.search(docs_text)
    if not m:
        raise ValueError("read-first block missing")
    return m.group(1)


def registry_accounts() -> list[str]:
    try:
        rows = REGISTRY.read_text().splitlines()
    except OSError:
        return []
    return [r.split()[0] for r in rows if r.strip() and not r.lstrip().startswith("#")]


def account_for(path: Path) -> str:
    """The account a log belongs to, from its folder: <name>-from-<account> or /srv/ctdc-<suffix>."""
    for part in reversed(path.parts[:-1]):
        if "-from-" in part:
            cand = part.rsplit("-from-", 1)[1]
            if ACCOUNT_RE.fullmatch(cand):
                return cand
    for part in path.parts:
        if part.startswith("ctdc-") and part != "ctdc-handoff":
            suffix = part[len("ctdc-"):]
            # same rule as srv-layout.sh: the private folder is the account name's last part
            matches = [a for a in registry_accounts() if a.rsplit("-", 1)[-1] == suffix]
            if len(matches) == 1:
                return matches[0]
            return {"ea": "ctdc-agent-anthropic-claude-ea", "codex": "ctdc-agent-openai-codex"}.get(suffix, part)
    return "unknown"


def log_datetime(path: Path) -> dt.datetime:
    m = STAMP_RE.search(path.name)
    if m:
        try:
            day = dt.datetime.strptime(m.group(1), "%Y%m%d")
            if m.group(2):
                day = day.replace(hour=int(m.group(2)[:2]), minute=int(m.group(2)[2:]))
            return day.replace(tzinfo=dt.timezone.utc)
        except ValueError:
            pass
    return dt.datetime.fromtimestamp(path.stat().st_mtime, dt.timezone.utc)


# --- ledger ---------------------------------------------------------------------------------------------------
def ledger_path() -> Path:
    return STATE / "recurrences.jsonl"


def record_key(r: dict) -> tuple:
    return (r["id"], r.get("folder", ""), r["file"], int(r["line"]))


def read_ledger(path: Path = None) -> list[dict]:
    path = path or ledger_path()
    rows = []
    try:
        with open(path) as f:
            for raw in f:
                raw = raw.strip()
                if raw:
                    try:
                        rows.append(json.loads(raw))
                    except ValueError:
                        continue
    except FileNotFoundError:
        pass
    return rows


def append_records(records: list[dict], path: Path = None) -> int:
    """Append records whose key is new; returns how many were added. Locked against a concurrent add."""
    path = path or ledger_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        f.seek(0)
        seen = set()
        for raw in f:
            try:
                seen.add(record_key(json.loads(raw)))
            except (ValueError, KeyError):
                continue
        added = 0
        for r in records:
            k = record_key(r)
            if k in seen:
                continue
            seen.add(k)
            f.write(json.dumps(r, sort_keys=True) + "\n")
            added += 1
        f.flush()
        os.fsync(f.fileno())
    return added


# --- scan -----------------------------------------------------------------------------------------------------
def scan_file(path: Path, entries: list[dict]) -> list[dict]:
    """First matching line per entry id in one log. The matched text is never kept."""
    pending = {e["id"]: e["compiled"] for e in entries if e["compiled"]}
    found = {}
    with open(path, "r", errors="replace") as f:
        for lineno, line in enumerate(f, 1):
            line = line.rstrip("\n")
            for eid, regs in list(pending.items()):
                if any(r.search(line) for r in regs):
                    found[eid] = lineno
                    del pending[eid]
            if not pending:
                break
    when = log_datetime(path)
    account, folder = account_for(path), path.parent.name
    return [dict(id=eid, date=when.strftime("%Y-%m-%d"), account=account, folder=folder, file=path.name,
                 line=lineno, source="log", recorded_at=utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"))
            for eid, lineno in sorted(found.items())]


def report_records(known_ids: set) -> list[dict]:
    """Agent-filed reports: each account writes only its own handoff folder; the owner must match."""
    out = []
    for name in sorted(glob.glob(REPORTS_GLOB)):
        path = Path(name)
        account = account_for(path)
        try:
            if pwd.getpwuid(path.stat().st_uid).pw_name != account or path.is_symlink():
                continue
            lines = path.read_text(errors="replace").splitlines()
        except (OSError, KeyError):
            continue
        for lineno, raw in enumerate(lines, 1):
            try:
                r = json.loads(raw)
                valid = (r.get("account") == account and r.get("id") in known_ids
                         and re.fullmatch(r"\d{4}-\d{2}-\d{2}", r.get("date", ""))
                         and isinstance(r.get("note", ""), str) and not NOTE_REFUSE.search(r.get("note", "")))
            except ValueError:
                valid = False
            if valid:
                out.append(dict(id=r["id"], date=r["date"], account=account, folder=path.parent.name,
                                file=path.name, line=lineno, source="report", note=r.get("note", "")[:300],
                                recorded_at=utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")))
    return out


def load_bar() -> float:
    try:
        spec = importlib.util.spec_from_file_location("load_baseline_dda", REPO / "scripts/load-baseline.py")
        lb = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(lb)
        return float(lb.gate(LOAD_DEFAULT, LOAD_HEADROOM, LOAD_CAP))
    except Exception:                        # the bar must always be computable
        return LOAD_DEFAULT


def cmd_scan(args) -> int:
    if args.load_gate:
        load1, bar = os.getloadavg()[0], load_bar()
        if load1 >= bar:
            print(f"dont-do-again: load1 {load1:.1f} >= {bar:.1f}, scan skipped this run")
            return 0
    entries = load_signatures()
    since = parse_iso(args.since or DEFAULT_SINCE)
    records, scanned = [], 0
    for pattern in args.logs or DEFAULT_LOGS:
        for name in sorted(glob.glob(pattern, recursive=True)):
            path = Path(name)
            try:
                if path.is_symlink() or not path.is_file() or not os.access(path, os.R_OK):
                    continue
                if log_datetime(path) < since:
                    continue
                records += scan_file(path, entries)
                scanned += 1
            except OSError:
                continue
    records += report_records({e["id"] for e in entries})
    added = append_records(records)
    print(f"dont-do-again: scanned {scanned} logs; {added} new recurrence(s) recorded")
    return 0


# --- add ------------------------------------------------------------------------------------------------------
def cmd_add(args) -> int:
    known = {e["id"] for e in load_signatures()}
    if args.id not in known:
        raise SystemExit("unknown entry id: " + args.id)
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", args.date):
        raise SystemExit("date must be YYYY-MM-DD (UTC)")
    dt.date.fromisoformat(args.date)
    if not ACCOUNT_RE.fullmatch(args.account):
        raise SystemExit("account must be a registry account name")
    note = " ".join(args.note.split())
    if not note or len(note) > 300 or NOTE_REFUSE.search(note):
        raise SystemExit("note must be 1-300 characters with no identifier, address, key or secret-shaped value")
    now = utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
    row = dict(id=args.id, date=args.date, account=args.account, note=note)
    ledger = ledger_path()
    if os.access(ledger if ledger.exists() else ledger.parent, os.W_OK):
        n = len(read_ledger())
        added = append_records([dict(row, folder="reported", file="add", line=n + 1, source="report",
                                     recorded_at=now)])
        print(f"dont-do-again: {args.id} recurrence recorded in the ledger" if added else "already recorded")
        return 0
    me = pwd.getpwuid(os.getuid()).pw_name
    if me != args.account:
        raise SystemExit("an agent files only its own recurrences (account must be " + me + ")")
    drop = Path(os.environ.get("DDA_REPORT_DIR", f"/srv/ctdc-handoff/dont-do-again-from-{me}"))
    drop.mkdir(mode=0o755, exist_ok=True)
    with open(drop / "reports.jsonl", "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        f.write(json.dumps(dict(row, filed_at=now), sort_keys=True) + "\n")
    print(f"dont-do-again: {args.id} filed in {drop}/reports.jsonl; the next daily scan records it")
    return 0


# --- render ---------------------------------------------------------------------------------------------------
def summarize(rows: list[dict]) -> dict:
    by = {}
    for r in rows:
        by.setdefault(r["id"], []).append(r)
    return by


def recurrences_section(rows: list[dict], titles: dict, today: dt.date) -> str:
    week_ago = (today - dt.timedelta(days=7)).isoformat()
    by = summarize(rows)
    recent = {k: [r for r in v if r["date"] >= week_ago] for k, v in by.items()}
    recent = {k: v for k, v in recent.items() if v}
    out = ["", RECURRENCES_HEADING, "",
           f"_Rendered {utcnow().strftime('%Y-%m-%d %H:%MZ')} by `scripts/dont-do-again.py` from the recurrence "
           "ledger (daily log scan plus reported repeats). Log file names and line numbers only; log text is never "
           "copied. File a repeat with `scripts/dont-do-again.py add`._", "",
           f"### Repeated since last week (since {week_ago})", ""]
    if recent:
        for k in sorted(recent, key=lambda k: (-len(recent[k]), k)):
            v = recent[k]
            accounts = ", ".join(sorted({r["account"] for r in v}))
            out.append(f"- **{k}** {titles.get(k, '')}: {len(v)} time(s), last {max(r['date'] for r in v)} ({accounts})")
    else:
        out.append("- none recorded")
    out += ["", "### All recorded recurrences", ""]
    if by:
        out += ["| Entry | Title | Count | Last seen | Recent dates |", "|---|---|---|---|---|"]
        for k in sorted(by):
            dates = sorted({r["date"] for r in by[k]}, reverse=True)
            out.append(f"| {k} | {titles.get(k, '')} | {len(by[k])} | {dates[0]} | {', '.join(dates[:5])} |")
    else:
        out.append("No recurrence recorded since the list was written.")
    return "\n".join(out) + "\n"


def digest_text(rows: list[dict], titles: dict, today: dt.date) -> str:
    week_ago = (today - dt.timedelta(days=7)).isoformat()
    recent = [r for r in rows if r["date"] >= week_ago]
    by = summarize(recent)
    lines = [f"# Don't Do Again -- recurrences, week to {today.isoformat()}", "",
             f"Window: {week_ago} to {today.isoformat()} (UTC). Source: the daily scan of relay and warm logs plus "
             "reported repeats (`scripts/dont-do-again.py`). Full list: on-box `DONT_DO_AGAIN.md` in each agent "
             "home; cloud: vault `01-Sources/personal-notes/Series/agents/<account>/DONT_DO_AGAIN.md`.", ""]
    if by:
        for k in sorted(by, key=lambda k: (-len(by[k]), k)):
            v = by[k]
            accounts = ", ".join(sorted({r["account"] for r in v}))
            dates = ", ".join(sorted({r["date"] for r in v}))
            lines.append(f"- **{k}** {titles.get(k, '')}: {len(v)} time(s) on {dates} ({accounts})")
    else:
        lines.append("- No recurrence recorded this week.")
    lines += ["", "An agent that repeats an entry says so and files `scripts/dont-do-again.py add`; cloud agents "
              "post the repeat on the board for the primary on-box operator to file."]
    return "\n".join(lines) + "\n"


def atomic_write(path: Path, text: str, mode: int = 0o640) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix="." + path.name + ".")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def cmd_render(args) -> int:
    docs = DOCS.read_text()
    titles = {e["id"]: e["title"] for e in load_signatures()}
    rows = read_ledger()
    today = utcnow().date()
    atomic_write(CONTEXT_OUT, docs + recurrences_section(rows, titles, today))
    print(f"dont-do-again: wrote {CONTEXT_OUT} ({len(rows)} recurrence(s) in the ledger)")
    year, week, _ = today.isocalendar()
    have = []
    if DIGEST_DIR.is_dir():
        for p in DIGEST_DIR.glob("DDA-RECURRENCES-*.md"):
            try:
                have.append(dt.date.fromisoformat(p.stem.rsplit("-RECURRENCES-", 1)[1]).isocalendar()[:2])
            except ValueError:
                continue
    if args.force_digest or (year, week) not in have:
        out = DIGEST_DIR / f"DDA-RECURRENCES-{today.isoformat()}.md"
        atomic_write(out, digest_text(rows, titles, today), 0o644)
        print(f"dont-do-again: weekly digest {out}")
    return 0


# --- compose / read-first -------------------------------------------------------------------------------------
def compose(signed: str, rendered: str | None) -> str:
    if rendered and rendered.startswith(signed) and rendered[len(signed):].startswith("\n" + RECURRENCES_HEADING + "\n"):
        return rendered
    return signed


def cmd_compose(args) -> int:
    signed = DOCS.read_text()
    try:
        rendered = CONTEXT_OUT.read_text()
    except OSError:
        rendered = None
    sys.stdout.write(compose(signed, rendered))
    return 0


def cmd_read_first(args) -> int:
    sys.stdout.write(read_first(DOCS.read_text()))
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("scan")
    s.add_argument("--since")
    s.add_argument("--logs", nargs="+")
    s.add_argument("--load-gate", action="store_true", help="skip the scan above the baseline load bar")
    r = sub.add_parser("render")
    r.add_argument("--force-digest", action="store_true")
    a = sub.add_parser("add")
    a.add_argument("--id", required=True)
    a.add_argument("--date", default=utcnow().strftime("%Y-%m-%d"))
    a.add_argument("--account", required=True)
    a.add_argument("--note", required=True)
    sub.add_parser("compose")
    sub.add_parser("read-first")
    args = p.parse_args(argv)
    return {"scan": cmd_scan, "render": cmd_render, "add": cmd_add, "compose": cmd_compose,
            "read-first": cmd_read_first}[args.cmd](args)


if __name__ == "__main__":
    raise SystemExit(main())
