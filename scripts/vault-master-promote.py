#!/usr/bin/env python3
"""scripts/vault-master-promote.py -- promote filed contributions into their append-only vault masters, and watch for
masters and registries that fall behind (operator 2026-12-23).

WHY. Agents write the vault only as create-only contributions, so a master (the backing ledger, the casebook) moves
only when the operator appends to it. Nothing did that, and nothing said that nobody did: on 2026-12-23 the backing
ledger still ended at its 2026-10-21 entries with nine filed batches waiting (10-28 to 12-23), and the casebook stopped
at G29 / D19 / P42 while contributions ran to G60 / D31 / P78. A promoter spec was written on 2026-12-09 and parked
waiting on a decision while the gap grew. This script is that promoter, for every master in config/vault-masters.json,
plus a sentinel that pushes while any master or the box's scheduled-task registry lags.

    scripts/with-dispatch-env.sh env PYTHONPATH=src python3 scripts/vault-master-promote.py plan    [--json]
    scripts/with-dispatch-env.sh env PYTHONPATH=src python3 scripts/vault-master-promote.py apply   [--master NAME] [--all]
    scripts/with-dispatch-env.sh env PYTHONPATH=src python3 scripts/vault-master-promote.py sentinel [--no-push]
    scripts/with-dispatch-env.sh env PYTHONPATH=src python3 scripts/vault-master-promote.py status
    scripts/with-dispatch-env.sh env PYTHONPATH=src python3 scripts/vault-master-promote.py drop --id BL-...
    scripts/with-dispatch-env.sh env PYTHONPATH=src python3 scripts/vault-master-promote.py spec [--plan] [--file FILE]

APPROVAL (2026-12-23, the deferred half of the 12-09 spec). A waiting entry reaches a master in one of two ways:
  - a signed `ledger-promote` approval for its batch: the sentinel raises one request per master and batch (pattern
    ledger-promote-<master>-<sha8 of the batch's ids>), listing every entry id and heading, reuses it while it is
    pending, and pushes (push + email, the quiet windows held) once a day until it is signed. The request never
    expires (governance.NO_EXPIRY_KINDS). An allow appends exactly that batch at the next sentinel run; a deny keeps
    the entries filed and out of the master, and they are not asked again (`drop` removes one before approving);
  - a signed publish: a published Executive Standard post (a signed blog-repo commit, draft not true) whose front
    matter cites `backing: [BL-...]` promotes those cited entries, marked approved-by-publish <slug> <commit>.
  Nothing is auto-approved, and the box (the requester) can never approve its own request (governance.resolve_signed).
  `apply` appends only approved entries; `apply --all` is the operator-run catch-up that appends every waiting entry.

OPERATOR-RUN ONLY. `apply` writes the vault master with the operator's WebDAV login, so an agent account cannot run
it (it holds no vault credential). It never edits, reorders or removes existing master text:
  - the new master is the old master's bytes, unchanged, plus one dated promotion block at the end;
  - the old master is first saved, create-only, to <master folder>/history/<name>-<UTC stamp>.md;
  - the write carries If-Match on the ETag it read, so a concurrent edit fails the write instead of being lost;
  - the appended block passes the scrub gate first; the result is read back and checked byte for byte.
Rerun-safe: every promoted entry carries a `promoted-id` marker, and an entry whose id or text is already in the
master is never appended again. Casebook entries keep their own numbers (G/D/P); a casebook contribution without a
number (a guardrail-proof draft) is reported for the operator to number, never appended.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "config" / "vault-masters.json"
STATE_FILE = Path(os.environ.get("VAULT_MASTER_STATE",
                                 str(Path.home() / ".local/state/ctdc/vault-master-sentinel.json")))
SPEC_STATE = Path(os.environ.get("SPEC_PROMOTE_STATE", str(Path.home() / ".local/state/ctdc/spec-promote.json")))
STATUS_JSON = "/srv/ctdc-handoff/status/status.json"
PUSH_EVERY_S = 24 * 3600

MARK_RE = re.compile(r"<!-- promoted-id: (\S+)")
DATED_RE = re.compile(r"^### (\d{4}-\d{2}-\d{2})\b.*$", re.M)
CASE_START_RE = re.compile(r"^(?:\*\*([GDP])(\d+)\.|#{2,4} ([GDP])(\d+)\b[ .(:])", re.M)
STAMP_RE = re.compile(r"(\d{8}T\d{6}Z)")


# ── text helpers (pure; tested) ────────────────────────────────────────────────────────────────────────────────
def strip_front_matter(text: str) -> str:
    """Drop every leading `---` front-matter block (a contribution carries the gateway's block and its own)."""
    t = text.lstrip("﻿")
    while t.startswith("---\n"):
        end = t.find("\n---\n", 4)
        if end < 0:
            break
        t = t[end + 5:].lstrip("\n")
    return t


def norm(text: str) -> str:
    return " ".join(text.split())


def sha8(text: str) -> str:
    return hashlib.sha256(norm(text).encode("utf-8")).hexdigest()[:8]


def split_dated(text: str) -> list[tuple[str, str]]:
    """Backing-ledger entries: each starts at `### YYYY-MM-DD ...` and runs to the next `### `, `## ` heading or a
    `---` rule. Returns [(id, entry text)], id = BL-<date>-<sha8 of the entry>."""
    body = strip_front_matter(text)
    out = []
    for m in DATED_RE.finditer(body):
        rest = body[m.start():]
        stop = re.search(r"\n(?=### |## |---\s*\n)", rest[4:])
        entry = rest[: stop.start() + 4] if stop else rest
        entry = entry.rstrip() + "\n"
        out.append((f"BL-{m.group(1)}-{sha8(entry)}", entry))
    return out


def split_casebook(text: str) -> list[tuple[str, str]]:
    """Casebook entries: each starts at `**G30. ...` or a `## G59.` / `## G60 (` heading and runs to the next entry
    start or the next `#`/`##` heading or `---` rule. Table rows (`| **G30** |`) never match. Returns [(G30, text)]."""
    body = strip_front_matter(text)
    starts = list(CASE_START_RE.finditer(body))
    out = []
    for i, m in enumerate(starts):
        letter = m.group(1) or m.group(3)
        num = m.group(2) or m.group(4)
        end = starts[i + 1].start() if i + 1 < len(starts) else len(body)
        chunk = body[m.start():end]
        is_heading = chunk.startswith("#")
        stop_re = r"\n(?=# |---\s*\n)" if is_heading else r"\n(?=# |## |### |---\s*\n)"
        stop = re.search(stop_re, chunk[1:])
        if stop:
            chunk = chunk[: stop.start() + 1]
        out.append((f"{letter}{int(num)}", chunk.rstrip() + "\n"))
    return out


def master_ids(master_text: str, splitter: str) -> tuple[set[str], set[str]]:
    """(ids present, normalised hashes of entries present) in a master."""
    ids = set(MARK_RE.findall(master_text))
    hashes = set()
    if splitter == "dated-heading":
        for i, e in split_dated(master_text):
            ids.add(i)
            hashes.add(sha8(e))
    else:
        for i, e in split_casebook(master_text):
            ids.add(i)
            hashes.add(sha8(e))
    return ids, hashes


def plan_master(master_text: str, contributions: list[dict], splitter: str) -> dict:
    """contributions: [{"name", "text", "submitted"}], oldest first. Returns the entries to append (later files win
    for a repeated casebook number), the sources used, and the contributions that hold no numbered entry."""
    have_ids, have_hashes = master_ids(master_text, splitter)
    split = split_dated if splitter == "dated-heading" else split_casebook
    pending: dict[str, dict] = {}
    superseded, unnumbered = [], []
    for c in sorted(contributions, key=lambda c: c["name"]):
        entries = split(c["text"])
        if not entries:
            unnumbered.append(c["name"])
            continue
        for eid, text in entries:
            if eid in have_ids or sha8(text) in have_hashes:
                continue
            if eid in pending:
                superseded.append((eid, pending[eid]["source"], c["name"]))
            pending[eid] = {"id": eid, "text": text, "source": c["name"], "submitted": c.get("submitted", "")}
    order = sorted(pending.values(), key=_entry_order(splitter))
    return {"pending": order, "superseded": superseded, "unnumbered": unnumbered,
            "sources": sorted({p["source"] for p in order})}


def _entry_order(splitter: str):
    if splitter == "dated-heading":
        return lambda p: (p["id"][3:13], p["source"])
    return lambda p: ("GDP".index(p["id"][0]), int(p["id"][1:]))


def _demote(entry: str) -> str:
    """A casebook entry written as `## G59. Title` sits under the promotion block's `###` section headings, so its own
    headings move down two levels. Text is otherwise unchanged."""
    return re.sub(r"^(#{2,3}) ", lambda m: "#" * (len(m.group(1)) + 2) + " ", entry, flags=re.M)


SECTION = {"G": "A. Guardrails", "D": "B. Development examples", "P": "C. Pitfalls"}


def _mark(e: dict, why: dict | None) -> str:
    r = (why or {}).get(e["id"])
    return f"<!-- promoted-id: {e['id']} from {e['source']}{'; ' + r if r else ''} -->"


def compose_block(name: str, plan: dict, splitter: str, when: str, why: dict | None = None) -> str:
    """The one block appended to a master. Every entry carries a promoted-id marker (rerun-safety) and, when given,
    why it was promoted (approval <id> / approved-by-publish <slug> <commit> / operator catch-up)."""
    p = plan["pending"]
    head = [f"\n\n---\n\n## PROMOTED {when} -- {len(p)} entr{'y' if len(p) == 1 else 'ies'} from "
            f"{len(plan['sources'])} filed contribution{'s' if len(plan['sources']) != 1 else ''}",
            "",
            f"Appended by scripts/vault-master-promote.py (operator-run). The text above this line is unchanged; each "
            f"entry below is verbatim from its contribution{' (its headings moved down two levels to fit)' if splitter != 'dated-heading' else ''}.",
            "Sources:"]
    head += [f"- `{s}`" for s in plan["sources"]]
    lines = ["\n".join(head), ""]
    if splitter == "dated-heading":
        for e in p:
            lines.append(f"{_mark(e, why)}\n{e['text']}")
    else:
        for letter in "GDP":
            group = [e for e in p if e["id"][0] == letter]
            if not group:
                continue
            lines.append(f"### {SECTION[letter]}\n")
            for e in group:
                lines.append(f"{_mark(e, why)}\n{_demote(e['text'])}")
    return "\n".join(lines).rstrip() + "\n"


def stamp_of(name: str) -> str:
    m = STAMP_RE.search(name)
    return m.group(1) if m else ""


def age_days(stamp: str, now: float) -> float:
    if not stamp:
        return 0.0
    t = datetime.strptime(stamp, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc).timestamp()
    return (now - t) / 86400


def lagging(plan: dict, now: float, lag_days: float) -> list[dict]:
    """Entries waiting longer than lag_days since their contribution was filed."""
    return [e for e in plan["pending"] if age_days(stamp_of(e["source"]), now) > lag_days]


def registry_gaps(timer_units: list[str], registry_text: str) -> list[str]:
    """Timers that no registry file names. A timer counts as named by its full unit name or its name without the
    `corporatetraveldc-` prefix and `.timer` suffix."""
    low = registry_text.lower()
    missing = []
    for u in sorted(set(timer_units)):
        short = u.removesuffix(".timer").removeprefix("corporatetraveldc-").lower()
        if u.lower() not in low and short not in low:
            missing.append(u)
    return missing


def load_quiet_window():
    """Reuse the backup-sync push's quiet windows (21:00-22:00 and 05:00-06:00 America/New_York)."""
    spec = importlib.util.spec_from_file_location("sync_gate_qw", ROOT / "scripts/backup/sync_gate.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.in_quiet_window


def push_due(state: dict, now: float, quiet) -> bool:
    """One push a day while anything lags, never inside a quiet window (the next run after it sends)."""
    if quiet(now):
        return False
    return now - float(state.get("last_push", 0)) >= PUSH_EVERY_S


# ── approvals and publish citations (pure where possible; tested) ─────────────────────────────────────────────
LEDGER_STATE = Path(os.environ.get("LEDGER_PROMOTE_STATE",
                                   str(Path.home() / ".local/state/ctdc/ledger-promote.json")))
REQUESTER = "box:vault-master-sentinel"      # never a human approval signer, so it can never approve
BL_ID_RE = re.compile(r"\bBL-\d{4}-\d{2}-\d{2}-[0-9a-f]{8}\b")


def batch_pattern(master: str, ids: list[str]) -> str:
    return f"ledger-promote-{master}-{hashlib.sha256(' '.join(sorted(ids)).encode()).hexdigest()[:8]}"


def heading(text: str) -> str:
    line = next((ln for ln in text.splitlines() if ln.strip()), "")
    return re.sub(r"^[#*\s]+", "", line).strip()[:140]


def lp_load(path: Path | None = None) -> dict:
    try:
        st = json.loads((path or LEDGER_STATE).read_text())
    except (OSError, ValueError):
        st = {}
    st.setdefault("batches", {})
    st.setdefault("dropped", [])
    st.setdefault("published", {})
    return st


def lp_save(st: dict, path: Path | None = None) -> None:
    p = path or LEDGER_STATE
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, sort_keys=True, indent=1))
    tmp.replace(p)


