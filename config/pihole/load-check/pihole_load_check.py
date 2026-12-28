#!/usr/bin/env python3
"""config/pihole/load-check/pihole_load_check.py -- 2026-12-28 (operator: re-baseline the load cutoff for the Pi-hole
load alert).

Why: Pi-hole's own load check (misc.check.load) has no threshold. It warns when the 15-minute load is above the CPU
count (4 here), and this box's normal load is about 22-27 with the local model resident, so its warning never clears
and means nothing. The relay turns that check off and installs this one, which follows the measured load baseline
like every other load gate on the box (docs/LOAD_BUDGET.md):

  bar = max(DEFAULT_BAR, 24 h median + HEADROOM), never above CAP (default 32, 10, 38; the lockdown line 40 stays
  absolute and belongs to the thermal guard). Baseline missing, stale (> 2 h) or thin (< 12 samples) -> DEFAULT_BAR.

  run      (timer, every 5 min) read load15; over the bar for OVER_N runs in a row -> one push; back under
           (bar - CLEAR_MARGIN) for CLEAR_N runs in a row -> one "back to normal" push. One push per episode.
  status   print the bar, the baseline it came from, load15 and the episode state. Changes nothing.

Config: KEY=VALUE lines in /etc/pihole-load-check/load-check.conf, read and validated, never sourced. ASCII only.
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

CONF = Path(os.environ.get("PIHOLE_LOAD_CHECK_CONF", "/etc/pihole-load-check/load-check.conf"))
DEFAULTS = {"DEFAULT_BAR": "32", "HEADROOM": "10", "CAP": "38", "OVER_N": "3", "CLEAR_N": "3", "CLEAR_MARGIN": "2",
            "STATE": "/var/lib/pihole-load-check/state.json", "NTFY_URL": "", "NTFY_TOPIC": "", "NTFY_TOKEN_FILE": ""}
NUM = ("DEFAULT_BAR", "HEADROOM", "CAP", "CLEAR_MARGIN")
INT = ("OVER_N", "CLEAR_N")
LOCKDOWN = 40.0


class ConfError(ValueError):
    pass


def read_conf(path: Path = CONF) -> dict:
    c = dict(DEFAULTS)
    if path.exists():
        for n, line in enumerate(path.read_text().splitlines(), 1):
            line = line.split("#", 1)[0].strip()
            if not line:
                continue
            k, sep, v = line.partition("=")
            k, v = k.strip(), v.strip()
            if not sep or k not in DEFAULTS:
                raise ConfError(f"{path} line {n}: unknown key or not KEY=VALUE")
            c[k] = v
    for k in NUM:
        try:
            c[k] = float(c[k])
        except ValueError:
            raise ConfError(f"{k}: a number") from None
    for k in INT:
        try:
            c[k] = int(c[k])
        except ValueError:
            raise ConfError(f"{k}: a whole number") from None
        if c[k] < 1:
            raise ConfError(f"{k}: 1 or more")
    if not (0 < c["DEFAULT_BAR"] <= c["CAP"] < LOCKDOWN):
        raise ConfError("need 0 < DEFAULT_BAR <= CAP < 40 (the lockdown line)")
    return c


# The same rule as scripts/load-baseline.py gate and config/dns-latency/dns_latency_guard.py baseline_bar, inlined
# because this engine is installed on its own under /usr/local/libexec. Never raises.
def baseline_bar(default: float, headroom: float, cap: float, now: float | None = None) -> tuple[float, str]:
    try:
        if (os.environ.get("LOAD_BASELINE_DISABLE") or "").strip().lower() in ("1", "true", "yes", "on"):
            return default, "fixed (LOAD_BASELINE_DISABLE)"
        st = json.loads(Path(os.environ.get("LOAD_BASELINE_STATE",
                                            "/var/lib/corporatetraveldc/load-baseline.json")).read_text())
        med, upd = st.get("median_24h"), st.get("updated_at")
        t = time.time() if now is None else now
        if med is None or upd is None or t - float(upd) > 7200 or int(st.get("count", 0)) < 12:
            return default, "fixed (baseline missing, stale or thin)"
        bar = round(min(max(float(cap), float(default)), max(float(default), float(med) + headroom)), 1)
        return bar, f"baseline median {float(med):.1f} + {headroom:g}"
    except Exception:
        return default, "fixed (baseline unreadable)"


def load15() -> float:
    return float(Path(os.environ.get("LOAD_BASELINE_LOADAVG", "/proc/loadavg")).read_text().split()[2])


def step(st: dict, load: float, bar: float, c: dict) -> tuple[dict, str | None]:
    """Pure: the new state and the push to send (None, "over" or "clear")."""
    st = {"alerting": bool(st.get("alerting")), "over": int(st.get("over", 0)), "under": int(st.get("under", 0))}
    if load > bar:
        st["over"], st["under"] = st["over"] + 1, 0
    elif load < bar - c["CLEAR_MARGIN"]:
        st["over"], st["under"] = 0, st["under"] + 1
    else:
        st["over"], st["under"] = 0, 0
    if not st["alerting"] and st["over"] >= c["OVER_N"]:
        st["alerting"] = True
        return st, "over"
    if st["alerting"] and st["under"] >= c["CLEAR_N"]:
        st["alerting"] = False
        return st, "clear"
    return st, None


def push(c: dict, title: str, msg: str, prio: str) -> bool:
    if not (c["NTFY_URL"] and c["NTFY_TOPIC"]):
        return False
    import urllib.request
    h = {"Title": title, "Priority": prio}
    if c["NTFY_TOKEN_FILE"]:
        try:
            h["Authorization"] = "Bearer " + Path(c["NTFY_TOKEN_FILE"]).read_text().strip()
        except OSError:
            pass
    try:
        urllib.request.urlopen(urllib.request.Request(f"{c['NTFY_URL'].rstrip('/')}/{c['NTFY_TOPIC']}",
                                                      data=msg.encode()[:1000], headers=h), timeout=10)
        return True
    except Exception:
        return False


def main(argv: list[str]) -> int:
    cmd = argv[1] if len(argv) > 1 else "status"
    try:
        c = read_conf()
    except ConfError as e:
        print(f"pihole-load-check: {e}", file=sys.stderr)
        return 2
    bar, why = baseline_bar(c["DEFAULT_BAR"], c["HEADROOM"], c["CAP"])
    load = load15()
    sp = Path(c["STATE"])
    try:
        st = json.loads(sp.read_text())
    except (OSError, ValueError):
        st = {}
    if cmd == "status":
        print(f"pihole-load-check: load15 {load:.2f}, bar {bar:.1f} ({why}), alerting {bool(st.get('alerting'))}, "
              f"over {st.get('over', 0)}/{c['OVER_N']}, under {st.get('under', 0)}/{c['CLEAR_N']}")
        return 0
    if cmd != "run":
        print("usage: pihole_load_check.py run | status", file=sys.stderr)
        return 2
    st, ev = step(st, load, bar, c)
    sent = None
    if ev == "over":
        sent = push(c, "Box load above its normal bar",
                    f"15-min load {load:.1f} is above the bar {bar:.1f} ({why}) for {c['OVER_N']} checks "
                    f"(5 min apart). Lockdown stays at 40.", "4")
    elif ev == "clear":
        sent = push(c, "Box load back to normal", f"15-min load {load:.1f}, bar {bar:.1f} ({why}).", "2")
    st.update(load15=load, bar=bar, why=why, at=int(time.time()))
    sp.parent.mkdir(parents=True, exist_ok=True)
    tmp = sp.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, sort_keys=True) + "\n")
    os.replace(tmp, sp)
    print(f"pihole-load-check: load15 {load:.2f}, bar {bar:.1f} ({why})" +
          (f"; {ev} push {'sent' if sent else 'not sent (no ntfy config or send failed)'}" if ev else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
