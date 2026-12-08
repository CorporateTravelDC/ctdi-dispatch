#!/usr/bin/env python3
"""scripts/load-baseline-review.py -- the weekly load baseline review (operator 2026-12-07).

Weekly (corporatetraveldc-load-baseline-review.timer, Monday 13:40 UTC). Compares the last 7 finished UTC days of
the load baseline history (scripts/load-baseline.py writes one summary row per day to LOAD_BASELINE_HISTORY) with
the 7 days before, counts the thermal guard's soft-tier, LOCKDOWN and degraded episodes for each week from its
append-only event log (THERMAL_GUARD_EVENTS), and pushes one summary to the guard's topic with the guard's own
push helper: priority 3 normally, 4 when any trigger fires:

  - the weekly median (median of the daily medians) moved by >= 3 against the previous week;
  - the week's p99 (the highest daily p99) is within 5 of the LOCKDOWN line;
  - more LOCKDOWNs than the previous week;
  - any degraded episode;
  - the sampler is stale (load-baseline.json older than 2 h or missing) or the history holds fewer than 7 days.

The message lists the bars in force now (relay, bring-up, guard resume, soft tier), so the operator sees what moved.
The same text is written to LOAD_BASELINE_REVIEW_OUT (default /var/lib/corporatetraveldc/load-baseline-review.txt)
for the EA mirror. Counts and load numbers only; ASCII.

  load-baseline-review.py            review, write the file, push
  load-baseline-review.py --dry-run  review and print; no file, no push
"""
from __future__ import annotations

import importlib.util
import json
import os
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from common.load_baseline import baseline_bar  # noqa: E402

HISTORY = Path(os.environ.get("LOAD_BASELINE_HISTORY", "/var/lib/corporatetraveldc/load-baseline-history.jsonl"))
STATE = Path(os.environ.get("LOAD_BASELINE_STATE", "/var/lib/corporatetraveldc/load-baseline.json"))
OUT = Path(os.environ.get("LOAD_BASELINE_REVIEW_OUT", "/var/lib/corporatetraveldc/load-baseline-review.txt"))
DAY_S = 86400
STALE_S = 7200
MEDIAN_MOVE = 3.0
P99_MARGIN = 5.0


