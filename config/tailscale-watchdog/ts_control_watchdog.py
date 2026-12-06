#!/usr/bin/env python3
"""ts_control_watchdog.py -- 2026-12-04 (operator): restart tailscaled when it has lost its control connection.

Why (casebook P63): on the 12-04 19:19Z reboot the hotspot (enu1) came up before the home ethernet, and tailscaled
opened its control connection over it. When ethernet took the default route a few seconds later, that connection
went dead and tailscaled never noticed: its map long-poll timed out every 2 minutes from 19:21Z, the control server
marked the box offline, and every remote device lost the exit node. SSH over the tailnet kept working (it rides the
direct peer connection, which needs no control server), so the box looked fine from inside. One restart at 19:26Z
fixed it in 2 seconds.

Each run (timer: 3 min after boot, then every 2 min; also 60 s after any uplink comes up or goes down):
  1. `tailscale status --json`: BackendState and Self.Online.
  2. Online -> clear the episode (and say "back online" if this watchdog had restarted it).
  3. Offline while BackendState is Running -> is the control server reachable from this box (HTTPS to
     controlplane.tailscale.com, answered at all)? No -> the internet is down: that is the failover watchdog's job,
     nothing is restarted. Yes -> once the box has been offline for OFFLINE_MIN_S (180 s) across at least 2
     readings, restart tailscaled. At most one restart per RESTART_GAP_S (30 min); a second episode inside that
     window is reported and held, never looped.
  4. NeedsLogin / NeedsMachineAuth / Stopped -> never restarted (a restart cannot log in, and a re-login gives the
     box a new node key, which holds devices gate-only): reported once per episode.
  5. `tailscale` itself fails -> nothing done (tailscaled not running is systemd's Restart= business).

State: STATE (JSON). Exit 3 when there is something to tell the operator (a restart, a hold, a login needed, back
online after a restart), so the unit's OnFailure= runs ts_control_notify.py as the operator account, which holds the
push credentials root does not read; 0 otherwise. No address, key or peer name is stored or printed.

  ts_control_watchdog.py [--state FILE] [--dry-run]
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

STATE = Path(os.environ.get("TS_WATCHDOG_STATE", "/var/lib/ctdc-ts-watchdog/state.json"))
CONTROL_URL = os.environ.get("TS_WATCHDOG_CONTROL_URL", "https://controlplane.tailscale.com/key?v=71")
OFFLINE_MIN_S = int(os.environ.get("TS_WATCHDOG_OFFLINE_MIN_S", "180"))
RESTART_GAP_S = int(os.environ.get("TS_WATCHDOG_RESTART_GAP_S", "1800"))
NEEDS_HUMAN = {"NeedsLogin", "NeedsMachineAuth", "Stopped"}


def hhmm(t: float) -> str:
    return time.strftime("%H:%MZ", time.gmtime(t))


def reading() -> dict:
    """What tailscaled says about itself: {"ok": bool, "backend": str, "online": bool}."""
    try:
        p = subprocess.run(["tailscale", "status", "--json"], capture_output=True, text=True, timeout=20)
        s = json.loads(p.stdout)
        return {"ok": True, "backend": str(s.get("BackendState", "")), "online": bool((s.get("Self") or {}).get("Online"))}
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return {"ok": False, "backend": "", "online": False}


def control_reachable() -> bool:
    """Does the control server answer HTTPS from this box at all? Any HTTP status counts as an answer."""
    try:
        urllib.request.urlopen(urllib.request.Request(CONTROL_URL, method="GET"), timeout=10).read(64)
        return True
    except urllib.error.HTTPError:
        return True
    except Exception:                                           # noqa: BLE001 -- DNS, TLS, timeout, refused: no
        return False


def uplink() -> str:
    """The interface the default route uses right now (a name only, for the message)."""
    try:
        out = subprocess.run(["ip", "route", "get", "1.1.1.1"], capture_output=True, text=True, timeout=5).stdout
        parts = out.split()
        return parts[parts.index("dev") + 1] if "dev" in parts else "?"
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return "?"


def decide(state: dict, r: dict, now: float, reachable) -> tuple[dict, str, list[dict]]:
    """Pure decision: (new state, action, messages). action is "none", "restart" or "hold".
    `reachable` is called only when it matters (offline while Running)."""
    st = dict(state)
    msgs: list[dict] = []
    if not r["ok"]:
        st["last"] = {"t": now, "what": "status unavailable"}
        return st, "none", msgs
    if r["backend"] in NEEDS_HUMAN:
        if st.get("needs_human") != r["backend"]:
            msgs.append({"kind": "login", "priority": 4,
                         "title": "Tailscale needs a login on the box",
                         "text": f"tailscaled reports {r['backend']} ({hhmm(now)}). The watchdog never restarts or logs in "
                                 "for this: log in by hand. A new login gives the box a new node key, which holds "
                                 "devices gate-only until their pass is signed (bash /srv/ctdc-ea/rpass)."})
        st.update(needs_human=r["backend"], offline_since=None, readings=0)
        st["last"] = {"t": now, "what": r["backend"]}
        return st, "none", msgs
    st.pop("needs_human", None)
    if r["online"]:
        if st.get("restarted_episode"):
            msgs.append({"kind": "recovered", "priority": 3,
                         "title": "Tailscale control back online",
                         "text": f"The box shows online again at {hhmm(now)}, after the watchdog's restart at "
                                 f"{hhmm(st.get('last_restart', now))}. Remote devices can use the exit node."})
        st.update(offline_since=None, readings=0, restarted_episode=False, held_reported=False)
        st["last"] = {"t": now, "what": "online"}
        return st, "none", msgs
    if not reachable():
        st["last"] = {"t": now, "what": "offline; control server unreachable (internet down?): not restarted"}
        st.update(offline_since=None, readings=0)
        return st, "none", msgs
    if not st.get("offline_since"):
        st["offline_since"], st["readings"] = now, 0
    st["readings"] = int(st.get("readings", 0)) + 1
    gone = now - st["offline_since"]
    st["last"] = {"t": now, "what": f"offline {int(gone)}s with the control server reachable"}
    if gone < OFFLINE_MIN_S or st["readings"] < 2:
        return st, "none", msgs
    last = float(st.get("last_restart") or 0)
    if now - last < RESTART_GAP_S:
        if not st.get("held_reported"):
            msgs.append({"kind": "held", "priority": 5,
                         "title": "Tailscale control still lost after a restart",
                         "text": f"The box has shown offline for {int(gone // 60)} min with the control server "
                                 f"reachable, and the watchdog already restarted tailscaled at {hhmm(last)}. It will not "
                                 f"restart again before {hhmm(last + RESTART_GAP_S)}. Look: sudo journalctl -u "
                                 "tailscaled -b | grep -iE 'control|map|login'"})
            st["held_reported"] = True
        return st, "hold", msgs
    msgs.append({"kind": "restart", "priority": 4,
                 "title": "Tailscale control connection lost: restarted",
                 "text": f"The box showed offline to Tailscale for {int(gone // 60)} min while the internet was up "
                         f"(default route {{uplink}}), so remote devices could not use the exit node. Restarted "
                         f"tailscaled at {hhmm(now)}; SSH sessions over the tailnet drop for a few seconds."})
    st.update(last_restart=now, restarted_episode=True, held_reported=False, offline_since=None, readings=0,
              restarts=int(st.get("restarts", 0)) + 1)
    return st, "restart", msgs


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--state", type=Path, default=STATE)
    ap.add_argument("--dry-run", action="store_true", help="decide and print; restart nothing, write nothing")
    a = ap.parse_args(argv)
    try:
        state = json.loads(a.state.read_text())
    except (OSError, ValueError):
        state = {}
    now = time.time()
    st, action, msgs = decide({k: v for k, v in state.items() if k != "_notify"}, reading(), now, control_reachable)
    up = uplink()
    for m in msgs:
        m["text"] = m["text"].replace("{uplink}", up)
    if action == "restart" and not a.dry_run:
        rc = subprocess.run(["systemctl", "restart", "tailscaled.service"], timeout=90).returncode
        st["last"] = {"t": now, "what": f"restarted tailscaled (rc {rc})"}
    print(f"ts-control-watchdog: {st.get('last', {}).get('what', '?')}; action {action}"
          + (f"; tell: {', '.join(m['kind'] for m in msgs)}" if msgs else ""))
    if a.dry_run:
        return 0
    st["_notify"] = msgs
    a.state.parent.mkdir(parents=True, exist_ok=True)
    tmp = a.state.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, indent=1))
    os.replace(tmp, a.state)
    return 3 if msgs else 0


if __name__ == "__main__":
    sys.exit(main())