class Approvals:
    """The governance calls the promoter needs. Tests replace it."""

    def create(self, pattern: str, command: str, reasoning: str) -> str:
        from common import governance
        r = governance.create_approval(pattern, command, kind="ledger-promote", requester=REQUESTER,
                                       reasoning=reasoning, ttl_seconds=governance.approval_ttl("ledger-promote"))
        return r["id"]

    def status(self, request_id: str) -> str:
        from common import governance
        row = governance.approval_view(request_id) or {}
        return row.get("status", "missing")

    def withdraw(self, request_id: str) -> None:
        from common import governance
        governance.withdraw_approval(request_id, REQUESTER)


def refresh(st: dict, appr) -> None:
    """Copy each open batch's request status from governance (pending, allowed, denied, withdrawn, ...)."""
    for b in st["batches"].values():
        if b.get("status") == "pending":
            b["status"] = appr.status(b["request_id"])


def _ids_in(st: dict, master: str, statuses: tuple[str, ...]) -> set[str]:
    return {i for b in st["batches"].values() if b["master"] == master and b.get("status") in statuses
            for i in b["ids"]}


def raise_batch(st: dict, master: str, plan: dict, appr, now: float) -> dict | None:
    """One request per master and batch. A pending one is reused (new entries wait for the next batch). Entries
    already in an open, allowed or denied batch, dropped, or cited by a publish are not asked again."""
    refresh(st, appr)
    for pat, b in st["batches"].items():
        if b["master"] == master and b.get("status") == "pending":
            return {"pattern": pat, "request_id": b["request_id"], "count": len(b["ids"]), "new": False}
    skip = (_ids_in(st, master, ("pending", "allowed", "denied", "promoted")) | set(st["dropped"])
            | set(st["published"]))
    new = [e for e in plan["pending"] if e["id"] not in skip]
    if not new:
        return None
    ids = [e["id"] for e in new]
    pat = batch_pattern(master, ids)
    command = (f"vault-master-promote: append these {len(new)} filed entr{'y' if len(new) == 1 else 'ies'} "
               f"verbatim to the end of the {master} master; nothing in it is edited or removed.\n"
               + "\n".join(f"{e['id']}  {heading(e['text'])}  (from {e['source']})" for e in new))
    rid = appr.create(pat, command, f"{len(new)} filed entries for {master} wait outside the master")
    st["batches"][pat] = {"master": master, "ids": ids, "request_id": rid, "status": "pending", "created": now}
    return {"pattern": pat, "request_id": rid, "count": len(new), "new": True}


