#!/usr/bin/env python3
"""config/pihole/device-labels/device_labels.py -- 2026-12-28 (operator: the dashboard panel "Block rate by device"
names each device as dev-<tag>-<last octet>, never by address or host name, so a screenshot can be shared).

Writes OUT (default /usr/share/nginx/html/ctdc-pihole/device-labels.json): {"labels": {address: label}, "at": epoch}.
  - tag: the DNS leak watch's device tag (dev-<10 hex>, an HMAC under its tag key) of the device's Tailscale machine
    key, else its stable node ID, else its host name -- the same tag as config/uplink-meter/meter.py and the leak
    watch, so one device carries one tag everywhere. Without the key the tag is an unkeyed hash, as there.
  - last octet: the last number of the IPv4 address, or the last group of an IPv6 address.
  - this box's loopback (127.0.0.1, ::1) carries the box's own tag.
nginx serves OUT only to a signed-in Pi-hole session (auth_request to FTL /api/auth). Run by a timer every 15 min as
root, because the tag key and `tailscale whois` need it. ASCII only. Identities never leave this process.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

TAG_KEY = Path(os.environ.get("DNSLEAK_TAG_KEY", "/var/lib/ctdc-dnsleak/hold-tag.key"))
OUT = Path(os.environ.get("DEVICE_LABELS_OUT", "/usr/share/nginx/html/ctdc-pihole/device-labels.json"))
_ID_RE = re.compile(r"(?:mkey:[0-9a-f]{64}|n[A-Za-z0-9]{6,40}CNTRL)")


def tag_key() -> bytes:
    try:
        return bytes.fromhex(TAG_KEY.read_text().strip())
    except (OSError, ValueError):
        return b""


def tag_of(ident: str, key: bytes) -> str:
    """The leak watch's tag (config/uplink-meter/meter.py tag_of)."""
    n = (ident or "").strip().lower().encode()
    h = hmac.new(key, n, "sha256").hexdigest() if key else hashlib.sha256(b"ctdc-dnsleak-tag\n" + n).hexdigest()
    return "dev-" + h[:10]


def last_octet(ip: str) -> str:
    if ":" in ip:
        return (ip.rstrip(":").rsplit(":", 1)[-1] or "0").lower()
    return ip.rsplit(".", 1)[-1]


def label(tag: str, ip: str) -> str:
    return f"{tag}-{last_octet(ip)}"


def labels(status: dict, whois, key: bytes) -> dict:
    """tailscale status JSON + whois(ip) -> {ip: label}. Pure apart from whois, so the tests can run it."""
    out: dict = {}
    self_node = status.get("Self") or {}
    for i, node in enumerate([self_node] + list((status.get("Peer") or {}).values())):
        name = node.get("HostName") or node.get("DNSName") or ""
        sid = str(node.get("ID") or "")
        ips = list(node.get("TailscaleIPs") or [])
        mk = ""
        for ip in ips:
            mk = whois(ip)
            if mk:
                break
        ident = next((v for v in (mk, sid) if v and _ID_RE.fullmatch(v)), "") or name or (ips[0] if ips else "")
        if not ident:
            continue
        tag = tag_of(ident, key)
        if i == 0:
            ips += ["127.0.0.1", "::1"]
        for ip in ips:
            out[ip] = label(tag, ip)
    return out


def _run(cmd: list) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=20).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def _whois(ip: str) -> str:
    try:
        n = json.loads(_run(["tailscale", "whois", "--json", ip]) or "{}").get("Node") or {}
        return str(n.get("Machine") or n.get("StableID") or "")
    except ValueError:
        return ""


def main() -> int:
    try:
        st = json.loads(_run(["tailscale", "status", "--json"]) or "{}")
    except ValueError:
        st = {}
    lab = labels(st, _whois, tag_key())
    if not lab:
        print("device-labels: no tailnet devices read; the old file is kept", file=sys.stderr)
        return 1
    OUT.parent.mkdir(parents=True, exist_ok=True)
    tmp = OUT.with_suffix(".tmp")
    tmp.write_text(json.dumps({"labels": lab, "at": int(time.time())}, sort_keys=True) + "\n")
    os.chmod(tmp, 0o644)
    os.replace(tmp, OUT)
    print(f"device-labels: {len(lab)} address(es) labelled -> {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
