"""common.nas_archive -- the ATCSCC advisory archive and the ops-plan replay (NAS tripwire spec v4, operator 2026-12-08).

Live advisories arrive over TFMS into nas_advisories (common.nas_infra.store_advisory, since 2026-12-12). This module
adds the past ones and replays the ops-plan rules over any stored day:

  python3 -m common.nas_archive import < advisories.jsonl
      one JSON object per line: {"number", "title", "body", "issued_at" (epoch) or the body's own issue line}.
      Verbatim FAA text saved by hand, each file listed with its source URL, retrieval time and hash;
      idempotent: the same number + content is stored once (store_advisory's key).
  python3 -m common.nas_archive replay --day 2026-11-13 [--json PATH]
      the day's operations plans in issue order, with the six plan rules run after each plan as if live, and the national
      advisory trigger. Prints a timeline (UTC with ET beside it) and the first time each rule fired.
  python3 -m common.nas_archive backtest [--days 30 | --start 2026-11-13]
      every stored day: which rules fired, so ordinary days show the false-positive count (spec section 4).
      A day with no stored advisory prints "no data", never 0 plans (2026-12-26: 27 days before the live
      archive began printed as quiet days).
  python3 -m common.nas_archive archive-fill --from 2026-11-13 --to 2026-12-12 --cache DIR
      fills the days before the live archive from the FAA's public advisory database (fly.faa.gov): each day's
      list, then the body of each operations plan, program and national advisory. Every page is saved raw in
      DIR/YYYY-MM-DD/ with its URL, retrieval time and sha256 (SOURCES.jsonl); a saved page is never fetched
      again. An advisory number already stored for that day is skipped. One request every --pace seconds, and
      it waits while the load is at or above the relay bar (common.load_baseline).

Read-only apart from the import and archive-fill; nothing pushes.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import html as _html
import json
import re
import sys
import time
from pathlib import Path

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


def backtest(days: int = 30, today: float | None = None, start_day: str | None = None) -> list[dict]:
    """One row per day from start_day (or the last `days` days) to today. 2026-12-26: each row carries its
    advisory count, and a day before the oldest stored advisory is no longer silently left out."""
    from common import db
    today = today if today is not None else time.time()
    end = today - today % 86400 + 86400
    with db.conn() as c:
        oldest = (dict(c.execute("SELECT MIN(received_at) AS m FROM nas_advisories").fetchone() or {}) or {}).get("m")
    if not oldest:
        return []
    start = _day_bounds(start_day)[0] if start_day else max(float(oldest) - float(oldest) % 86400, end - days * 86400)
    out = []
    d = start
    while d < end:
        day = dt.datetime.fromtimestamp(d, tz=dt.timezone.utc).strftime("%Y-%m-%d")
        r = replay(day)
        out.append({"day": day, "plans": r["plans"], "advisories": r["advisories"], "fired": sorted(r["first"])})
        d += 86400
    return out


# ── archive-fill: the days before the live archive (2026-12-26) ──────────────────────────────────────────────────
FAA_LIST_URL = ("https://www.fly.faa.gov/adv/adv_list?whichAdvisories=ATCSCC&advisoryCategory=All&date={d}"
                "&airflow=true&ctop=true&gStop=true&gDelay=true&route=true&other=true")
FAA_ADV_URL = "https://www.fly.faa.gov/adv/adv_otherdis?adv_date={mmddyyyy}&advn={n}"
_UA = "corporatetraveldc/1.0 (advisory archive back-fill; low rate)"
_ROW_RX = re.compile(r'adv_otherdis\?adv_date=\d+&(?:amp;)?advn=(\d+)[^>]*>\s*\d+\s*</a>\s*</td>\s*<td>(.*?)</td>'
                     r'\s*<td>.*?</td>\s*<td>(.*?)</td>\s*<td>(.*?)</td>', re.S | re.I)
_SEND_RX = re.compile(r"(\d{2})/(\d{2})/(\d{2})\s+(\d{2}):(\d{2})")


def _clean(cell: str) -> str:
    return " ".join(_html.unescape(re.sub(r"<[^>]+>", " ", cell)).split())


def list_rows(listing: str) -> list[dict]:
    """Pure: the rows of one fly.faa.gov advisory list: number, control element, title, send time (UTC epoch)."""
    out = []
    for n, element, title, sent in _ROW_RX.findall(listing):
        m = _SEND_RX.search(sent)
        at = None
        if m:
            mo, da, yy, hh, mi = (int(x) for x in m.groups())
            at = dt.datetime(2000 + yy, mo, da, hh, mi, tzinfo=dt.timezone.utc).timestamp()
        out.append({"number": f"{int(n):03d}", "facilities": _clean(element), "title": _clean(title).upper(),
                    "sent_at": at})
    return out


def wanted(title: str) -> bool:
    """Pure: the advisories the replay reads: operations plans (R1, R2, R4, R5), program advisories (R3's history)
    and national advisories."""
    t = title or ""
    return "OPERATIONS PLAN" in t or bool(op.PROGRAM_RX.search(t)) or bool(nd.NATIONAL_ADVISORY_RX.search(t))


def body_of(page: str) -> str:
    m = re.search(r"<pre[^>]*>(.*?)</pre>", page, re.S | re.I)
    return _html.unescape(re.sub(r"<[^>]+>", "", m.group(1))).strip() if m else ""


def _polite_get(url: str, dest: Path, pace: float, opener=None) -> str:
    """A saved page is read from disk. Otherwise wait for the load bar, fetch once, save it raw with its source line,
    then sleep `pace` seconds."""
    if dest.exists():
        return dest.read_bytes().decode("latin-1", "replace")
    from common import load_baseline
    bar = load_baseline.relay_bar(24.0)
    while float(open("/proc/loadavg").read().split()[0]) >= bar:
        time.sleep(60)
        bar = load_baseline.relay_bar(24.0)
    import urllib.request
    req = urllib.request.Request(url, headers={"User-Agent": _UA})
    with (opener or urllib.request.urlopen)(req, timeout=30) as r:
        raw = r.read()
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(raw)
    with (dest.parent / "SOURCES.jsonl").open("a") as f:
        f.write(json.dumps({"file": dest.name, "url": url, "sha256": hashlib.sha256(raw).hexdigest(),
                            "retrieved_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}) + "\n")
    time.sleep(pace)
    return raw.decode("latin-1", "replace")


def _stored_numbers(c, day: str) -> set[str]:
    t0, t1 = _day_bounds(day)
    return {str(r["advisory_number"] or "").lstrip("0").zfill(3) for r in c.execute(
        "SELECT advisory_number FROM nas_advisories WHERE received_at >= ? AND received_at < ?", (t0, t1)).fetchall()}


def archive_fill(first: str, last: str, cache: Path, pace: float = 5.0, get=None) -> list[dict]:
    """Fill first..last (inclusive) from the public archive. Returns one summary row per day. `get(url, dest)` is
    injectable for tests; by default it is the polite fetch above."""
    from common import db, nas_infra
    get = get or (lambda url, dest: _polite_get(url, dest, pace))
    out = []
    d = dt.date.fromisoformat(first)
    while d <= dt.date.fromisoformat(last):
        ds, dd = d.isoformat(), Path(cache) / d.isoformat()
        row = {"day": ds, "listed": 0, "wanted": 0, "stored": 0, "present": 0, "failed": 0}
        try:
            rows = list_rows(get(FAA_LIST_URL.format(d=ds), dd / "adv_list.html"))
        except Exception as e:   # noqa: BLE001
            row["error"] = f"list fetch failed ({type(e).__name__})"
            out.append(row)
            d += dt.timedelta(days=1)
            continue
        row["listed"] = len(rows)
        with db.conn() as c:
            nas_infra._ensure(c)
            have = _stored_numbers(c, ds)
        for a in rows:
            if not wanted(a["title"]):
                continue
            row["wanted"] += 1
            if a["number"] in have:
                row["present"] += 1
                continue
            try:
                page = get(FAA_ADV_URL.format(mmddyyyy=d.strftime("%m%d%Y"), n=int(a["number"])),
                           dd / f"advzy-{a['number']}.html")
            except Exception:   # noqa: BLE001
                row["failed"] += 1
                continue
            body = body_of(page)
            at = op.parse(body).issued_at if body else None
            at = at if at is not None and ds == dt.datetime.fromtimestamp(at, tz=dt.timezone.utc).strftime(
                "%Y-%m-%d") else a["sent_at"]
            if not body or at is None:
                row["failed"] += 1
                continue
            if nas_infra.store_advisory(a["number"], a["facilities"], a["title"], body, now=float(at)):
                row["stored"] += 1
            else:
                row["failed"] += 1
        out.append(row)
        d += dt.timedelta(days=1)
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
    b.add_argument("--start", help="first day (YYYY-MM-DD); overrides --days")
    f = sub.add_parser("archive-fill")
    f.add_argument("--from", dest="first", required=True)
    f.add_argument("--to", dest="last", required=True)
    f.add_argument("--cache", required=True)
    f.add_argument("--pace", type=float, default=5.0)
    args = ap.parse_args(argv)
    if args.cmd == "archive-fill":
        bad = 0
        for r_ in archive_fill(args.first, args.last, Path(args.cache), args.pace):
            bad += bool(r_.get("error") or r_["failed"])
            print(f"  {r_['day']} | listed {r_['listed']:>3} | wanted {r_['wanted']:>3} | stored {r_['stored']:>3} | "
                  f"already {r_['present']:>3} | failed {r_['failed']:>2} {r_.get('error') or ''}".rstrip())
        print(f"archive-fill: {bad} day(s) with a failure")
        return 1 if bad else 0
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
    rows = backtest(args.days, start_day=args.start)
    print("backtest (day | plans | advisories | rules fired):")
    for r_ in rows:
        if not r_["advisories"]:
            print(f"  {r_['day']} |  - |    - | no data (no advisory stored for this day)")
            continue
        print(f"  {r_['day']} | {r_['plans']:>2} | {r_['advisories']:>4} | {', '.join(r_['fired']) or '-'}")
    nodata = sum(1 for r_ in rows if not r_["advisories"])
    print(f"days: {len(rows)}; with data: {len(rows) - nodata}; no data: {nodata}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
