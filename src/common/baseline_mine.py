"""common.baseline_mine -- ordinary-day baselines mined from the Borg archives, one table at a time (operator 2026-12-14).

The nightly archives hold full database dumps (pg_dump -Fc, uncompressed). A relay streams ONE table out of one dump
(borg extract --stdout | pg_restore -t TABLE -a -f -) straight into this module's stdin: no dump, no table and no raw
row is ever written to disk. What is kept is only what is derived:

  baseline_series     per (table, metric, dim_kind, dim, UTC hour): a count. Airports, centres and airline carriers
                      only (three-letter airline-style callsigns; everything else folds into "other"); the busiest
                      DIM_TOP places per metric plus "ALL". No callsign, registration, address or row is stored.
  baseline_anomalies  hours far from their own hour-of-week norm (robust z: |x - median| / (1.4826 * MAD + 1)).
  baseline_runs       which archive and span each table came from, rows read, the column census (null rates).

The throughline of a table is its hour-of-day / weekday shape and its anomaly hours; cross_links() threads anomaly
hours across tables that share a place (or the national "ALL") within +/-1 h, the way the RSS digest threads topics.

  python3 -m common.baseline_mine ingest --table flight_events --archive NAME < copy-stream
  python3 -m common.baseline_mine report [--table T]          (throughline + cross-links, markdown on stdout)
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import statistics
import sys
import time
from collections import Counter, defaultdict

DIM_TOP = 60
ANOMALY_Z = 4.0
ANOMALY_MIN = 10            # an hour needs at least this many to count as an anomaly
_AIRLINE = re.compile(r"^([A-Z]{3})\d{1,4}[A-Z]?$")
# 2026-12-15: ACARS stores flights with the two-letter airline code (an IATA designator such as a letter pair or a
# letter and a digit), so every ACARS row fell into "other". A US registration (N + a digit) is never a carrier.
_AIRLINE2 = re.compile(r"^([A-Z][A-Z0-9]|[0-9][A-Z])(\d{1,4})[A-Z]?$")
CROSS_Z = 6.0               # a cross-link needs both sides at least this far from their norm
OUTAGE_FRACTION = 0.1       # a national hour below this share of its usual value is our own feed down
AFTER_OUTAGE_H = 2          # a high hour this soon after our outage may be a backlog, and is tagged
_COPY_HEAD = re.compile(r"^COPY\s+(?:[\w\"]+\.)?\"?(\w+)\"?\s*\((.*)\)\s+FROM\s+stdin;", re.I)


def _epoch(v):
    if v is None or v == "\\N" or v == "":
        return None
    try:
        f = float(v)
        return f / 1000.0 if f > 1e11 else f
    except ValueError:
        pass
    try:
        return dt.datetime.fromisoformat(v.replace("Z", "+00:00").replace(" ", "T", 1)).timestamp()
    except ValueError:
        return None


def _airport(v):
    v = (v or "").strip().upper()
    if v in ("", "\\N"):
        return None
    return v[1:] if len(v) == 4 and v[0] == "K" else v


def _carrier(callsign):
    cs = (callsign or "").strip().upper()
    m = _AIRLINE.match(cs)
    if m:
        return m.group(1)
    m = _AIRLINE2.match(cs)
    if m and not (cs[0] == "N" and cs[1].isdigit()):
        return m.group(1)
    return "other"


# ----------------------------------------------------------------------------------------------- table profiles
# Each profile: the columns it reads and a function row(dict) -> [(metric, dim_kind, dim, epoch)]. Only the named
# columns are kept from each COPY line; everything else is dropped as it is read.

def _flight_events(r):
    out = []
    dep, arr = _epoch(r.get("departure_time")), _epoch(r.get("arrival_time"))
    seen = _epoch(r.get("first_seen_at")) or _epoch(r.get("updated_at"))
    o, d = _airport(r.get("origin")), _airport(r.get("destination"))
    cs = (r.get("airline") or "") + (r.get("flight_num") or "")
    car = _carrier(cs)
    if seen:
        out.append(("flights_first_seen", "all", "ALL", seen))
        out.append(("flights_first_seen", "carrier", car, seen))
        if o:
            out.append(("flights_first_seen_from", "airport", o, seen))
        if d:
            out.append(("flights_first_seen_to", "airport", d, seen))
    if dep and o:
        out.append(("departures", "airport", o, dep))
        out.append(("departures", "all", "ALL", dep))
    if arr and d:
        out.append(("arrivals", "airport", d, arr))
        out.append(("arrivals", "all", "ALL", arr))
    return out


def _flight_ooooi_times(r):
    out = []
    o, d = _airport(r.get("origin")), _airport(r.get("destination"))
    car = _carrier(r.get("callsign") or ((r.get("airline") or "") + (r.get("flight_num") or "")))
    for col, metric, ap in (("airline_off_time", "off", o), ("airline_on_time", "on", d),
                            ("airline_out_time", "out", o), ("airline_in_time", "in", d)):
        t = _epoch(r.get(col))
        if t:
            out.append((metric, "all", "ALL", t))
            if ap:
                out.append((metric, "airport", ap, t))
            out.append((metric, "carrier", car, t))
    return out


def _nas_programs(r):
    t = _epoch(r.get("fetched_at"))
    if not t:
        return []
    typ = (r.get("type") or "?").upper()
    fac = _airport(r.get("facility")) or "?"
    return [(f"program_{typ.lower()}", "airport", fac, t), (f"program_{typ.lower()}", "all", "ALL", t)]


def _notams(r):
    """2026-12-15: the table has no fetched_at / issued / location columns; the first run fell back to the effective
    start (2014 to 2027). `notams` is now the hour a NOTAM first reached us (inserted_at), and `notams_effective` the
    hour it takes effect, kept apart."""
    loc = _airport(r.get("facility")) or "?"
    out = []
    got, eff = _epoch(r.get("inserted_at")), _epoch(r.get("effective_start"))
    if got:
        out += [("notams", "all", "ALL", got), ("notams", "airport", loc, got)]
    if eff:
        out += [("notams_effective", "all", "ALL", eff)]
    return out


def _acars_messages(r):
    t = _epoch(r.get("received_at") or r.get("timestamp") or r.get("created_at"))
    if not t:
        return []
    car = _carrier(r.get("flight") or r.get("callsign"))
    return [("acars", "all", "ALL", t), ("acars", "carrier", car, t)]


def _nas_advisories(r):
    """2026-12-26: the advisory archive, counted the way common.tripwire_candidates counts it live (the 400-day back
    test for tripwire candidates)."""
    from common.tripwire_candidates import advisory_features
    return advisory_features({**r, "received_at": _epoch(r.get("received_at"))})


PROFILES = {
    "flight_events": (("departure_time", "arrival_time", "first_seen_at", "updated_at", "origin", "destination",
                       "airline", "flight_num"), _flight_events),
    "flight_ooooi_times": (("airline", "flight_num", "callsign", "origin", "destination", "airline_out_time",
                            "airline_off_time", "airline_on_time", "airline_in_time"), _flight_ooooi_times),
    "nas_programs": (("type", "facility", "fetched_at"), _nas_programs),
    "notams": (("inserted_at", "effective_start", "facility"), _notams),
    "acars_messages": (("received_at", "timestamp", "created_at", "flight", "callsign"), _acars_messages),
    "nas_advisories": (("title", "facilities", "received_at"), _nas_advisories),
}
# A table whose hourly counts are small (a few advisories an hour) needs a lower floor than ANOMALY_MIN.
MIN_N = {"nas_advisories": 3}


# ----------------------------------------------------------------------------------------------- reading the stream

def _unescape(v: str) -> str:
    return v.replace("\\t", "\t").replace("\\n", "\n").replace("\\\\", "\\") if "\\" in v else v


def read_copy(lines, table: str):
    """Yield {col: value} for the wanted columns of `table`'s COPY block in a pg_restore -f - stream."""
    wanted = set(PROFILES[table][0])
    cols = None
    idx: list[tuple[int, str]] = []
    for line in lines:
        if cols is None:
            m = _COPY_HEAD.match(line)
            if m and m.group(1) == table:
                cols = [c.strip().strip('"') for c in m.group(2).split(",")]
                idx = [(i, c) for i, c in enumerate(cols) if c in wanted]
            continue
        if line.startswith("\\."):
            return
        parts = line.rstrip("\n").split("\t")
        yield {c: (None if i >= len(parts) or parts[i] == "\\N" else _unescape(parts[i])) for i, c in idx}


