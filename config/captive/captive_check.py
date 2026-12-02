#!/usr/bin/env python3
"""captive_check.py -- 2026-12-01 (operator): is an uplink of this box behind a captive portal? Trigger and test page:
http://neverssl.com/ (plain HTTP, never redirects on an open network, so a portal can always intercept it).

For every uplink with a default route (tailscale0 and loopback skipped):
  1. resolve neverssl.com through THAT network's own DNS server (from NetworkManager), sent from that uplink's
     address. neverssl.com is the only name this check ever asks a venue's DNS. It runs as the unbound user, the one
     the DNS lock (config/dns-lock) lets send DNS off the box, so the lock needs no exception;
  2. fetch http://neverssl.com/ over that uplink, pinned to the address from step 1, without following redirects;
  3. classify: open (the NeverSSL page), captive (a redirect, or a different page: the portal), or no-answer.
State goes to STATE (one JSON object per uplink: state, since, portal host and URL); nothing else is stored.
Exit 3 when an uplink has just become captive, so the unit's OnFailure= runs the operator-side notifier
(captive_notify.py, which holds the push credentials this user does not); 0 otherwise.

  captive_check.py [--state FILE]      run the check
"""
from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

HOST = "neverssl.com"
MARKER = "NeverSSL"
STATE = Path(os.environ.get("CAPTIVE_STATE", "/var/lib/ctdc-captive/state.json"))
SKIP = re.compile(r"^(lo|tailscale\d*|podman\d*|veth.*|cni.*|docker\d*|virbr\d*)$")


def run(cmd: list[str], timeout: int = 12) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""


def uplinks() -> list[str]:
    out = run(["ip", "-4", "route", "show", "default"])
    seen = []
    for line in out.splitlines():
        m = re.search(r"\bdev (\S+)", line)
        if m and not SKIP.match(m.group(1)) and m.group(1) not in seen:
            seen.append(m.group(1))
    return seen


def iface_addr(iface: str) -> str | None:
    m = re.search(r"inet (\d+\.\d+\.\d+\.\d+)/", run(["ip", "-4", "-o", "addr", "show", "dev", iface]))
    return m.group(1) if m else None


def iface_dns(iface: str) -> list[str]:
    out = run(["nmcli", "-g", "IP4.DNS", "device", "show", iface])
    dns = []
    for part in re.split(r"[|\s]+", out.strip()):
        try:
            if ipaddress.ip_address(part).version == 4:
                dns.append(part)
        except ValueError:
            pass
    return dns


def resolve(server: str, src: str) -> str | None:
    out = run(["dig", "+short", "+tries=1", "+time=3", "-b", src, f"@{server}", HOST, "A"])
    for line in out.splitlines():
        try:
            ipaddress.ip_address(line.strip())
            return line.strip()
        except ValueError:
            continue
    return None


def classify(status: int | None, location: str, body: str) -> tuple[str, str, str]:
    """(state, portal_host, portal_url) from one HTTP answer to http://neverssl.com/ (redirects not followed)."""
    if status is None:
        return "no-answer", "", ""
    if 300 <= status < 400 and location:
        host = (urlsplit(location).hostname or "").lower()
        if host in (HOST, f"www.{HOST}") or host.endswith(f".{HOST}"):
            return "open", "", ""                       # neverssl's own http->http hop
        return "captive", host, location
    if status == 200 and MARKER in body:
        return "open", "", ""
    m = re.search(r"""(?:http-equiv=["']?refresh["']?[^>]*url=|location(?:\.href)?\s*=\s*["'])\s*([^"'>\s]+)""", body, re.I)
    url = m.group(1) if m else ""
    return "captive", (urlsplit(url).hostname or "").lower() if url else "", url


def fetch(iface: str, ip: str) -> tuple[int | None, str, str]:
    out = run(["curl", "-sS", "--max-time", "8", "--interface", iface, "--resolve", f"{HOST}:80:{ip}", "-o", "-",
               "-w", "\n__CTDC__%{http_code} %{redirect_url}", f"http://{HOST}/"], timeout=15)
    if "__CTDC__" not in out:
        return None, "", ""
    body, _, tail = out.rpartition("\n__CTDC__")
    code, _, loc = tail.partition(" ")
    try:
        return int(code) or None, loc.strip(), body[:20000]
    except ValueError:
        return None, "", ""


def check_one(iface: str) -> dict:
    src = iface_addr(iface)
    servers = iface_dns(iface)
    if not src or not servers:
        return {"state": "no-answer", "why": "no address or no DNS server on this uplink"}
    ip = next((a for a in (resolve(s, src) for s in servers) if a), None)
    if not ip:
        return {"state": "no-answer", "why": f"{HOST} did not resolve through this network's DNS"}
    state, host, url = classify(*fetch(iface, ip))
    return {"state": state, "portal_host": host, "portal_url": url[:500]}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--state", type=Path, default=STATE)
    a = ap.parse_args(argv)
    try:
        prev = json.loads(a.state.read_text())
    except (OSError, ValueError):
        prev = {}
    now = int(time.time())
    cur, newly = {}, []
    for iface in uplinks():
        r = check_one(iface)
        p = prev.get(iface, {})
        r["since"] = p.get("since", now) if p.get("state") == r["state"] else now
        r["checked"] = now
        if r["state"] == "captive" and p.get("state") != "captive":
            newly.append(iface)
        cur[iface] = r
        print(f"captive-check: {iface}: {r['state']}" + (f" (portal {r['portal_host'] or 'page'})" if r["state"] == "captive" else ""))
    a.state.parent.mkdir(parents=True, exist_ok=True)
    tmp = a.state.with_suffix(".tmp")
    tmp.write_text(json.dumps({**cur, "_newly_captive": newly}, indent=1))
    os.chmod(tmp, 0o644)
    tmp.replace(a.state)
    return 3 if newly else 0


if __name__ == "__main__":
    sys.exit(main())
