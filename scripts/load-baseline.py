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


def sample() -> int:
    t = now()
    load1 = float(LOADAVG.read_text().split()[0])
    st = load_state()
    samples = [s for s in st.get("samples", []) if t - s[0] <= WINDOW_S]
    samples.append([round(t), load1])
    st = {"samples": samples, "updated_at": round(t), "count": len(samples), **summarize(samples)}
    STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_suffix(".json.new")
    tmp.write_text(json.dumps(st) + "\n")
    tmp.replace(STATE)
    print(f"load-baseline: load1 {load1:.2f}; median_24h {st['median_24h']} p90_24h {st['p90_24h']} ({len(samples)} samples)")
    return 0


def gate(default: float, headroom: float, cap: float) -> float:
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
