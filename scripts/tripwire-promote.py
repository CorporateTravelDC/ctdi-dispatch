#!/usr/bin/env python3
"""scripts/tripwire-promote.py -- the operator's step for tripwire candidates (operator 2026-12-26; the LADD import
pattern). Run through the standing relay /srv/ctdc-ea/rtwc, which calls:

  scripts/with-dispatch-env.sh python3 scripts/tripwire-promote.py list [--all]
  scripts/with-dispatch-env.sh python3 scripts/tripwire-promote.py promote SIGNATURE
  scripts/with-dispatch-env.sh python3 scripts/tripwire-promote.py remove SIGNATURE --reason TEXT
  scripts/with-dispatch-env.sh python3 scripts/tripwire-promote.py verify

Only a CONFIRMED candidate (the same signature in two different ISO weeks: a later week, the 28-day back test or
the 400-day back test) can be promoted. The rule list only adds; remove writes an explicit removal entry and keeps
the rule's row. Every step is a hash-chained tripwire_ledger entry (common.tripwire_candidates). Prints signatures,
weeks, counts and outcomes only.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))


def main(argv=None) -> int:
    from common import db, tripwire_candidates as tc
    ap = argparse.ArgumentParser(prog="tripwire-promote")
    sub = ap.add_subparsers(dest="cmd", required=True)
    ls = sub.add_parser("list")
    ls.add_argument("--all", action="store_true", help="also promoted and removed")
    p = sub.add_parser("promote")
    p.add_argument("signature")
    r = sub.add_parser("remove")
    r.add_argument("signature")
    r.add_argument("--reason", required=True)
    sub.add_parser("verify")
    a = ap.parse_args(argv)
    with db.conn() as c:
        tc._ensure(c)
        if a.cmd == "list":
            rows = tc.listing(c, include_all=a.all)
            if not rows:
                print("no candidates")
            for x in rows:
                calls = ", ".join(f"{k} {v}" for k, v in sorted(x["calls"].items())) or "none"
                print(f"{x['status']:<9} {x['signature']}\n          first {x['first']} (z {x['score']}); weeks "
                      f"{', '.join(x['weeks'])}; evidence {', '.join(x['sources'])}; calls {calls}"
                      + (f"\n          {x['note']}" if x["note"] else ""))
            return 0
        if a.cmd == "verify":
            ok, msg = tc.verify(c)
            print(("tripwire ledger intact; head " if ok else "TRIPWIRE LEDGER BROKEN: ") + msg)
            return 0 if ok else 1
        try:
            e = tc.promote(c, a.signature) if a.cmd == "promote" else tc.remove(c, a.signature, a.reason)
        except ValueError as err:
            print(f"tripwire-promote: {a.cmd} refused: {err}", file=sys.stderr)
            return 2
        print(f"{a.cmd}: {a.signature} (ledger seq {e['seq']})")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