def approved(st: dict, master: str) -> dict[str, str]:
    """Entry id -> why, for every entry an allowed batch or a signed publish approves and not yet promoted."""
    out = {}
    for b in st["batches"].values():
        if b["master"] == master and b.get("status") == "allowed":
            for i in b["ids"]:
                out[i] = f"approval {b['request_id']}"
    for i, why in st["published"].items():
        if why.get("master", "backing-ledger") == master and not why.get("promoted"):
            out[i] = f"approved-by-publish {why['slug']} {why['commit'][:12]}"
    return {i: w for i, w in out.items() if i not in set(st["dropped"])}


def mark_promoted(st: dict, master: str, ids: set[str]) -> list[str]:
    """Record promoted ids; a batch whose ids are all in the master is closed. Returns the request ids of batches
    that were still PENDING (the operator's catch-up promoted them first): the caller withdraws those requests."""
    st["promoted_ids"] = sorted(set(st.get("promoted_ids", [])) | set(ids))
    done = set(st["promoted_ids"])
    stale = []
    for b in st["batches"].values():
        if b["master"] == master and b.get("status") in ("allowed", "pending") and set(b["ids"]) <= done:
            if b["status"] == "pending":
                stale.append(b["request_id"])
            b["status"] = "promoted"
    for i in ids:
        if i in st["published"]:
            st["published"][i]["promoted"] = True
    return stale


