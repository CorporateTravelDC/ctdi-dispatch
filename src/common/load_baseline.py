"""common/load_baseline.py -- one load bar for every load-aware stopgap (operator 2026-12-07).

"Every load-aware stopgap follows the measured load baseline": the box idles at load1 25-29 since the local model
became resident, so a fixed bar set before that (the model pre-flight gate's 7.00, the council responder's 12, the
sentinels' 24) either waits its full window and proceeds anyway or skips every run. scripts/load-baseline.py samples
load1 every 5 minutes into STATE (24 h of samples, median, p90). This module is the importable half of its
`gate DEFAULT HEADROOM CAP`:

    baseline_bar(default, headroom, cap) = max(default, median_24h + headroom), never above max(cap, default)

It reads STATE at call time, so a new baseline reaches every consumer at that consumer's next execution: no
restart, no cache. It falls back to `default` (the call site's old constant) when the baseline is missing, stale
(older than LOAD_BASELINE_STALE_S, 2 h), thin (fewer than LOAD_BASELINE_MIN_SAMPLES, 12, one hour), corrupt or
unreadable (a container without the /var/lib/corporatetraveldc mount), and it never raises. LOAD_BASELINE_DISABLE=1
pins every consumer to its default.

Rules (docs/LOAD_BUDGET.md "One baseline, every gate"): light background jobs and pre-flight model gates use the
relay rule (headroom 6, cap 34); heavier jobs the bring-up rule (headroom 4, cap 34); a "wait for quiet" check uses
headroom 0 (quiet = at or below the box's normal load). Every cap sits below the LOCKDOWN line (40), which stays
absolute and never reads this module.
"""
from __future__ import annotations

import json
import math
import os
import time

STATE_DEFAULT = "/var/lib/corporatetraveldc/load-baseline.json"

RELAY = (6.0, 34.0)        # light background jobs, pre-flight model gates (scripts/relay-wait-load.sh)
BRINGUP = (4.0, 34.0)      # heavier jobs: unit starts, rollouts, replays (scripts/lib/serial-bringup.sh)
QUIET = (0.0, 34.0)        # "wait for quiet": at or below the measured normal load


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def baseline_bar(default: float, headroom: float, cap: float, *, state: str | os.PathLike | None = None,
                 now: float | None = None) -> float:
    """The load bar to use now. `default` is the call site's old constant and the fallback; never raises."""
    try:
        d = float(default)
    except (TypeError, ValueError):
        return default
    try:
        if (os.environ.get("LOAD_BASELINE_DISABLE") or "").strip().lower() in ("1", "true", "yes", "on"):
            return d
        path = state if state is not None else os.environ.get("LOAD_BASELINE_STATE", STATE_DEFAULT)
        with open(path, encoding="utf-8") as fh:
            st = json.load(fh)
        if not isinstance(st, dict):
            return d
        med, upd = st.get("median_24h"), st.get("updated_at")
        if med is None or upd is None:
            return d
        med, upd = float(med), float(upd)
        if not (math.isfinite(med) and math.isfinite(upd)):
            return d
        if now is None:
            nv = os.environ.get("LOAD_BASELINE_NOW")
            now = float(nv) if nv else time.time()
        if now - upd > _env_float("LOAD_BASELINE_STALE_S", 7200.0):
            return d
        if int(st.get("count", 0)) < int(_env_float("LOAD_BASELINE_MIN_SAMPLES", 12.0)):
            return d
        return round(min(max(float(cap), d), max(d, med + float(headroom))), 1)
    except Exception:                       # a bar must always be computable
        return d


def relay_bar(default: float) -> float:
    return baseline_bar(default, *RELAY)


def bringup_bar(default: float) -> float:
    return baseline_bar(default, *BRINGUP)


def quiet_bar(default: float) -> float:
    return baseline_bar(default, *QUIET)
