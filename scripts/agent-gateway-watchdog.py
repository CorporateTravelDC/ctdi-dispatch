#!/usr/bin/env python3
"""scripts/agent-gateway-watchdog.py -- keep the cloud agents' connector path up, except in a security lockdown.

Operator 2026-12-04. After the 19:19Z reboot the vault connector answered 502 for this session's whole start-up: the
gateway was not serving yet when the client first connected, and nothing told anyone. Restart=always on each unit
only fires when a process exits; it never catches a layer that is running but not answering, or one that was
stopped. This is the outside check, the same pattern as runner-health-watchdog.sh.

The path a connector call takes, checked in order (the first layer that fails is the one acted on):
  gateway   the web service on 127.0.0.1:8000           -> restart corporatetraveldc-web.service (user unit)
  nginx     the reverse proxy on 127.0.0.1:80           -> ALERT ONLY: it is a system unit, restarting it needs root
  tunnel    the public hostname through Cloudflare      -> restart cloudflared.service (user unit)
Each probe asks for the gateway's OAuth metadata document, which answers 200 whenever the gateway is serving.

It restarts a layer only when all of these hold:
  - that layer has failed for 3 minutes across at least 2 readings;
  - no security lockdown: none of the lockdown markers (lockdown.sh, its persistent marker, the device-access
    lockdown) exists, and the gateway is not FROZEN by the operator's kill-all (a frozen gateway answers 503
    "frozen by the operator"; that is a security state, never a fault to repair);
  - the load guard is not shedding the stack (tier 2): the restart waits until the restore is done;
  - it hasn't restarted that layer in the last 30 minutes (a repeat is reported and held, never looped).
A lockdown or a freeze is reported once ("standing down"), then left alone until it ends. Every restart, hold,
stand-down and recovery sends one ops-health push. Nothing here reads or sends a token.

Runs as the operator account from a user timer (3 min after boot, then every 2 min).
  agent-gateway-watchdog.py [--status] [--dry-run] [--state FILE]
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

HOST = os.environ.get("GATEWAY_HOST", "agents.example.com")
PROBE = "/.well-known/oauth-authorization-server"
FROZEN_PROBE = "/oauth/token"
STATE = Path(os.environ.get("GATEWAY_WATCH_STATE", "/var/lib/corporatetraveldc/agent-gateway-watch/state.json"))
GUARD_STATE = Path("/var/lib/corporatetraveldc/thermal_ingest_guard_state.json")
LOCKDOWN_MARKERS = ("/run/corporatetraveldc-lockdown-active", "/var/lib/ctdc-lockdown/lockdown-active",
                    "/var/lib/corporatetraveldc/device-access/lockdown.json")   # same list as scripts/backup/sync_gate.py
FAIL_MIN_S = int(os.environ.get("GATEWAY_WATCH_FAIL_MIN_S", "180"))
RESTART_GAP_S = int(os.environ.get("GATEWAY_WATCH_RESTART_GAP_S", "1800"))
ENV_FILE, SECRETS_FILE = "/etc/corporatetraveldc/dispatch.env", "/etc/corporatetraveldc/dispatch-secrets.env"

LAYERS = (  # name, url, send Host header, unit to restart (None = alert only)
    ("gateway", f"http://127.0.0.1:8000{PROBE}", True, "corporatetraveldc-web.service"),
    ("nginx", f"http://127.0.0.1:80{PROBE}", True, None),
    ("tunnel", f"https://{HOST}{PROBE}", False, "cloudflared.service"),
)


def hhmm(t: float) -> str:
    return time.strftime("%H:%MZ", time.gmtime(t))


def fetch(url: str, host_header: bool, method: str = "GET") -> tuple[int | None, str]:
    req = urllib.request.Request(url, method=method, data=b"" if method == "POST" else None)
    # Cloudflare refuses Python's default client signature (error 1010, 2026-12-04), so name ourselves
    req.add_header("User-Agent", "ctdc-agent-gateway-watchdog/1")
    if host_header:
        req.add_header("Host", HOST)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, r.read(400).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read(400).decode("utf-8", "replace")
    except Exception:                                           # noqa: BLE001 -- refused, timeout, DNS, TLS: down
        return None, ""


def readings() -> dict:
    """{"gateway": ok?, "nginx": ok?, "tunnel": ok?} plus whether the gateway is frozen."""
    out = {name: fetch(url, hh)[0] == 200 for name, url, hh, _ in LAYERS}
    code, body = fetch(f"http://127.0.0.1:8000{FROZEN_PROBE}", True, "POST")
    out["frozen"] = code == 503 and "frozen" in body
    return out


def guards() -> dict:
    present = [m for m in LOCKDOWN_MARKERS if os.path.exists(m)]
    try:
        tier = int(json.loads(GUARD_STATE.read_text()).get("tier", 0))
    except (OSError, ValueError, TypeError):
        tier = 0                                                # fail open: an unreadable guard file never blocks
    return {"lockdown": present, "load_tier": tier}


def decide(state: dict, r: dict, g: dict, now: float) -> tuple[dict, str | None, list[dict]]:
    """Pure decision: (new state, layer to restart or None, messages)."""
    st, msgs = dict(state), []
    lock = g["lockdown"] or r.get("frozen")
    if lock:
        why = "the gateway is frozen by the operator" if r.get("frozen") else "security lockdown (" + ", ".join(g["lockdown"]) + ")"
        if not st.get("standing_down"):
            msgs.append({"kind": "stand-down", "priority": 3, "title": "Agent gateway watchdog standing down",
                         "text": f"{why} at {hhmm(now)}. The watchdog will not restart anything until it ends."})
        st.update(standing_down=True, failing={})
        return st, None, msgs
    if st.pop("standing_down", None):
        msgs.append({"kind": "resumed", "priority": 3, "title": "Agent gateway watchdog resumed",
                     "text": f"The lockdown or freeze has ended ({hhmm(now)}); the watchdog is checking again."})
    failing = dict(st.get("failing") or {})
    bad = next((name for name, *_ in LAYERS if not r.get(name)), None)
    for name, *_ in LAYERS:
        if name != bad:
            if failing.pop(name, None) and st.get("restarted", {}).get(name):
                msgs.append({"kind": "recovered", "priority": 3, "title": f"Agent connector path back ({name})",
                             "text": f"The {name} layer answers again at {hhmm(now)}, after the watchdog's restart."})
                st.setdefault("restarted", {}).pop(name, None)
    if bad is None:
        st["failing"] = failing
        return st, None, msgs
    f = failing.get(bad) or {"since": now, "readings": 0}
    f["readings"] += 1
    failing[bad] = f
    st["failing"] = failing
    gone = now - f["since"]
    if gone < FAIL_MIN_S or f["readings"] < 2:
        return st, None, msgs
    unit = dict((n, u) for n, _, _, u in LAYERS)[bad]
    if unit is None:
        if not f.get("reported"):
            msgs.append({"kind": "needs-root", "priority": 4, "title": "Agent connector path down at nginx",
                         "text": f"The gateway answers but nginx in front of it doesn't, for {int(gone // 60)} min ({hhmm(now)}). "
                                 "nginx is a system service, so this watchdog can't restart it: sudo systemctl restart nginx"})
            f["reported"] = True
        return st, None, msgs
    if bad == "gateway" and g["load_tier"] >= 2:
        if not f.get("reported"):
            msgs.append({"kind": "deferred", "priority": 4, "title": "Agent gateway down; restart deferred",
                         "text": f"The gateway hasn't answered for {int(gone // 60)} min, but the load guard is shedding the "
                                 "stack. The restart waits until the guard has brought the stack back."})
            f["reported"] = True
        return st, None, msgs
    last = float(st.get("last_restart", {}).get(bad, 0))
    if now - last < RESTART_GAP_S:
        if not f.get("held"):
            msgs.append({"kind": "held", "priority": 5, "title": f"Agent connector still down after a restart ({bad})",
                         "text": f"The {bad} layer is down again although the watchdog restarted it at {hhmm(last)}. "
                                 f"No second restart before {hhmm(last + RESTART_GAP_S)}: please look."})
            f["held"] = True
        return st, None, msgs
    msgs.append({"kind": "restart", "priority": 4, "title": f"Agent connector path down: restarted {bad}",
                 "text": f"The {bad} layer hadn't answered for {int(gone // 60)} min, so cloud agents couldn't reach the "
                         f"vault or the board. Restarted {unit} at {hhmm(now)}."})
    st.setdefault("last_restart", {})[bad] = now
    st.setdefault("restarted", {})[bad] = True
    failing.pop(bad, None)
    return st, bad, msgs


def env_value(path: str, key: str) -> str:
    try:
        for line in open(path, encoding="utf-8"):
            if line.startswith(f"{key}="):
                return line.split("=", 1)[1].rstrip("\n")
    except OSError:
        pass
    return ""


def push(msgs: list[dict]) -> None:
    base = env_value(ENV_FILE, "NTFY_BASE_URL") or "http://127.0.0.1:2586"
    topic = env_value(ENV_FILE, "NTFY_OPS_TOPIC") or "ops-health"
    token = env_value(SECRETS_FILE, "NTFY_TOKEN").split(":", 1)[0]
    for m in msgs:
        req = urllib.request.Request(f"{base.rstrip('/')}/{topic}", data=m["text"].encode(), method="POST",
                                     headers={"Title": m["title"], "Priority": str(m["priority"]), "Tags": "satellite"})
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        try:
            urllib.request.urlopen(req, timeout=10).read()
        except Exception as e:                                  # noqa: BLE001
            print(f"agent-gateway-watchdog: push ({m['kind']}) failed ({type(e).__name__})")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--status", action="store_true", help="print the readings and guards; change nothing")
    ap.add_argument("--dry-run", action="store_true", help="decide and print; restart, push and write nothing")
    ap.add_argument("--state", type=Path, default=STATE)
    a = ap.parse_args(argv)
    r, g = readings(), guards()
    if a.status:
        print(json.dumps({"readings": r, "guards": g}, indent=1))
        return 0
    try:
        state = json.loads(a.state.read_text())
    except (OSError, ValueError):
        state = {}
    st, layer, msgs = decide(state, r, g, time.time())
    print("agent-gateway-watchdog:", " ".join(f"{k}={'ok' if v else 'DOWN'}" for k, v in r.items() if k != "frozen"),
          f"frozen={r['frozen']} lockdown={bool(g['lockdown'])} tier={g['load_tier']} action={layer or 'none'}")
    if a.dry_run:
        for m in msgs:
            print(f"  would push: {m['title']}")
        return 0
    if layer:
        unit = dict((n, u) for n, _, _, u in LAYERS)[layer]
        rc = subprocess.run(["systemctl", "--user", "restart", unit], timeout=180).returncode
        print(f"agent-gateway-watchdog: restarted {unit} (rc {rc})")
    if msgs:
        push(msgs)
    a.state.parent.mkdir(parents=True, exist_ok=True)
    tmp = a.state.with_suffix(".tmp")
    tmp.write_text(json.dumps(st))
    os.replace(tmp, a.state)
    return 0


if __name__ == "__main__":
    sys.exit(main())