def _promoted_ids(st: dict) -> set[str]:
    return set(st.get("promoted_ids", []))


def front_matter_backing(text: str) -> tuple[bool, list[str]]:
    """(published, cited BL ids) from a post's front matter: published unless `draft: true`; ids from a `backing:`
    field, inline list or YAML list."""
    if not text.startswith("---\n"):
        return False, []
    end = text.find("\n---\n", 4)
    fm = text[4:end] if end > 0 else ""
    if re.search(r"^draft:\s*true\b", fm, re.M):
        return False, []
    m = re.search(r"^backing:[ \t]*(.*)$((?:\n[ \t]+-.*)*)", fm, re.M)
    if not m:
        return True, []
    return True, sorted(set(BL_ID_RE.findall(m.group(1) + m.group(2))))


def publish_citations(repo: Path, verify) -> dict[str, dict]:
    """Entry id -> {slug, commit} for every cited entry in a published post whose newest commit is signed.
    verify(repo, path) -> commit hash when that file's newest commit carries a good signature, else None."""
    out = {}
    for f in sorted((repo / "_md").glob("*.md")):
        try:
            published, ids = front_matter_backing(f.read_text(encoding="utf-8"))
        except OSError:
            continue
        if not (published and ids):
            continue
        commit = verify(repo, f)
        if not commit:
            continue
        for i in ids:
            out.setdefault(i, {"slug": f.stem, "commit": commit, "master": "backing-ledger"})
    return out


def git_signed_commit(repo: Path, path: Path) -> str | None:
    """The newest commit touching path, when git reports a good signature (G, or U: good, unknown validity)."""
    try:
        out = subprocess.run(["git", "-C", str(repo), "log", "-1", "--format=%H %G?", "--", str(path)],
                             capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL).stdout.split()
    except (OSError, subprocess.SubprocessError):
        return None
    return out[0] if len(out) == 2 and out[1] in ("G", "U") else None


# ── vault I/O (operator login, at run time only) ───────────────────────────────────────────────────────────────
def _wd():
    from second_brain import webdav_client
    return webdav_client


def rel(path: str) -> str:
    return f"{_wd().BUSINESS_ROOT}/{path.strip('/')}"


def list_tree(path: str) -> list[str]:
    """Every file under a contribution folder (one level of account subfolders)."""
    import requests
    wd = _wd()
    out = []
    url = wd._url(rel(path)).rstrip("/") + "/"
    body = ('<?xml version="1.0" encoding="utf-8"?><d:propfind xmlns:d="DAV:"><d:prop><d:resourcetype/>'
            '</d:prop></d:propfind>')
    r = requests.request("PROPFIND", url, auth=wd._auth(), data=body, allow_redirects=False, timeout=30,
                         headers={"Host": wd.HOST_HEADER, "Content-Type": "application/xml", "Depth": "1"})
    if r.status_code == 404:
        return []
    r.raise_for_status()
    hrefs = re.findall(r"<d:href>([^<]+)</d:href>", r.text)
    from urllib.parse import unquote
    base = unquote(re.sub(r"^https?://[^/]+", "", url)).rstrip("/")
    for h in hrefs:
        h = unquote(h).rstrip("/")
        if h == base or not h.startswith(base + "/"):
            continue
        sub = path.strip("/") + "/" + h[len(base) + 1:]
        if h.endswith(".md"):
            out.append(sub)
        elif "." not in h.rsplit("/", 1)[-1]:
            out.extend(list_tree(sub))
    return sorted(set(out))


def get_text(path: str) -> str | None:
    b = _wd().get(rel(path))
    return None if b is None else b.decode("utf-8")


def get_with_etag(path: str) -> tuple[str, str]:
    import requests
    wd = _wd()
    r = requests.get(wd._url(rel(path)), auth=wd._auth(), headers={"Host": wd.HOST_HEADER}, timeout=30,
                     allow_redirects=False)
    r.raise_for_status()
    return r.content.decode("utf-8"), r.headers.get("ETag", "")


def put_if_match(path: str, content: str, etag: str) -> None:
    import requests
    wd = _wd()
    if not etag:
        raise RuntimeError(f"{path}: the server gave no ETag, so a safe update is impossible; nothing written")
    r = requests.request("PUT", wd._url(rel(path)), auth=wd._auth(), data=content.encode("utf-8"), timeout=60,
                         allow_redirects=False,
                         headers={"Host": wd.HOST_HEADER, "Content-Type": "text/markdown", "If-Match": etag})
    if r.status_code == 412:
        raise RuntimeError(f"{path}: the master changed since it was read (412); nothing written, rerun")
    r.raise_for_status()


def read_contributions(folder: str) -> list[dict]:
    out = []
    for p in list_tree(folder):
        t = get_text(p)
        if t is not None:
            out.append({"name": p.rsplit("/", 1)[-1], "path": p, "text": t, "submitted": stamp_of(p)})
    return out


def build_plans(cfg: dict, only: str | None = None) -> list[dict]:
    plans = []
    for m in cfg["masters"]:
        if only and m["name"] != only:
            continue
        master = get_text(m["master"]) or ""
        contribs = read_contributions(m["contributions"])
        p = plan_master(master, contribs, m["splitter"])
        p.update(name=m["name"], master=m["master"], splitter=m["splitter"], master_text=master,
                 contributions=len(contribs))
        plans.append(p)
    return plans


