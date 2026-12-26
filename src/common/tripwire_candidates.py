"""common.tripwire_candidates -- anomalies that no acknowledged rule explains become tripwire candidates, each with a
dated Call; a candidate becomes a rule only when the operator promotes it (operator 2026-12-26).

The operator's request: "build in a rebaseline that picks up anomalies like that organically. For anything that hasn't
already been acknowledged by myself, it comes in ... for review before it becomes a hard set rule", with the approval
logic of the LADD import, and (same day) back-dated proof as well as a later week: "Anything within either the 28-day
back test or the 400-day back test for anything local shall also be proven as a promotion metric."

How it runs (once an hour, from the NAS tripwire pass):

  1. live baseline   The advisory archive (nas_advisories, local) is counted per UTC hour: advisories by kind, ground
                     stops and delay programs by control element, and per operations plan the possible-stop airports,
                     the uncaused ones and R6's unsupported major-hub weight. The counts go to baseline_series
                     (source "live:nas_advisories"); each hour far from its own hour of the week over the previous 28
                     days (common.baseline_mine.anomalies, robust z) goes to baseline_anomalies. The archive miner
                     (baseline_mine, Borg) writes the same advisory counts (not the plan metrics) for "nas_advisories"
                     over every archived day: the 400-day back test. The plan metrics have the 28-day test only.
  2. candidates      A new anomaly hour that no acknowledged rule explains opens a candidate. Acknowledged: an active
                     promoted rule with the same signature, or a NAS tripwire signal (any rule the operator already
                     has) within an hour that names the same place (for a national count, any signal that opened or
                     upgraded an event). Signature = source|metric|place kind|place|direction, never a time or text.
  3. Calls           Each candidate makes one dated Call: "this recurs within 7 days". It is scored like the research
                     lanes' Calls: materialized (recurred in the window), blew_out (recurred at twice the size or more),
                     extended (recurred in the next 7 days), failed (did not recur, data present), nothing (no data to
                     score). Calls are the scorecard; they are not the promotion test.
  4. confirmation    LADD import pattern: one week alone is never enough. A candidate is CONFIRMED when the same
                     signature also occurred in a different ISO week, from any of: a later week (forward), the 28-day
                     live back test (back-28), or the archive back test up to 400 days (back-400). Until then it is
                     PENDING: "Current status unknown. Recorded on cautionary protocol." It records and never pushes.
  5. promotion       Only the operator promotes, with the standing relay (scripts/tripwire-promote.py through
                     /srv/ctdc-ea/rtwc), and only a confirmed candidate. The rule list only adds; a rule leaves only by
                     an explicit removal entry (its row stays, with removed_at). A promoted rule records a signal when
                     its anomaly appears (level None: no event, no push, like every ops-plan rule before its backtest).

Every step is an entry in tripwire_ledger, hash-chained like reference_import_ledger (common.import_ledger): the
signature, hours, scores and counts, never an identifier, callsign or advisory text. Tables: pg_schema/0112.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import re
import time
from collections import Counter

log = logging.getLogger(__name__)

SOURCE = "nas_advisories"
LIVE = "live:" + SOURCE
BACK_SHORT_DAYS = 28
BACK_LONG_DAYS = 400
CALL_WINDOW_S = 7 * 86400
CALL_GRACE_S = 7 * 86400
LIVE_Z = 6.0                # 2026 backfill: z>=4 gave 1,948 anomaly hours on 241 days, z>=6 1,143 on 157
LIVE_MIN = 3                # an hour needs at least this many (or that norm) to count
PLAN_CARRY_H = 12           # a plan's metrics hold until the next plan, at most this many hours
RECENT_H = 48               # anomaly hours this recent can open a candidate
ACK_WINDOW_S = 3600
PENDING_NOTE = "Current status unknown. Recorded on cautionary protocol."
LEDGER_KINDS = ("candidate-open", "evidence", "confirmed", "call-open", "call-scored", "rule-promote", "rule-remove",
                "rule-hit")
OUTCOMES = ("materialized", "blew_out", "extended", "failed", "nothing")

_KIND_RX = (("gs", re.compile(r"GROUND\s+STOP", re.I)),
            ("gdp", re.compile(r"GROUND\s+DELAY|\bGDP\b", re.I)),
            ("afp", re.compile(r"AIRSPACE\s+FLOW|\bAFP\b", re.I)),
            ("capping", re.compile(r"CAPP|\bCAPS\b", re.I)),
            ("route", re.compile(r"ROUTE", re.I)),
            ("plan", re.compile(r"OPERATIONS\s+PLAN", re.I)))
_CNX_RX = re.compile(r"\b(CNX|CNXL|CANCEL)", re.I)

_DDL = (
    """CREATE TABLE IF NOT EXISTS tripwire_candidates (signature TEXT PRIMARY KEY, source_table TEXT NOT NULL,
        metric TEXT NOT NULL, dim_kind TEXT NOT NULL, dim TEXT NOT NULL, direction TEXT NOT NULL,
        first_hour REAL NOT NULL, first_value INTEGER, first_expected REAL, first_score REAL,
        status TEXT NOT NULL, evidence TEXT NOT NULL, opened_at REAL NOT NULL, updated_at REAL NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS tripwire_calls (id INTEGER PRIMARY KEY AUTOINCREMENT, signature TEXT NOT NULL,
        made_at REAL NOT NULL, claim TEXT NOT NULL, window_from REAL NOT NULL, window_to REAL NOT NULL,
        grace_to REAL NOT NULL, first_score REAL, outcome TEXT, scored_at REAL, detail TEXT,
        UNIQUE (signature, window_from))""",
    """CREATE TABLE IF NOT EXISTS tripwire_rules (signature TEXT PRIMARY KEY, promoted_at REAL NOT NULL,
        promoted_seq INTEGER NOT NULL, removed_at REAL, removed_seq INTEGER, reason TEXT)""",
    """CREATE TABLE IF NOT EXISTS tripwire_ledger (seq INTEGER PRIMARY KEY, at TEXT NOT NULL, kind TEXT NOT NULL,
        body TEXT NOT NULL, prev_hash TEXT NOT NULL UNIQUE, entry_hash TEXT NOT NULL UNIQUE)""",
)


def _ensure(c) -> None:
    from common import baseline_mine, db_backend
    baseline_mine._ensure(c)
    if db_backend.backend() == "postgres":
        return                                                     # pg_schema/0112_tripwire_candidates.sql
    for ddl in _DDL:
        c.execute(ddl)


# ------------------------------------------------------------------------------------------------ ledger

def stamp(c, kind: str, body: dict) -> dict:
    """Append one hash-chained entry (same hashing as common.import_ledger). Returns the entry."""
    from common import db_backend
    from common.import_ledger import _canonical, _entry_hash
    if kind not in LEDGER_KINDS:
        raise ValueError(f"kind must be one of {LEDGER_KINDS}")
    b = _canonical(body)
    at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    if db_backend.backend() == "postgres":
        c.execute("SELECT pg_advisory_xact_lock(hashtext('tripwire_ledger'))")
    row = c.execute("SELECT seq, entry_hash FROM tripwire_ledger ORDER BY seq DESC LIMIT 1").fetchone()
    seq = (row["seq"] + 1) if row else 1
    prev = row["entry_hash"] if row else ""
    eh = _entry_hash(prev, seq, at, kind, b)
    c.execute("INSERT INTO tripwire_ledger (seq, at, kind, body, prev_hash, entry_hash) VALUES (?, ?, ?, ?, ?, ?)",
              (seq, at, kind, b, prev, eh))
    return {"seq": seq, "at": at, "kind": kind, "body": body, "entry_hash": eh}


def verify(c) -> tuple[bool, str]:
    from common.import_ledger import _entry_hash
    prev = ""
    rows = [dict(r) for r in c.execute("SELECT seq, at, kind, body, prev_hash, entry_hash FROM tripwire_ledger "
                                       "ORDER BY seq").fetchall()]
    for i, e in enumerate(rows, 1):
        if e["seq"] != i:
            return False, f"seq {i}: gap"
        if e["prev_hash"] != prev:
            return False, f"seq {i}: prev_hash does not link"
        if _entry_hash(prev, e["seq"], e["at"], e["kind"], e["body"]) != e["entry_hash"]:
            return False, f"seq {i}: entry_hash does not recompute"
        prev = e["entry_hash"]
    return True, prev


# ------------------------------------------------------------------------------------------------ features

def advisory_features(row: dict) -> list[tuple]:
    """(metric, dim_kind, dim, epoch) for one advisory row {title, facilities, received_at}: the same profile the
    archive miner uses for nas_advisories (common.baseline_mine PROFILES), so live and mined counts match."""
    t = row.get("received_at")
    try:
        t = float(t)
    except (TypeError, ValueError):
        return []
    title = (row.get("title") or "").upper()
    out = [("advzy", "all", "ALL", t)]
    kind = next((k for k, rx in _KIND_RX if rx.search(title)), "other")
    out.append((f"advzy_{kind}", "all", "ALL", t))
    if kind in ("gs", "gdp") and not _CNX_RX.search(title):
        el = (row.get("facilities") or "").split("/")[0].strip().upper()
        if re.fullmatch(r"[A-Z0-9]{3,4}", el):
            out.append((f"advzy_{kind}", "airport", el, t))
    return out


def plan_features(plan, wx=None, facility_of=None) -> list[tuple]:
    """Per operations plan: possible-stop airports, the uncaused ones (R1's count) and R6's unsupported major-hub
    weight (live mode). (metric, 'all', 'ALL', issued_at)."""
    from common import ops_plan as op
    if plan.issued_at is None:
        return []
    poss = sorted({p for pl in op._possible(plan) for p in pl.places})
    cons = {**plan.narrative_causes(), **plan.constraints("terminal_constraints")}
    uncaused = [a for a in poss if not op._covered(a, cons, facility_of)]
    v = op.hub_verdicts(plan, wx, facility_of)
    weight = sum(r["weight"] for r in v.values() if r.get("live") in op.UNSUPPORTED)
    t = plan.issued_at
    return [("plan_possible", "all", "ALL", t, len(poss)), ("plan_uncaused", "all", "ALL", t, len(uncaused)),
            ("plan_hub_weight", "all", "ALL", t, weight)]


def hourly_counts(advisories: list[dict], wx=None, facility_of=None) -> Counter:
    """{(metric, kind, dim, hour): value}. Advisory metrics count; plan metrics keep the hour's largest value."""
    from common import ops_plan as op
    counts: Counter = Counter()
    seen: set = set()
    for r in sorted(advisories, key=lambda x: float(x.get("received_at") or 0)):
        n = str(r.get("advisory_number") or r.get("number") or "").lstrip("0")
        day = int(float(r.get("received_at") or 0) // 86400)
        if n and (day, n) in seen:
            continue                   # a revision or rebroadcast: one advisory number counts once a day
        seen.add((day, n))
        for m, k, d, t in advisory_features(r):
            counts[(m, k, d, t - t % 3600)] += 1
        if op.is_ops_plan(r.get("body")):
            for m, k, d, t, v in plan_features(op.parse(r["body"], float(r["received_at"])), wx, facility_of):
                key = (m, k, d, t - t % 3600)
                counts[key] = max(counts.get(key, 0), v)
    return carry_plans(counts)


def carry_plans(counts: Counter, max_h: int = PLAN_CARRY_H) -> Counter:
    """A plan metric is a state, not an event: each plan's value holds for the hours after it until the next plan
    (at most max_h hours), so the hour-of-week norm is the usual state and not the usual zero between plans."""
    by: dict = {}
    for (m, k, d, h), v in counts.items():
        if m.startswith("plan_"):
            by.setdefault((m, k, d), {})[h] = v
    for (m, k, d), s in by.items():
        hours = sorted(s)
        for i, h in enumerate(hours):
            nxt = hours[i + 1] if i + 1 < len(hours) else h + (max_h + 1) * 3600
            x = h + 3600
            while x < nxt and x <= h + max_h * 3600:
                counts.setdefault((m, k, d, x), s[h])
                x += 3600
    return counts


# ------------------------------------------------------------------------------------------------ the hourly run

def signature(source_table: str, metric: str, dim_kind: str, dim: str, score: float) -> str:
    src = source_table[5:] if source_table.startswith("live:") else source_table
    return f"{src}|{metric}|{dim_kind}|{dim}|{'high' if score > 0 else 'low'}"


def _week(t: float) -> str:
    y, w, _ = dt.datetime.fromtimestamp(t, tz=dt.timezone.utc).isocalendar()
    return f"{y}-W{w:02d}"


def _rows(c, sql, args=()):
    return [dict(r) for r in c.execute(sql, args).fetchall()]


def refresh_live(c, now: float, wx=None, facility_of=None) -> dict:
    """Step 1: count the last BACK_SHORT_DAYS + 1 days of nas_advisories per hour (titles only), and the plan metrics
    for the plans of the last two days (the cause check is the costly part; older plan hours are read back from
    baseline_series). Store the last two days' series and their anomaly hours."""
    from common import baseline_mine as bm
    t0 = now - (BACK_SHORT_DAYS + 1) * 86400
    t_recent = now - 2 * 86400
    adv = _rows(c, "SELECT advisory_number, title, facilities, received_at, CASE WHEN received_at >= ? AND "
                   "UPPER(title) LIKE "
                   "'%OPERATIONS PLAN%' THEN body ELSE NULL END AS body FROM nas_advisories WHERE received_at >= ? "
                   "AND received_at < ?", (t_recent, t0, now))
    counts = hourly_counts(adv, wx, facility_of)
    for r in _rows(c, "SELECT metric, dim_kind, dim, hour_utc, value FROM baseline_series WHERE source_table = ? "
                      "AND metric LIKE 'plan_%' AND hour_utc >= ? AND hour_utc < ?", (LIVE, t0, t_recent - 3600)):
        counts.setdefault((r["metric"], r["dim_kind"], r["dim"], float(r["hour_utc"])), int(r["value"]))
    hour_now = now - now % 3600
    if adv:                                                       # every hour in the span counts, zero included
        h, lo = hour_now - 3600, t0 - t0 % 3600 + 3600
        while h >= lo:
            counts.setdefault(("advzy", "all", "ALL", h), 0)
            h -= 3600
    anoms = [a for a in bm.anomalies(counts, z=LIVE_Z, min_n=LIVE_MIN) if t_recent <= a[3] < hour_now]
    recent = {k: v for k, v in counts.items() if t_recent - 3600 <= k[3] < hour_now}
    for (m, k, d, h), v in recent.items():
        c.execute("INSERT INTO baseline_series (source_table, metric, dim_kind, dim, hour_utc, value) "
                  "VALUES (?,?,?,?,?,?) ON CONFLICT (source_table, metric, dim_kind, dim, hour_utc) DO UPDATE SET "
                  "value = excluded.value", (LIVE, m, k, d, float(h), int(v)))
    for (m, k, d, h, v, e, s) in anoms:
        c.execute("INSERT INTO baseline_anomalies (source_table, metric, dim_kind, dim, hour_utc, value, expected, "
                  "score) VALUES (?,?,?,?,?,?,?,?) ON CONFLICT (source_table, metric, dim_kind, dim, hour_utc) "
                  "DO UPDATE SET value = excluded.value, expected = excluded.expected, score = excluded.score",
                  (LIVE, m, k, d, float(h), int(v), float(e), float(s)))
    day = dt.datetime.fromtimestamp(now, tz=dt.timezone.utc).strftime("%Y-%m-%d")
    c.execute("INSERT INTO baseline_runs (source_table, archive, ran_at, rows_read, span_from, span_to, detail) "
              "VALUES (?,?,?,?,?,?,?) ON CONFLICT (source_table, archive) DO UPDATE SET ran_at = excluded.ran_at, "
              "rows_read = excluded.rows_read, span_to = excluded.span_to, detail = excluded.detail",
              (LIVE, f"live-{day}", now, len(adv), t0, now, json.dumps({"hour": hour_now})))
    return {"advisories": len(adv), "series": len(recent), "anomalies": len(anoms)}


def acknowledged(c, a: dict, rules: set[str]) -> str | None:
    """Why an anomaly hour is already explained, or None. Never matches on text: the place code or a level."""
    sig = signature(a["source_table"], a["metric"], a["dim_kind"], a["dim"], a["score"])
    if sig in rules:
        return "rule"
    t = float(a["hour_utc"])
    sigs = _rows(c, "SELECT trigger, level, detail FROM nas_disruption_signals WHERE at >= ? AND at < ? "
                    "AND trigger NOT LIKE 'tripwire_%'", (t - ACK_WINDOW_S, t + 3600 + ACK_WINDOW_S))
    for s in sigs:
        if a["dim"] == "ALL":
            if s.get("level"):
                return f"signal:{s['trigger']}"
            if a["metric"].startswith("plan_") and str(s.get("trigger") or "").startswith("ops_plan_"):
                return f"signal:{s['trigger']}"            # the plan rules (R1-R6) already read the plan's shape
        elif re.search(rf'"{re.escape(a["dim"])}"', s.get("detail") or ""):
            return f"signal:{s['trigger']}"
    return None


def occurrences(c, sig: str, t0: float, t1: float) -> list[dict]:
    """Anomaly hours with this signature in [t0, t1), live and archive-mined (source with or without "live:")."""
    src, metric, kind, dim, direction = sig.split("|")
    rows = _rows(c, "SELECT source_table, hour_utc, value, expected, score FROM baseline_anomalies WHERE metric = ? "
                    "AND dim_kind = ? AND dim = ? AND (source_table = ? OR source_table = ?) AND hour_utc >= ? "
                    "AND hour_utc < ? ORDER BY hour_utc", (metric, kind, dim, src, "live:" + src, t0, t1))
    return [r for r in rows if (r["score"] > 0) == (direction == "high")]


def back_evidence(c, sig: str, first_hour: float) -> list[dict]:
    """Back-dated proof (operator 2026-12-26): the same signature in a DIFFERENT ISO week before the first hour,
    within the 28-day live back test (back-28) or the 400-day archive back test (back-400). One entry per week."""
    wk0, out, seen = _week(first_hour), [], set()
    for r in occurrences(c, sig, first_hour - BACK_LONG_DAYS * 86400, first_hour):
        w = _week(r["hour_utc"])
        if w == wk0 or w in seen:
            continue
        seen.add(w)
        src = "back-28" if first_hour - r["hour_utc"] <= BACK_SHORT_DAYS * 86400 else "back-400"
        out.append({"source": src, "hour": r["hour_utc"], "week": w, "score": r["score"]})
    return out


def _set_status(c, sig: str, ev: list, now: float) -> str:
    weeks = {e["week"] for e in ev}
    status = "confirmed" if len(weeks) >= 2 else "pending"
    c.execute("UPDATE tripwire_candidates SET evidence = ?, status = CASE WHEN status IN ('promoted', 'removed') "
              "THEN status ELSE ? END, updated_at = ? WHERE signature = ?", (json.dumps(ev), status, now, sig))
    return status


def open_candidates(c, now: float) -> list[dict]:
    """Step 2: each recent anomaly hour nobody explains opens a candidate (once per signature), with its back
    evidence and its Call. A known candidate gains forward evidence from a later week."""
    rules = {r["signature"] for r in _rows(c, "SELECT signature FROM tripwire_rules WHERE removed_at IS NULL")}
    recent = _rows(c, "SELECT source_table, metric, dim_kind, dim, hour_utc, value, expected, score "
                      "FROM baseline_anomalies WHERE source_table = ? AND hour_utc >= ? ORDER BY hour_utc",
                   (LIVE, now - RECENT_H * 3600))
    opened, hits = [], []
    for a in recent:
        sig = signature(a["source_table"], a["metric"], a["dim_kind"], a["dim"], a["score"])
        why = acknowledged(c, a, rules)
        if why == "rule":
            hits.append({"signature": sig, "hour": a["hour_utc"], "score": a["score"]})
            continue
        if why:
            continue
        cand = c.execute("SELECT status, first_hour, evidence FROM tripwire_candidates WHERE signature = ?",
                         (sig,)).fetchone()
        if cand:
            cand = dict(cand)
            ev = json.loads(cand["evidence"] or "[]")
            w = _week(a["hour_utc"])
            if a["hour_utc"] > cand["first_hour"] and w not in {e["week"] for e in ev}:
                e = {"source": "forward", "hour": a["hour_utc"], "week": w, "score": a["score"]}
                ev.append(e)
                stamp(c, "evidence", {"signature": sig, **e})
                if _set_status(c, sig, ev, now) == "confirmed" and cand["status"] == "pending":
                    stamp(c, "confirmed", {"signature": sig, "weeks": sorted({x["week"] for x in ev})})
            continue
        first = {"source": "first", "hour": a["hour_utc"], "week": _week(a["hour_utc"]), "score": a["score"]}
        c.execute("INSERT INTO tripwire_candidates (signature, source_table, metric, dim_kind, dim, direction, "
                  "first_hour, first_value, first_expected, first_score, status, evidence, opened_at, updated_at) "
                  "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT (signature) DO NOTHING",
                  (sig, a["source_table"], a["metric"], a["dim_kind"], a["dim"], sig.rsplit("|", 1)[1],
                   a["hour_utc"], a["value"], a["expected"], a["score"], "pending", json.dumps([first]), now, now))
        stamp(c, "candidate-open", {"signature": sig, "hour": a["hour_utc"], "value": a["value"],
                                    "expected": a["expected"], "score": a["score"], "note": PENDING_NOTE})
        ev = [first]
        for e in back_evidence(c, sig, a["hour_utc"]):
            ev.append(e)
            stamp(c, "evidence", {"signature": sig, **e})
        if _set_status(c, sig, ev, now) == "confirmed":
            stamp(c, "confirmed", {"signature": sig, "weeks": sorted({x["week"] for x in ev})})
        wf, wt = a["hour_utc"] + 3600, a["hour_utc"] + CALL_WINDOW_S
        claim = (f"{a['metric']} at {a['dim']} goes {'above' if a['score'] > 0 else 'below'} its hour-of-week norm "
                 f"again within 7 days")
        c.execute("INSERT INTO tripwire_calls (signature, made_at, claim, window_from, window_to, grace_to, "
                  "first_score) VALUES (?,?,?,?,?,?,?) ON CONFLICT (signature, window_from) DO NOTHING",
                  (sig, now, claim, wf, wt, wt + CALL_GRACE_S, a["score"]))
        stamp(c, "call-open", {"signature": sig, "window_from": wf, "window_to": wt, "grace_to": wt + CALL_GRACE_S})
        opened.append({"signature": sig, "status": "confirmed" if len({x["week"] for x in ev}) >= 2 else "pending"})
    return opened + [{"rule_hit": h} for h in hits]


def score_call(call: dict, occ: list[dict], covered_days: int, now: float) -> str | None:
    """Pure. The outcome of one Call, or None while it cannot be scored yet."""
    first = abs(call.get("first_score") or 0)
    inside = [o for o in occ if call["window_from"] <= o["hour_utc"] < call["window_to"]]
    if inside:
        if now < call["window_to"]:
            return None
        return "blew_out" if first and max(abs(o["score"]) for o in inside) >= 2 * first else "materialized"
    if now < call["grace_to"]:
        return None
    if any(call["window_to"] <= o["hour_utc"] < call["grace_to"] for o in occ):
        return "extended"
    return "failed" if covered_days >= 4 else "nothing"


def score_calls(c, now: float) -> list[dict]:
    out = []
    for call in _rows(c, "SELECT id, signature, window_from, window_to, grace_to, first_score FROM tripwire_calls "
                         "WHERE outcome IS NULL AND window_to <= ?", (now,)):
        occ = occurrences(c, call["signature"], call["window_from"], call["grace_to"])
        days = c.execute("SELECT COUNT(*) AS n FROM baseline_runs WHERE source_table = ? AND ran_at >= ? "
                         "AND ran_at < ?", (LIVE, call["window_from"], call["window_to"])).fetchone()
        outcome = score_call(call, occ, int(dict(days)["n"] or 0), now)
        if not outcome:
            continue
        c.execute("UPDATE tripwire_calls SET outcome = ?, scored_at = ?, detail = ? WHERE id = ?",
                  (outcome, now, json.dumps({"occurrences": len(occ)}), call["id"]))
        stamp(c, "call-scored", {"signature": call["signature"], "window_from": call["window_from"],
                                 "outcome": outcome, "occurrences": len(occ)})
        out.append({"signature": call["signature"], "outcome": outcome})
    return out


def run(c, now: float, wx=None, facility_of=None) -> dict:
    """The hourly step, from the NAS tripwire pass. At most once per UTC hour. Returns a summary and, for promoted
    rules whose anomaly appeared, the signals to record (level None)."""
    _ensure(c)
    hour_now = now - now % 3600
    last = c.execute("SELECT MAX(ran_at) AS t FROM baseline_runs WHERE source_table = ?", (LIVE,)).fetchone()
    if last and dict(last).get("t") and float(dict(last)["t"]) >= hour_now:
        return {"skipped": "this hour already ran", "signals": []}
    live = refresh_live(c, now, wx, facility_of)
    opened = open_candidates(c, now)
    scored = score_calls(c, now)
    signals = []
    for o in opened:
        h = o.get("rule_hit")
        if h:
            k = f"{h['signature']}|{int(h['hour'])}"
            seen = c.execute("SELECT 1 FROM nas_disruption_signals WHERE trigger = 'tripwire_rule' AND signal_key = ?",
                             (k,)).fetchone()
            if not seen:
                stamp(c, "rule-hit", {"signature": h["signature"], "hour": h["hour"], "score": h["score"]})
            signals.append({"key": k, "signature": h["signature"], "hour": h["hour"], "score": h["score"]})
    return {**live, "candidates": [o for o in opened if "signature" in o], "scored": scored, "signals": signals}


def backfill_from_lists(cache) -> dict:
    """The archive back test from a cache of the public FAA advisory archive (one folder per day: adv_list.html with
    every advisory title, and advzy-NNN.html pages; common.nas_archive archive-fill writes it). Every title counts;
    the operations plans saved in the cache give the plan metrics (no weather: R6's weight from missing causes only).
    Stored as source "nas_advisories", with its own hour-of-week norms. Idempotent (upserts)."""
    from pathlib import Path
    from common import baseline_mine as bm, db, nas_archive as na
    with db.conn() as c:
        _ensure(c)
    rows, days = [], 0
    for dd in sorted(Path(cache).iterdir()):
        lst = dd / "adv_list.html"
        if not (dd.is_dir() and re.fullmatch(r"\d{4}-\d{2}-\d{2}", dd.name) and lst.exists()):
            continue
        days += 1
        for a in na.list_rows(lst.read_bytes().decode("latin-1", "replace")):
            if a.get("sent_at") is None:
                continue
            body = None
            if "OPERATIONS PLAN" in a["title"]:
                f = dd / f"advzy-{a['number']}.html"
                body = na.body_of(f.read_bytes().decode("latin-1", "replace")) if f.exists() else None
            at = a["sent_at"]
            if body:
                from common import ops_plan as op
                at = op.parse(body).issued_at or at
            rows.append({"advisory_number": a["number"], "title": a["title"], "facilities": a["facilities"],
                         "received_at": at, "body": body})
    counts = hourly_counts(rows)
    if rows:
        lo = min(k[3] for k in counts)
        hi = max(k[3] for k in counts)
        h = lo
        while h <= hi:
            counts.setdefault(("advzy", "all", "ALL", h), 0)
            h += 3600
    counts = bm.top_dims(counts)
    anoms = bm.anomalies(counts, z=LIVE_Z, min_n=LIVE_MIN)
    span = (min((k[3] for k in counts), default=None), max((k[3] for k in counts), default=None))
    meta = {"rows": len(rows), "span": span, "census_null_rate": {}}
    res = bm.store(SOURCE, f"faa-list-{Path(cache).name}", counts, meta, anoms)
    return {"days": days, **res}


# ------------------------------------------------------------------------------------------------ the operator

def promote(c, sig: str, now: float | None = None) -> dict:
    """Operator only (scripts/tripwire-promote.py). A confirmed candidate becomes a rule. Add only."""
    _ensure(c)
    now = time.time() if now is None else now
    cand = c.execute("SELECT status, evidence FROM tripwire_candidates WHERE signature = ?", (sig,)).fetchone()
    if not cand:
        raise ValueError("no such candidate")
    cand = dict(cand)
    if cand["status"] != "confirmed":
        raise ValueError(f"status is {cand['status']}: only a confirmed candidate (two different weeks) is promoted")
    if c.execute("SELECT 1 FROM tripwire_rules WHERE signature = ? AND removed_at IS NULL", (sig,)).fetchone():
        raise ValueError("already a rule")
    weeks = sorted({e["week"] for e in json.loads(cand["evidence"] or "[]")})
    e = stamp(c, "rule-promote", {"signature": sig, "weeks": weeks})
    c.execute("INSERT INTO tripwire_rules (signature, promoted_at, promoted_seq) VALUES (?, ?, ?) "
              "ON CONFLICT (signature) DO UPDATE SET promoted_at = excluded.promoted_at, "
              "promoted_seq = excluded.promoted_seq, removed_at = NULL, removed_seq = NULL, reason = NULL",
              (sig, now, e["seq"]))
    c.execute("UPDATE tripwire_candidates SET status = 'promoted', updated_at = ? WHERE signature = ?", (now, sig))
    return e


def remove(c, sig: str, reason: str, now: float | None = None) -> dict:
    """Operator only. The explicit removal entry: the rule row stays, with removed_at and the ledger seq."""
    _ensure(c)
    now = time.time() if now is None else now
    if not (reason or "").strip():
        raise ValueError("a removal needs a reason")
    if not c.execute("SELECT 1 FROM tripwire_rules WHERE signature = ? AND removed_at IS NULL", (sig,)).fetchone():
        raise ValueError("not an active rule")
    e = stamp(c, "rule-remove", {"signature": sig, "reason": reason.strip()[:200]})
    c.execute("UPDATE tripwire_rules SET removed_at = ?, removed_seq = ?, reason = ? WHERE signature = ?",
              (now, e["seq"], reason.strip()[:200], sig))
    c.execute("UPDATE tripwire_candidates SET status = 'removed', updated_at = ? WHERE signature = ?", (now, sig))
    return e


def listing(c, include_all: bool = False) -> list[dict]:
    _ensure(c)
    where = "" if include_all else "WHERE status IN ('pending', 'confirmed')"
    out = []
    for r in _rows(c, f"SELECT signature, status, first_hour, first_score, evidence FROM tripwire_candidates {where} "
                      "ORDER BY status, first_hour DESC"):
        ev = json.loads(r["evidence"] or "[]")
        calls = Counter(x["outcome"] or "open" for x in _rows(
            c, "SELECT outcome FROM tripwire_calls WHERE signature = ?", (r["signature"],)))
        out.append({"signature": r["signature"], "status": r["status"],
                    "first": dt.datetime.fromtimestamp(r["first_hour"], tz=dt.timezone.utc).strftime("%Y-%m-%d %H:00Z"),
                    "score": r["first_score"], "weeks": sorted({e["week"] for e in ev}),
                    "sources": sorted({e["source"] for e in ev}), "calls": dict(calls),
                    "note": PENDING_NOTE if r["status"] == "pending" else ""})
    return out


def main(argv=None) -> int:
    import argparse
    from common import db
    ap = argparse.ArgumentParser(prog="tripwire_candidates")
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("backfill")
    b.add_argument("--cache", required=True)
    sub.add_parser("verify")
    args = ap.parse_args(argv)
    if args.cmd == "backfill":
        print(json.dumps(backfill_from_lists(args.cache)))
        return 0
    with db.conn() as c:
        _ensure(c)
        ok, msg = verify(c)
        print(("tripwire ledger intact; head " if ok else "TRIPWIRE LEDGER BROKEN: ") + msg)
        return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