def census_columns(lines_sample: list[dict], wanted) -> dict:
    n = len(lines_sample) or 1
    return {c: round(sum(1 for r in lines_sample if r.get(c) is None) / n, 3) for c in wanted}


def aggregate(rows, table: str, max_census: int = 20000):
    """Counts per (metric, dim_kind, dim, hour) plus the census of the first rows and the row count."""
    fn = PROFILES[table][1]
    counts: Counter = Counter()
    sample, n = [], 0
    lo = hi = None
    for r in rows:
        n += 1
        if len(sample) < max_census:
            sample.append(r)
        for metric, kind, dim, t in fn(r):
            h = int(t // 3600 * 3600)
            counts[(metric, kind, dim, h)] += 1
            lo = h if lo is None or h < lo else lo
            hi = h if hi is None or h > hi else hi
    return counts, {"rows": n, "census_null_rate": census_columns(sample, PROFILES[table][0]),
                    "span": [lo, hi]}


def top_dims(counts: Counter, top: int = DIM_TOP) -> Counter:
    """Keep ALL plus the busiest `top` dims per (metric, dim_kind); the rest fold into 'other'."""
    tot: dict = defaultdict(Counter)
    for (m, k, d, _h), v in counts.items():
        tot[(m, k)][d] += v
    keep = {mk: {d for d, _ in c.most_common(top)} | {"ALL"} for mk, c in tot.items()}
    out: Counter = Counter()
    for (m, k, d, h), v in counts.items():
        out[(m, k, d if d in keep[(m, k)] else "other", h)] += v
    return out


def anomalies(counts: Counter, z: float = ANOMALY_Z, min_n: int = ANOMALY_MIN) -> list[tuple]:
    """(metric, kind, dim, hour, value, expected, score) for hours far from the same hour-of-week, robust z.
    Hours with no rows inside the series' span count as 0 (a missing hour is a real drop, not missing data)."""
    series: dict = defaultdict(dict)
    for (m, k, d, h), v in counts.items():
        series[(m, k, d)][h] = v
    out = []
    for (m, k, d), s in series.items():
        lo, hi = min(s), max(s)
        by_how: dict = defaultdict(list)
        h = lo
        while h <= hi:
            w = dt.datetime.fromtimestamp(h, tz=dt.timezone.utc)
            by_how[w.weekday() * 24 + w.hour].append((h, s.get(h, 0)))
            h += 3600
        for how, pts in by_how.items():
            vals = [v for _h, v in pts]
            if len(vals) < 3:
                continue
            med = statistics.median(vals)
            mad = statistics.median([abs(v - med) for v in vals])
            for hh, v in pts:
                score = (v - med) / (1.4826 * mad + 1.0)
                if abs(score) >= z and max(v, med) >= min_n:
                    out.append((m, k, d, hh, v, med, round(score, 2)))
    return out


# ----------------------------------------------------------------------------------------------- storage

def _ensure(c) -> None:
    from common import db_backend
    if db_backend.backend() == "postgres":
        return                                                     # pg_schema/0106_baseline_mine.sql
    c.execute("""CREATE TABLE IF NOT EXISTS baseline_series (source_table TEXT NOT NULL, metric TEXT NOT NULL,
        dim_kind TEXT NOT NULL, dim TEXT NOT NULL, hour_utc REAL NOT NULL, value INTEGER NOT NULL,
        PRIMARY KEY (source_table, metric, dim_kind, dim, hour_utc))""")
    c.execute("""CREATE TABLE IF NOT EXISTS baseline_anomalies (source_table TEXT NOT NULL, metric TEXT NOT NULL,
        dim_kind TEXT NOT NULL, dim TEXT NOT NULL, hour_utc REAL NOT NULL, value INTEGER NOT NULL, expected REAL,
        score REAL, PRIMARY KEY (source_table, metric, dim_kind, dim, hour_utc))""")
    c.execute("""CREATE TABLE IF NOT EXISTS baseline_runs (id INTEGER PRIMARY KEY AUTOINCREMENT, source_table TEXT NOT NULL,
        archive TEXT NOT NULL, ran_at REAL NOT NULL, rows_read INTEGER, span_from REAL, span_to REAL, detail TEXT,
        UNIQUE (source_table, archive))""")


def store(table: str, archive: str, counts: Counter, meta: dict, anoms: list[tuple]) -> dict:
    """Upsert the hourly counts (an hour seen in two archives keeps the larger count: the later dump has the hour
    complete), the anomalies, and the run. Returns what was written."""
    from common import db
    with db.conn() as c:
        _ensure(c)
        for (m, k, d, h), v in counts.items():
            c.execute("INSERT INTO baseline_series (source_table, metric, dim_kind, dim, hour_utc, value) "
                      "VALUES (?,?,?,?,?,?) ON CONFLICT (source_table, metric, dim_kind, dim, hour_utc) DO UPDATE SET "
                      "value = CASE WHEN excluded.value > baseline_series.value THEN excluded.value "
                      "ELSE baseline_series.value END", (table, m, k, d, float(h), int(v)))
        for (m, k, d, h, v, e, s) in anoms:
            c.execute("INSERT INTO baseline_anomalies (source_table, metric, dim_kind, dim, hour_utc, value, expected, "
                      "score) VALUES (?,?,?,?,?,?,?,?) ON CONFLICT (source_table, metric, dim_kind, dim, hour_utc) "
                      "DO UPDATE SET value = excluded.value, expected = excluded.expected, score = excluded.score",
                      (table, m, k, d, float(h), int(v), float(e), float(s)))
        c.execute("INSERT INTO baseline_runs (source_table, archive, ran_at, rows_read, span_from, span_to, detail) "
                  "VALUES (?,?,?,?,?,?,?) ON CONFLICT (source_table, archive) DO UPDATE SET ran_at = excluded.ran_at, "
                  "rows_read = excluded.rows_read, span_from = excluded.span_from, span_to = excluded.span_to, "
                  "detail = excluded.detail",
                  (table, archive, time.time(), meta["rows"], meta["span"][0], meta["span"][1],
                   json.dumps({"census_null_rate": meta["census_null_rate"]})))
    return {"series_points": len(counts), "anomalies": len(anoms), "rows_read": meta["rows"]}


def ingest(lines, table: str, archive: str) -> dict:
    if table not in PROFILES:
        raise SystemExit(f"no profile for {table}; known: {', '.join(sorted(PROFILES))}")
    counts, meta = aggregate(read_copy(lines, table), table)
    counts = top_dims(counts)
    anoms = anomalies(counts, min_n=MIN_N.get(table, ANOMALY_MIN))
    return {**store(table, archive, counts, meta, anoms), "census_null_rate": meta["census_null_rate"],
            "span": [_fmt(meta["span"][0]), _fmt(meta["span"][1])]}


# ----------------------------------------------------------------------------------------------- the throughline

def _fmt(h):
    return dt.datetime.fromtimestamp(h, tz=dt.timezone.utc).strftime("%Y-%m-%d %H:00Z") if h is not None else "-"


def own_outage_hours(series: list[dict]) -> dict[str, set[int]]:
    """table -> hours when the table's national (ALL) count fell below OUTAGE_FRACTION of its usual value for that
    hour of the week (a missing hour inside the span counts as 0). That is our own feed down, not the NAS. Pure
    (series: baseline_series dicts with source_table, metric, dim, hour_utc, value)."""
    by: dict = defaultdict(dict)
    for r in series:
        if r["dim"] == "ALL":
            by[(r["source_table"], r["metric"])][int(r["hour_utc"])] = r["value"]
    out: dict[str, set[int]] = defaultdict(set)
    for (t, _m), s in by.items():
        lo, hi = min(s), max(s)
        how: dict = defaultdict(list)
        h = lo
        while h <= hi:
            w = dt.datetime.fromtimestamp(h, tz=dt.timezone.utc)
            how[w.weekday() * 24 + w.hour].append((h, s.get(h, 0)))
            h += 3600
        for pts in how.values():
            if len(pts) < 3:
                continue
            med = statistics.median(v for _h, v in pts)
            if med < ANOMALY_MIN:
                continue
            out[t] |= {hh for hh, v in pts if v < OUTAGE_FRACTION * med}
    return out


def gate_anomalies(rows: list[dict], outages: dict[str, set[int]]) -> list[dict]:
    """Drop a low anomaly in one of its table's own-outage hours; tag a high one up to AFTER_OUTAGE_H after one."""
    out = []
    for a in rows:
        hrs = outages.get(a["source_table"], set())
        h = int(a["hour_utc"])
        if a["score"] < 0 and h in hrs:
            continue
        a = dict(a)
        a["after_own_outage"] = a["score"] > 0 and any(h - k * 3600 in hrs for k in range(1, AFTER_OUTAGE_H + 1))
        out.append(a)
    return out


def cross_links(rows: list[dict], window_s: int = 3600, min_z: float = CROSS_Z) -> list[dict]:
    """Anomaly hours from DIFFERENT tables, both at least min_z from their norm, within the window, at the same place
    or both national (ALL). 2026-12-15: "ALL with anything" at |z| >= 4 gave 24,000 to 76,000 links, mostly our own
    outages against routine hours. Pure (rows: gated baseline_anomalies dicts)."""
    rows = sorted((r for r in rows if abs(r["score"]) >= min_z), key=lambda r: r["hour_utc"])
    out = []
    for i, a in enumerate(rows):
        for b in rows[i + 1:]:
            if b["hour_utc"] - a["hour_utc"] > window_s:
                break
            if a["source_table"] == b["source_table"] or a["dim"] != b["dim"]:
                continue
            out.append({"hour": _fmt(a["hour_utc"]), "a": f"{a['source_table']}.{a['metric']}:{a['dim']}",
                        "b": f"{b['source_table']}.{b['metric']}:{b['dim']}",
                        "score_a": a["score"], "score_b": b["score"]})
    return out


def reset(table: str) -> int:
    """Remove one table's stored baseline (series, anomalies, runs) before it is mined again with a changed profile;
    otherwise the larger-count merge would mix the old and the new meaning of a metric. Returns rows removed."""
    from common import db
    n = 0
    with db.conn() as c:
        _ensure(c)
        for t in ("baseline_series", "baseline_anomalies", "baseline_runs"):
            n += c.execute(f"DELETE FROM {t} WHERE source_table = ?", (table,)).rowcount or 0
    return n


def report(table: str | None = None, limit: int = 25) -> str:
    from common import db
    with db.conn() as c:
        _ensure(c)
        runs = [dict(r) for r in c.execute("SELECT source_table, archive, rows_read, span_from, span_to, detail "
                                           "FROM baseline_runs ORDER BY source_table, span_from").fetchall()]
        an = [dict(r) for r in c.execute("SELECT * FROM baseline_anomalies ORDER BY hour_utc").fetchall()]
        allser = [dict(r) for r in c.execute(
            "SELECT source_table, metric, dim, hour_utc, value FROM baseline_series WHERE dim = 'ALL'").fetchall()]
        shape = [dict(r) for r in c.execute(
            "SELECT source_table, metric, hour_utc, value FROM baseline_series WHERE dim = 'ALL'"
            + (" AND source_table = ?" if table else ""), ((table,) if table else ())).fetchall()]
    lines = ["# Baselines from the archives", ""]
    for r in runs:
        if table and r["source_table"] != table:
            continue
        cen = json.loads(r["detail"] or "{}").get("census_null_rate", {})
        lines.append(f"- {r['source_table']} from {r['archive']}: {r['rows_read']} rows, {_fmt(r['span_from'])} to "
                     f"{_fmt(r['span_to'])}; empty share by column: "
                     + ", ".join(f"{k} {v:.0%}" for k, v in sorted(cen.items())))
    lines += ["", "## Shape (national, mean per hour of day UTC)", ""]
    by: dict = defaultdict(lambda: defaultdict(list))
    for s in shape:
        by[(s["source_table"], s["metric"])][int(s["hour_utc"] % 86400 // 3600)].append(s["value"])
    for (t, m), hours in sorted(by.items()):
        lines.append(f"- {t}.{m}: " + " ".join(f"{h:02d}h {round(statistics.mean(v))}" for h, v in sorted(hours.items())))
    outages = own_outage_hours(allser)
    raw_n = len(an)
    an = gate_anomalies(an, outages)
    lines += ["", f"## Our own outages (national hour below {OUTAGE_FRACTION:.0%} of usual)", ""]
    for t in sorted(outages):
        if not table or t == table:
            lines.append(f"- {t}: {len(outages[t])} hours")
    lines.append(f"- low anomalies in those hours, dropped: {raw_n - len(an)}")
    lines += ["", f"## Largest anomaly hours (|z| >= {ANOMALY_Z})", ""]
    for a in sorted((x for x in an if not table or x["source_table"] == table), key=lambda x: -abs(x["score"]))[:limit]:
        lines.append(f"- {_fmt(a['hour_utc'])} {a['source_table']}.{a['metric']} {a['dim_kind']}:{a['dim']} "
                     f"{a['value']} vs {a['expected']:.0f} usual (z {a['score']})"
                     + ("  [after our own outage: possible backlog]" if a.get("after_own_outage") else ""))
    links = cross_links(an)
    lines += ["", f"## Cross-links between tables ({len(links)}; both |z| >= {CROSS_Z}, same place or both national)", ""]
    for l in links[:limit]:
        lines.append(f"- {l['hour']}: {l['a']} (z {l['score_a']}) with {l['b']} (z {l['score_b']})")
    return "\n".join(lines) + "\n"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="baseline_mine")
    sub = ap.add_subparsers(dest="cmd", required=True)
    i = sub.add_parser("ingest")
    i.add_argument("--table", required=True)
    i.add_argument("--archive", required=True)
    r = sub.add_parser("report")
    r.add_argument("--table")
    x = sub.add_parser("reset", help="remove one table's stored baseline before it is mined with a changed profile")
    x.add_argument("--table", required=True)
    args = ap.parse_args(argv)
    if args.cmd == "reset":
        print(f"baseline reset for {args.table}: {reset(args.table)} rows removed")
        return 0
    if args.cmd == "ingest":
        print(json.dumps(ingest(sys.stdin, args.table, args.archive), indent=1))
        return 0
    sys.stdout.write(report(args.table))
    return 0


if __name__ == "__main__":
    sys.exit(main())