def cmd_plan(cfg: dict, as_json: bool, only: str | None) -> int:
    plans = build_plans(cfg, only)
    if as_json:
        print(json.dumps([{k: v for k, v in p.items() if k != "master_text"} | {"pending": [
            {k: e[k] for k in ("id", "source")} for e in p["pending"]]} for p in plans], indent=1))
        return 0
    for p in plans:
        print(f"== {p['name']}: {len(p['pending'])} entr{'y' if len(p['pending']) == 1 else 'ies'} to append "
              f"from {len(p['sources'])} of {p['contributions']} contribution(s) -> {p['master']}")
        for e in p["pending"]:
            print(f"   + {e['id']:<22} {e['source']}")
        for eid, old, new in p["superseded"]:
            print(f"   ~ {eid} appears again: {new} replaces {old}")
        for u in p["unnumbered"]:
            print(f"   ? no numbered entry, not appended (the operator numbers it): {u}")
    return 0


def cmd_apply(cfg: dict, only: str | None, all_entries: bool = False, st: dict | None = None) -> int:
    """Append to each master: with all_entries (the operator-run catch-up) every waiting entry; otherwise only the
    entries an allowed ledger-promote batch or a signed publish approves."""
    from second_brain.scrub_gate import gate
    from second_brain.index_db import get_conn, index_note
    own = st is None
    st = lp_load() if own else st
    when = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%MZ")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    rc = 0
    for m in cfg["masters"]:
        if only and m["name"] != only:
            continue
        old, etag = get_with_etag(m["master"])
        contribs = read_contributions(m["contributions"])
        p = plan_master(old, contribs, m["splitter"])
        if all_entries:
            why = {e["id"]: "operator catch-up" for e in p["pending"] if e["id"] not in set(st["dropped"])}
        else:
            why = approved(st, m["name"])
        p["pending"] = [e for e in p["pending"] if e["id"] in why]
        p["sources"] = sorted({e["source"] for e in p["pending"]})
        if not p["pending"]:
            print(f"== {m['name']}: nothing to append ({'already current' if all_entries else 'no approved entry waits'})")
            continue
        block = compose_block(m["name"], p, m["splitter"], when, why)
        gate(block, source=f"vault-master-promote:{m['name']}")
        new = old.rstrip("\n") + "\n" + block
        assert new.startswith(old.rstrip("\n")), "existing master text would change"
        folder, base = m["master"].rsplit("/", 1)
        snap = f"{folder}/history/{base[:-3]}-{stamp}.md"
        _wd().put_create_only(rel(snap), old)
        put_if_match(m["master"], new, etag)
        back = get_text(m["master"]) or ""
        if back != new:
            print(f"!! {m['name']}: the read-back differs from what was written; the pre-promotion copy is {snap}")
            rc = 1
            continue
        with get_conn() as conn:
            index_note(conn, rel(m["master"]), title=base[:-3], content=new, tags=f"{m['name']},master,promoted",
                       ingest_method="promotion")
        for rid in mark_promoted(st, m["name"], {e["id"] for e in p["pending"]}):
            try:   # the catch-up already appended this batch; its signature is no longer needed
                Approvals().withdraw(rid)
            except Exception as exc:  # noqa: BLE001
                print(f"   (could not withdraw the now-unneeded request {rid}: {exc})")
        last = p["pending"][-1]["id"]
        print(f"== {m['name']}: appended {len(p['pending'])} entr{'y' if len(p['pending']) == 1 else 'ies'} from "
              f"{len(p['sources'])} contribution(s); last entry now {last}; pre-promotion copy {snap}")
        for u in p["unnumbered"]:
            print(f"   ? not appended, needs a number: {u}")
    if own:
        lp_save(st)
    return rc


def approval_round(cfg: dict, plans: list[dict], st: dict, appr, now: float, alert=None, resolve=None,
                   citations: dict | None = None) -> list[str]:
    """The sentinel's approval step, without vault writes: record publish citations for waiting entries, refresh the
    batches, raise or reuse one request per master, and push for every pending request (one a day, quiet windows
    held, push + email); a batch no longer pending gets its resolved notice. Returns report lines."""
    lines = []
    waiting = {p["name"]: {e["id"] for e in p["pending"]} for p in plans}
    for i, c in (citations or {}).items():
        if i in waiting.get(c.get("master", "backing-ledger"), set()) and i not in st["published"]:
            st["published"][i] = c
    refresh(st, appr)
    for p in plans:
        r = raise_batch(st, p["name"], p, appr, now)
        if r:
            lines.append(f"{p['name']}: {r['count']} entries wait for a signed ledger-promote request "
                         f"({'new' if r['new'] else 'pending'} {r['pattern']})")
    for pat, b in st["batches"].items():
        key = f"ledger-promote:{pat}"
        if b.get("status") == "pending" and alert:
            alert(key, f"Ledger promotion waits: {b['master']}",
                  f"{len(b['ids'])} filed entries for {b['master']} wait for your signature. Read them: "
                  f"scripts/approve.sh list", now=now, priority=3, kind="ledger_promote_request")
        elif b.get("status") != "pending" and resolve:
            resolve(key, f"{b['master']} batch {pat[-8:]}: {b.get('status')}.", now=now)
    return lines


def box_timers() -> list[str]:
    units = []
    try:
        out = subprocess.run(["systemctl", "--user", "list-timers", "--all", "--no-legend", "--plain"],
                             capture_output=True, text=True, timeout=20, stdin=subprocess.DEVNULL).stdout
        units += [w for line in out.splitlines() for w in line.split() if w.endswith(".timer")]
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        st = json.loads(Path(STATUS_JSON).read_text())
        units += [t["unit"] for t in st.get("timers", []) if t.get("unit", "").endswith(".timer")]
    except (OSError, ValueError):
        pass
    return sorted({u for u in units if u.startswith(("corporatetraveldc-", "ctdc-"))})


