#!/usr/bin/env python3
"""captive_notify.py -- 2026-12-01: the operator-side half of the captive-portal check. Runs as the operator account
(OnFailure= of ctdc-captive-check.service, which exits 3 when an uplink has just become captive), because the push
credentials live in files that account reads and the unbound user does not.

Reads the check's state, and for each newly captive uplink sends one ops-health push naming the uplink and the portal
address, so the portal can be completed from a device on the same network. The token is read from the env file inside
this process and sent in a header, never on a command line; nothing else is read or sent.
"""
from __future__ import annotations

import json
import os
import sys
import urllib.request
from pathlib import Path

STATE = Path(os.environ.get("CAPTIVE_STATE", "/var/lib/ctdc-captive/state.json"))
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
        print("captive-notify: no state; nothing sent")
        return 0
    newly = [i for i in st.get("_newly_captive", []) if isinstance(st.get(i), dict)]
    if not newly:
        return 0
    base = env_value(ENV, "NTFY_BASE_URL") or "http://127.0.0.1:2586"
    topic = env_value(ENV, "NTFY_OPS_TOPIC") or "ops-health"
    token = env_value(SECRETS, "NTFY_TOKEN").split(":", 1)[0]
    for iface in newly:
        r = st[iface]
        where = r.get("portal_url") or (f"http://{r['portal_host']}/" if r.get("portal_host") else "http://neverssl.com/")
        msg = (f"Uplink {iface} is behind a captive portal: the box's traffic on it is held by the venue. "
               f"Complete the portal from a device on the same network: {where}")
        req = urllib.request.Request(f"{base.rstrip('/')}/{topic}", data=msg.encode(), method="POST",
                                     headers={"Title": f"captive portal on {iface}", "Priority": "4", "Tags": "warning"})
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        try:
            urllib.request.urlopen(req, timeout=10).read()
            print(f"captive-notify: pushed for {iface}")
        except Exception as e:                                  # noqa: BLE001
            print(f"captive-notify: push for {iface} failed ({type(e).__name__})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
