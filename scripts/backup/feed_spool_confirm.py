#!/usr/bin/env python3
"""scripts/backup/feed_spool_confirm.py -- which feed spool files are safe to discard (operator 2026-12-24).

Must-send before discard: common/feed_retention.py writes the national raw rows of the busy SWIM feeds to gzip JSONL
spool files under FEED_SPOOL_DIR (default /var/lib/corporatetraveldc/feed-spool, inside every Borg archive of
ctdi-backup.sh). The poller deletes those rows, and the file, only when this script's CONFIRMED.json lists the file
with the same SHA-256 and BOTH confirmations:

  borg     the first `backup` entry in the private ledger (backup_ledger.py) whose archive ctdi-<UTC start> started
           after the file was last written, with no Borg warning. With --borg-list (BORG_REPO and BORG_PASSCOMMAND
           set, as inside ctdi-backup.sh) the file must also appear in `borg list` of that archive, and a warning
           no longer blocks.
  proton   a later `sync` entry with ok true and verified true (the proton_sync.py hash run). LOCAL ONLY (held by the
           sync gate), a failed sync and an unverified copy (the rclone path, no hash run) do not confirm.
           FEED_SPOOL_ACCEPT_UNVERIFIED=1 lets an ok rclone copy count.

A file without both is listed under "held" with the reason; nothing is deleted. A broken ledger chain confirms
nothing. The Proton upload record is the sync entry's ledger seq and entry hash.

    feed_spool_confirm.py [--spool DIR] [--out FILE] [--borg-list] [--dry-run]

Run by ctdi-backup.sh at the end of every run (podman unshare, so the container-owned files are readable). Prints
counts only. ASCII output. Never deletes anything.
"""
from __future__ import annotations

import argparse
import calendar
import hashlib
import importlib.util
import json
import os
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
SPOOL = Path(os.environ.get("FEED_SPOOL_DIR", "/var/lib/corporatetraveldc/feed-spool"))
CONFIRM_NAME = "CONFIRMED.json"


def _ledger():
    spec = importlib.util.spec_from_file_location("backup_ledger", HERE / "backup_ledger.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def archive_start(name: str) -> float | None:
    """ctdi-YYYYmmddTHHMMSSZ -> epoch; None for any other name (catch-up runs create no archive)."""
    if not str(name or "").startswith("ctdi-"):
        return None
    try:
        return float(calendar.timegm(time.strptime(name[5:], "%Y%m%dT%H%M%SZ")))
    except ValueError:
        return None


def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def decide(files: dict[str, float], entries: list[dict], *, accept_unverified: bool = False,
           listed: dict[str, set[str]] | None = None) -> tuple[dict, dict]:
    """files {rel: mtime}; entries = the ledger. Returns (confirmed {rel: {...}}, held {rel: reason}).
    listed {archive: set of spool paths}, when given, is the borg list result per archive."""
    backups = [e for e in entries if e.get("kind") == "backup"
               and isinstance((e.get("data") or {}).get("archive"), dict)]
    syncs = [e for e in entries if e.get("kind") == "sync"]
    confirmed, held = {}, {}
    for rel, mtime in sorted(files.items()):
        b = None
        for e in backups:
            name = e["data"]["archive"].get("name") or ""
            start = archive_start(name)
            if start is None or start <= mtime:
                continue
            if listed is not None:
                if rel not in listed.get(name, set()):
                    continue
            elif e["data"].get("borg_warnings"):
                continue
            b = e
            break
        if b is None:
            held[rel] = "no_archive_yet"
            continue
        reason, s_ok = "no_sync_yet", None
        for s in syncs:
            if s.get("seq", 0) <= b.get("seq", 0):
                continue
            d = s.get("data") or {}
            if d.get("ok") and (d.get("verified") or accept_unverified):
                s_ok = s
                break
            reason = ("local_only" if d.get("local_only") else
                      "sync_unverified" if d.get("ok") else "sync_failed")
        if s_ok is None:
            held[rel] = reason
            continue
        confirmed[rel] = {"borg_archive": b["data"]["archive"].get("name"), "borg_seq": b.get("seq"),
                          "proton_upload": f"seq:{s_ok.get('seq')} hash:{s_ok.get('entry_hash')}",
                          "proton_target": (s_ok.get("data") or {}).get("target"),
                          "verified": bool((s_ok.get("data") or {}).get("verified"))}
    return confirmed, held


def borg_listed(archives: list[str], spool: Path) -> dict[str, set[str]]:
    """{archive: spool paths relative to the spool dir} from `borg list --json-lines`. Needs BORG_REPO and
    BORG_PASSCOMMAND in the environment; an archive that cannot be listed gives an empty set (held)."""
    out: dict[str, set[str]] = {}
    prefix = str(spool).lstrip("/") + "/"
    for a in archives:
        got: set[str] = set()
        try:
            r = subprocess.run(["borg", "list", "--json-lines", f"::{a}", str(spool).lstrip("/")],
                               capture_output=True, text=True, timeout=1800, stdin=subprocess.DEVNULL)
            for line in r.stdout.splitlines() if r.returncode == 0 else []:
                p = (json.loads(line).get("path") or "")
                if p.startswith(prefix) and p.endswith(".jsonl.gz"):
                    got.add(p[len(prefix):])
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
        out[a] = got
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--spool", type=Path, default=SPOOL)
    ap.add_argument("--out", type=Path, default=None)
    ap.add_argument("--borg-list", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    out = a.out or (a.spool / CONFIRM_NAME)
    bl = _ledger()
    ok, _head = bl.verify()
    paths = sorted(p for p in a.spool.glob("*/*.jsonl.gz") if p.is_file()) if a.spool.is_dir() else []
    files = {str(p.relative_to(a.spool)): p.stat().st_mtime for p in paths}
    if not ok:
        confirmed, held = {}, {rel: "ledger_broken" for rel in files}
    else:
        entries = bl.entries()
        listed = None
        if a.borg_list and os.environ.get("BORG_REPO") and os.environ.get("BORG_PASSCOMMAND"):
            names = [e["data"]["archive"].get("name") for e in entries if e.get("kind") == "backup"
                     and isinstance((e.get("data") or {}).get("archive"), dict)]
            oldest = min(files.values(), default=None)
            names = [n for n in names if n and oldest is not None and (archive_start(n) or 0) > oldest]
            listed = borg_listed(names[:3], a.spool)
        confirmed, held = decide(files, entries, listed=listed,
                                 accept_unverified=os.environ.get("FEED_SPOOL_ACCEPT_UNVERIFIED") == "1")
    for rel, v in confirmed.items():
        v["sha256"] = sha256_file(a.spool / rel)
    doc = {"generated": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "source": "feed_spool_confirm.py",
           "ledger_ok": ok, "files": confirmed, "held": held}
    reasons: dict[str, int] = {}
    for r in held.values():
        reasons[r] = reasons.get(r, 0) + 1
    print(f"feed-spool-confirm: {len(files)} spool file(s), {len(confirmed)} confirmed (Borg + Proton), "
          f"{len(held)} held {json.dumps(reasons, sort_keys=True)}")
    if a.dry_run or not a.spool.is_dir():
        return 0
    tmp = out.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(doc, sort_keys=True, indent=1))
    os.chmod(tmp, 0o644)
    os.replace(tmp, out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