def cmd_sentinel(cfg: dict, push: bool) -> int:
    now = time.time()
    lag_days = float(cfg.get("lag_days", 7))
    lines = []
    lag = {}
    for p in build_plans(cfg):
        late = lagging(p, now, lag_days)
        lag[p["name"]] = len(late)
        if late:
            oldest = min(stamp_of(e["source"]) for e in late)
            lines.append(f"{p['name']}: {len(late)} entries waiting over {lag_days:g} d (oldest {oldest[:8]})")
    if push:   # approvals: publish citations, allowed batches promoted, then one request per master and batch
        st = lp_load()
        repo = Path(cfg.get("publish_repo", ""))
        cites = publish_citations(repo, git_signed_commit) if repo.is_dir() else {}
        plans = build_plans(cfg)
        from common import reconcile_alert
        for ln in approval_round(cfg, plans, st, Approvals(), now, reconcile_alert.alert, reconcile_alert.resolve,
                                 cites):
            print(ln)          # its own push (ledger_promote_request); not part of the lag push below
        if any(approved(st, p["name"]) for p in plans):
            cmd_apply(cfg, None, all_entries=False, st=st)
            approval_round(cfg, build_plans(cfg), st, Approvals(), now, None, reconcile_alert.resolve)
        lp_save(st)
        if cfg.get("spec") and os.environ.get("SPEC_PROMOTE_ENABLED", "0").strip() == "1":
            try:   # its own push (spec_promoted); a failure here never stops the masters or the registry check
                if cmd_spec(cfg):
                    lines.append("spec: a promoted change did not read back; see the sentinel log")
            except Exception as exc:  # noqa: BLE001
                lines.append(f"spec: promotion failed ({type(exc).__name__})")
    reg = cfg["registry"]
    files = [f for f in list_tree(reg["folder"]) if f"/{reg['box_account']}/" in f]
    text = "\n".join(get_text(f) or "" for f in files)
    drop = Path(reg.get("box_drop", "/srv/ctdc-handoff/box-timer-registry-from-dispatch")) / "CURRENT.md"
    try:   # the live, stamped box registry (scripts/box-timer-registry.py) names every timer it filed
        text += "\n" + drop.read_text(encoding="utf-8")
    except OSError:
        pass
    gaps = registry_gaps(box_timers(), text)
    if gaps:
        lines.append(f"registry: {len(gaps)} box timer(s) not listed ({', '.join(g.removesuffix('.timer') for g in gaps[:4])}"
                     f"{' ...' if len(gaps) > 4 else ''})")
    try:   # the end-of-run reconcile reads the lag from here (no vault read in a hook)
        st0 = json.loads(STATE_FILE.read_text())
    except (OSError, ValueError):
        st0 = {}
    st0.update(lag=lag, lag_at=now, registry_gaps=gaps)
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(st0))
    for ln in lines:
        print(ln)
    if not lines:
        print("all masters and the box registry are current")
        return 0
    if not push:
        return 1
    try:
        state = json.loads(STATE_FILE.read_text())
    except (OSError, ValueError):
        state = {}
    if push_due(state, now, load_quiet_window()):
        from common import ntfy_push
        msg = ("; ".join(lines) + ". Promote: bash /srv/ctdc-ea/rmasters")[:200]
        ntfy_push.send(topic="ops-health", title="Vault masters behind", message=msg, priority=3,
                       kind="vault_master_lag", vertical="platform_ops",
                       detail={"state": "lagging", "day": datetime.now(timezone.utc).strftime("%Y-%m-%d")})
        state["last_push"] = now
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        STATE_FILE.write_text(json.dumps(state))
    return 1


def spec_changes(cfg_spec: dict, contribs: list[dict]) -> list[dict]:
    """The spec-change blocks of the allowed accounts' contributions, oldest first. The account is the folder the
    gateway files under (a contributor cannot write another account's folder)."""
    from second_brain.spec_promote import parse_changes
    out = []
    for c in sorted(contribs, key=lambda c: (c["submitted"], c["name"])):
        account = c["path"].removeprefix(cfg_spec["contributions"].rstrip("/") + "/").split("/", 1)[0]
        if account in cfg_spec["accounts"] and c["submitted"] >= cfg_spec["since"]:
            out += parse_changes(c["text"], c["name"])
    return out


