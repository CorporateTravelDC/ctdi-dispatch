#!/usr/bin/env python3
"""scripts/load-baseline.py -- the box's measured normal load, and the load gates that follow it (2026-12-06, operator:
"a measured load budget, not October's guesses").

Why: every load gate was sized in October (relay 24, serial bring-up 18, guard resume 20). With the local model
resident, this box idles at load1 25-29, so on a normal day those gates either held forever or timed out and went
ahead anyway; on 2026-12-06 a lockdown's shed units stayed down because load never fell below 20.

  load-baseline.py sample                 (timer, every 5 min) append load1 to STATE, keep 24 h, write median/p90
  load-baseline.py gate DEFAULT HEADROOM CAP
        print the gate to use: max(DEFAULT, median_24h + HEADROOM), never above CAP. Falls back to DEFAULT when the
        baseline is missing, older than STALE_S (2 h) or thinner than MIN_SAMPLES (12, one hour). Never fails: on any
        error it prints DEFAULT, so a gate can always be computed.
  load-baseline.py status                 print the state

2026-12-07 (weekly review): when a sample lands on a new UTC day, the finished day's summary (median, p90, p99, max,
sample count) is appended to HISTORY (one JSON object per line, the newest 180 days kept, rewritten atomically).
scripts/load-baseline-review.py reads it weekly.

The lockdown line (40) stays absolute; every cap here sits below it. ASCII output only.
"""
from __future__ import annotations

import json
import os
import statistics
import sys
import time
from pathlib import Path

STATE = Path(os.environ.get("LOAD_BASELINE_STATE", "/var/lib/corporatetraveldc/load-baseline.json"))
LOADAVG = Path(os.environ.get("LOAD_BASELINE_LOADAVG", "/proc/loadavg"))
HISTORY = Path(os.environ.get("LOAD_BASELINE_HISTORY", "/var/lib/corporatetraveldc/load-baseline-history.jsonl"))
HISTORY_DAYS = 180
WINDOW_S = 24 * 3600
STALE_S = int(os.environ.get("LOAD_BASELINE_STALE_S", 7200))
MIN_SAMPLES = int(os.environ.get("LOAD_BASELINE_MIN_SAMPLES", 12))


def now() -> float:
    v = os.environ.get("LOAD_BASELINE_NOW")
    return float(v) if v else time.time()


def load_state() -> dict:
    try:
        return json.loads(STATE.read_text())
    except (OSError, ValueError):
        return {}


def summarize(samples: list) -> dict:
    vals = sorted(v for _, v in samples)
    if not vals:
        return {"median_24h": None, "p90_24h": None}
    p90 = vals[min(len(vals) - 1, int(round(0.9 * (len(vals) - 1))))]
    return {"median_24h": round(statistics.median(vals), 2), "p90_24h": round(p90, 2)}


def utc_day(t: float) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(t))


def day_summary(samples: list, day: str) -> dict | None:
    vals = sorted(v for ts, v in samples if utc_day(ts) == day)
    if not vals:
        return None
    pick = lambda q: vals[min(len(vals) - 1, int(round(q * (len(vals) - 1))))]
    return {"day": day, "median": round(statistics.median(vals), 2), "p90": round(pick(0.9), 2),
            "p99": round(pick(0.99), 2), "max": round(vals[-1], 2), "count": len(vals)}


def append_history(row: dict) -> None:
    """Add one day (replacing a row for the same day), keep the newest HISTORY_DAYS days, write atomically."""
    rows = {}
    try:
        for line in HISTORY.read_text().splitlines():
            try:
                r = json.loads(line)
                rows[str(r["day"])] = r
            except (ValueError, KeyError, TypeError):
                continue
    except OSError:
        pass
    rows[row["day"]] = row
    keep = sorted(rows)[-HISTORY_DAYS:]
    HISTORY.parent.mkdir(parents=True, exist_ok=True)
    tmp = HISTORY.with_name(HISTORY.name + ".new")
    tmp.write_text("".join(json.dumps(rows[d], sort_keys=True) + "\n" for d in keep))
    tmp.replace(HISTORY)


def sample() -> int:
    t = now()
    load1 = float(LOADAVG.read_text().split()[0])
    st = load_state()
    prev_day, today = st.get("day"), utc_day(t)
    if prev_day and prev_day != today:
        # The finished day, from the samples still held (24 h window) before they are trimmed.
        row = day_summary(st.get("samples", []), prev_day)
        if row:
            try:
                append_history(row)
            except OSError as e:
                print(f"load-baseline: history not written: {e}", file=sys.stderr)
    samples = [s for s in st.get("samples", []) if t - s[0] <= WINDOW_S]
    samples.append([round(t), load1])
    st = {"samples": samples, "updated_at": round(t), "count": len(samples), "day": today, **summarize(samples)}
    STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_suffix(".json.new")
    tmp.write_text(json.dumps(st) + "\n")
    tmp.replace(STATE)
    print(f"load-baseline: load1 {load1:.2f}; median_24h {st['median_24h']} p90_24h {st['p90_24h']} ({len(samples)} samples)")
    return 0


def gate(default: float, headroom: float, cap: float) -> float:
    # 2026-12-07: one rule for shell and Python consumers -- the same function src/common/load_baseline.py gives
    # every Python gate. The inline copy below is only for a tree without src/ (it never ran differently).
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
        from common.load_baseline import baseline_bar
        return baseline_bar(default, headroom, cap, state=STATE, now=now())
    except ImportError:
        pass
    st = load_state()
    med = st.get("median_24h")
    fresh = st.get("updated_at") is not None and now() - float(st["updated_at"]) <= STALE_S
    if med is None or not fresh or int(st.get("count", 0)) < MIN_SAMPLES:
        return default
    return round(min(cap, max(default, float(med) + headroom)), 1)


def main(argv: list[str]) -> int:
    cmd = argv[1] if len(argv) > 1 else "sample"
    if cmd == "sample":
        return sample()
    if cmd == "gate":
        try:
            d, h, c = (float(x) for x in argv[2:5])
        except (ValueError, IndexError):
            print("usage: load-baseline.py gate DEFAULT HEADROOM CAP", file=sys.stderr)
            return 2
        try:
            print(f"{gate(d, h, c):g}")
        except Exception:                    # a gate must always be computable
            print(f"{d:g}")
        return 0
    if cmd == "status":
        st = load_state()
        st.pop("samples", None)
        print(json.dumps(st, indent=2, sort_keys=True))
        return 0
    print("usage: load-baseline.py sample | gate DEFAULT HEADROOM CAP | status", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
