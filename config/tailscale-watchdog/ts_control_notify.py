#!/usr/bin/env python3
"""ts_control_notify.py -- 2026-12-04: the operator-side half of the Tailscale control watchdog. Runs as the operator
account (OnFailure= of ctdc-ts-control-watchdog.service, which exits 3 when it has something to say), because the push
credentials live in files that account reads and root's watchdog does not read.

Reads the watchdog's state and sends each queued message (a restart, a hold, a login needed, back online) as one
ops-health push. The messages carry times and an interface name only: no address, key or peer. The token is read from the env file inside
this process and sent in a header, never on a command line; nothing else is read or sent.
"""
from __future__ import annotations

import json
import os
import sys
import urllib.request
from pathlib import Path

STATE = Path(os.environ.get("TS_WATCHDOG_STATE", "/var/lib/ctdc-ts-watchdog/state.json"))
ENV = "/etc/corporatetraveldc/dispatch.env"
SECRETS = "/etc/corporatetraveldc/dispatch-secrets.env"


def env_value(path: str, key: str) -> str:
    """podman --env-file semantics: everything after the first '='; never sourced."""
    try:
        for line in open(path, encoding="utf-8"):
            if line.startswith(f"{key}="):
                return line.split("=", 1)[1].rstrip("\n")
    except OSError:
        pass
    return ""


def main() -> int:
    try:
        st = json.loads(STATE.read_text())
    except (OSError, ValueError):
        print("ts-control-notify: no state; nothing sent")
        return 0
    msgs = [m for m in st.get("_notify", []) if isinstance(m, dict) and m.get("text")]
    if not msgs:
        return 0
    base = env_value(ENV, "NTFY_BASE_URL") or "http://127.0.0.1:2586"
    topic = env_value(ENV, "NTFY_OPS_TOPIC") or "ops-health"
    token = env_value(SECRETS, "NTFY_TOKEN").split(":", 1)[0]
    for m in msgs:
        req = urllib.request.Request(f"{base.rstrip('/')}/{topic}", data=m["text"].encode(), method="POST",
                                     headers={"Title": m.get("title", "Tailscale control"),
                                              "Priority": str(m.get("priority", 4)), "Tags": "satellite"})
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        try:
            urllib.request.urlopen(req, timeout=10).read()
            print(f"ts-control-notify: pushed ({m.get('kind')})")
        except Exception as e:                                  # noqa: BLE001
            print(f"ts-control-notify: push ({m.get('kind')}) failed ({type(e).__name__})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
