"""common.nas_archive -- the ATCSCC advisory archive and the ops-plan replay (NAS tripwire spec v4, operator 2026-12-08).

Live advisories arrive over TFMS into nas_advisories (common.nas_infra.store_advisory, since 2026-12-12). This module
adds the past ones and replays the ops-plan rules over any stored day:

  python3 -m common.nas_archive import < advisories.jsonl
      one JSON object per line: {"number", "title", "body", "issued_at" (epoch) or the body's own issue line}.
      Verbatim FAA text saved by hand, each file listed with its source URL, retrieval time and hash;
      idempotent: the same number + content is stored once (store_advisory's key).
  python3 -m common.nas_archive replay --day 2026-11-13 [--json PATH]
      the day's operations plans in issue order, with the five rules run after each plan as if live, and the national
      advisory trigger. Prints a timeline (UTC with ET beside it) and the first time each rule fired.
  python3 -m common.nas_archive backtest [--days 30]
      every stored day: which rules fired, so ordinary days show the false-positive count (spec section 4).

Read-only apart from the import; nothing pushes.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sys

from common import nas_disruption as nd
from common import ops_plan as op


def _day_bounds(day: str) -> tuple[float, float]:
    d0 = dt.datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=dt.timezone.utc).timestamp()
    return d0, d0 + 86400


def import_lines(lines) -> dict:
    from common import nas_infra
    n = stored = skipped = 0
    for raw in lines:
        raw = raw.strip()
        if not raw:
            continue
        n += 1
        try:
            a = json.loads(raw)
        except ValueError:
            skipped += 1
            continue
        body = a.get("body") or ""
        at = a.get("issued_at") or op.parse(body).issued_at
        if not body or at is None:
            skipped += 1
            continue
        if nas_infra.store_advisory(str(a.get("number") or ""), a.get("facilities"), a.get("title"), body,
                                    now=float(at)):
            stored += 1
    return {"lines": n, "stored_or_present": stored, "skipped": skipped}


def _advisories(c, t0: float, t1: float) -> list[dict]:
    return [dict(r) for r in c.execute(
        "SELECT advisory_number, title, body, received_at FROM nas_advisories WHERE received_at >= ? "
        "AND received_at < ? ORDER BY received_at", (t0, t1)).fetchall()]


def replay_rows(rows: list[dict], facility_of=None, prior_programs=None) -> dict:
    """Pure: the timeline for one day's advisory rows (oldest first)."""
    plans: list[op.Plan] = []
    first: dict[str, dict] = {}
    timeline = []
    for a in rows:
        at = float(a["received_at"])
        for s in nd.advisory_signals([a]):
            timeline.append({"at": at, "kind": "national_advisory", "text": s.detail.get("title") or s.key})
            first.setdefault("national_advisory", {"at": at, "advisory": a.get("advisory_number")})
        if not op.is_ops_plan(a.get("body")):
            continue
        plans.append(op.parse(a["body"], at))
        for h in op.evaluate(plans, facility_of=facility_of, prior_programs=prior_programs):
            timeline.append({"at": at, "kind": h.rule, "advisory": a.get("advisory_number"), "text": h.text,
                             "airports": h.places})
            first.setdefault(h.rule, {"at": at, "advisory": a.get("advisory_number"), "text": h.text})
    return {"plans": len(plans), "advisories": len(rows), "timeline": timeline, "first": first}


def replay(day: str) -> dict:
    from common import db, nas_infra
    t0, t1 = _day_bounds(day)
    with db.conn() as c:
        rows = _advisories(c, t0, t1)
        tr = nas_infra.tracon_map(c)
        prior = nas_infra.prior_programs_fn(c, t1)
        # 2026-12-24: prior() reads the connection lazily, the first time a volume rule asks. It must run before the
        # connection goes back to the pool: the 40-day backtest failed three times with "connection socket closed",
        # because the first day old enough for the pattern window queried a connection that was already returned.
        out = replay_rows(rows, facility_of=tr.get, prior_programs=prior)
    out["day"] = day
    out["tracon_map"] = bool(tr)
    return out


def backtest(days: int = 30, today: float | None = None) -> list[dict]:
    from common import db
    import time
    today = today if today is not None else time.time()
    end = today - today % 86400 + 86400
    with db.conn() as c:
        oldest = (dict(c.execute("SELECT MIN(received_at) AS m FROM nas_advisories").fetchone() or {}) or {}).get("m")
    if not oldest:
        return []
    start = max(float(oldest) - float(oldest) % 86400, end - days * 86400)
    out = []
    d = start
    while d < end:
        day = dt.datetime.fromtimestamp(d, tz=dt.timezone.utc).strftime("%Y-%m-%d")
        r = replay(day)
        out.append({"day": day, "plans": r["plans"], "fired": sorted(r["first"])})
        d += 86400
    return out


def _fmt(at: float) -> str:
    return nd.fmt_utc_et(at)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="nas_archive")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("import")
    r = sub.add_parser("replay")
    r.add_argument("--day", required=True)
    r.add_argument("--json")
    b = sub.add_parser("backtest")
    b.add_argument("--days", type=int, default=30)
    args = ap.parse_args(argv)
    if args.cmd == "import":
        print(json.dumps(import_lines(sys.stdin)))
        return 0
    if args.cmd == "replay":
        res = replay(args.day)
        print(f"replay {res['day']}: {res['advisories']} advisories, {res['plans']} operations plans"
              f"{'' if res['tracon_map'] else ' (no NASR TRACON map: constraints named by TRACON not credited)'}")
        for t in res["timeline"]:
            print(f"  {_fmt(t['at'])}  {t['kind']:<34} {t.get('advisory') or '':>5}  {t['text']}")
        print("first time each rule fired:")
        for k, v in sorted(res["first"].items(), key=lambda kv: kv[1]["at"]):
            print(f"  {k:<34} {_fmt(v['at'])}  ADVZY {v.get('advisory') or '-'}")
        if args.json:
            with open(args.json, "w") as f:
                json.dump(res, f, indent=1)
        return 0
    rows = backtest(args.days)
    print("backtest (day | plans | rules fired):")
    for r_ in rows:
        print(f"  {r_['day']} | {r_['plans']:>2} | {', '.join(r_['fired']) or '-'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
