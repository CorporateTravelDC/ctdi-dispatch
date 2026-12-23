#!/usr/bin/env python3
"""scripts/events/es-snapshot.py -- 2026-12-22. The Events page's copied list from the Executive Standard repo.

    python3 scripts/events/es-snapshot.py [--repo PATH] [--out PATH]

Reads, READ ONLY, two things from the blog repo (a separate repo: no blog code lives in CTDI):
  - the front matter of each _md/*.md with draft: false (title, description, date, slug, canonical_url, kicker);
  - _data/newsdesk.json, the published News Desk picks (date, line, link, source, lane).
Writes one JSON file, atomically, that common/event_series.py reads in the poller and web containers (both mount
/var/lib/corporatetraveldc). It writes nothing in the blog repo and prints counts only. Safe to rerun.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from pathlib import Path

REPO = "/opt/corporatetraveldc/private/executivestandard-website"
OUT = "/var/lib/corporatetraveldc/events/es-snapshot.json"
FIELDS = ("title", "description", "date", "slug", "canonical_url", "kicker")


def front_matter(text: str) -> dict:
    """The simple `key: value` lines between the first two --- lines (the blog's front matter is flat)."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    out = {}
    for ln in lines[1:]:
        if ln.strip() == "---":
            break
        if ":" in ln and not ln.startswith((" ", "\t", "-")):
            k, v = ln.split(":", 1)
            v = v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                v = v[1:-1]
            out[k.strip()] = v
    return out


def snapshot(repo: Path) -> dict:
    articles = []
    for p in sorted((repo / "_md").glob("*.md")):
        fm = front_matter(p.read_text(encoding="utf-8", errors="replace"))
        if not fm or str(fm.get("draft", "false")).lower() == "true" or not fm.get("title"):
            continue
        articles.append({k: fm.get(k, "") for k in FIELDS})
    newsdesk = []
    try:
        d = json.loads((repo / "_data/newsdesk.json").read_text(encoding="utf-8"))
        for it in (d.get("items") if isinstance(d, dict) else d) or []:
            if isinstance(it, dict):
                newsdesk.append({k: it.get(k, "") for k in ("date", "line", "link", "source", "lane")})
    except (OSError, ValueError):
        pass
    return {"generated_at": time.time(), "articles": articles, "newsdesk": newsdesk}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default=REPO)
    ap.add_argument("--out", default=OUT)
    a = ap.parse_args(argv)
    repo = Path(a.repo)
    if not (repo / "_md").is_dir():
        print(f"!! no _md folder in {repo}", file=sys.stderr)
        return 1
    snap = snapshot(repo)
    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=out.parent, prefix=".es-snapshot.")
    with os.fdopen(fd, "w") as f:
        json.dump(snap, f, indent=1)
    os.chmod(tmp, 0o644)
    os.replace(tmp, out)
    print(f"es-snapshot: {len(snap['articles'])} articles, {len(snap['newsdesk'])} News Desk picks -> {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
