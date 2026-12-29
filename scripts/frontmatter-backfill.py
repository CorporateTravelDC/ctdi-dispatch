#!/usr/bin/env python3
"""scripts/frontmatter-backfill.py -- give the vault notes written before the 2026-12-23 title rule a front-matter
title (operator 2026-12-23: "Anything we have presently that was prior to the rebuild of the ontology").

OPERATOR-RUN ONLY (it writes the vault through the operator's WebDAV route):

  scripts/with-dispatch-env.sh env PYTHONPATH=src python3 scripts/frontmatter-backfill.py            # dry run
  scripts/with-dispatch-env.sh env PYTHONPATH=src python3 scripts/frontmatter-backfill.py --apply    # write

What it does:
  * Lists every Markdown note the vault index knows (vault_documents, filled by second-brain-index-scan).
  * Skips, always: contributions and the handoff/drafts mirror (create-only records: never edited), LADD and every
    privacy-list file, private / withheld / secrets paths, the knowledge-graph outputs, non-Markdown files.
  * For each remaining note with no real front-matter title: common.frontmatter.ensure_title adds
    `title:` (derived from the note: heading, subject, first sentence; draft.<task>.<stamp> last), `title_generated:
    true`, and `original_mtime:` (the vault's last-modified time before this change, kept for provenance). The body
    is never changed. A note that already has a title is not touched.
  * --apply keeps the ORIGINAL of every changed note first, byte for byte, in
    /srv/ctdc-ea/frontmatter-backfill-<UTC stamp>/originals/<vault path>, with a manifest (path, sha256 before and
    after). Each new text passes the scrub gate before it is written; a blocked note is left as it is.
  * Rerun-safe: a note that already has a title is skipped, so a second --apply changes nothing.
  * --sample N (dry run only, 2026-12-26): check N notes spread evenly over the whole list, not every note, and
    project the full-run counts from them. A relay step uses this (on 2026-12-24 a full dry run read all 23,603
    notes and held the chain for hours). Output is line-buffered and a progress line prints every 200 notes, so a
    long run is never silent.
Prints counts and paths only; never note text.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

SKIP = re.compile(
    r"(^|/)(Series/contributions|Series/handoff|research-intake|contributions)(/|$)"
    r"|ladd|privacy-list|withheld|private|secret|\.ssh|\.gnupg"
    r"|vault-graph\.html|graph\.json", re.I)


def candidates(conn) -> list[tuple[str, str]]:
    rows = conn.execute("SELECT path, mtime FROM vault_documents WHERE lower(path) LIKE '%.md' ORDER BY path").fetchall()
    out = []
    for r in rows:
        p, m = (r["path"], r["mtime"]) if hasattr(r, "keys") else (r[0], r[1])
        if not SKIP.search(p):
            out.append((p, m or ""))
    return out


def sample_evenly(items: list, n: int) -> list:
    """n items spread evenly over the list, first and last included; the whole list when n >= its length."""
    if n <= 0 or n >= len(items):
        return list(items)
    if n == 1:
        return [items[0]]
    step = (len(items) - 1) / (n - 1)
    return [items[round(i * step)] for i in range(n)]


def with_provenance(new: str, mtime: str) -> str:
    if not mtime or "original_mtime:" in new.split("\n---", 1)[0]:
        return new
    return new.replace("\ntitle_generated: true\n", f"\ntitle_generated: true\noriginal_mtime: {json.dumps(mtime)}\n", 1)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--apply", action="store_true", help="write the vault (default: dry run)")
    ap.add_argument("--limit", type=int, default=0, help="stop after N changed notes (0 = all)")
    ap.add_argument("--sample", type=int, default=0,
                    help="dry run only: check N notes spread evenly over the list and project the totals")
    a = ap.parse_args(argv)
    if a.sample and a.apply:
        ap.error("--sample is for a dry run only; --apply always checks every note")
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except (AttributeError, ValueError):
        pass

    from common import frontmatter
    from second_brain import webdav_client
    from second_brain.index_db import get_conn
    from second_brain.scrub_gate import gate, ScrubGateBlocked

    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    keep = Path(f"/srv/ctdc-ea/frontmatter-backfill-{stamp}")
    with get_conn() as conn:
        paths = candidates(conn)
    total = len(paths)
    if a.sample:
        paths = sample_evenly(paths, a.sample)
        print(f"== sample: {len(paths)} of {total} notes, spread evenly")
    seen = titled = changed = blocked = unreadable = 0
    manifest = []
    for rel, mtime in paths:
        seen += 1
        if seen % 200 == 0:
            print(f"   ... {seen}/{len(paths)} checked, {changed} {'titled' if a.apply else 'to title'}")
        raw = webdav_client.get(rel)
        if raw is None:
            unreadable += 1
            continue
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            unreadable += 1
            continue
        if not frontmatter.needs_title(text):
            titled += 1
            continue
        new = with_provenance(frontmatter.ensure_title(text, task=rel.rsplit("/", 2)[-2] if "/" in rel else None),
                              mtime)
        if new == text:
            titled += 1
            continue
        if a.apply:
            try:
                gate(new, source="frontmatter-backfill")
            except ScrubGateBlocked:
                blocked += 1
                print(f"  blocked by the scrub gate, left as it is: {rel}")
                continue
            dest = keep / "originals" / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(raw)
            webdav_client.put(rel, new, ensure_title=False)
        manifest.append({"path": rel, "sha256_before": hashlib.sha256(raw).hexdigest(),
                         "sha256_after": hashlib.sha256(new.encode("utf-8")).hexdigest()})
        changed += 1
        print(f"  {'titled' if a.apply else 'would title'}: {rel}")
        if a.limit and changed >= a.limit:
            break
    if a.apply and manifest:
        keep.mkdir(parents=True, exist_ok=True)
        (keep / "MANIFEST.json").write_text(json.dumps(manifest, indent=1) + "\n", encoding="utf-8")
        os.chmod(keep / "MANIFEST.json", 0o640)
    print(f"== {'APPLY' if a.apply else 'DRY RUN'}: {seen} notes checked, {titled} already titled, "
          f"{changed} {'titled' if a.apply else 'to title'}, {blocked} blocked, {unreadable} unreadable"
          + (f"; originals kept in {keep}" if a.apply and manifest else ""))
    if a.sample and seen:
        print(f"== projected for all {total} notes: about {round(changed * total / seen)} to title, "
              f"{round(titled * total / seen)} already titled, {round(unreadable * total / seen)} unreadable "
              f"(from a sample of {seen})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
