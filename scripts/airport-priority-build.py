#!/usr/bin/env python3
"""scripts/airport-priority-build.py -- build the stamped airport tier file (operator 2026-12-24).

Writes the JSON that src/common/airport_priority.py reads, in exactly its format and with its stamp:
  {"stamp": {"generated": "<UTC ISO>", "source": "scripts/airport-priority-build.py", "sha256": "<hex>"},
   "learned": [...], "top_into_dc": [...]}
stamp.sha256 = airport_priority.stamp(learned, top_into_dc) (the same function, imported, so the two never drift).

  top_into_dc  the top TOP_N (30) origins, US or international, by actual arrivals into a DC airport
               (flight_movements phase 'arr', destination in DC_METRO in either code form: TFMS writes the ICAO
               form, "KQAA", and some rows the FAA form), over the table's whole 14-day retention. Ranked, most first.
  learned      every airport that is an origin or destination of at least MIN_LEARNED (2) distinct flight watches:
               the current watchlist_entries rows, plus the airports named in watchlist_history event details
               (origin, destination, departure_airport, destination_airport, airport). A removed watch's row is
               deleted from watchlist_entries; its history events are what is left of it. Most-watched first.
Tier-1 (DC_METRO) airports are left out of both lists. Codes are written in airport_priority.norm() form.

Read-only: SELECT statements through common.db's connection (on the host it falls back to 127.0.0.1; credentials
from scripts/with-dispatch-env.sh). Run daily by corporatetraveldc-airport-priority.timer after
scripts/relay-wait-load.sh, or by hand:

    scripts/with-dispatch-env.sh python3 scripts/airport-priority-build.py [--out PATH] [--dry-run]

Default output: airport_priority.STATE_FILE (/var/lib/corporatetraveldc/airport-priority.json), which every ingest
and poller container mounts. Written atomically (temporary file, then rename), mode 0644. Prints counts only.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from common import airport_priority as ap  # noqa: E402

TOP_N = 30
MIN_LEARNED = 2
DETAIL_KEYS = ("origin", "destination", "departure_airport", "destination_airport", "airport")


def _rows(c, sql: str, args: tuple = ()) -> list[dict]:
    return [dict(r) for r in c.execute(sql, args).fetchall()]


def top_into_dc(c, n: int = TOP_N) -> list[str]:
    dests = sorted(ap.forms(ap.DC_METRO))
    rows = _rows(c, "SELECT origin, COUNT(*) AS n FROM flight_movements WHERE phase = 'arr' AND origin IS NOT NULL "
                    f"AND destination IN ({','.join('?' * len(dests))}) GROUP BY origin", tuple(dests))
    per: Counter = Counter()
    for r in rows:
        code = ap.norm(r.get("origin"))
        if code and code not in ap.DC_METRO:
            per[code] += int(r.get("n") or 0)
    return [code for code, _ in sorted(per.items(), key=lambda kv: (-kv[1], kv[0]))[:n]]


def learned(c, min_count: int = MIN_LEARNED) -> list[str]:
    seen: dict[str, set[str]] = {}

    def add(code, entry_id) -> None:
        a = ap.norm(code)
        if a and a not in ap.DC_METRO and entry_id is not None:
            seen.setdefault(a, set()).add(str(entry_id))

    for r in _rows(c, "SELECT id, origin, destination FROM watchlist_entries WHERE entry_type = 'flight'"):
        add(r.get("origin"), r.get("id"))
        add(r.get("destination"), r.get("id"))
    for r in _rows(c, "SELECT entry_id, event_detail FROM watchlist_history WHERE entry_type = 'flight' "
                      "AND event_detail IS NOT NULL"):
        try:
            d = json.loads(r.get("event_detail") or "{}")
        except (TypeError, ValueError):
            continue
        if isinstance(d, dict):
            for k in DETAIL_KEYS:
                if isinstance(d.get(k), str):
                    add(d[k], r.get("entry_id"))
    counted = [(a, len(ids)) for a, ids in seen.items() if len(ids) >= min_count]
    return [a for a, _ in sorted(counted, key=lambda kv: (-kv[1], kv[0]))]


def document(learned_codes: list[str], top_codes: list[str], now: float | None = None) -> dict:
    return {"stamp": {"generated": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now or time.time())),
                      "source": "scripts/airport-priority-build.py",
                      "sha256": ap.stamp(learned_codes, top_codes)},
            "learned": learned_codes, "top_into_dc": top_codes}


def write(doc: dict, out: Path) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(doc, indent=1) + "\n")
    os.chmod(tmp, 0o644)
    os.replace(tmp, out)


def main(argv=None) -> int:
    a = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    a.add_argument("--out", type=Path, default=ap.STATE_FILE)
    a.add_argument("--dry-run", action="store_true", help="build and print the counts; write nothing")
    x = a.parse_args(argv)
    from common import db
    with db.conn() as c:
        top = top_into_dc(c)
        lrn = learned(c)
    doc = document(lrn, top)
    print(f"[airport-priority] learned {len(lrn)} airport(s), top_into_dc {len(top)} airport(s), "
          f"stamp {doc['stamp']['sha256'][:12]}", flush=True)
    if x.dry_run:
        print("[airport-priority] dry run: nothing written")
        return 0
    write(doc, x.out)
    print(f"[airport-priority] wrote {x.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