def _guard():
    spec = importlib.util.spec_from_file_location("thermal_ingest_guard_review", ROOT / "scripts/thermal-ingest-guard.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def read_history(path: Path = HISTORY) -> list[dict]:
    rows = []
    try:
        for line in path.read_text().splitlines():
            try:
                r = json.loads(line)
                if isinstance(r, dict) and "day" in r and "median" in r:
                    rows.append(r)
            except ValueError:
                continue
    except OSError:
        pass
    return sorted(rows, key=lambda r: r["day"])


def read_events(path) -> list[dict]:
    out = []
    try:
        with open(path) as f:
            for line in f:
                try:
                    e = json.loads(line)
                    out.append({"ts": float(e["ts"]), "kind": str(e["kind"])})
                except (ValueError, KeyError, TypeError):
                    continue
    except OSError:
        pass
    return out


def week(rows: list[dict]) -> dict | None:
    if not rows:
        return None
    return {"days": len(rows), "median": round(statistics.median(float(r["median"]) for r in rows), 2),
            "p90": round(max(float(r.get("p90", 0)) for r in rows), 2),
            "p99": round(max(float(r.get("p99", 0)) for r in rows), 2),
            "max": round(max(float(r.get("max", 0)) for r in rows), 2),
            "samples": sum(int(r.get("count", 0)) for r in rows)}


def count(events: list[dict], kind: str, lo: float, hi: float) -> int:
    return sum(1 for e in events if e["kind"] == kind and lo <= e["ts"] < hi)


def review(now: float, history: list[dict], events: list[dict], baseline: dict, lockdown: float,
           bars: dict) -> tuple[int, str, list[str]]:
    today = time.strftime("%Y-%m-%d", time.gmtime(now))
    done = [r for r in history if r["day"] < today]
    cur, prev = week(done[-7:]), week(done[-14:-7])
    ep = {k: (count(events, k, now - 7 * DAY_S, now), count(events, k, now - 14 * DAY_S, now - 7 * DAY_S))
          for k in ("soft-trip", "lockdown", "degraded-start")}
    triggers = []
    upd = baseline.get("updated_at")
    if upd is None or now - float(upd) > STALE_S:
        triggers.append("the load sampler is stale (load-baseline.json older than 2 h or missing)")
    if cur is None or cur["days"] < 7:
        triggers.append(f"history holds {0 if cur is None else cur['days']} finished days (< 7)")
    if cur and prev and abs(cur["median"] - prev["median"]) >= MEDIAN_MOVE:
        triggers.append(f"median moved {prev['median']:.1f} -> {cur['median']:.1f}")
    if cur and cur["p99"] >= lockdown - P99_MARGIN:
        triggers.append(f"p99 {cur['p99']:.1f} is within {P99_MARGIN:.0f} of the LOCKDOWN line {lockdown:.0f}")
    if ep["lockdown"][0] > ep["lockdown"][1]:
        triggers.append(f"LOCKDOWNs up: {ep['lockdown'][1]} -> {ep['lockdown'][0]}")
    if ep["degraded-start"][0]:
        triggers.append(f"{ep['degraded-start'][0]} degraded episode(s)")

    def fmt(w):
        return ("n/a" if w is None else
                f"median {w['median']:.1f}, p90 {w['p90']:.1f}, p99 {w['p99']:.1f}, max {w['max']:.1f} "
                f"({w['days']} days, {w['samples']} samples)")
    lines = [f"Load baseline weekly review ({today} UTC)",
             f"This week: {fmt(cur)}",
             f"Previous week: {fmt(prev)}",
             "Episodes this week (previous): soft tier {0} ({1}), LOCKDOWN {2} ({3}), degraded {4} ({5})".format(
                 *ep["soft-trip"], *ep["lockdown"], *ep["degraded-start"]),
             "Bars now: relay {relay:g}, bring-up {bringup:g}, guard resume {resume:g}, soft tier {soft:g}; "
             "LOCKDOWN {lockdown:g} (absolute)".format(lockdown=lockdown, **bars),
             "Triggers: " + ("; ".join(triggers) if triggers else "none")]
    return (4 if triggers else 3), "\n".join(lines) + "\n", triggers


def current_bars(g, cfg) -> tuple[dict, float]:
    lockdown = g._float(cfg.get("THERMAL_GUARD_LOAD_LOCKDOWN"), 40.0)
    hyst = g._float(cfg.get("THERMAL_GUARD_RESUME_LOAD_HYSTERESIS"), 3.0)
    frac = g._float(cfg.get("THERMAL_GUARD_RESUME_FRACTION"), 0.5)
    return {"relay": baseline_bar(24, 6, 34), "bringup": baseline_bar(18, 4, 34),
            "resume": round(g._baseline_resume(lockdown * frac, lockdown, hyst), 1),
            "soft": g.soft_bar(g._float(cfg.get("THERMAL_GUARD_SOFT_LOAD"), 30.0), lockdown)}, lockdown


def main(argv: list[str]) -> int:
    dry = "--dry-run" in argv
    g = _guard()
    try:
        cfg = g._cfg()
    except OSError:                          # unreadable env: defaults, and the push fails soft
        cfg = {}
    bars, lockdown = current_bars(g, cfg)
    try:
        baseline = json.loads(STATE.read_text())
    except (OSError, ValueError):
        baseline = {}
    prio, text, triggers = review(time.time(), read_history(), read_events(g.GUARD_EVENTS), baseline, lockdown, bars)
    print(text, end="")
    if dry:
        return 0
    try:
        OUT.parent.mkdir(parents=True, exist_ok=True)
        tmp = OUT.with_name(OUT.name + ".new")
        tmp.write_text(text)
        tmp.replace(OUT)
    except OSError as e:
        print(f"load-baseline-review: summary file not written: {e}", file=sys.stderr)
    g.ntfy_alert(cfg, text, "Load baseline weekly review" + (" -- check" if triggers else ""), priority=prio)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