def cmd_spec(cfg: dict, file: str | None = None, plan_only: bool = False, alert=None) -> int:
    """Promote operator-approved spec changes (second_brain/spec_promote.py holds the rules; operator 2026-12-25).
    file: an operator's own run over one local file, which may also write a target that is not auto. Without it: the
    scheduled run over the filed contributions. Same write path as a master: scrub gate, history copy, If-Match,
    read-back. A second run changes nothing."""
    from second_brain import spec_promote as sp
    spec = cfg["spec"]
    now = datetime.now(timezone.utc)
    when, stamp = now.strftime("%Y-%m-%d %H:%MZ"), now.strftime("%Y%m%dT%H%M%SZ")
    try:
        st = json.loads(SPEC_STATE.read_text())
    except (OSError, ValueError):
        st = {}
    done = st.setdefault("promoted", {})
    changes = (sp.parse_changes(Path(file).read_text(encoding="utf-8")) if file
               else spec_changes(spec, read_contributions(spec["contributions"])))
    if not changes and (plan_only or not st.get("feeds")):       # a feed that waits is tried again at every run
        print("== spec: no change is filed")
        return 0
    targets, docs, etags = spec["targets"], {}, {}
    for name in sorted({c["target"] for c in changes} & set(targets)):
        docs[name], etags[name] = get_with_etag(targets[name]["path"])
    from second_brain.scrub_gate import ScrubGateBlocked, gate
    blocked = []
    for c in list(changes):         # one blocked change waits alone; it never stops the others
        try:
            gate("\n".join([c["text"], c["approval"], *(n for n, _ in c["feeds"])]), source=f"vault-master-promote:spec:{c['id']}")
        except ScrubGateBlocked:
            changes.remove(c)
            blocked.append((c, "refused", "blocked by the scrub gate"))
    res = sp.plan(changes, targets, docs, done, when, auto=file is None)
    res["waiting"] += [b for b in blocked if b[0]["id"] not in done]
    for c in res["promoted"]:
        print(f"== spec: {'would promote' if plan_only else 'promoting'} {c['id']} into {c['target']} {c['section']} ({c['mode']})")
        for name, url in c["feeds"] if plan_only else ():
            print(f"   feed: {name or '(no name)'} ({sp.feed_host(url) or 'no host'}): {sp.feed_fault(name, url) or 'would be tried'}")
    for c, status, why in res["waiting"]:
        print(f"   {status}: {c['id'] or '(no id)'}: {why}")
    if plan_only:
        return 0
    from second_brain.index_db import get_conn, index_note
    rc, live = 0, []
    for name, new in res["docs"].items():
        mine = [c for c in res["promoted"] if c["target"] == name]
        path = targets[name]["path"]
        folder, base = path.rsplit("/", 1)
        _wd().put_create_only(rel(f"{folder}/history/{base[:-3]}-{stamp}.md"), docs[name])
        put_if_match(path, new, etags[name])
        if (get_text(path) or "") != new:
            print(f"!! {name}: the read-back differs from what was written; the earlier copy is {folder}/history/{base[:-3]}-{stamp}.md")
            rc = 1
            continue
        live += mine
        done.update({c["id"]: c["sha"] for c in mine})
        for c in mine:
            for i, (fname, url) in enumerate(c["feeds"]):
                st.setdefault("feeds", {}).setdefault(url, {"name": fname, "genre": c["genre"], "hint": c["text"][:600],
                                                            "id": c["id"], "since": now.timestamp(), "over": i >= sp.MAX_FEEDS})
        _spec_save(st)          # before the index and the report: a failure there must not promote it again
        with get_conn() as conn:
            index_note(conn, rel(path), title=base[:-3], content=new, tags=f"{name},spec,promoted", ingest_method="promotion")
        print(f"== {name}: {len(mine)} change(s) live in {path}; earlier copy {folder}/history/{base[:-3]}-{stamp}.md")
    done.update({k: v for d in docs.values() for k, v in sp.MARK_RE.findall(d)})
    res["promoted"] = live
    rss = _spec_rss(sp, live, when)
    feed_news, feed_lines = _spec_feeds(sp, st, now.timestamp())
    waiting = sorted(f"{s}:{c['id']}:{c['sha']}" for c, s, _ in res["waiting"])
    if live or feed_news or waiting != st.get("waiting", []):     # a quiet run files nothing and sends nothing
        out = Path(os.environ.get("SPEC_PROMOTE_REPORT_DIR", spec["report_dir"]))
        out.mkdir(parents=True, exist_ok=True)
        text = sp.report(res, rss, when, feed_lines)
        for fname in (f"spec-promotions-{stamp}.md", "CURRENT.md"):
            (out / fname).write_text(text, encoding="utf-8")
        if alert is None:
            from common.reconcile_alert import alert
        bits = [f"live: {', '.join(c['id'] for c in live)}"] if live else []
        bits += [f"waiting: {', '.join(c['id'] or 'no id' for c, _, _ in res['waiting'])}"] if res["waiting"] else []
        bits = feed_news + bits + rss           # a host to allow comes first: the push keeps 200 characters
        title = f"Lane spec: {len(live)} promoted, {len(res['waiting'])} waiting"
        if feed_news:
            title += f", {len(feed_news)} feed update(s)"
        alert(f"spec-promote-{stamp}", title,
              "; ".join(bits) or "no change waits now", kind="spec_promoted")
    st["waiting"] = waiting
    _spec_save(st)
    return rc


def _spec_save(st: dict) -> None:
    lp_save(st, SPEC_STATE)


def _spec_rss(sp, live: list[dict], when: str) -> list[str]:
    """Hand the promoted changes to the RSS lanes. A failure here is reported; it never undoes a promotion."""
    if not live:
        return []
    try:
        from shared import news_lanes
        from shared.rss_catalog import find_existing_category
        ctx = news_lanes.load_context()
        lines = sp.add_lane_context(ctx, live, find_existing_category, news_lanes.suggest_category, when)
        news_lanes.save_context(ctx)
        return lines
    except Exception as exc:  # noqa: BLE001
        print(f"   (RSS lane context not updated: {type(exc).__name__})")
        return [f"RSS lane context not updated ({type(exc).__name__})"]


FEED_GIVE_UP_S = 14 * 86400
FEEDS_PER_RUN = 12


def _host_addresses(host: str) -> set[str]:
    import socket
    return {i[4][0] for i in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)}


def _feed_items(url: str) -> int:
    """How many items the address gives. Raises on an unsafe address, a refusal or a network fault."""
    from shared.feed_parse import FEED_HEADERS, FEED_HEADERS_PLAIN, RETRY_PLAIN_STATUS, parse_feed
    from shared.ssrf_guard import safe_get
    resp = safe_get(url, headers=FEED_HEADERS)
    if resp.status_code in RETRY_PLAIN_STATUS:
        resp = safe_get(url, headers=FEED_HEADERS_PLAIN)
    if resp.status_code != 200:
        raise RuntimeError(f"HTTP {resp.status_code}")
    return len(parse_feed(resp.content))


