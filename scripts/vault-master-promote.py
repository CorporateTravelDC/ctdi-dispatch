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
    scripts/with-dispatch-env.sh env PYTHONPATH=src python3 scripts/vault-master-promote.py apply   [--master NAME]
    scripts/with-dispatch-env.sh env PYTHONPATH=src python3 scripts/vault-master-promote.py sentinel [--no-push]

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


def compose_block(name: str, plan: dict, splitter: str, when: str) -> str:
    """The one block appended to a master. Every entry carries a promoted-id marker (rerun-safety)."""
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
            lines.append(f"<!-- promoted-id: {e['id']} from {e['source']} -->\n{e['text']}")
    else:
        for letter in "GDP":
            group = [e for e in p if e["id"][0] == letter]
            if not group:
                continue
            lines.append(f"### {SECTION[letter]}\n")
            for e in group:
                lines.append(f"<!-- promoted-id: {e['id']} from {e['source']} -->\n{_demote(e['text'])}")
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


def cmd_apply(cfg: dict, only: str | None) -> int:
    from second_brain.scrub_gate import gate
    from second_brain.index_db import get_conn, index_note
    when = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%MZ")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    rc = 0
    for m in cfg["masters"]:
        if only and m["name"] != only:
            continue
        old, etag = get_with_etag(m["master"])
        contribs = read_contributions(m["contributions"])
        p = plan_master(old, contribs, m["splitter"])
        if not p["pending"]:
            print(f"== {m['name']}: nothing to append (already current)")
            continue
        block = compose_block(m["name"], p, m["splitter"], when)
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
        last = p["pending"][-1]["id"]
        print(f"== {m['name']}: appended {len(p['pending'])} entr{'y' if len(p['pending']) == 1 else 'ies'} from "
              f"{len(p['sources'])} contribution(s); last entry now {last}; pre-promotion copy {snap}")
        for u in p["unnumbered"]:
            print(f"   ? not appended, needs a number: {u}")
    return rc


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


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    pl = sub.add_parser("plan"); pl.add_argument("--json", action="store_true"); pl.add_argument("--master")
    a = sub.add_parser("apply"); a.add_argument("--master")
    s = sub.add_parser("sentinel"); s.add_argument("--no-push", action="store_true")
    args = ap.parse_args(argv)
    cfg = json.loads(CONFIG.read_text())
    if args.cmd == "plan":
        return cmd_plan(cfg, args.json, args.master)
    if args.cmd == "apply":
        return cmd_apply(cfg, args.master)
    return cmd_sentinel(cfg, not args.no_push)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