def _try_feed(sp, url: str, f: dict) -> tuple[str, str]:
    """('added' | 'dropped' | 'blocked' | 'retry', what to report) for one feed of a promoted change."""
    from shared import news_lanes, rss_catalog
    fault = f"more than {sp.MAX_FEEDS} feeds in one change" if f.get("over") else sp.feed_fault(f["name"], url)
    if fault is None and rss_catalog.is_private_feed(url):
        fault = "the address carries a private key; the operator adds such a feed in the Intel tab"
    if fault:
        return "dropped", fault
    genre = f["genre"] or news_lanes.suggest_category(f["hint"])
    category = rss_catalog.find_existing_category(genre) if genre else None
    if category is None:
        return "dropped", f"no RSS category fits (genre: {f['genre'] or 'none'}); name a known one in a new change"
    if url.rstrip("/") in {u.rstrip("/") for u in rss_catalog.all_feed_urls()}:
        return "dropped", "the RSS pool has it already"
    host = sp.feed_host(url)
    try:
        if _host_addresses(host) & {"0.0.0.0", "::"}:
            return "blocked", f"Pi-hole blocks {host}. To allow it: sudo pihole allow --comment \"ctdc-research-feed:{f['id']}\" {host}"
        if not _feed_items(url):
            return "retry", "the address gives no readable feed"
    except Exception as exc:  # noqa: BLE001
        return "retry", str(exc) if type(exc) is RuntimeError else type(exc).__name__
    got = rss_catalog.add_user_feed(f["name"], url, category["id"], f"vault-master-promote:{f['id']}")
    if got == "added":
        return "added", f"in {category['id']}"
    return ("dropped", "the RSS pool has it already") if got == "exists" else ("retry", got)


def _spec_feeds(sp, st: dict, now: float) -> tuple[list[str], list[str]]:
    """Add the feeds of promoted changes to the RSS pool (operator 2026-12-26). Returns (what changed, for the push;
    every line for the report). A feed that waits stays in the state and is tried at each run for 14 days; a line goes
    out only when its state changes. The box asks for an allow entry; it never makes one."""
    news, lines = [], []
    feeds = st.get("feeds", {})
    for url in sorted(feeds, key=lambda u: feeds[u].get("tried", 0))[:FEEDS_PER_RUN]:
        f = feeds[url]
        try:
            state, why = _try_feed(sp, url, f)
        except Exception as exc:  # noqa: BLE001 -- a feed never undoes or stops a promotion
            state, why = "retry", type(exc).__name__
        if state in ("blocked", "retry") and now - f["since"] > FEED_GIVE_UP_S:
            state, why = "dropped", f"given up after 14 days; last: {why}"
        label = f"{f['name'] or 'no name'} ({sp.feed_host(url) or 'no host'})"
        if state != f.get("state") or state in ("added", "dropped"):
            news.append(f"allow {sp.feed_host(url)} in Pi-hole (feed {f['name']}; the command is in the report)"
                        if state == "blocked" else f"feed {label} {state}" + ("" if state == "added" else f": {why}"))
        if state in ("added", "dropped"):
            lines.append(f"{state}: {label}, {why} (from `{f['id']}`)")
            del feeds[url]
        else:
            f.update(state=state, why=why, tried=now)
    lines += [f"waiting: {f['name']} ({sp.feed_host(u)}), {f.get('why', 'not tried yet')} (from `{f['id']}`)" for u, f in feeds.items()]
    for ln in lines:
        print(f"   feed {ln}")
    return news, lines


def cmd_status() -> int:
    st = lp_load()
    for pat, b in sorted(st["batches"].items(), key=lambda kv: kv[1].get("created", 0)):
        print(f"{pat}  {b['status']:<9} {len(b['ids'])} entries  request {b['request_id']}")
    for i, c in sorted(st["published"].items()):
        print(f"{i}  cited by {c['slug']} ({c['commit'][:12]}){' promoted' if c.get('promoted') else ''}")
    for i in st["dropped"]:
        print(f"{i}  dropped")
    if not (st["batches"] or st["published"] or st["dropped"]):
        print("no ledger-promote batches yet")
    return 0


def drop(st: dict, entry_id: str, appr) -> str | None:
    """Leave one entry out (operator). An open batch holding it is withdrawn, so the next sentinel run files a new
    request without it. Nothing is deleted: the entry stays filed as a contribution. Returns the withdrawn pattern."""
    if entry_id not in st["dropped"]:
        st["dropped"].append(entry_id)
    for pat, b in st["batches"].items():
        if b.get("status") == "pending" and entry_id in b["ids"]:
            appr.withdraw(b["request_id"])
            b["status"] = "withdrawn"
            return pat
    return None


def cmd_drop(entry_id: str, appr) -> int:
    st = lp_load()
    pat = drop(st, entry_id, appr)
    lp_save(st)
    print(f"{entry_id} dropped{'; withdrew ' + pat if pat else ''}. It stays filed; it is never appended.")
    return 0


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    pl = sub.add_parser("plan"); pl.add_argument("--json", action="store_true"); pl.add_argument("--master")
    a = sub.add_parser("apply"); a.add_argument("--master")
    a.add_argument("--all", action="store_true", help="operator catch-up: append every waiting entry")
    s = sub.add_parser("sentinel"); s.add_argument("--no-push", action="store_true")
    sub.add_parser("status")
    d = sub.add_parser("drop"); d.add_argument("--id", required=True)
    x = sub.add_parser("spec", help="promote operator-approved lane spec changes")
    x.add_argument("--file", help="an operator's own run over one local file of spec-change blocks")
    x.add_argument("--plan", action="store_true", help="show the decision for each change; write nothing")
    args = ap.parse_args(argv)
    cfg = json.loads(CONFIG.read_text())
    if args.cmd == "plan":
        return cmd_plan(cfg, args.json, args.master)
    if args.cmd == "apply":
        return cmd_apply(cfg, args.master, all_entries=args.all)
    if args.cmd == "status":
        return cmd_status()
    if args.cmd == "drop":
        return cmd_drop(args.id, Approvals())
    if args.cmd == "spec":
        return cmd_spec(cfg, args.file, args.plan)
    return cmd_sentinel(cfg, not args.no_push)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
