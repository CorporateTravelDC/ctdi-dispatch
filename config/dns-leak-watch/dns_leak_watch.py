#!/usr/bin/env python3
"""dns_leak_watch.py -- 2026-11-27: DNS LEAK WATCH, and the root collector for DNS anomaly watch's bypass class
(docs/DNS_LEAK_WATCH.md).

ONE root collector, two consumers:
  * this tool's own report, the HARD-CODED IP class: a destination address no DNS answer handed out to ANYONE in the
    lookback window (INDEX_HOURS). Tiered so context is never mistaken for a finding:
        hardcoded     no Pi-hole answer to any client gave this address within the window
        other-client  answered within the window, but only for names other clients asked for
        cached-stale  answered for this device, but only before the window (an old cache)
        lookup        answered for this device within the window (normal)
  * the DNS BYPASS evidence, exported (not reported or pushed here) in latest.json "bypass_evidence" for
    scripts/dns-anomaly-watch.py, which classifies, correlates and alerts on it:
        dns53  plain DNS (port 53) forwarded to an outside resolver
        dot    port 853 over TCP (DNS over TLS)          doq  port 853 over UDP (DNS over QUIC)
        doh    TCP/UDP 443 to an address on the encrypted-resolver list (RESOLVER_LIST, a local file refreshed by
               the separate daily ctdc-dnsleak-resolvers timer; this watch only reads it)
     plus the dns-lock table's tailnet port-53 redirect counter as a per-run delta (optional; absent = skipped).
    Bypass destinations are left out of the hard-coded report (an encrypted resolver is usually a built-in address
    anyway; the finding that matters is the bypass).

The device's traffic must be routed through this host (a Tailscale exit node, or this host as its gateway). An nft
table (inet ctdc_dnsleak, rendered by `render-nft`) adds every NEW forwarded TCP/UDP connection from the watched
addresses to a dynamic set keyed on destination . protocol . port, with per-element counters. Each run (system timer,
every 3 min, as root): read the sets and counters; fold newly written Pi-hole log lines into a query index
(name -> client -> last query) and an answer index (address -> name -> last answer); classify each destination once;
write OUT_DIR/<date>.csv, summary.txt and latest.json (schema 1, stable); push once per new hard-coded key and a daily
digest. The first run is a silent baseline.

  dns_leak_watch.py render-nft --conf FILE
  dns_leak_watch.py run --conf FILE
  dns_leak_watch.py status --conf FILE
  dns_leak_watch.py refresh-resolvers --conf FILE     the daily refresh (its own timer): known + learned encrypted
                                                      resolvers, the Tailscale relay list, ECH-capable names
  dns_leak_watch.py load-sets --conf FILE             load the blocked-resolver nft sets (BLOCK=yes; the fw unit runs it)
  dns_leak_watch.py check-resolvers --file FILE
  dns_leak_watch.py release --conf FILE --host NAME | --all   lift a connection-check quarantine (2026-12-06: --all
                                                      is its own flag; `--host --all` read as two options)
  dns_leak_watch.py audit --conf FILE                 read-only per-device DNS audit: one row per dev-<tag> to
                                                      OUT_DIR/device-audit.tsv (0640), a tags-only summary line
  dns_leak_watch.py diagnose --conf FILE [--seconds N]  which client addresses Pi-hole logs while the device is active
"""
from __future__ import annotations

import argparse
import contextlib
import csv
import datetime as dt
import fcntl
import grp
import ipaddress
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

TABLE = "ctdc_dnsleak"
SCHEMA = 1
STALE_HORIZON_DAYS = 30            # answers older than this are forgotten (cached-stale needs some history)
FINDINGS_KEEP_DAYS = 7
BYPASS = ("dns53", "dot", "doq", "doh")
HARD = ("hardcoded", "other-client", "cached-stale")
CONTEXT = ("infra", "media")      # known infrastructure (Tailscale relays) and real-time media: listed, never pushed
KEYS = {"CLIENTS", "TAILNET", "PROXY_CLIENTS", "IFACE", "CHECK_WINDOW_MIN", "QUARANTINE", "QUARANTINE_GRACE_MIN",
        "DEVICE_SSH_CHECK", "DEVICE_SSH_USER", "QUARANTINE_EXEMPT", "EXEMPT_REAUTH_DAYS", "REAUTH_ON_RETURN",
        "ALWAYS_ON_HOSTS", "ROUTED_RECENT_MIN", "OFF_TUNNEL_ALERT_MIN", "NTFY_P5_TOPICS", "CAPTIVE_MIN_HOLD_MIN", "RELEASE_GRACE_MIN",
        "HOLD_NOTICE_TOPIC", "HOLD_NOTICE_PRIORITY", "TS_LOGIN_HOSTS",
        "RELEASE_APPROVAL_CMD", "RELEASE_APPROVAL_USER", "TAG_KEY_FILE", "PIHOLE_LOG", "OUT_DIR", "READ_GROUP", "SET_TIMEOUT", "INDEX_HOURS", "RDNS",
        "RESOLVER_LIST", "RESOLVER_LIST_URL", "RESOLVER_EXTRA_URLS", "RESOLVER_DOMAINS_URL", "RESOLVER_MIN",
        "INFRA_LIST", "INFRA_URL", "INFRA_CHECK_URL", "INFRA_SEED", "LEARNED_DAYS", "BLOCK", "ECH_NAMES", "ECH_PROBE_MAX", "METERED_IFACES", "DNSLOCK_COUNTER", "NTFY_URL", "NTFY_TOPIC", "NTFY_TOKEN_FILE"}
DEFAULTS = {"PIHOLE_LOG": "/var/log/pihole/pihole.log", "OUT_DIR": "/var/lib/ctdc-dnsleak", "READ_GROUP": "root",
            "SET_TIMEOUT": "6h", "INDEX_HOURS": "48", "RDNS": "no",
            "RESOLVER_LIST": "/etc/ctdc-dnsleak/encrypted-resolvers.txt", "RESOLVER_MIN": "100", "METERED_IFACES": "",
            "RESOLVER_LIST_URL": "https://raw.githubusercontent.com/hagezi/dns-blocklists/main/ips/doh.txt",
            "RESOLVER_EXTRA_URLS": "https://raw.githubusercontent.com/dibdot/DoH-IP-blocklists/master/doh-ipv4.txt "
                                   "https://raw.githubusercontent.com/dibdot/DoH-IP-blocklists/master/doh-ipv6.txt",
            "RESOLVER_DOMAINS_URL": "https://raw.githubusercontent.com/hagezi/dns-blocklists/main/wildcard/doh-onlydomains.txt",
            "INFRA_LIST": "/etc/ctdc-dnsleak/known-infra.txt",
            # the community list (github.com/jmaddington/tailscale-ips, also a pinned submodule of the bundler repo:
            # INFRA_SEED), cross-checked against Tailscale's own relay map: only addresses BOTH carry are kept
            "INFRA_URL": "https://raw.githubusercontent.com/jmaddington/tailscale-ips/main/tailscale.all.txt",
            "INFRA_CHECK_URL": "https://controlplane.tailscale.com/derpmap/default", "INFRA_SEED": "",
            "LEARNED_DAYS": "90", "BLOCK": "no", "ECH_NAMES": "cloudflare-ech.com", "ECH_PROBE_MAX": "300",
            "DNSLOCK_COUNTER": "inet ctdc_dnslock dns_tailnet_redirect",
            "NTFY_URL": "", "NTFY_TOPIC": "", "NTFY_TOKEN_FILE": "",
            "TAILNET": "no", "CHECK_WINDOW_MIN": "10", "QUARANTINE": "no", "QUARANTINE_GRACE_MIN": "5", "QUARANTINE_EXEMPT": "",
            "EXEMPT_REAUTH_DAYS": "0", "REAUTH_ON_RETURN": "no",
            "DEVICE_SSH_CHECK": "no", "DEVICE_SSH_USER": "",
            "ALWAYS_ON_HOSTS": "", "ROUTED_RECENT_MIN": "30", "OFF_TUNNEL_ALERT_MIN": "5", "NTFY_P5_TOPICS": "",
            "CAPTIVE_MIN_HOLD_MIN": "10", "RELEASE_GRACE_MIN": "30", "TAG_KEY_FILE": "/var/lib/ctdc-dnsleak/hold-tag.key", "RELEASE_APPROVAL_CMD": "", "RELEASE_APPROVAL_USER": "",
            "HOLD_NOTICE_TOPIC": "", "HOLD_NOTICE_PRIORITY": "1",
            "TS_LOGIN_HOSTS": "controlplane.tailscale.com login.tailscale.com accounts.google.com accounts.youtube.com ssl.gstatic.com www.gstatic.com fonts.gstatic.com fonts.googleapis.com apis.google.com"}
# Tailscale's own address ranges: the only networks wider than 65536 addresses CLIENTS accepts (TAILNET=yes = both).
TAILNET_RANGES = ("100.64.0.0/10", "fd7a:115c:a1e0::/48")
ANS = re.compile(r"\b(?:reply|cached|cached-stale)\s+(\S+)\s+is\s+(\S+)")
QRY = re.compile(r"\bquery\[[A-Za-z0-9]+\]\s+(\S+)\s+from\s+(\S+)")


# "shared-address": an other-client destination whose Pi-hole answer name or reverse-DNS name ends in one of these
# large CDN / cloud suffixes. A heuristic (docs/DNS_LEAK_WATCH.md, "Reading the tiers"): a CDN without PTR records
# (Cloudflare, most Fastly) is not caught, and a customer's own server on these clouds reads as shared too.
SHARED_SUFFIXES = ("cloudfront.net", "akamaiedge.net", "akamaitechnologies.com", "akamai.net", "edgekey.net",
                   "edgesuite.net", "1e100.net", "googleusercontent.com", "gvt1.com", "googlevideo.com",
                   "amazonaws.com", "azureedge.net", "cloudapp.azure.com", "cloudapp.net", "trafficmanager.net",
                   "fastly.net", "fastlylb.net", "cdn.cloudflare.net", "edgecastcdn.net", "llnwd.net", "aaplimg.com",
                   "fbcdn.net", "cdninstagram.com", "steamcontent.com")


def is_shared(*names) -> bool:
    return any(n and any(n == s or n.endswith("." + s) for s in SHARED_SUFFIXES) for n in names)


class ConfError(ValueError):
    pass


# ---------------------------------------------------------------------------------------------------- config --
def parse_conf(text: str) -> dict:
    """key=value lines, '#' comments; parsed, never sourced. Unknown keys and bad values are errors."""
    c = dict(DEFAULTS)
    for n, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise ConfError(f"line {n}: not key=value")
        k, v = (s.strip() for s in line.split("=", 1))
        if k not in KEYS:
            raise ConfError(f"line {n}: unknown key {k}")
        c[k] = v.strip('"').strip("'")
    if c["TAILNET"] not in ("yes", "no"):
        raise ConfError("TAILNET: yes or no")
    nets = [ipaddress.ip_network(r) for r in TAILNET_RANGES] if c["TAILNET"] == "yes" else []
    for tok in re.split(r"[,\s]+", c.get("CLIENTS", "").strip()):
        if not tok:
            continue
        try:
            nets.append(ipaddress.ip_network(tok, strict=False))
        except ValueError:
            raise ConfError(f"CLIENTS: {tok!r} is not an address or CIDR") from None
    if not nets:
        raise ConfError("CLIENTS: at least one address or CIDR is required")
    wide_ok = {ipaddress.ip_network(r) for r in TAILNET_RANGES}
    if any(n.num_addresses > 65536 and n not in wide_ok for n in nets):
        raise ConfError("CLIENTS: a network wider than 65536 addresses is refused (except Tailscale's two ranges)")
    nets = list(dict.fromkeys(nets))
    c["CLIENTS"] = nets
    proxies = []
    for tok in re.split(r"[,\s]+", c.get("PROXY_CLIENTS", "").strip()):
        if not tok:
            continue
        try:
            proxies.append(ipaddress.ip_network(tok, strict=False))
        except ValueError:
            raise ConfError(f"PROXY_CLIENTS: {tok!r} is not an address or CIDR") from None
    c["PROXY_CLIENTS"] = proxies
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,15}", c.get("IFACE", "")):
        raise ConfError("IFACE: an interface name is required (e.g. tailscale0, or the LAN interface)")
    for k in ("PIHOLE_LOG", "OUT_DIR", "RESOLVER_LIST", "INFRA_LIST", "TAG_KEY_FILE"):
        if not c[k].startswith("/") or ".." in c[k].split("/"):
            raise ConfError(f"{k}: an absolute path is required")
    if not re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", c["READ_GROUP"]):
        raise ConfError("READ_GROUP: not a group name")
    if not re.fullmatch(r"\d{1,3}[smhd]", c["SET_TIMEOUT"]):
        raise ConfError("SET_TIMEOUT: like 6h or 90m")
    if not re.fullmatch(r"\d{1,3}", c["INDEX_HOURS"]) or not 1 <= int(c["INDEX_HOURS"]) <= 168:
        raise ConfError("INDEX_HOURS: 1-168")
    c["INDEX_HOURS"] = int(c["INDEX_HOURS"])
    for k, lo, hi in (("CHECK_WINDOW_MIN", 2, 120), ("QUARANTINE_GRACE_MIN", 0, 1440)):
        if not re.fullmatch(r"\d{1,4}", c[k]) or not lo <= int(c[k]) <= hi:
            raise ConfError(f"{k}: {lo}-{hi}")
        c[k] = int(c[k])
    ex = [x for x in re.split(r"[,\s]+", c["QUARANTINE_EXEMPT"].strip()) if x]
    if any(not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,62}", x) for x in ex):
        raise ConfError("QUARANTINE_EXEMPT: host names, comma-separated")
    c["QUARANTINE_EXEMPT"] = ex
    # 2026-12-03 (operator): an exemption is a trust grant, so it is tied to liveness -- it counts only while the
    # device keeps re-authenticating to Tailscale (its key live, and set to expire within this many days). 0 = off.
    if not re.fullmatch(r"\d{1,3}", c["EXEMPT_REAUTH_DAYS"]) or not 0 <= int(c["EXEMPT_REAUTH_DAYS"]) <= 180:
        raise ConfError("EXEMPT_REAUTH_DAYS: 0-180 (0 = exemptions do not depend on re-authentication)")
    c["EXEMPT_REAUTH_DAYS"] = int(c["EXEMPT_REAUTH_DAYS"])
    # 2026-12-03 (operator): a device back from being off proves it is still a valid device and user by
    # re-authenticating to Tailscale (about 90 s); that, not a timed hold, is its check (off_tunnel).
    if c["REAUTH_ON_RETURN"] not in ("yes", "no"):
        raise ConfError("REAUTH_ON_RETURN: yes or no")
    ao = [x for x in re.split(r"[,\s]+", c["ALWAYS_ON_HOSTS"].strip()) if x]
    if ao != ["*"] and any(not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,62}", x) for x in ao):
        raise ConfError("ALWAYS_ON_HOSTS: host names, comma-separated, or * for every peer")
    c["ALWAYS_ON_HOSTS"] = ao
    for k, lo, hi in (("ROUTED_RECENT_MIN", 1, 1440), ("OFF_TUNNEL_ALERT_MIN", 1, 1440), ("CAPTIVE_MIN_HOLD_MIN", 0, 1440),
                      ("RELEASE_GRACE_MIN", 0, 1440)):
        if not re.fullmatch(r"\d{1,4}", c[k]) or not lo <= int(c[k]) <= hi:
            raise ConfError(f"{k}: {lo}-{hi}")
        c[k] = int(c[k])
    tp = [x for x in re.split(r"[,\s]+", c["NTFY_P5_TOPICS"].strip()) if x]
    if any(not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", x) for x in tp):
        raise ConfError("NTFY_P5_TOPICS: topic names, comma-separated")
    c["NTFY_P5_TOPICS"] = tp or [""]                       # empty = the normal NTFY_TOPIC
    if c["HOLD_NOTICE_TOPIC"] and not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", c["HOLD_NOTICE_TOPIC"]):
        raise ConfError("HOLD_NOTICE_TOPIC: a topic name, or empty")
    if c["HOLD_NOTICE_PRIORITY"] not in ("1", "2", "3", "4", "5"):
        raise ConfError("HOLD_NOTICE_PRIORITY: 1-5")
    c["HOLD_NOTICE_PRIORITY"] = int(c["HOLD_NOTICE_PRIORITY"])
    if c["RELEASE_APPROVAL_CMD"] and (not c["RELEASE_APPROVAL_CMD"].startswith("/") or ".." in c["RELEASE_APPROVAL_CMD"].split("/")
                                      or " " in c["RELEASE_APPROVAL_CMD"]):
        raise ConfError("RELEASE_APPROVAL_CMD: an absolute path to a program, no arguments")
    if c["RELEASE_APPROVAL_USER"] and not re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", c["RELEASE_APPROVAL_USER"]):
        raise ConfError("RELEASE_APPROVAL_USER: a user name")
    if c["RELEASE_APPROVAL_CMD"] and (not c["RELEASE_APPROVAL_USER"] or c["RELEASE_APPROVAL_USER"] == "root"):
        raise ConfError("RELEASE_APPROVAL_CMD needs RELEASE_APPROVAL_USER, a non-root user it runs as")
    if c["QUARANTINE"] not in ("no", "alert-then-quarantine"):
        raise ConfError("QUARANTINE: no or alert-then-quarantine")
    if c["DEVICE_SSH_CHECK"] not in ("yes", "no"):
        raise ConfError("DEVICE_SSH_CHECK: yes or no")
    if c["DEVICE_SSH_USER"] and not re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", c["DEVICE_SSH_USER"]):
        raise ConfError("DEVICE_SSH_USER: a user name")
    if c["DEVICE_SSH_CHECK"] == "yes" and (not c["DEVICE_SSH_USER"] or c["DEVICE_SSH_USER"] == "root"):
        raise ConfError("DEVICE_SSH_CHECK=yes needs DEVICE_SSH_USER, a non-root user")
    if c["RDNS"] not in ("yes", "no"):
        raise ConfError("RDNS: yes or no")
    if c["RESOLVER_LIST_URL"] and not re.fullmatch(r"https://[A-Za-z0-9.-]+(/[A-Za-z0-9._/~-]*)?", c["RESOLVER_LIST_URL"]):
        raise ConfError("RESOLVER_LIST_URL: an https URL")
    url = r"https://[A-Za-z0-9.-]+(/[A-Za-z0-9._/~-]*)?"
    extra = [u for u in re.split(r"[\s,]+", c["RESOLVER_EXTRA_URLS"].strip()) if u]
    if any(not re.fullmatch(url, u) for u in extra) or len(extra) > 8:
        raise ConfError("RESOLVER_EXTRA_URLS: up to 8 https URLs, space-separated")
    c["RESOLVER_EXTRA_URLS"] = extra
    for k in ("RESOLVER_DOMAINS_URL", "INFRA_URL", "INFRA_CHECK_URL"):
        if c[k] and not re.fullmatch(url, c[k]):
            raise ConfError(f"{k}: an https URL, or empty")
    if c["INFRA_SEED"] and (not c["INFRA_SEED"].startswith("/") or ".." in c["INFRA_SEED"].split("/")):
        raise ConfError("INFRA_SEED: an absolute path, or empty")
    if c["BLOCK"] not in ("yes", "no"):
        raise ConfError("BLOCK: yes or no")
    for k, lo, hi in (("LEARNED_DAYS", 1, 3650), ("ECH_PROBE_MAX", 0, 5000)):
        if not re.fullmatch(r"\d{1,4}", c[k]) or not lo <= int(c[k]) <= hi:
            raise ConfError(f"{k}: {lo}-{hi}")
        c[k] = int(c[k])
    ech = [x.lower().rstrip(".") for x in re.split(r"[\s,]+", c["ECH_NAMES"].strip()) if x]
    if any(not re.fullmatch(r"[a-z0-9]([a-z0-9-]{0,62}\.)+[a-z]{2,63}", x) for x in ech):
        raise ConfError("ECH_NAMES: domain names, space-separated")
    c["ECH_NAMES"] = ech
    # 2026-12-06 (operator): Tailscale's login/control hosts, resolved by the daily refresh into tailscale-login.txt
    # (both families) and accepted ahead of the quarantine drops, so a held device can still re-authenticate
    ts = [x.lower().rstrip(".") for x in re.split(r"[\s,]+", c["TS_LOGIN_HOSTS"].strip()) if x]
    if len(ts) > 16 or any(not re.fullmatch(r"[a-z0-9]([a-z0-9-]{0,62}\.)+[a-z]{2,63}", x) for x in ts):
        raise ConfError("TS_LOGIN_HOSTS: up to 16 domain names, space-separated, or empty")
    c["TS_LOGIN_HOSTS"] = ts
    if not re.fullmatch(r"\d{1,5}", c["RESOLVER_MIN"]) or int(c["RESOLVER_MIN"]) < 1:
        raise ConfError("RESOLVER_MIN: a positive number")
    c["RESOLVER_MIN"] = int(c["RESOLVER_MIN"])
    if c["METERED_IFACES"] and not re.fullmatch(r"[A-Za-z0-9_.-]{1,15}([ ,][A-Za-z0-9_.-]{1,15})*", c["METERED_IFACES"]):
        raise ConfError("METERED_IFACES: interface names, space- or comma-separated")
    if c["DNSLOCK_COUNTER"] and not re.fullmatch(r"(inet|ip|ip6) [a-z_][a-z0-9_]{0,63} [a-z_][a-z0-9_]{0,63}", c["DNSLOCK_COUNTER"]):
        raise ConfError("DNSLOCK_COUNTER: 'family table counter', or empty")
    if c["NTFY_URL"] and not re.fullmatch(r"https?://[A-Za-z0-9.:\[\]_-]+(/[A-Za-z0-9._/-]*)?", c["NTFY_URL"]):
        raise ConfError("NTFY_URL: http(s)://host[:port]")
    if c["NTFY_TOPIC"] and not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", c["NTFY_TOPIC"]):
        raise ConfError("NTFY_TOPIC: letters, digits, - and _")
    if c["NTFY_TOKEN_FILE"] and not c["NTFY_TOKEN_FILE"].startswith("/"):
        raise ConfError("NTFY_TOKEN_FILE: an absolute path")
    return c


def render_nft(c: dict) -> str:
    v4 = [str(n) for n in c["CLIENTS"] if n.version == 4]
    v6 = [str(n) for n in c["CLIENTS"] if n.version == 6]
    el = lambda xs: f" elements = {{ {', '.join(xs)} }};" if xs else ""
    t = c["SET_TIMEOUT"]
    i = c["IFACE"]
    block = "" if c["BLOCK"] != "yes" else f"""
        # BLOCK=yes (forward defense): DoT/DoQ by port, DoH by address (the blocked-resolver sets, loaded by
        # `load-sets` from the daily list plus what this watch learns), and plain DNS that was NOT redirected to this
        # host. Rejected, not dropped, so an app falls back to its normal DNS at once, which Pi-hole answers. After
        # record_new, so every blocked attempt is still counted and attributed.
        iifname "{i}" ct state new meta l4proto tcp th dport {{ 53, 853 }} counter name "c_blocked" reject with tcp reset
        iifname "{i}" ct state new meta l4proto udp th dport {{ 53, 853, 8853 }} counter name "c_blocked" reject
        iifname "{i}" ct state new ip daddr @resolvers4 tcp dport 443 counter name "c_blocked" reject with tcp reset
        iifname "{i}" ct state new ip daddr @resolvers4 udp dport 443 counter name "c_blocked" reject
        iifname "{i}" ct state new ip6 daddr @resolvers6 tcp dport 443 counter name "c_blocked" reject with tcp reset
        iifname "{i}" ct state new ip6 daddr @resolvers6 udp dport 443 counter name "c_blocked" reject"""
    return f"""# /etc/nftables.d/ctdc-dnsleak.nft -- RENDERED by dns_leak_watch.py render-nft; do not edit (docs/DNS_LEAK_WATCH.md)
table inet {TABLE}
delete table inet {TABLE}
table inet {TABLE} {{
    set clients4 {{ type ipv4_addr; flags interval;{el(v4)} }}
    set clients6 {{ type ipv6_addr; flags interval;{el(v6)} }}
    set seen4 {{ type ipv4_addr . ipv4_addr . inet_proto . inet_service; flags dynamic, timeout; timeout {t}; size 65535; counter; }}
    set seen6 {{ type ipv6_addr . ipv6_addr . inet_proto . inet_service; flags dynamic, timeout; timeout {t}; size 65535; counter; }}
    set dnsdst4 {{ type ipv4_addr . ipv4_addr . inet_proto . inet_service; flags dynamic, timeout; timeout {t}; size 65535; counter; }}
    set dnsdst6 {{ type ipv6_addr . ipv6_addr . inet_proto . inet_service; flags dynamic, timeout; timeout {t}; size 65535; counter; }}
    set resolvers4 {{ type ipv4_addr; flags interval; auto-merge; comment "blocked encrypted resolvers (load-sets)"; }}
    set resolvers6 {{ type ipv6_addr; flags interval; auto-merge; comment "blocked encrypted resolvers (load-sets)"; }}
    set quar4 {{ type ipv4_addr; comment "quarantined devices (QUARANTINE=alert-then-quarantine)"; }}
    set quar6 {{ type ipv6_addr; comment "quarantined devices (QUARANTINE=alert-then-quarantine)"; }}
    set tslogin4 {{ type ipv4_addr; flags interval; auto-merge; comment "Tailscale login/control hosts (load-sets)"; }}
    set tslogin6 {{ type ipv6_addr; flags interval; auto-merge; comment "Tailscale login/control hosts (load-sets)"; }}
    counter c_new {{ }}
    counter c_dns53 {{ }}
    counter c_dot {{ }}
    counter c_quic {{ }}
    counter c_tls {{ }}
    counter c_blocked {{ }}
    counter c_dnsdst {{ }}
    chain pre_dns {{   # before any dstnat redirect (dns-lock), so the address an app hard-coded is still visible
        type filter hook prerouting priority dstnat - 10; policy accept;
        iifname "{i}" ct state new meta l4proto {{ tcp, udp }} th dport {{ 53, 853, 8853 }} fib daddr type != local jump record_dns
    }}
    chain record_dns {{
        ip saddr @clients4 update @dnsdst4 {{ ip saddr . ip daddr . meta l4proto . th dport }} counter name "c_dnsdst"
        ip6 saddr @clients6 update @dnsdst6 {{ ip6 saddr . ip6 daddr . meta l4proto . th dport }} counter name "c_dnsdst"
    }}
    chain forward_main {{   # not 'fwd': that is an nft keyword (the fwd statement); 2026-11-27 install failed on it
        type filter hook forward priority filter - 20; policy accept;
        iifname "{c['IFACE']}" ct state new meta l4proto {{ tcp, udp }} jump record_new{block}
        # quarantine AFTER the watch records the attempt, so a quarantined device's traffic still counts toward the
        # PASS that releases it; only forwarded traffic is dropped (DNS to this host and Tailscale itself are not)
        # 2026-12-06 (operator): Tailscale's login/control hosts are accepted first, so a held device can re-authenticate
        # (REAUTH_ON_RETURN would otherwise deadlock: held until it re-auths, unable to reach the login page)
        iifname "{c['IFACE']}" ip daddr @tslogin4 tcp dport {{ 80, 443 }} accept
        iifname "{c['IFACE']}" ip6 daddr @tslogin6 tcp dport {{ 80, 443 }} accept
        iifname "{c['IFACE']}" ip saddr @quar4 ip daddr != {TAILNET_RANGES[0]} counter drop
        iifname "{c['IFACE']}" ip6 saddr @quar6 ip6 daddr != {TAILNET_RANGES[1]} counter drop
    }}
    chain record_new {{
        ip saddr @clients4 update @seen4 {{ ip saddr . ip daddr . meta l4proto . th dport }} goto count_new
        ip6 saddr @clients6 update @seen6 {{ ip6 saddr . ip6 daddr . meta l4proto . th dport }} goto count_new
    }}
    chain count_new {{
        counter name "c_new"
        th dport 53 counter name "c_dns53"
        th dport 853 counter name "c_dot"
        udp dport 443 counter name "c_quic"
        tcp dport 443 counter name "c_tls"
    }}
}}
"""


# ------------------------------------------------------------------------------------- encrypted resolvers --
def parse_resolvers(text: str) -> list:
    """One address or CIDR per line; '#' comments and blank lines ignored; anything else is skipped (counted)."""
    nets, bad = [], 0
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        try:
            nets.append(ipaddress.ip_network(line, strict=False))
        except ValueError:
            bad += 1
    return nets, bad


def load_resolvers(path: str):
    try:
        nets, _ = parse_resolvers(Path(path).read_text())
        return nets
    except OSError:
        return None                                       # no list: DoH-by-address detection is off (said in summary)


def in_nets(addr: str, nets) -> bool:
    try:
        a = ipaddress.ip_address(addr)
    except ValueError:
        return False
    return any(a.version == n.version and a in n for n in nets or [])


def side_file(c: dict, name: str) -> Path:
    """Files the daily refresh keeps beside RESOLVER_LIST: blocked-resolvers.txt (what BLOCK=yes rejects) and
    resolver-domains.txt (encrypted-resolver host names, for learning their addresses from Pi-hole's answers)."""
    return Path(c["RESOLVER_LIST"]).with_name(name)


def load_names(path: Path) -> set:
    try:
        return {l.split("#", 1)[0].strip().lower().rstrip(".") for l in path.read_text().splitlines()} - {""}
    except OSError:
        return set()


def name_in(name: str, names: set) -> bool:
    """name, or any parent of it, is in names (a wildcard domain list)."""
    parts = (name or "").lower().rstrip(".").split(".")
    return any(".".join(parts[i:]) in names for i in range(len(parts) - 1))


# Never blocked: LAN (RFC 1918), shared (CGNAT / tailnet), unique-local and mapped IPv6; plus, by property below,
# loopback, link-local, multicast, unspecified and reserved.
NEVER_BLOCK = tuple(ipaddress.ip_network(n) for n in (
    "10.x.x.x/8", "100.64.0.0/10", "172.x.x.x/12", "192.168.x.x/16", "::ffff:0:0/96", "fc00::/7"))


def blockable(addr: str, infra) -> bool:
    """Never block a local address (NEVER_BLOCK, which includes the tailnet) or known infrastructure."""
    try:
        a = ipaddress.ip_address(addr.split("/")[0])
    except ValueError:
        return False
    if a.is_loopback or a.is_link_local or a.is_multicast or a.is_unspecified or (a.version == 4 and a.is_reserved):
        return False
    return not any(a.version == n.version and a in n for n in NEVER_BLOCK) and not in_nets(str(a), infra)


def shared_names(addr: str, idx, domains: set, now: float, hours: int) -> list:
    """Names Pi-hole answered with this address (within the window) that are NOT encrypted-resolver names: an address
    that also serves ordinary sites is never blocked (blocking it would break those sites)."""
    cut = now - hours * 3600
    return sorted(n for n, t in idx.answers.get(addr, {}).items() if t >= cut and not name_in(n, domains))


# ------------------------------------------------------------------------------------------ Pi-hole index --
class Index:
    """queries: name -> {client: last query epoch}; answers: address -> {name: last answer epoch}.
    Pi-hole's log does not tie a reply to the client that asked, so an answer is attributed to every client that
    queried that name (docs: "how classification works")."""

    def __init__(self, data: dict | None = None):
        d = data or {}
        self.queries: dict[str, dict] = dict(d.get("queries", {}))
        self.answers: dict[str, dict] = dict(d.get("answers", {}))
        self.inode = d.get("inode")
        self.offset = d.get("offset", 0)
        self.pass_q: dict[str, int] = {}                    # queries per client in THIS pass (not persisted)

    def feed(self, lines, now: float) -> int:
        n = 0
        for line in lines:
            m = ANS.search(line)
            if m:
                addr = m.group(2)
                try:
                    ipaddress.ip_address(addr)
                except ValueError:
                    continue
                self.answers.setdefault(addr, {})[m.group(1).rstrip(".")] = now
                n += 1
                continue
            m = QRY.search(line)
            if m:
                self.queries.setdefault(m.group(1).rstrip("."), {})[m.group(2)] = now
                self.pass_q[m.group(2)] = self.pass_q.get(m.group(2), 0) + 1
        return n

    def prune(self, now: float):
        cut = now - STALE_HORIZON_DAYS * 86400
        self.answers = {a: {k: t for k, t in v.items() if t >= cut} for a, v in self.answers.items()}
        self.answers = {a: v for a, v in self.answers.items() if v}
        self.queries = {q: {k: t for k, t in v.items() if t >= cut} for q, v in self.queries.items()}
        self.queries = {q: v for q, v in self.queries.items() if v}

    def classify(self, addr: str, mine, now: float, hours: int) -> tuple[str, str]:
        """(tier, name) for one destination; mine(client) says whether a client address is the watched device."""
        cut = now - hours * 3600
        ans = self.answers.get(addr, {})
        recent = [n for n, t in ans.items() if t >= cut]
        if recent:
            for n in recent:
                if any(mine(c) and t >= cut for c, t in self.queries.get(n, {}).items()):
                    return "lookup", n
            return "other-client", recent[0]
        for n in ans:                                    # only answers older than the window remain
            if any(mine(c) for c in self.queries.get(n, {})):
                return "cached-stale", n
        return "hardcoded", ""

    def to_json(self) -> dict:
        return {"queries": self.queries, "answers": self.answers, "inode": self.inode, "offset": self.offset}


def update_index(idx: Index, log: Path, now: float, first: bool):
    """Only what was appended since the last run; a rotation (new inode) reads the rotated file's remainder once; the
    first run also reads yesterday's rotation (same path + .1) whole."""
    if not log.exists():
        return
    st = log.stat()
    rotated = Path(str(log) + ".1")
    if first and rotated.exists():
        with open(rotated, errors="replace") as fh:
            idx.feed(fh, now)
    if idx.inode not in (None, st.st_ino):
        if rotated.exists() and rotated.stat().st_ino == idx.inode:
            with open(rotated, errors="replace") as fh:
                fh.seek(idx.offset)
                idx.feed(fh, now)
        idx.offset = 0
    if st.st_size < idx.offset:
        idx.offset = 0
    with open(log, errors="replace") as fh:
        fh.seek(idx.offset)
        idx.feed(fh, now)
        idx.offset = fh.tell()
    idx.inode = st.st_ino


def classify_destination(dest: str, proto: str, port: int, idx: Index, mine, resolvers, now: float, hours: int,
                         infra=None):
    """(class, name). A bypass kind (dns53 / dot / doq / doh) wins over everything: those destinations are exported
    as bypass evidence for DNS anomaly watch and left out of this tool's hard-coded report. Then known infrastructure
    (a Tailscale relay: reached by address by design) is context, never a finding; then the hard-coded tiers."""
    tier, name = idx.classify(dest, mine, now, hours)
    if port == 53:
        return "dns53", name
    if port in (853, 8853):
        return ("doq" if proto == "udp" else "dot"), name
    if port == 443 and in_nets(dest, resolvers):
        return "doh", name
    if tier != "lookup" and in_nets(dest, infra):
        return "infra", name or "Tailscale relay"
    # 2026-11-28: UDP to a high port with no DNS answer behind it is how calls carry their media (the app learns the
    # relay's address from its call server, never from DNS). Not DNS, not a bypass: listed under its own heading, and
    # no push. DNS ports never land here (handled above).
    if tier == "hardcoded" and proto == "udp" and port >= 1024:
        return "media", name or "real-time media (no DNS by design)"
    return tier, name


# -------------------------------------------------------------------------------------------------- nft --
def _proto(p) -> str:
    return {6: "tcp", 17: "udp"}.get(p, str(p)) if isinstance(p, int) else str(p)


def parse_set_json(obj: dict) -> list:
    """`nft -j list set` output -> [(source, destination, proto, port, connections)] (source "" for 3-part keys)."""
    out = []
    for item in obj.get("nftables", []):
        s = item.get("set")
        if not s:
            continue
        for e in s.get("elem", []) or []:
            el = e.get("elem", e) if isinstance(e, dict) else e
            val = el.get("val", el) if isinstance(el, dict) else el
            parts = val.get("concat") if isinstance(val, dict) else None
            if not parts or len(parts) not in (3, 4):
                continue
            if len(parts) == 3:
                parts = [""] + list(parts)
            cnt = (el.get("counter") or {}).get("packets", 0) if isinstance(el, dict) else 0
            try:
                out.append((str(parts[0]), str(parts[1]), _proto(parts[2]), int(parts[3]), int(cnt)))
            except (TypeError, ValueError):
                continue
    return out


def nft_json(*args) -> dict:
    r = subprocess.run(["nft", "-j", *args], capture_output=True, text=True, timeout=30)
    if r.returncode != 0:
        raise RuntimeError(f"nft {' '.join(args)}: {r.stderr.strip()[:200]}")
    return json.loads(r.stdout)


def counter_packets(spec: str):
    """packets of one named counter ('family table name'), or None when the table/counter does not exist."""
    try:
        o = nft_json("list", "counter", *spec.split())
    except Exception:
        return None
    for it in o.get("nftables", []):
        if "counter" in it:
            return int(it["counter"].get("packets", 0))
    return None


def read_counters(c: dict) -> dict:
    out = {n: counter_packets(f"inet {TABLE} {n}") for n in ("c_new", "c_dns53", "c_dot", "c_quic", "c_tls")}
    out["dnslock_redirect"] = counter_packets(c["DNSLOCK_COUNTER"]) if c["DNSLOCK_COUNTER"] else None
    return out


# ------------------------------------------------------------------------------------------------ report --
def _mine_fn(nets, proxies=()):
    nets = list(nets) + list(proxies)

    def mine(client: str) -> bool:
        try:
            a = ipaddress.ip_address(client)
        except ValueError:
            return False
        return any(a.version == n.version and a in n for n in nets)
    return mine


def process(elements, idx: Index, state: dict, c: dict, resolvers, now: float, devmap=None, hostof=None, infra=None,
            blocked=None):
    """Fold set elements into state['seen'] (keyed destination|proto|port, aggregated over devices); classify each
    destination on first sight. With per-device data (devmap: host -> addresses, hostof: address -> host) "this device"
    is the source's own device; without it, all CLIENTS are one device. Returns new findings
    [(class, dest, proto, port, name)]."""
    seen = state.setdefault("seen", {})
    group = _mine_fn(c["CLIENTS"], c["PROXY_CLIENTS"])
    # 2026-11-28: a destination is classified on first sight, so a Tailscale relay first seen before it was on the
    # infra list stayed "hard-coded" for good. Every pass re-checks those against the current list.
    for k, r in seen.items():               # 2026-11-28: by the same rules as a new destination, resolvers included
        if r.get("class") != "hardcoded":
            continue
        d, p, port = k.split("|")
        port = int(port)
        new_cls = None
        if port == 443 and in_nets(d, resolvers):
            new_cls = "doh"
        elif infra and in_nets(d, infra):
            new_cls = "infra"
        elif p == "udp" and port >= 1024:
            new_cls = "media"
        if new_cls:
            r["class"], r["reclassified_at"] = new_cls, now
            if new_cls == "infra":
                r["name"] = r.get("name") or "Tailscale relay"
                state["reclassified_infra"] = state.get("reclassified_infra", 0) + 1
            state.setdefault("reclassified", {})
            state["reclassified"][new_cls] = state["reclassified"].get(new_cls, 0) + 1
    new = []
    for src, dest, proto, port, cnt in elements:
        host = (hostof or {}).get(src, "")
        if host and devmap:
            nets = [ipaddress.ip_network(a) for a in devmap.get(host, [])]
            mine = _mine_fn(nets, c["PROXY_CLIENTS"])
        else:
            mine = group
        key = f"{dest}|{proto}|{port}"
        rec = seen.get(key)
        if rec is None:
            cls, name = classify_destination(dest, proto, port, idx, mine, resolvers, now, c["INDEX_HOURS"], infra)
            rec = seen[key] = {"first": now, "class": cls, "name": name, "conns": 0, "last_cnt": {}, "host": host}
            if c["BLOCK"] == "yes" and cls in BYPASS and (cls != "doh" or in_nets(dest, blocked)):
                rec["blocked"] = True                    # the forward chain rejected it (recorded first)
            new.append((cls, dest, proto, port, name))
        elif not rec.get("name"):
            tier, name = idx.classify(dest, mine, now, c["INDEX_HOURS"])
            if name:
                rec["later_name"] = name                  # context only: the first classification stands
        lc = rec.get("last_cnt")
        if not isinstance(lc, dict):                       # pre-per-device state: one counter
            lc = rec["last_cnt"] = {}
        sk = host or "-"
        last = lc.get(sk, 0)
        rec["conns"] += max(cnt - last if cnt >= last else cnt, 0)
        lc[sk] = cnt
        rec["last"] = now
    return new


def process_dnsdst(elements, state: dict, now: float, hostof=None) -> list:
    """The pre_dns chain's set: DNS (53 / 853 / 8853) sent to an address other than this host, recorded BEFORE the
    dns-lock redirect rewrites it. This names the resolver an app hard-coded and the device that sent it, even when
    the redirect neutralised it (the redirect counter alone cannot). state['dnsdst']: dest|proto|port ->
    {first, last, conns, hosts: {host: conns}, last_cnt}. Returns the destinations seen for the first time."""
    out = state.setdefault("dnsdst", {})
    new = []
    for src, dest, proto, port, cnt in elements:
        key = f"{dest}|{proto}|{port}"
        rec = out.get(key)
        if rec is None:
            rec = out[key] = {"first": now, "conns": 0, "hosts": {}, "last_cnt": {}}
            new.append(key)
        host = (hostof or {}).get(src, "") or "-"
        last = rec["last_cnt"].get(host, 0)
        delta = max(cnt - last if cnt >= last else cnt, 0)
        rec["last_cnt"][host] = cnt
        rec["conns"] += delta
        rec["hosts"][host] = rec["hosts"].get(host, 0) + delta
        rec["last"] = now
    keep = now - STALE_HORIZON_DAYS * 86400
    state["dnsdst"] = {k: v for k, v in out.items() if v.get("last", v["first"]) >= keep}
    return new


def learn(state: dict, learned: dict, now: float) -> list:
    """Fold hard-coded resolvers into the learned list (OUT_DIR/learned-resolvers.json): every address something
    sent DNS to directly (the pre_dns set: plain 53, DoT, DoQ), and every forwarded 853/8853 destination. Entries
    unseen for LEARNED_DAYS are dropped by the daily refresh. Returns [(address, origin)] learned in this pass;
    origin "direct" (the pre_dns set, which nothing else reports) or "forwarded" (DNS anomaly watch alerts on it)."""
    new = []
    def add(addr, via, hosts, origin="direct"):
        e = learned.get(addr)
        if e is None:
            e = learned[addr] = {"first": now, "via": [], "hosts": [], "kind": "hard-coded"}
            new.append((addr, origin))
        elif e.get("kind") == "public-learned":
            e["kind"] = "hard-coded"                    # seen used directly: that is the stronger fact
        e["last"] = now
        e["via"] = sorted(set(e["via"]) | {via})
        e["hosts"] = sorted(set(e["hosts"]) | {h for h in hosts if h and h != "-"})[:20]
    for key, v in state.get("dnsdst", {}).items():
        d, p_, port = key.split("|")
        add(d, f"{p_}/{port}", v.get("hosts", {}))
    for key, v in state.get("seen", {}).items():
        if v["class"] in ("dot", "doq", "dns53"):
            d, p_, port = key.split("|")
            add(d, f"{p_}/{port}", [v.get("host", "")], "forwarded")
    return new


def nft_add_blocked(addrs) -> bool:
    """Add addresses to the live blocked-resolver sets at once (BLOCK=yes), between daily refreshes."""
    v4 = [a for a in addrs if ":" not in a]
    v6 = [a for a in addrs if ":" in a]
    script = "".join(f"add element inet {TABLE} {s} {{ {', '.join(xs)} }}\n" for s, xs in (("resolvers4", v4), ("resolvers6", v6)) if xs)
    if not script:
        return True
    try:
        return subprocess.run(["nft", "-f", "-"], input=script, capture_output=True, text=True, timeout=30).returncode == 0
    except Exception:
        return False


def load_sets(c: dict, runner=None) -> int:
    """(Re)load the blocked-resolver sets from blocked-resolvers.txt, atomically (one nft transaction). Run by the
    fw unit after it loads the table, and by the daily refresh. A missing list = empty sets (nothing blocked by
    address; DoT/DoQ by port are still rejected)."""
    try:
        nets, _ = parse_resolvers(side_file(c, "blocked-resolvers.txt").read_text())
    except OSError:
        nets = []
    try:                                                   # learned hard-coded resolvers marked blockable
        lr = json.loads((Path(c["OUT_DIR"]) / "learned-resolvers.json").read_text())
        nets += [ipaddress.ip_network(a) for a, e in lr.items() if e.get("block")]
    except (OSError, ValueError):
        pass
    nets = list(dict.fromkeys(nets))
    v4 = [str(n) for n in nets if n.version == 4]
    v6 = [str(n) for n in nets if n.version == 6]
    script = f"flush set inet {TABLE} resolvers4\nflush set inet {TABLE} resolvers6\n"
    script += "".join(f"add element inet {TABLE} {s} {{ {', '.join(xs)} }}\n" for s, xs in (("resolvers4", v4), ("resolvers6", v6)) if xs)
    if c["BLOCK"] != "yes":
        print("dns-leak-watch: BLOCK=no: blocked-resolver sets left empty (detection only)")
        script = f"flush set inet {TABLE} resolvers4\nflush set inet {TABLE} resolvers6\n"
        v4, v6 = [], []
    l4, l6 = login_addrs(c)                                # 2026-12-06: always, BLOCK or not (same transaction)
    script += f"flush set inet {TABLE} tslogin4\nflush set inet {TABLE} tslogin6\n"
    script += "".join(f"add element inet {TABLE} {s} {{ {', '.join(xs)} }}\n" for s, xs in (("tslogin4", l4), ("tslogin6", l6)) if xs)
    r = (runner or (lambda sc: subprocess.run(["nft", "-f", "-"], input=sc, capture_output=True, text=True, timeout=60)))(script)
    if getattr(r, "returncode", 1) != 0:
        print(f"dns-leak-watch: load-sets FAILED: {(getattr(r, 'stderr', '') or '').strip()[:200]}")
        return 1
    print(f"dns-leak-watch: blocked-resolver sets loaded: {len(v4)} IPv4, {len(v6)} IPv6 entries; "
          f"Tailscale login allow set: {len(l4)} IPv4, {len(l6)} IPv6")
    return 0


# ------------------------------------------------------------------------------ Tailscale login allow set --
# 2026-12-06 (operator): a held device (quarantine here, gate-only in device-access) must still reach Tailscale's
# login/control hosts, or turning REAUTH_ON_RETURN on deadlocks it: held until it re-authenticates, and unable to
# reach the page that re-authenticates it. The daily refresh resolves TS_LOGIN_HOSTS (IPv4 and IPv6) into
# tailscale-login.txt beside RESOLVER_LIST; load-sets fills tslogin4/6 here and device-access renders the same file
# into its own table. A failed resolution keeps the last good file. A browser login through an identity provider
# also needs that provider's hosts: add them to TS_LOGIN_HOSTS.
# 2026-12-06 (operator signs in to Tailscale with Google): the default includes the hosts a browser uses for Google
# sign-in (accounts, the youtube cookie check, gstatic/fonts assets, apis). Google rotates addresses; the daily
# resolver refresh follows them, and `systemctl start ctdc-dnsleak-resolvers.service` refreshes on demand.
def login_addrs(c: dict) -> tuple[list, list]:
    """(IPv4, IPv6) host addresses from tailscale-login.txt; never a local, tailnet or non-host entry."""
    try:
        nets, _ = parse_resolvers(side_file(c, "tailscale-login.txt").read_text())
    except OSError:
        nets = []
    ok = [n for n in dict.fromkeys(nets) if n.num_addresses == 1 and blockable(str(n.network_address), [])]
    return ([str(n.network_address) for n in ok if n.version == 4], [str(n.network_address) for n in ok if n.version == 6])


def refresh_login(c: dict, resolve=None) -> str:
    """Resolve TS_LOGIN_HOSTS (both families) into tailscale-login.txt. resolve(host) -> [addresses] (tests)."""
    hosts = c["TS_LOGIN_HOSTS"]
    if not hosts:
        return "Tailscale login allow set: off (TS_LOGIN_HOSTS empty)"
    if resolve is None:
        import socket
        def resolve(h):
            out = []
            for fam in (socket.AF_INET, socket.AF_INET6):
                with contextlib.suppress(OSError):
                    out += [ai[4][0] for ai in socket.getaddrinfo(h, 443, fam, socket.SOCK_STREAM)]
            return out
    addrs, failed = [], 0
    for h in hosts:
        try:
            got = [a for a in (resolve(h) or []) if blockable(a, [])]
        except Exception:
            got = []
        failed += not got
        addrs += got
    if failed and addrs:                                   # a host that did not resolve keeps its last good addresses
        addrs += [*login_addrs(c)[0], *login_addrs(c)[1]]
    addrs = sorted(set(addrs), key=lambda a: (":" in a, a))
    if not addrs:
        return f"Tailscale login allow set: no address resolved for {len(hosts)} host(s); last good list kept"
    _write_list(side_file(c, "tailscale-login.txt"), addrs, "TS_LOGIN_HOSTS resolved by refresh-resolvers")
    v6 = sum(1 for a in addrs if ":" in a)
    return (f"Tailscale login allow set: {len(addrs) - v6} IPv4, {v6} IPv6 from {len(hosts)} host(s)"
            + (f" ({failed} did not resolve)" if failed else ""))


# ------------------------------------------------------------------------------ per-device connection check --
# Every tailnet device the collector watches gets a CHECK_WINDOW_MIN evaluation window whenever it comes online or
# starts sending forwarded traffic; while it stays online, a new window opens after each verdict:
#   PASS        forwarded traffic AND Pi-hole lookups from it (or from PROXY_CLIENTS while it was active) AND no bypass
#   FAIL        forwarded traffic but no lookups (its DNS goes elsewhere, or is broken), or any bypass evidence
#   NOT-ROUTED  online but no forwarded traffic: it is not using this exit node, so this box cannot vouch for it
# Alerts: once per device per verdict change (a first PASS is not pushed; a PASS after FAIL / NOT-ROUTED is).
# QUARANTINE=alert-then-quarantine: a device still FAILing QUARANTINE_GRACE_MIN after its first FAIL has its forwarded
# traffic dropped (nft sets quar4/quar6), except to the tailnet itself; DNS to this host and Tailscale's own control
# traffic are not forwarded traffic, so they keep working. Released automatically on its next PASS, or by
# `apply.sh release HOST|--all`. Never this host, a PROXY_CLIENTS address, or a QUARANTINE_EXEMPT host.
DEVICE_PUBLIC = {"verdict", "verdict_since", "reason", "online", "window_open", "quarantined", "quarantined_at",
                 "os", "device_check", "device_check_at", "exempt", "captive_quarantine", "captive_since",
                 "off_tunnel", "last_release", "names", "grace_until", "hold_verified", "host", "rekeyed_from",
                 "exempt_lapsed", "reauth_wait"}


# Device TAGS (2026-11-28, operator): every screen, push and report names a device only as dev-<10 hex>, an HMAC of its
# host name under a secret key (TAG_KEY_FILE, root and the release user only), so a device name cannot be read off a
# held-devices screen, shoulder-surfed, or guessed by hashing likely names (the key: root and READ_GROUP, beside the
# reports; the release gate runs in that group). The names stay in root-only files; the
# signed release carries the real name, its machine key and the tag (the audit has all three).
_TAG_KEY = {"key": b""}


def load_tag_key(c: dict) -> bytes:
    """The tag key; root creates it once (32 random bytes, 0640 root:READ_GROUP)."""
    p = Path(c["TAG_KEY_FILE"])
    try:
        k = bytes.fromhex(p.read_text().strip())
        if len(k) >= 16:
            return k
    except (OSError, ValueError):
        pass
    if os.geteuid() != 0:
        return b""
    import secrets
    k = secrets.token_bytes(32)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(k.hex() + "\n")
    os.chmod(tmp, 0o640)
    os.chown(tmp, 0, grp.getgrnam(c["READ_GROUP"]).gr_gid)
    os.replace(tmp, p)
    return k


_NAME_TAG: dict = {}      # host / tailnet name (lower) -> that device's tag, filled each pass by evaluate_devices


def tag_of_name(name: str) -> str:
    """The tag of the device known by NAME this pass (its machine-key tag), else the tag of the name itself."""
    return _NAME_TAG.get((name or "").strip().lower()) or tag_of(name)


def device_id(host: str, machine: str) -> str:
    """The device's record key: its Tailscale machine key when known (a rename keeps it), else its host name."""
    return machine if re.fullmatch(r"(?:mkey:[0-9a-f]{64}|n[A-Za-z0-9]{6,40}CNTRL)", machine or "") else host


def tag_of(name: str, key: bytes | None = None) -> str:
    """dev-<10 hex> for a device name (case-insensitive). Without a key, an unkeyed hash (still no name shown)."""
    import hashlib
    import hmac
    k = _TAG_KEY["key"] if key is None else key
    n = (name or "").strip().lower().encode()
    h = hmac.new(k, n, "sha256").hexdigest() if k else hashlib.sha256(b"ctdc-dnsleak-tag\n" + n).hexdigest()
    return "dev-" + h[:10]


def _ts_epoch(v) -> float | None:
    """Tailscale's RFC 3339 KeyExpiry (absent when the device's key expiry is disabled) as epoch seconds."""
    if not v:
        return None
    try:
        return dt.datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def reauth_ok(pe: dict, days: int, now: float) -> tuple[bool, str]:
    """2026-12-03: may an exemption count for this peer? Only while it re-authenticates to Tailscale at least every
    `days` days: its key not expired, key expiry not disabled, and the expiry no further away than `days`."""
    if days <= 0:
        return True, ""
    if pe.get("key_expired"):
        return False, "its Tailscale key has expired (re-authenticate the device)"
    ke = pe.get("key_expiry")
    if not ke:
        return False, "key expiry is disabled for it, so it never re-authenticates"
    if ke - now > days * 86400:
        return False, f"its key expires in {int((ke - now) // 86400)} d, more than EXEMPT_REAUTH_DAYS ({days})"
    return True, ""


def reauthed_since(pe: dict | None, before: float | None) -> tuple[bool, str]:
    """2026-12-03: has this peer re-authenticated to Tailscale since `before` (its key expiry when it went off)? A
    re-authentication issues a new key, so its expiry moves later. Also: the key is live and its user still exists."""
    pe = pe or {}
    ke = pe.get("key_expiry")
    if pe.get("key_expired"):
        return False, "its Tailscale key has expired"
    if not pe.get("user_ok"):
        return False, "its Tailscale user is not on the tailnet"
    if not ke:
        return False, "key expiry is disabled for it, so a re-authentication cannot be seen"
    if before is not None and ke <= before + 60:
        return False, "it has not re-authenticated to Tailscale since it went off"
    return True, "re-authenticated to Tailscale since it went off"


def tailscale_peers(c: dict, raw: dict | None = None):
    """(peers, self_addrs): peers = [{host, os, online, addrs}] whose addresses fall in CLIENTS, from
    `tailscale status --json` (root may run it). (None, set()) when Tailscale is unavailable."""
    if raw is None:
        try:
            r = subprocess.run(["tailscale", "status", "--json"], capture_output=True, text=True, timeout=20)
            raw = json.loads(r.stdout) if r.returncode == 0 else None
        except Exception:
            raw = None
    if not raw:
        return None, set()
    me = set((raw.get("Self") or {}).get("TailscaleIPs") or [])
    users = {str(k) for k in (raw.get("User") or {})}
    out = []
    for pe in (raw.get("Peer") or {}).values():
        addrs = [a for a in pe.get("TailscaleIPs") or [] if in_nets(a, c["CLIENTS"])]
        host = re.sub(r"[^A-Za-z0-9-]", "-", (pe.get("HostName") or "").strip())[:63]
        alias = re.sub(r"[^A-Za-z0-9-]", "-", (pe.get("DNSName") or "").split(".")[0].strip())[:63]
        if addrs and host:
            out.append({"host": host, "os": (pe.get("OS") or "").lower(), "online": bool(pe.get("Online")), "addrs": addrs,
                        "aliases": [alias] if alias and alias.lower() != host.lower() else [],
                        "node": str(pe.get("PublicKey") or pe.get("ID") or ""), "id": str(pe.get("ID") or ""),
                        "key_expiry": _ts_epoch(pe.get("KeyExpiry")), "key_expired": bool(pe.get("Expired")),
                        "user_ok": str(pe.get("UserID", "")) in users if users else False})
    return out, me


# 2026-11-28: `tailscale whois` exposes no machine key for a peer, so a device's identity is its machine key
# when given, else Tailscale's STABLE NODE ID (Node.StableID = status Peer.ID): stable through renames and
# re-logins, new on a reinstall (which, with Tailnet Lock on, needs a trusted signature to join).
def machine_key(addr: str, runner=None) -> str:
    """The peer's Tailscale machine key (stable across re-authentication and renames), or ''."""
    try:
        if runner:
            out = runner(["tailscale", "whois", "--json", addr])
        else:
            r = subprocess.run(["tailscale", "whois", "--json", addr], capture_output=True, text=True, timeout=20)
            out = r.stdout if r.returncode == 0 else ""
        node = json.loads(out or "{}").get("Node") or {}
        return str(node.get("Machine") or node.get("StableID") or "")
    except Exception:
        return ""


def protected(host: str, addrs, c: dict, self_addrs, local=None, names=(), tag: str = "") -> bool:
    """Never quarantined: a QUARANTINE_EXEMPT host (by its host name or its tailnet name), this host's own addresses,
    PROXY_CLIENTS, loopback."""
    if host in c["QUARANTINE_EXEMPT"] or any(a in c["QUARANTINE_EXEMPT"] for a in names) or (tag and tag in c["QUARANTINE_EXEMPT"]):
        return True
    local = local_addresses() if local is None else local
    for a in addrs:
        if a in self_addrs or a in local or in_nets(a, c["PROXY_CLIENTS"]) or a.startswith("127.") or a == "::1":
            return True
    return False


def nft_quarantine(op: str, addrs) -> bool:
    """op 'add' | 'delete' the device's addresses in quar4 / quar6. add is idempotent; deleting a missing one is ignored."""
    ok = True
    for a in addrs:
        s = "quar6" if ":" in a else "quar4"
        r = subprocess.run(["nft", op, "element", "inet", TABLE, s, "{", a, "}"], capture_output=True, text=True, timeout=10)
        if r.returncode != 0 and op == "add":
            ok = False
    return ok


def signed_release(c: dict, host: str, since: float, runner=None, machine: str = "") -> str:
    """The id of a SIGNED captive-portal release for HOST resolved after SINCE, or "". RELEASE_APPROVAL_CMD is run as
    RELEASE_APPROVAL_USER (runuser; never root, never a shell) with `check --host HOST --since EPOCH`; only an exact
    "ok <id>" first line counts. The program must verify the human signature itself (this deployment:
    scripts/captive-release-gate.sh, which re-verifies it with the governance code)."""
    if not c["RELEASE_APPROVAL_CMD"]:
        return ""
    cmd = ["runuser", "-u", c["RELEASE_APPROVAL_USER"], "--", c["RELEASE_APPROVAL_CMD"], "check", "--host", host,
           "--since", str(int(since))] + (["--machine", machine] if re.fullmatch(r"(?:mkey:[0-9a-f]{64}|n[A-Za-z0-9]{6,40}CNTRL)", machine) else [])
    try:
        if runner:
            out = runner(cmd)
        else:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
            out = r.stdout if r.returncode == 0 else ""
    except Exception:
        return ""
    m = re.fullmatch(r"ok ([A-Za-z0-9_-]{4,64})", (out.splitlines() or [""])[0].strip())
    return m.group(1) if m else ""


def request_release(c: dict, host: str, reason: str, runner=None) -> str:
    """File (or find) the pending captive-portal release request for HOST: RELEASE_APPROVAL_CMD `request` as
    RELEASE_APPROVAL_USER. It does nothing until the operator signs it. Returns the request id, or ""."""
    if not c["RELEASE_APPROVAL_CMD"]:
        return ""
    cmd = ["runuser", "-u", c["RELEASE_APPROVAL_USER"], "--", c["RELEASE_APPROVAL_CMD"], "request", "--host", host,
           "--reason", reason[:200], "--filed-by-watch"]
    try:
        if runner:
            out = runner(cmd)
        else:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
            out = r.stdout if r.returncode == 0 else ""
    except Exception:
        return ""
    for line in out.splitlines():
        m = re.match(r"(?:requested|already pending) ([A-Za-z0-9_-]{4,64})(?: for dev-[0-9a-f]{10})?;", line.strip())
        if m:
            return m.group(1)
    return ""


def _held(d: dict) -> bool:
    return bool(d.get("quarantined") or d.get("captive_quarantine"))


def device_check(c: dict, host: str, script: Path, runner=None) -> list:
    """DEVICE_SSH_CHECK=yes: run the vendored dns-lockdown-check.sh on a Linux peer through Tailscale SSH as
    DEVICE_SSH_USER (60 s limit). Keeps only its PASS / FAIL lines."""
    cmd = ["timeout", "60", "tailscale", "ssh", f"{c['DEVICE_SSH_USER']}@{host}", "--", "bash", "-s"]
    try:
        if runner:
            outp = runner(cmd, script.read_text())
        else:
            outp = subprocess.run(cmd, input=script.read_text(), capture_output=True, text=True, timeout=75).stdout
    except Exception as e:
        return [f"FAIL  device check could not run ({type(e).__name__})"]
    lines = [l.strip() for l in outp.splitlines() if l.strip().startswith(("PASS", "FAIL"))]
    return lines[:20] or ["FAIL  device check returned no PASS/FAIL lines"]


def off_tunnel(c: dict, h: str, d: dict, r: dict, addrs, online: bool, fwd: int, last_fwd: float, now: float,
               notify, nft=nft_quarantine, addr_protected=False, requester=None, peer=None):
    """ALWAYS_ON_HOSTS only. An episode starts when a host routed through this box within ROUTED_RECENT_MIN goes
    tailnet-Offline, or stays Online with no forwarded traffic. OFF_TUNNEL_ALERT_MIN later: ONE priority-5 push per
    episode (NTFY_P5_TOPIC). When it comes back (Online + forwarded traffic) after an ALERTED episode it is put in a
    captive-portal hold at once: the quarantine sets, so DNS to this host and Tailscale keep working. The box cannot
    block anything DURING the outage: the device's traffic is not routed here then. Never this host, PROXY_CLIENTS or
    QUARANTINE_EXEMPT. ALWAYS_ON_HOSTS=* means every peer; this host and PROXY_CLIENTS addresses are never watched
    for this at all; a QUARANTINE_EXEMPT host still gets the push but is never held. The P5 goes to every topic in
    NTFY_P5_TOPICS, once per episode."""
    t = tag_of(h)
    name = d.get("host") or h
    if addr_protected or (c["ALWAYS_ON_HOSTS"] != ["*"] and name not in c["ALWAYS_ON_HOSTS"]):
        r.pop("episode", None)
        return
    back = online and fwd > 0
    ep = r.get("episode")
    if not back:
        if ep is None and last_fwd and now - last_fwd <= c["ROUTED_RECENT_MIN"] * 60:
            start = last_fwd if online else max(last_fwd, now - 1)    # offline: from when we first see it offline
            ep = r["episode"] = {"start": now if not online else start, "alerted": False,
                                 "kind": "offline" if not online else "not-routed",
                                 "key_expiry": (peer or {}).get("key_expiry")}   # 2026-12-03: the re-auth baseline
        if ep is not None:
            if not online:
                ep["kind"] = "offline"
            d["off_tunnel"] = {"since": ep["start"], "alerted": ep["alerted"], "kind": ep["kind"]}
            if not ep["alerted"] and now - ep["start"] >= c["OFF_TUNNEL_ALERT_MIN"] * 60:
                ep["alerted"] = True
                d["off_tunnel"]["alerted"] = True
                mins = int((now - ep["start"]) // 60)
                for topic in c["NTFY_P5_TOPICS"]:
                    notify(f"dns-leak-watch: {t} off the tunnel {mins}+ min (captive portal?)",
                           f"{t} has not routed through this box for {mins} min ({'tailnet offline' if ep['kind'] == 'offline' else 'online but not using this exit node'}). "
                           f"Its traffic is NOT protected meanwhile. When it returns it is held until a signed captive-portal "
                           f"release, or until it passes the connection check after {c['CAPTIVE_MIN_HOLD_MIN']} min.", 5,
                           topic)
        return
    if ep is None:
        return
    r.pop("episode", None)
    d.pop("off_tunnel", None)
    if not ep["alerted"]:
        return                                                         # a short blip: nothing to do
    if c.get("REAUTH_ON_RETURN") == "yes":
        # 2026-12-03 (operator): the return check is a Tailscale re-authentication. Done since it went off (key live,
        # user still on the tailnet): not held, exempt or not. Not done: held -- exempt or not -- and lifted the moment
        # the re-authentication shows up (reauth_release), besides the signed and manual releases.
        ok_, why_ = reauthed_since(peer, ep.get("key_expiry"))
        if ok_:
            notify(f"dns-leak-watch: {t} back on the tunnel", f"{t} is routed through this box again: not held.", 4)
            return
        if nft("add", addrs):
            d["captive_quarantine"], d["captive_since"] = True, now
            d["reauth_wait"] = ep.get("key_expiry") or 0
            # 2026-12-03 (operator): stolen-device defence -- the push may reach the held device itself, so it never
            # says what lifts the hold; only someone who already knows the device's check can clear it. The reason is
            # kept in the box's own state (reauth_why, root-only) for the operator.
            d["reauth_why"] = why_
            notify(f"dns-leak-watch: HELD {t}",
                   f"{t} is back after {int((now - ep['start']) // 60)} min off the tunnel. Forwarded traffic held. "
                   f"Operator release: a signed release, or apply.sh release {t}", 5,
                   c["NTFY_P5_TOPICS"][0] if c["NTFY_P5_TOPICS"] else "")
        return
    if d.get("exempt"):
        notify(f"dns-leak-watch: {t} back on the tunnel", f"{t} is routed through this box again (exempt: not held).", 4)
        return
    if now < d.get("grace_until", 0):
        notify(f"dns-leak-watch: {t} back on the tunnel", f"{t} is routed through this box again (released "
               f"{int((now - d.get('last_release', {}).get('at', now)) // 60)} min ago: not held again).", 4)
        return
    if nft("add", addrs):
        d["captive_quarantine"], d["captive_since"] = True, now
        if c["HOLD_NOTICE_TOPIC"]:
            # 2026-11-27 (operator): the hold is announced QUIETLY (priority 1 by default: no sound, no status-bar icon)
            # to a private topic, with the release request already filed. The device's own ctdc-release shortcut signs
            # it: the operator's SSH approval signature and passphrase. Nothing in this push can release anything.
            # 2026-11-28: the push names the device by its tag only.
            rid = (requester or request_release)(c, name, f"auto: held after {int((now - ep['start']) // 60)} min off the tunnel")
            d["release_request"] = rid
            notify(f"{t}: pending", f"{t} is waiting{f' (ref {rid})' if rid else ''}. Run ctdc-release on it to sign.",
                   c["HOLD_NOTICE_PRIORITY"], c["HOLD_NOTICE_TOPIC"])
            return
        notify(f"dns-leak-watch: HELD {t} (troublesome captive portal?)",
               f"{t} is back after {int((now - ep['start']) // 60)} min off the tunnel. Forwarded traffic held; DNS to this "
               f"host and Tailscale keep working. Release: a signed captive-portal release, or automatically once it "
               f"passes the connection check after {c['CAPTIVE_MIN_HOLD_MIN']} min, or: apply.sh release {t}", 5,
               c["NTFY_P5_TOPICS"][0])


def reauth_release(c: dict, d: dict, addrs, peer, now: float, notify, nft=nft_quarantine) -> bool:
    """2026-12-03: lift a hold that waits for a Tailscale re-authentication once one shows up (the key's expiry moved
    later than when the device went off, the key is live, the user still exists). A grace follows, as after a signed
    release."""
    if "reauth_wait" not in d or not d.get("captive_quarantine"):
        return False
    ok_, _ = reauthed_since(peer, d["reauth_wait"])
    if not ok_:
        return False
    nft("delete", addrs)
    d["captive_quarantine"] = False
    d.pop("captive_since", None); d.pop("reauth_wait", None); d.pop("reauth_why", None)
    d["last_release"] = {"at": now, "how": "reauth"}
    d["grace_until"] = now + c["RELEASE_GRACE_MIN"] * 60
    notify(f"dns-leak-watch: released {d.get('tag', '')} (verified)", f"{d.get('tag', '')}: hold lifted.", 4)
    return True


def evaluate_devices(c: dict, state: dict, root: dict, peers, self_addrs, elements, pass_q: dict, classes: dict,
                     now: float, first: bool, notify, nft=nft_quarantine, checker=None, local=None, approver=None,
                     whois=None):
    """One pass of the per-device connection check. elements: (src, dest, proto, port, cnt); classes:
    dest|proto|port -> class; pass_q: Pi-hole queries per client address in this pass. state['devices'] holds host
    names only; root['devices'] and root['elem_last'] hold the addresses (root-only file)."""
    devs = state.setdefault("devices", {})
    rdev = root.setdefault("devices", {})
    elast = root.setdefault("elem_last", {})
    win = c["CHECK_WINDOW_MIN"] * 60
    proxy_q = sum(n for cl, n in pass_q.items() if in_nets(cl, c["PROXY_CLIENTS"]))
    by_src: dict = {}
    for src, dest, proto, port, cnt in elements:
        by_src.setdefault(src, []).append((dest, proto, port, cnt))
    events = []
    # 2026-11-28 (operator): every device record is keyed by its Tailscale MACHINE KEY when known (`tailscale whois`,
    # cached for an hour per address and node key -- a reinstall or re-login is a new node key), so a rename -- About Phone, or the admin console -- keeps its holds, grace,
    # exemption and history. A NEW machine key that turns up under the host or tailnet name of a device that is held
    # and no longer on the tailnet (a reinstall: Tailnet Lock made someone sign it) INHERITS that hold, with a push.
    mkc = root.setdefault("mk_cache", {})
    for k in [k for k, v in mkc.items() if now - v.get("at", 0) >= 86400]:
        del mkc[k]                                           # stale entries go after a day
    plan = []
    for pe in peers:
        a0 = (pe["addrs"] or [""])[0]
        ck = f"{a0}|{pe.get('node', '')}"
        ent = mkc.get(ck) or {}
        if a0 and (not ent.get("mk") or now - ent.get("at", 0) >= 3600):
            got = (whois or machine_key)(a0)
            if got:
                ent = mkc[ck] = {"mk": got, "at": now}
        plan.append((pe, device_id(pe["host"], ent.get("mk", "") or pe.get("id", ""))))
    present = {i for _, i in plan}
    _NAME_TAG.clear()
    for pe, i in plan:
        h, addrs = i, pe["addrs"]
        name, aliases = pe["host"], pe.get("aliases") or []
        if h != name and h not in devs and name in devs and not (devs[name].get("host") or name).startswith("mkey:"):
            devs[h] = devs.pop(name)                       # the record kept under the name until now: same device
            rdev[h] = rdev.pop(name, {})
        if h != name and h not in devs:
            names_now = {name.lower(), *(a.lower() for a in aliases)}
            for k, od in list(devs.items()):
                old_names = {(od.get("host") or k).lower(), *(n.lower() for n in od.get("names") or [])}
                if k in present or not _held(od) or not (names_now & old_names):
                    continue
                nd = devs[h] = {"verdict": None, "online": False, "rekeyed_from": tag_of(k)}
                for f in ("captive_quarantine", "captive_since", "quarantined", "quarantined_at", "fail_since",
                          "release_request"):
                    if f in od:
                        nd[f] = od[f]
                od["captive_quarantine"] = od["quarantined"] = False
                nft("delete", rdev.get(k, {}).get("addrs", []))
                notify(f"dns-leak-watch: RE-KEYED while held: {tag_of(h)}",
                       f"A device with a new Tailscale machine key took the name of {tag_of(k)}, which was held and is "
                       f"gone from the tailnet (a reinstall). The hold moves to the new key {tag_of(h)}: a signed "
                       f"release or apply.sh release clears it.", 5, c["NTFY_P5_TOPICS"][0])
                break
        d = devs.setdefault(h, {"verdict": None, "online": False})
        r = rdev.setdefault(h, {})
        r["addrs"] = addrs
        if h.startswith("mkey:"):
            r["machine"] = h
        d["host"] = name
        d["os"] = pe["os"]
        d["names"] = aliases
        d["tag"] = tag_of(h)
        for n in (name, *aliases):
            _NAME_TAG[n.lower()] = d["tag"]
        d["exempt"] = protected(name, addrs, c, self_addrs, local, d["names"], d["tag"])
        # 2026-12-03: a listed exemption also needs liveness (Tailscale re-authentication); the box's own addresses,
        # PROXY_CLIENTS and loopback stay protected unconditionally
        if d["exempt"] and not protected(name, addrs, {**c, "QUARANTINE_EXEMPT": []}, self_addrs, local):
            ok_, why_ = reauth_ok(pe, c.get("EXEMPT_REAUTH_DAYS", 0), now)
            if not ok_:
                d["exempt"] = False
                if d.get("exempt_lapsed") != why_:
                    notify(f"dns-leak-watch: exemption lapsed: {d['tag']}",
                           f"{d['tag']} is on QUARANTINE_EXEMPT but no longer qualifies; it is watched like any other "
                           f"device. Reason: apply.sh status.", 4, c["NTFY_P5_TOPICS"][0] if c["NTFY_P5_TOPICS"] else "")
                d["exempt_lapsed"] = why_
            else:
                d.pop("exempt_lapsed", None)
        fwd, byp, blk = 0, False, 0
        for a in addrs:
            for dest, proto, port, cnt in by_src.get(a, []):
                k = f"{a}|{dest}|{proto}|{port}"
                last = elast.get(k, 0)
                delta = cnt - last if cnt >= last else cnt
                elast[k] = cnt
                if delta > 0:
                    fwd += delta
                    cl = classes.get(f"{dest}|{proto}|{port}")
                    if cl in BYPASS:
                        byp = True
                    elif cl == "blocked":                  # BLOCK=yes rejected it: an attempt that got nowhere
                        blk += delta
        q = sum(pass_q.get(a, 0) for a in addrs) + (proxy_q if fwd else 0)
        # 2026-11-28: a hold is VERIFIED when the device is online on the tailnet AND still sends its traffic through
        # this box (recorded, then dropped) within the last 15 minutes: proof it is held, not just off the tunnel
        if d.get("captive_quarantine") or d.get("quarantined"):
            if pe["online"] and fwd > 0:
                r["hold_seen_at"] = now
            d["hold_verified"] = bool(pe["online"] and now - r.get("hold_seen_at", 0) <= 15 * 60)
        else:
            d.pop("hold_verified", None)
            r.pop("hold_seen_at", None)
        was_online, d["online"] = d.get("online", False), pe["online"]
        last_fwd = r.get("last_fwd_at", 0)
        if fwd > 0 and pe["online"]:
            r["last_fwd_at"] = now
        if first:
            continue                                                  # baseline: counters recorded, no windows
        addr_prot = protected(h, addrs, {**c, "QUARANTINE_EXEMPT": []}, self_addrs, local)
        off_tunnel(c, h, d, r, addrs, pe["online"], fwd, last_fwd, now, notify, nft, addr_prot, peer=pe)
        reauth_release(c, d, addrs, pe, now, notify, nft)
        if not pe["online"]:
            d["window_open"] = False
            r.pop("win", None)
            continue
        w = r.get("win")
        if w is None and (not was_online or fwd > 0 or not r.get("evaluated")):
            w = r["win"] = {"start": now, "fwd": 0, "q": 0, "bypass": False, "blocked": 0}
            d["window_open"] = True
            if c["DEVICE_SSH_CHECK"] == "yes" and pe["os"] == "linux" and now - d.get("device_check_at", 0) >= 6 * 3600:
                run_check = checker or (lambda host: device_check(c, host, Path(__file__).with_name("dns-lockdown-check.sh")))
                d["device_check"], d["device_check_at"] = run_check(h), now
        if w is None:
            continue
        w["fwd"] += fwd
        w["q"] += q
        w["bypass"] = w["bypass"] or byp
        w["blocked"] = w.get("blocked", 0) + blk
        if now - w["start"] >= win:                                    # window end: the verdict
            if w["fwd"] == 0:
                verdict, reason = "NOT-ROUTED", "online, but no traffic through this exit node"
            elif w["bypass"]:
                verdict, reason = "FAIL", "DNS bypass evidence (plain DNS elsewhere, 853, or a known DoH resolver)"
            elif w["q"] == 0:
                verdict, reason = "FAIL", "traffic through this exit node but no Pi-hole lookups (DNS elsewhere, or broken)"
            else:
                verdict, reason = "PASS", f"{w['fwd']} connection(s), {w['q']} lookup(s), no bypass" + (
                    f"; {w['blocked']} bypass attempt(s) BLOCKED" if w.get("blocked") else "")
            r["evaluated"] = True
            r["win"] = {"start": now, "fwd": 0, "q": 0, "bypass": False, "blocked": 0}   # rolling: the next window starts now
            prev = d.get("verdict")
            if verdict != prev:
                d["verdict_since"] = now
                if not (verdict == "PASS" and prev is None):
                    events.append((h, verdict, reason, prev))
            d["verdict"], d["reason"] = verdict, reason
            if verdict == "FAIL":
                d.setdefault("fail_since", now)
            else:
                d.pop("fail_since", None)
            if verdict == "PASS" and d.get("quarantined"):
                d["quarantined"] = False
                if not _held(d):
                    nft("delete", addrs)
                d["last_release"] = {"at": now, "how": "auto", "why": "passed the connection check"}
                notify(f"dns-leak-watch: released {d['tag']} (auto)", f"{d['tag']} passed the connection check; quarantine lifted.", 4)
        # Grace is checked on EVERY pass: a device whose last verdict was FAIL and whose current window still shows no
        # sign of passing (traffic with lookups and no bypass) is quarantined QUARANTINE_GRACE_MIN after its first FAIL.
        w = r["win"]
        still_failing = w["bypass"] or (w["fwd"] > 0 and w["q"] == 0) or w["fwd"] == 0
        if (c["QUARANTINE"] == "alert-then-quarantine" and d.get("verdict") == "FAIL" and still_failing
                and not d.get("quarantined") and not d["exempt"] and "fail_since" in d and now >= d.get("grace_until", 0)
                and now - d["fail_since"] >= c["QUARANTINE_GRACE_MIN"] * 60):
            if nft("add", addrs):
                d["quarantined"], d["quarantined_at"] = True, now
                notify(f"dns-leak-watch: QUARANTINED {d['tag']}", f"{d['tag']} still failing {c['QUARANTINE_GRACE_MIN']} min after its "
                       f"first FAIL ({d.get('reason', '')}). Forwarded traffic dropped; DNS to this host and Tailscale keep "
                       f"working. Released on its next PASS, or: apply.sh release {d['tag']}", 5)
    for h, d in devs.items():                                          # captive holds: signed or auto release
        if not d.get("captive_quarantine"):
            continue
        addrs = rdev.get(h, {}).get("addrs", [])
        since = d.get("captive_since", now)
        how = why = ""
        aid = signed_release(c, d.get("host") or h, since, approver, machine=rdev.get(h, {}).get("machine", ""))
        for name in list(d.get("names") or []):                 # a release filed under the tailnet name counts too
            if aid:
                break
            aid = signed_release(c, name, since, approver)
        if aid:
            how, why = "signed", f"signed captive-portal release {aid}"
        elif ("reauth_wait" not in d                            # 2026-12-03: a re-auth hold is never timed out
              and d.get("verdict") == "PASS" and d.get("verdict_since", 0) >= since
              and now - since >= c["CAPTIVE_MIN_HOLD_MIN"] * 60):
            how, why = "auto", f"passed the connection check, held {int((now - since) // 60)} min"
        if how:
            d["captive_quarantine"] = False
            d.pop("reauth_wait", None); d.pop("reauth_why", None)
            if how == "signed":                                 # a human released THIS device: every hold on it goes
                d["quarantined"] = False
                d.pop("fail_since", None)
                rdev.get(h, {}).pop("episode", None)
                d.pop("off_tunnel", None)
                d["grace_until"] = now + c["RELEASE_GRACE_MIN"] * 60
            if not _held(d):
                nft("delete", addrs)
            d["last_release"] = {"at": now, "how": how, "why": why}
            left = " Still QUARANTINED (failing the connection check): it is held until it passes, or apply.sh release." \
                if _held(d) else ""
            t = d.get("tag") or tag_of(h)
            notify(f"dns-leak-watch: released {t} ({how})" if not left else f"dns-leak-watch: {t} STILL HELD",
                   f"{t}: captive-portal hold lifted: {why}.{left}", 4)
    for h, d in devs.items():                                          # re-assert after a table reload
        if _held(d) and rdev.get(h, {}).get("addrs"):
            nft("add", rdev[h]["addrs"])
    for h, verdict, reason, prev in events:
        t = tag_of(h)
        notify(f"dns-leak-watch: {t} {verdict}", f"{t}: {verdict} (was {prev or 'unchecked'}): {reason}.",
               4 if verdict != "PASS" else 3)
    return events


def release(c: dict, host: str, nft=nft_quarantine) -> int:
    """Manual escape: lift the quarantine on HOST, or on every device for --all."""
    out = Path(c["OUT_DIR"])
    with _locked(out):
        sp, rp = out / "state.json", out / "root-state.json"
        state = json.loads(sp.read_text()) if sp.exists() else {}
        root = json.loads(rp.read_text()) if rp.exists() else {}
        devs = state.get("devices", {})
        _TAG_KEY["key"] = load_tag_key(c)
        want = host.lower()
        hosts = [h for h, d in devs.items() if _held(d) and (host == "--all" or want in
                 ((d.get("host") or h).lower(), tag_of(h), *(n.lower() for n in d.get("names") or [])))]
        now = time.time()
        for h in hosts:
            nft("delete", root.get("devices", {}).get(h, {}).get("addrs", []))
            d = state["devices"][h]
            d["quarantined"] = d["captive_quarantine"] = False
            d.pop("reauth_wait", None); d.pop("reauth_why", None)
            d.pop("fail_since", None)                      # a new grace period starts from the next FAIL
            d.pop("off_tunnel", None)
            root.get("devices", {}).get(h, {}).pop("episode", None)   # a release while it is off the tunnel: not re-held
            d["grace_until"] = now + c["RELEASE_GRACE_MIN"] * 60
            d["last_release"] = {"at": time.time(), "how": "manual", "why": "apply.sh release"}
            push(c, f"dns-leak-watch: released {tag_of(h)} (manual)", f"{tag_of(h)}: every hold lifted by apply.sh release.", 4)
        _write_private(sp, json.dumps(state), 0, 0o600)
        if hosts:                                          # root-only, 0600, like the run's own save
            tmp = rp.with_suffix(".tmp")
            tmp.write_text(json.dumps(root))
            os.chmod(tmp, 0o600)
            os.replace(tmp, rp)
        held = sorted(tag_of(h) for h, d in devs.items() if _held(d))
    print(f"dns-leak-watch: released {len(hosts)} device(s)" + (f": {', '.join(tag_of(h) for h in hosts)}" if hosts else
          f" (no held device by that name; held now: {', '.join(held) or 'none'})"))
    return 0 if hosts or host == "--all" else 1


def forget(c: dict, host: str, peers=None, nft=nft_quarantine) -> int:
    """2026-11-28: remove a device record that no longer matches anything on the tailnet: a record kept under an old
    name (the phone renamed before records moved to node IDs), or a removed device. Refused for any record whose node
    ID or name is on the live tailnet: a live device's record is not forgettable, only releasable."""
    out = Path(c["OUT_DIR"])
    if peers is None:
        peers, _ = tailscale_peers(c)
    if peers is None:
        print("dns-leak-watch: Tailscale could not be read; nothing forgotten")
        return 1
    with _locked(out):
        _TAG_KEY["key"] = load_tag_key(c)
        sp, rp = out / "state.json", out / "root-state.json"
        state = json.loads(sp.read_text()) if sp.exists() else {}
        root = json.loads(rp.read_text()) if rp.exists() else {}
        devs = state.get("devices", {})
        want = host.lower()
        hits = [k for k, d in devs.items()
                if want in ((d.get("host") or k).lower(), tag_of(k), *(n.lower() for n in d.get("names") or []))]
        live_ids = {p.get("id") for p in peers if p.get("id")}
        # names of live devices that have NO node-ID record yet: only those make a name-keyed record live. A name-keyed
        # record beside the live device's own node-ID record is a leftover duplicate (2026-11-28: the pre-rename record
        # still carried the phone's live tailnet name, and forget refused it).
        live_names = {n.lower() for p in peers if p.get("id") not in devs
                      for n in (p["host"], *(p.get("aliases") or []))}
        if not hits:
            print("dns-leak-watch: no device record by that name or tag")
            return 1
        gone = []
        for k in hits:
            d = devs[k]
            names = {(d.get("host") or k).lower(), *(n.lower() for n in d.get("names") or [])}
            by_id = device_id("", k) == k                  # a record keyed by a node ID / machine key, not a name
            if (k in live_ids) if by_id else bool(names & live_names):
                print(f"dns-leak-watch: {tag_of(k)} is a LIVE device on the tailnet; not forgotten (release it instead)")
                continue
            nft("delete", root.get("devices", {}).get(k, {}).get("addrs", []))
            devs.pop(k, None)
            root.get("devices", {}).pop(k, None)
            gone.append(tag_of(k))
        _write_private(sp, json.dumps(state), 0, 0o600)
        tmp = rp.with_suffix(".tmp")
        tmp.write_text(json.dumps(root))
        os.chmod(tmp, 0o600)
        os.replace(tmp, rp)
    print("dns-leak-watch: forgotten: " + (", ".join(gone) if gone else "none"))
    return 0 if gone else 1


def device_summary(state: dict, now: float) -> list:
    devs = state.get("devices", {})
    if not devs:
        return []
    L = ["== CONNECTION CHECK (per tailnet device; PASS = traffic through this box with Pi-hole lookups and no bypass)"]
    for h, d in sorted(devs.items()):
        v = d.get("verdict") or ("offline" if not d.get("online") else "checking")
        extra = (" QUARANTINED" if d.get("quarantined") else "") + (" HELD(captive portal)" if d.get("captive_quarantine") else "")
        if d.get("quarantined") or d.get("captive_quarantine"):
            extra += " (verified: online, routed, dropped)" if d.get("hold_verified") else " (not verified: not routed here now)"
        if d.get("off_tunnel"):
            extra += f" OFF-TUNNEL since {_ts(d['off_tunnel']['since'])}"
        extra = extra or (" (exempt)" if d.get("exempt") else "")
        L.append(f"  {d.get('tag') or tag_of(h):<16} {v:<11}{extra}  {d.get('reason', '')}")
        for line in d.get("device_check", [])[:8]:
            L.append(f"      on-device: {line}")
    return L + [""]


@contextlib.contextmanager
def _locked(out: Path):
    out.mkdir(parents=True, exist_ok=True)
    with open(out / ".lock", "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        yield


def rdns(addr: str) -> str:
    try:
        r = subprocess.run(["dig", "+short", "+time=1", "+tries=1", "-x", addr, "@127.0.0.1"],
                           capture_output=True, text=True, timeout=4)
        return (r.stdout.split() or [""])[0].rstrip(".")
    except Exception:
        return ""


def _ts(t: float, fmt="%m-%d %H:%MZ") -> str:
    return dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime(fmt)


def class_totals(state: dict) -> dict:
    tot = {k: {"destinations": 0, "connections": 0} for k in BYPASS + HARD + CONTEXT + ("lookup",)}
    for v in state.get("seen", {}).values():
        t = tot.setdefault(v["class"], {"destinations": 0, "connections": 0})
        t["destinations"] += 1
        t["connections"] += v.get("conns", 0)
    return tot


def latest_json(state: dict, c: dict, counters: dict, now: float, resolvers) -> dict:
    """The stable machine-readable output (schema 1). "hardcoded" is this tool's finding; "bypass_evidence" is the
    raw material DNS anomaly watch classifies and alerts on."""
    keep = now - FINDINGS_KEEP_DAYS * 86400
    hard, byp = [], []
    for key, v in state.get("seen", {}).items():
        if v["first"] < keep or v["class"] not in BYPASS + ("hardcoded",):
            continue
        d, p, port = key.split("|")
        row = {"key": f"{v['class']}|{key}", "class": v["class"], "dest": d, "proto": p, "port": int(port),
               "first_seen": v["first"], "conns": v.get("conns", 0), "name": v.get("name", ""),
               "later_name": v.get("later_name", ""), "rdns": v.get("rdns", ""), "host": tag_of_name(v["host"]) if v.get("host") else "",
               "blocked": bool(v.get("blocked"))}
        (byp if v["class"] in BYPASS else hard).append(row)
    for lst in (hard, byp):
        lst.sort(key=lambda f: -f["first_seen"])
    tot = class_totals(state)
    return {"schema": SCHEMA, "tool": "dns-leak-watch", "generated": now, "since": state.get("since"),
            "clients": [str(n) for n in c["CLIENTS"]], "index_hours": c["INDEX_HOURS"],
            "resolver_list": {"loaded": resolvers is not None, "entries": len(resolvers or [])},
            "enforce": {"block": c["BLOCK"] == "yes", "blocked_attempts": sum(1 for v in state.get("seen", {}).values() if v.get("blocked"))},
            "infra": {"destinations": tot["infra"]["destinations"], "connections": tot["infra"]["connections"]},
            "learned_resolvers": state.get("learned_count", 0),
            "dns_destinations": sorted(({"dest": k.split("|")[0], "proto": k.split("|")[1], "port": int(k.split("|")[2]),
                                         "conns": v["conns"], "hosts": {tag_of_name(h): n for h, n in v.get("hosts", {}).items()}, "first_seen": v["first"]}
                                        for k, v in state.get("dnsdst", {}).items()), key=lambda r: -r["conns"])[:200],
            "counters": counters, "classes": tot,
            "devices": {tag_of(h): {**{k: v for k, v in d.items() if k in DEVICE_PUBLIC and k not in ("names", "tag", "host")},
                                    "match": sorted({tag_of(h), *(tag_of(n) for n in [d.get("host") or h, *(d.get("names") or [])])})}
                        for h, d in state.get("devices", {}).items()},
            "shared_address": sum(1 for v in state.get("seen", {}).values() if v.get("shared")),
            "proxy_clients": [str(n) for n in c["PROXY_CLIENTS"]],
            "hardcoded": {"destinations": tot["hardcoded"]["destinations"], "connections": tot["hardcoded"]["connections"],
                          "findings": hard[:500]},
            "bypass_evidence": {"destinations": sum(tot[k]["destinations"] for k in BYPASS),
                                "connections": sum(tot[k]["connections"] for k in BYPASS),
                                "dnslock_redirect_total": state.get("redirect_total", 0),
                                "dnslock_redirect_last_delta": state.get("redirect_delta", 0),
                                "findings": byp[:500]}}


def summary_text(state: dict, counters: dict, now: float, resolvers) -> str:
    seen = state.get("seen", {})
    tot = class_totals(state)
    rows = lambda classes: sorted(((k, v) for k, v in seen.items() if v["class"] in classes), key=lambda kv: -kv[1].get("conns", 0))

    def fmt(k, v):
        d, p, port = k.split("|")
        extra = v.get("name") or (f"(later answered: {v['later_name']})" if v.get("later_name") else "")
        label = "shared-address" if v.get("shared") else v["class"]
        return f"  {v.get('conns', 0):6d}  {_ts(v['first'])}  {label:<14} {p}/{port:<5} {d:<40} {extra} {v.get('rdns', '')}".rstrip()

    nb = sum(tot[k]["destinations"] for k in BYPASS)
    L = [f"dns-leak-watch summary at {_ts(now, '%Y-%m-%d %H:%MZ')} (since {state.get('since', '?')})",
         f"destinations: {len(seen)}   HARD-CODED: {tot['hardcoded']['destinations']}   "
         f"other-client: {tot['other-client']['destinations']}   cached-stale: {tot['cached-stale']['destinations']}   "
         f"normal lookups: {tot['lookup']['destinations']}   (bypass evidence: {nb}, reported by DNS anomaly watch)",
         "new connections counted: " + ", ".join(f"{k[2:] if k.startswith('c_') else k} {v if v is not None else '-'}" for k, v in counters.items()),
         f"encrypted-resolver list: {'%d entries' % len(resolvers) if resolvers is not None else 'NOT LOADED (the resolver timer has not run yet)'}"
         f"   learned hard-coded resolvers: {state.get('learned_count', 0)}",
         f"forward defense (BLOCK): {'ON' if state.get('block') else 'off (detection only)'}"
         + (f"   blocked attempts: {sum(1 for v in seen.values() if v.get('blocked'))} destination(s)" if state.get("block") else ""),
         ""] + device_summary(state, now) + dnsdst_summary(state) + [
         f"== HARD-CODED IP: no DNS answer to anyone in the last {state.get('index_hours', '?')} h gave this address"]
    L += [fmt(k, v) for k, v in rows(("hardcoded",))[:80]] or ["  (none)"]
    n_shared = sum(1 for v in seen.values() if v.get("shared"))
    L += ["", f"-- context, never alerted: other-client (answered, but only for other clients' lookups; {n_shared} of them "
              "on a shared CDN/cloud address) and cached-stale (answered for this device before the window)"]
    L += [fmt(k, v) for k, v in rows(("other-client", "cached-stale"))[:60]] or ["  (none)"]
    L += ["", "-- known infrastructure, never alerted (Tailscale relays: reached by address by design)"]
    L += [fmt(k, v) for k, v in rows(("infra",))[:40]] or ["  (none)"]
    L += ["", "-- real-time media, never alerted (UDP to a high port with no DNS answer: call media relays learn their "
              "address from the call server, not DNS)"]
    L += [fmt(k, v) for k, v in rows(("media",))[:40]] or ["  (none)"]
    if state.get("ech_names"):
        L += ["", f"-- ECH-capable names this tailnet looked up: {len(state['ech_names'])} (their TLS hides the site name"
                  " on the wire; Pi-hole still filtered the lookup itself)"]
        L += [f"  {n}" for n in state["ech_names"][:20]]
    L += ["", "-- normal lookups, by name (connections)"]
    by = {}
    for k, v in rows(("lookup",)):
        by[v["name"]] = by.get(v["name"], 0) + v.get("conns", 0)
    L += [f"  {n:6d}  {name}" for name, n in sorted(by.items(), key=lambda kv: -kv[1])[:60]]
    return "\n".join(L) + "\n"


def dnsdst_summary(state: dict) -> list:
    d = state.get("dnsdst", {})
    if not d:
        return []
    L = ["== DNS SENT STRAIGHT TO AN OUTSIDE RESOLVER (seen before the dns-lock redirect; port 53 was answered by"
         " Pi-hole anyway, 853/8853 rejected when BLOCK=yes)"]
    for k, v in sorted(d.items(), key=lambda kv: -kv[1]["conns"])[:40]:
        dest, p_, port = k.split("|")
        hosts = ", ".join(f"{tag_of_name(h)} {n}" for h, n in sorted(v.get("hosts", {}).items(), key=lambda kv: -kv[1])[:4])
        L.append(f"  {v['conns']:6d}  {_ts(v['first'])}  {p_}/{port:<5} {dest:<40} from {hosts}")
    return L + [""]


def push(c: dict, title: str, msg: str, priority: int = 3, topic: str = ""):
    topic = topic or c["NTFY_TOPIC"]
    if not (c["NTFY_URL"] and topic):
        return
    req = urllib.request.Request(f"{c['NTFY_URL'].rstrip('/')}/{topic}", data=msg.encode()[:3500],
                                 headers={"Title": title, "Priority": str(priority)})
    if c["NTFY_TOKEN_FILE"]:
        try:
            tok = Path(c["NTFY_TOKEN_FILE"]).read_text().strip()
            if tok:
                req.add_header("Authorization", f"Bearer {tok}")
        except OSError:
            pass
    try:
        urllib.request.urlopen(req, timeout=8).close()
    except Exception as e:
        print(f"dns-leak-watch: push failed (non-fatal): {type(e).__name__}")


def _own(path: Path, gid: int):
    if os.geteuid() == 0:                                  # root in production; tests run unprivileged
        os.chown(path, 0, gid)


def _write_private(path: Path, text: str, gid: int, mode: int = 0o640):
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text)
    os.chmod(tmp, mode)
    _own(tmp, gid)
    os.replace(tmp, path)


def run(c: dict, now: float | None = None, elements=None, counters=None, resolvers="load", ts_raw=None,
        nft=nft_quarantine, checker=None, local=None, approver=None, dnsdst=None, adder=None, whois=None) -> dict:
    now = now or time.time()
    with _locked(Path(c["OUT_DIR"])):
        return _run(c, now, elements, counters, resolvers, ts_raw, nft, checker, local, approver, dnsdst, adder, whois)


def _run(c, now, elements, counters, resolvers, ts_raw, nft, checker, local, approver, dnsdst=None, adder=None,
         whois=None) -> dict:
    if whois is None and ts_raw is not None:               # a supplied tailnet (tests): no live whois either
        whois = lambda addr: ""
    out = Path(c["OUT_DIR"])
    out.mkdir(parents=True, exist_ok=True)
    gid = grp.getgrnam(c["READ_GROUP"]).gr_gid
    os.chmod(out, 0o750)
    _own(out, gid)
    _TAG_KEY["key"] = load_tag_key(c)
    sp = out / "state.json"                                # device names: root only, 0600 (2026-11-28)
    state = json.loads(sp.read_text()) if sp.exists() else {}
    rp = out / "root-state.json"                           # device addresses and the Pi-hole index: root only, 0600
    root = json.loads(rp.read_text()) if rp.exists() else {}
    if "index" in state and "index" not in root:
        root["index"] = state["index"]
    state.pop("index", None)
    first = not state
    state.setdefault("since", _ts(now, "%Y-%m-%d %H:%MZ"))
    state["index_hours"] = c["INDEX_HOURS"]
    if resolvers == "load":
        resolvers = load_resolvers(c["RESOLVER_LIST"])
    infra = load_resolvers(c["INFRA_LIST"]) or []
    blocked = load_resolvers(str(side_file(c, "blocked-resolvers.txt"))) or []
    domains = load_names(side_file(c, "resolver-domains.txt"))
    idx = Index(root.get("index"))
    update_index(idx, Path(c["PIHOLE_LOG"]), now, first)
    idx.prune(now)
    if elements is None:
        elements = []
        for s in ("seen4", "seen6"):
            elements += parse_set_json(nft_json("list", "set", "inet", TABLE, s))
        if dnsdst is None:
            dnsdst = []
            for s in ("dnsdst4", "dnsdst6"):
                with contextlib.suppress(Exception):     # an older table without the pre_dns sets: skipped
                    dnsdst += parse_set_json(nft_json("list", "set", "inet", TABLE, s))
    dnsdst = [e if len(e) == 5 else ("",) + tuple(e) for e in (dnsdst or [])]
    for key, v in state.get("seen", {}).items():         # a relay first seen before the infra list knew it
        if v["class"] in HARD and in_nets(key.split("|")[0], infra):
            v["class"], v["name"] = "infra", v.get("name") or "Tailscale relay"
    if counters is None:
        counters = read_counters(c)
    red = counters.get("dnslock_redirect")
    if red is not None:                                    # the dns-lock table is optional (absent = skipped)
        prev = state.get("redirect_last")
        if prev is not None:
            state["redirect_delta"] = red - prev if red >= prev else red
            state["redirect_total"] = state.get("redirect_total", 0) + state["redirect_delta"]
        state["redirect_last"] = red
    elements = [e if len(e) == 5 else ("",) + tuple(e) for e in elements]   # (src, dest, proto, port, cnt)
    peers, self_addrs = tailscale_peers(c, ts_raw) if (c["TAILNET"] == "yes" or ts_raw is not None) else (None, set())
    devmap = {pe["host"]: pe["addrs"] for pe in peers or []}
    hostof = {a: h for h, al in devmap.items() for a in al}
    new = process(elements, idx, state, c, resolvers, now, devmap, hostof, infra, blocked)
    process_dnsdst(dnsdst, state, now, hostof)
    lp = out / "learned-resolvers.json"
    learned = json.loads(lp.read_text()) if lp.exists() else {}
    learned_pairs = learn(state, learned, now)
    new_learned = [a for a, _ in learned_pairs]
    direct = [a for a, o in learned_pairs if o == "direct"]
    to_block = []
    for a in new_learned:
        sh = shared_names(a, idx, domains, now, c["INDEX_HOURS"])
        learned[a]["block"] = blockable(a, infra) and not sh
        learned[a]["shared"] = sh[:5]
        if c["BLOCK"] == "yes" and learned[a]["block"] and not in_nets(a, blocked):
            to_block.append(a)
    if to_block:
        ok = (adder or nft_add_blocked)(to_block)
        for a in to_block:
            learned[a]["blocked_live"] = bool(ok)
    if direct and not first:                               # forwarded ones are DNS anomaly watch's to alert on
        push(c, f"dns-leak-watch: {len(direct)} hard-coded resolver(s) learned",
             "; ".join(f"{a} via {','.join(learned[a]['via'])}" + (f" from {','.join(tag_of_name(h) for h in learned[a]['hosts'][:3])}" if learned[a]["hosts"] else "")
                       + (" BLOCKED" if a in to_block else (" (shared address: not blocked)" if learned[a]["shared"] else ""))
                       for a in direct[:6]) + f". {out}/summary.txt", 3)
    _write_private(lp, json.dumps(learned, indent=1), gid)
    state["learned_count"] = len(learned)
    if peers is not None:
        classes = {k: ("blocked" if v.get("blocked") else v["class"]) for k, v in state.get("seen", {}).items()}
        evaluate_devices(c, state, root, peers, self_addrs, elements, idx.pass_q, classes, now, first,
                         lambda ti, m, pr=3, tp="": push(c, ti, m, pr, tp), nft, checker, local, approver, whois)
    if c["RDNS"] == "yes":
        for cls, d, p, port, _ in [n for n in new if n[0] in BYPASS + ("hardcoded", "other-client")][:20]:
            state["seen"][f"{d}|{p}|{port}"]["rdns"] = rdns(d)
    for cls, d, p, port, name in new:
        if cls == "other-client":
            rec = state["seen"][f"{d}|{p}|{port}"]
            rec["shared"] = is_shared(name, rec.get("rdns", ""))
    day = _ts(now, "%Y-%m-%d")
    csvp = out / f"{day}.csv"
    fresh = not csvp.exists()
    with open(csvp, "a", newline="") as fh:
        w = csv.writer(fh)
        if fresh:
            w.writerow(["first_seen_utc", "class", "proto", "dport", "destination", "pihole_name", "rdns_hint"])
        for cls, d, p, port, name in new:
            w.writerow([_ts(now, "%Y-%m-%dT%H:%M:%SZ"), cls, p, port, d, name, state["seen"][f"{d}|{p}|{port}"].get("rdns", "")])
    os.chmod(csvp, 0o640)
    _own(csvp, gid)
    alerted = set(state.get("alerted", []))
    nh = [n for n in new if n[0] == "hardcoded" and f"{n[0]}|{n[1]}|{n[2]}|{n[3]}" not in alerted]
    if not first:                                          # bypass evidence is DNS anomaly watch's to alert on
        if nh:
            push(c, f"dns-leak-watch: {len(nh)} new hard-coded destination(s)",
                 ", ".join(f"{d} {p}/{port}" for _, d, p, port, _ in nh[:8]) + f". {out}/summary.txt", 3)
        if state.get("digest_day") not in (None, day):
            t = class_totals(state)
            push(c, "dns-leak-watch: daily digest",
                 f"hard-coded {t['hardcoded']['destinations']}, other-client {t['other-client']['destinations']}, "
                 f"{len(state.get('seen', {}))} destinations. {out}/summary.txt", 2)
    alerted |= {f"{n[0]}|{n[1]}|{n[2]}|{n[3]}" for n in new if n[0] == "hardcoded"}
    state["alerted"] = sorted(alerted)
    state["digest_day"] = day
    root["index"] = idx.to_json()
    state["counters"] = counters
    state["block"] = c["BLOCK"] == "yes"
    state["ech_names"] = sorted(load_names(Path(c["OUT_DIR"]) / "ech-names.txt"))
    _write_private(out / "summary.txt", summary_text(state, counters, now, resolvers), gid)
    _write_private(out / "latest.json", json.dumps(latest_json(state, c, counters, now, resolvers), indent=1), gid)
    _write_private(sp, json.dumps(state), 0, 0o600)
    tmp = rp.with_suffix(".tmp")
    tmp.write_text(json.dumps(root))
    os.chmod(tmp, 0o600)
    os.replace(tmp, rp)
    return {"new": len(new), "bypass_evidence": len([n for n in new if n[0] in BYPASS]),
            "hardcoded": len([n for n in new if n[0] == "hardcoded"]), "destinations": len(state["seen"]), "first_run": first}


# --------------------------------------------------------------------------------- daily resolver refresh --
def default_iface() -> str:
    try:
        out = subprocess.run(["ip", "route", "show", "default"], capture_output=True, text=True, timeout=5).stdout
    except Exception:
        return ""
    parts = (out.splitlines() or [""])[0].split()
    return parts[parts.index("dev") + 1] if "dev" in parts else ""


def _fetch_cached(c: dict, url: str, fetch, cache_dir: Path):
    """(text, fresh): the body of url, or the last good copy of it when the fetch fails ((None, False) if none)."""
    import hashlib
    cp = cache_dir / (hashlib.sha256(url.encode()).hexdigest()[:16] + ".txt")
    try:
        body = (fetch or (lambda u: urllib.request.urlopen(u, timeout=30).read()))(url)
        text = body.decode("utf-8", "replace") if isinstance(body, bytes) else body
        cache_dir.mkdir(parents=True, exist_ok=True)
        cp.write_text(text)
        return text, True
    except Exception as e:
        print(f"dns-leak-watch: fetch failed ({type(e).__name__}): {url.split('/')[2]}; " + ("last good copy used" if cp.exists() else "no copy"))
        return (cp.read_text() if cp.exists() else None), False


def derp_addresses(text: str) -> set:
    """Every IPv4/IPv6 node address in Tailscale's DERP map JSON (empty on anything unparsable)."""
    try:
        doc = json.loads(text)
    except (TypeError, ValueError):
        return set()
    out = set()
    for reg in (doc.get("Regions") or {}).values():
        for n in (reg or {}).get("Nodes") or []:
            for k in ("IPv4", "IPv6"):
                v = (n or {}).get(k)
                with contextlib.suppress(ValueError):
                    if v:
                        out.add(str(ipaddress.ip_address(v)))
    return out


def seed_infra(c: dict) -> int:
    """First run only: no INFRA_LIST yet and an INFRA_SEED file exists -> install it as-is. Returns entries seeded."""
    dest, seed = Path(c["INFRA_LIST"]), c["INFRA_SEED"]
    if dest.exists() or not seed or not Path(seed).is_file():
        return 0
    nets, _ = parse_resolvers(Path(seed).read_text())
    _write_list(dest, [str(n.network_address) for n in nets], "pinned seed " + seed)
    return len(nets)


def refresh_infra(c: dict, fetch, cache: Path) -> str:
    """INFRA_LIST = Tailscale's own DERP map (INFRA_CHECK_URL), fetched from Tailscale's control server: every relay it
    lists is kept. The community list (INFRA_URL) is only compared with it: its entries the official map does not carry
    are dropped and reported, so a stale or tampered community list can never silence an alert for an address
    Tailscale does not run. (2026-11-28: keeping only the addresses BOTH lists carry dropped every relay the community
    list had not caught up with yet, and those relays were reported as hard-coded.) Official map unreachable: the last good INFRA_LIST stays (or, on a first run,
    INFRA_SEED, the bundler's pinned submodule copy, is installed as-is). Returns a one-line status."""
    dest = Path(c["INFRA_LIST"])
    comm, _ = _fetch_cached(c, c["INFRA_URL"], fetch, cache) if c["INFRA_URL"] else (None, False)
    off, off_fresh = _fetch_cached(c, c["INFRA_CHECK_URL"], fetch, cache) if c["INFRA_CHECK_URL"] else (None, False)
    official = derp_addresses(off) if off else set()
    if not official:
        n = seed_infra(c)
        if n:
            return f"infra list: official relay map unavailable; seeded {n} from {c['INFRA_SEED']}"
        return "infra list: official relay map unavailable; last good list kept"
    if comm:
        cn = {str(n.network_address) for n in parse_resolvers(comm)[0] if n.num_addresses == 1}
        keep, dropped = sorted(official), sorted(cn - official)
        src = "Tailscale's DERP map, compared with jmaddington/tailscale-ips"
    else:
        keep, dropped, src = sorted(official), [], "Tailscale's DERP map (community list unavailable)"
    _write_list(dest, keep, src)
    return (f"infra list: {len(keep)} Tailscale relay addresses ({src})"
            + (f"; {len(dropped)} community entr(ies) NOT in the official map dropped: {', '.join(dropped[:5])}" if dropped else "")
            + (f"; {len(official - cn)} not yet on the community list" if comm and official - cn else ""))


def _write_list(dest: Path, addrs, source: str):
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".tmp")
    tmp.write_text(f"# written by dns_leak_watch.py refresh-resolvers; source: {source}\n" + "".join(f"{a}\n" for a in addrs))
    os.chmod(tmp, 0o644)
    if os.geteuid() == 0:
        os.chown(tmp, 0, 0)
    os.replace(tmp, dest)


def ech_probe(names, limit: int, resolver=None) -> list:
    """Names whose HTTPS (type 65) record carries an ECH config, asked through this host's own resolver; at most
    `limit` names and about 120 s."""
    out, t0 = [], time.time()
    for n in list(names)[:limit]:
        if time.time() - t0 > 120:
            break
        try:
            r = resolver(n) if resolver else subprocess.run(["dig", "+short", "+time=1", "+tries=1", "HTTPS", n, "@127.0.0.1"],
                                                            capture_output=True, text=True, timeout=3).stdout
        except Exception:
            continue
        if "ech=" in (r or ""):
            out.append(n)
    return out


def refresh_resolvers(c: dict, fetch=None, iface=None, prober=None, loader=None, resolve=None) -> int:
    """The daily refresh (its own timer, root). Skips entirely on a metered default route (METERED_IFACES).
      1 encrypted resolvers, KNOWN: RESOLVER_LIST_URL + RESOLVER_EXTRA_URLS (DoH/DoT/DoQ address lists), each with a
        last-good copy; fewer than RESOLVER_MIN merged entries is refused and the old list kept.
      2 encrypted resolvers, LEARNED: (a) public: the addresses Pi-hole handed out for names on RESOLVER_DOMAINS_URL
        (resolver host names); (b) hard-coded: what the watch recorded apps sending DNS to directly (run).
        Entries unseen for LEARNED_DAYS are dropped.
      RESOLVER_LIST = known + learned (detection). blocked-resolvers.txt = the part BLOCK=yes may reject: never a
      non-global, tailnet or Tailscale-relay address, nor one Pi-hole also answered for ordinary names (shared).
      3 the infra list (refresh_infra).   4 ECH-capable names (ech_probe).   5 BLOCK=yes: reload the nft sets.
      0 (2026-12-06, first, even on a metered route: a few DNS lookups) the Tailscale login allow set (refresh_login),
        reloaded into the live table at once.
    Returns 0 updated / unchanged / skipped, 1 a known-list source failed or was refused (last good kept)."""
    import hashlib
    dest = Path(c["RESOLVER_LIST"])
    out = Path(c["OUT_DIR"])
    cache = out / "sources"
    iface = default_iface() if iface is None else iface
    table_up = loader or (lambda: counter_packets(f"inet {TABLE} c_blocked") is not None)
    print(f"dns-leak-watch: {refresh_login(c, resolve)}")
    metered = {x for x in re.split(r"[ ,]+", c["METERED_IFACES"]) if x}
    if iface and iface in metered:
        print(f"dns-leak-watch: resolver refresh skipped: the default route ({iface}) is metered; lists kept")
        seed_infra(c)                                      # local file only: no network on a metered route
        if c["TS_LOGIN_HOSTS"] and table_up():
            load_sets(c)                                   # the login allow set (resolver sets: the last list)
        return 0
    rc, known, bad = 0, [], 0
    for url in [c["RESOLVER_LIST_URL"]] + c["RESOLVER_EXTRA_URLS"]:
        if not url:
            continue
        text, fresh = _fetch_cached(c, url, fetch, cache)
        rc |= 0 if fresh else 1
        if text:
            nets, b = parse_resolvers(text)
            known += nets
            bad += b
    known = list(dict.fromkeys(known))
    if len(known) < c["RESOLVER_MIN"]:
        print(f"dns-leak-watch: resolver refresh REFUSED: {len(known)} known entries (< RESOLVER_MIN {c['RESOLVER_MIN']}); list kept")
        return 1
    dom_text, _ = _fetch_cached(c, c["RESOLVER_DOMAINS_URL"], fetch, cache) if c["RESOLVER_DOMAINS_URL"] else (None, False)
    domains = {l.split("#", 1)[0].strip().lower().lstrip("*.").rstrip(".") for l in (dom_text or "").splitlines()} - {""}
    if domains:
        dp = side_file(c, "resolver-domains.txt")
        dp.parent.mkdir(parents=True, exist_ok=True)
        dp.write_text("".join(f"{d}\n" for d in sorted(domains)))
        os.chmod(dp, 0o644)
    else:
        domains = load_names(side_file(c, "resolver-domains.txt"))
    infra_msg = refresh_infra(c, fetch, cache)
    infra = load_resolvers(c["INFRA_LIST"]) or []
    now = time.time()
    with _locked(out):
        rp = out / "root-state.json"
        idx = Index((json.loads(rp.read_text()) if rp.exists() else {}).get("index"))
        lp = out / "learned-resolvers.json"
        learned = json.loads(lp.read_text()) if lp.exists() else {}
        cut = now - c["INDEX_HOURS"] * 3600
        for addr, names in idx.answers.items():          # 2a: public resolvers, learned from Pi-hole's answers
            hit = sorted(n for n, t in names.items() if t >= cut and name_in(n, domains))
            if hit:
                e = learned.setdefault(addr, {"first": now, "via": [], "hosts": [], "kind": "public-learned"})
                e["last"] = now
                e["via"] = sorted(set(e["via"]) | {f"pihole:{hit[0]}"})
        learned = {a: e for a, e in learned.items() if e.get("last", e.get("first", 0)) >= now - c["LEARNED_DAYS"] * 86400}
        lnets = []
        for a, e in learned.items():
            with contextlib.suppress(ValueError):
                lnets.append(ipaddress.ip_network(a))
            sh = shared_names(a, idx, domains, now, c["INDEX_HOURS"])
            e["shared"], e["block"] = sh[:5], blockable(a, infra) and not sh
        gid = grp.getgrnam(c["READ_GROUP"]).gr_gid
        out.mkdir(parents=True, exist_ok=True)
        _write_private(lp, json.dumps(learned, indent=1), gid)
        merged = list(dict.fromkeys(known + lnets))
        clean = "".join(f"{n}\n" for n in merged)
        sha = hashlib.sha256(clean.encode()).hexdigest()
        changed = not (dest.exists() and dest.read_text() == clean)
        if changed:
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_suffix(dest.suffix + ".tmp")
            tmp.write_text(clean)
            os.chmod(tmp, 0o644)
            if os.geteuid() == 0:
                os.chown(tmp, 0, 0)
            os.replace(tmp, dest)
        blockset = [n for n in known if blockable(str(n.network_address), infra)
                    and not (n.num_addresses == 1 and shared_names(str(n.network_address), idx, domains, now, c["INDEX_HOURS"]))]
        _write_list(side_file(c, "blocked-resolvers.txt"), [str(n) for n in blockset], "known lists minus local, tailnet, "
                    "Tailscale relays and shared addresses (learned entries are added from learned-resolvers.json)")
        recent = sorted(idx.queries, key=lambda n: -max(idx.queries[n].values()))[:c["ECH_PROBE_MAX"]]
        ech = sorted(set(c["ECH_NAMES"]) | set(ech_probe(recent, c["ECH_PROBE_MAX"], prober))) if c["ECH_PROBE_MAX"] or c["ECH_NAMES"] else []
        _write_private(out / "ech-names.txt", "".join(f"{n}\n" for n in ech), gid)
    print(f"dns-leak-watch: resolver list {'updated' if changed else 'unchanged'}: {len(known)} known ({bad} skipped) + "
          f"{len(learned)} learned ({sum(1 for e in learned.values() if e.get('kind') == 'hard-coded')} hard-coded), "
          f"{len(blockset)} blockable known, sha256 {sha[:16]}")
    print(f"dns-leak-watch: {infra_msg}")
    print(f"dns-leak-watch: ECH-capable names: {len(ech)}")
    if c["BLOCK"] == "yes" or c["TS_LOGIN_HOSTS"]:
        if table_up():
            load_sets(c)                                   # blocked resolvers (BLOCK=yes) and the login allow set
        else:
            print("dns-leak-watch: the table is not loaded; sets load with the fw unit")
    return rc


# --------------------------------------------------------------------------------------- per-device audit --
# 2026-12-06 (operator): a read-only, device-by-device answer to "who resolves through the box". It joins what the
# box already keeps -- this watch's device state (state.json / root-state.json, its Pi-hole index), the device-access
# report (pins and holds, by the same dev-<tag>), Pi-hole FTL's network tables (opened read-only) and the live
# dnsdst4/6 sets (DNS sent straight to an outside resolver) -- into one row per device. Nothing is changed, pushed or
# loaded. Rows and the summary carry tags only: never a name, an address or a hardware address.
AUDIT_COLS = ("tag", "source", "pinned", "via_box", "bypass", "last_lookup_utc", "hold")
FTL_DB = "/etc/pihole/pihole-FTL.db"
DEVACCESS_CONF = "/etc/ctdc-devaccess/devaccess.conf"
DEVACCESS_REPORT = "/var/lib/corporatetraveldc/device-access-firewall.json"


def read_ftl(db: str = FTL_DB):
    """[(hwaddr, ip, lastQuery, numQueries)] from Pi-hole FTL's network tables, opened read-only; None if unreadable.
    (Root reads it directly; dns-anomaly-watch.py, a user service, goes through `sg pihole` for the same access.)"""
    import sqlite3
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
        try:
            return [(str(h or ""), str(ip or ""), float(lq or 0), int(nq or 0)) for h, ip, lq, nq in con.execute(
                "SELECT n.hwaddr, a.ip, n.lastQuery, n.numQueries FROM network n JOIN network_addresses a ON a.network_id = n.id")]
        finally:
            con.close()
    except Exception:
        return None


def devaccess_report_path(conf: str = DEVACCESS_CONF) -> str:
    """The device-access REPORT key (its config is key=value, read, never sourced), else its default."""
    try:
        for line in Path(conf).read_text().splitlines():
            k, _, v = line.strip().partition("=")
            if k.strip() == "REPORT" and v.strip().startswith("/") and ".." not in v.strip().split("/"):
                return v.strip()
    except OSError:
        pass
    return DEVACCESS_REPORT


def _da_hold(state: str) -> str:
    s = state or ""
    if s.startswith("LOCKED"):
        return "devaccess-locked"
    if s.startswith("HELD"):
        return "devaccess-relogin"
    if "dropped" in s:
        return "devaccess-dropped"
    if s.startswith("gate-only"):
        return "devaccess-gate-only"
    return ""


def audit(c: dict, now: float | None = None, ftl="read", dnsdst="read", devaccess="read", local=None) -> tuple[list, str]:
    """(rows, summary). Each row: AUDIT_COLS. ftl / dnsdst / devaccess: injected in tests; "read" = the live sources,
    None = unavailable (columns that depend on it say so)."""
    now = now or time.time()
    out = Path(c["OUT_DIR"])
    _TAG_KEY["key"] = load_tag_key(c)
    rd = lambda p: json.loads(p.read_text()) if p.exists() else {}
    state, root = rd(out / "state.json"), rd(out / "root-state.json")
    devs, rdev = state.get("devices", {}), root.get("devices", {})
    idx = Index(root.get("index"))
    if ftl == "read":
        ftl = read_ftl()
    if dnsdst == "read":
        dnsdst = []
        for s_ in ("dnsdst4", "dnsdst6"):
            with contextlib.suppress(Exception):
                dnsdst += parse_set_json(nft_json("list", "set", "inet", TABLE, s_))
    if devaccess == "read":
        try:
            devaccess = json.loads(Path(devaccess_report_path()).read_text())
        except (OSError, ValueError):
            devaccess = None
    local = local_addresses() if local is None else local
    cut = now - c["INDEX_HOURS"] * 3600
    q_last: dict = {}                                      # client address -> last Pi-hole query (this watch's index)
    for clients in idx.queries.values():
        for cl, t in clients.items():
            q_last[cl] = max(q_last.get(cl, 0), t)
    ftl_ip: dict = {}
    for hw, ip, lq, nq in ftl or []:
        if ip and nq > 0:
            ftl_ip[ip] = max(ftl_ip.get(ip, 0), lq)
    dd_src: dict = {}
    for src, dest, proto, port, cnt in dnsdst or []:
        dd_src.setdefault(src, set()).add(f"{dest}|{proto}|{port}")
    da_peers = {p.get("tag"): p for p in (devaccess or {}).get("peers", []) if p.get("tag")}
    fmt = lambda t: dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%Y-%m-%dT%H:%MZ") if t else "-"
    rows, tailnet_addrs = [], set()
    for h, d in sorted(devs.items()):
        tag = d.get("tag") or tag_of(h)
        addrs = (rdev.get(h) or {}).get("addrs") or []
        tailnet_addrs |= set(addrs)
        names = {(d.get("host") or h).lower(), *(n.lower() for n in d.get("names") or [])}
        last = max([q_last.get(a, 0) for a in addrs] + [ftl_ip.get(a, 0) for a in addrs] + [0])
        ev = {}
        n_dd = len(set().union(*(dd_src.get(a, set()) for a in addrs))) if addrs else 0
        n_dd += sum(1 for v in state.get("dnsdst", {}).values() if any(k.lower() in names for k in v.get("hosts", {})))
        if n_dd:
            ev["dnsdst"] = n_dd
        for v in state.get("seen", {}).values():
            if v.get("class") in BYPASS and (v.get("host") or "").lower() in names and v.get("last", v["first"]) >= cut:
                ev[v["class"]] = ev.get(v["class"], 0) + 1
        byp = " ".join(f"{k}:{n}" for k, n in sorted(ev.items())) or "none"
        # "no": DNS that LEFT the box (a forwarded dns53/dot/doq/doh connection) or a FAIL verdict. dnsdst alone is
        # an attempt: port 53 there was redirected to Pi-hole by dns-lock (it shows in the bypass column only)
        if set(ev) & set(BYPASS) or d.get("verdict") == "FAIL":
            via = "no"
        elif d.get("verdict") == "PASS" or last >= cut:
            via = "yes"
        else:
            via = "unknown"
        hold = [w for w, on in (("quarantine", d.get("quarantined")), ("captive", d.get("captive_quarantine")),
                                ("off-tunnel", d.get("off_tunnel")), ("reauth-wait", d.get("reauth_wait"))) if on]
        dp = da_peers.pop(tag, None)
        if dp and _da_hold(dp.get("state", "")):
            hold.append(_da_hold(dp["state"]))
        pinned = "?" if devaccess is None else ("y" if dp and dp.get("pinned_as") else "n")
        rows.append((tag, "tailnet", pinned, via, byp, fmt(last), "+".join(hold) or "none"))
    for tag, dp in sorted(da_peers.items()):               # on the device-access report, not watched here
        rows.append((tag, "tailnet", "y" if dp.get("pinned_as") else "n", "unknown", "unwatched", "-",
                     _da_hold(dp.get("state", "")) or "none"))
    lan: dict = {}                                         # Pi-hole clients that are neither tailnet nor this box
    for hw, ip, lq, nq in ftl or []:
        if not ip or nq <= 0 or ip in tailnet_addrs or ip in local or lq < now - STALE_HORIZON_DAYS * 86400:
            continue
        try:
            a = ipaddress.ip_address(ip)
        except ValueError:
            continue
        if a.is_loopback or a.is_unspecified or in_nets(ip, [ipaddress.ip_network(r) for r in TAILNET_RANGES]):
            continue
        e = lan.setdefault(tag_of("lan:" + (hw or ip).lower()), {"last": 0, "dd": set()})
        e["last"] = max(e["last"], lq)
        e["dd"] |= dd_src.get(ip, set())
    for tag, e in sorted(lan.items()):
        via = "yes" if e["last"] >= cut else "unknown"
        rows.append((tag, "lan", "n", via, f"dnsdst:{len(e['dd'])}" if e["dd"] else "none", fmt(e["last"]), "none"))
    cnt = lambda col, val: sum(1 for r in rows if r[AUDIT_COLS.index(col)] == val)
    def tags(pred, n=12):
        t = [r[0] for r in rows if pred(r)]
        return ", ".join(t[:n]) + (f" +{len(t) - n}" if len(t) > n else "") if t else "none"
    summary = (f"dns-leak-watch audit: {len(rows)} device(s) ({cnt('source', 'tailnet')} tailnet, {cnt('source', 'lan')} lan); "
               f"via box yes {cnt('via_box', 'yes')}, no {cnt('via_box', 'no')}, unknown {cnt('via_box', 'unknown')}; "
               f"pinned {cnt('pinned', 'y')}; not via box: {tags(lambda r: r[3] == 'no')}; "
               f"held: {tags(lambda r: r[6] != 'none')}"
               + ("" if ftl is not None else "; Pi-hole FTL unreadable")
               + ("" if devaccess is not None else "; device-access report unreadable"))
    return rows, summary


def write_audit(c: dict, rows: list, summary: str, now: float | None = None) -> Path:
    now = now or time.time()
    out = Path(c["OUT_DIR"])
    gid = grp.getgrnam(c["READ_GROUP"]).gr_gid
    text = (f"# dns-leak-watch per-device DNS audit, {_ts(now, '%Y-%m-%d %H:%MZ')} (read-only; tags only)\n"
            f"# {summary}\n" + "\t".join(AUDIT_COLS) + "\n" + "".join("\t".join(r) + "\n" for r in rows))
    p = out / "device-audit.tsv"
    _write_private(p, text, gid, 0o640)
    return p


# ------------------------------------------------------------------------------------------------ diagnose --
def local_addresses() -> set:
    try:
        out = subprocess.run(["ip", "-o", "addr", "show"], capture_output=True, text=True, timeout=5).stdout
    except Exception:
        return set()
    return {f.split("/")[0] for line in out.splitlines() for i, f in enumerate(line.split()) if i == 3}


def diagnose_counts(lines, c: dict, local: set) -> dict:
    """Which kind of client address Pi-hole logs queries from: the watched device, a configured proxy, this host
    (loopback / one of its own addresses), or something else. Counts only; no address is returned."""
    watched, proxy = _mine_fn(c["CLIENTS"]), _mine_fn(c["PROXY_CLIENTS"])
    out = {"watched device (CLIENTS)": 0, "proxy (PROXY_CLIENTS)": 0, "this host (loopback / own address)": 0, "other": 0}
    for line in lines:
        m = QRY.search(line)
        if not m:
            continue
        cl = m.group(2)
        if watched(cl):
            out["watched device (CLIENTS)"] += 1
        elif proxy(cl):
            out["proxy (PROXY_CLIENTS)"] += 1
        elif cl in local or cl.startswith("127.") or cl == "::1":
            out["this host (loopback / own address)"] += 1
        else:
            out["other"] += 1
    return out


def diagnose(c: dict, seconds: int) -> int:
    log = Path(c["PIHOLE_LOG"])
    start = log.stat().st_size if log.exists() else 0
    c0 = counter_packets(f"inet {TABLE} c_new")
    print(f"dns-leak-watch: diagnose: use the watched device now; watching Pi-hole's log for {seconds} s ...", flush=True)
    time.sleep(seconds)
    with open(log, errors="replace") as fh:
        fh.seek(start)
        counts = diagnose_counts(fh, c, local_addresses())
    c1 = counter_packets(f"inet {TABLE} c_new")
    print(f"   new connections from the device in the window: {(c1 - c0) if None not in (c0, c1) else 'n/a (table not loaded)'}")
    for k, v in counts.items():
        print(f"   queries from {k:<38} {v}")
    if counts["watched device (CLIENTS)"] == 0 and counts["this host (loopback / own address)"] + counts["proxy (PROXY_CLIENTS)"] > 0:
        print("   -> the device's DNS reaches Pi-hole through this host (exit-node DNS proxy): put this host's loopback and "
              "tailnet addresses in PROXY_CLIENTS, or other-client will be over-reported")
    elif counts["watched device (CLIENTS)"] > 0:
        print("   -> Pi-hole sees the device's own address: PROXY_CLIENTS can stay empty")
    else:
        print("   -> no queries seen: use the device during the window, or check that its DNS reaches this Pi-hole")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["render-nft", "run", "status", "refresh-resolvers", "check-resolvers", "diagnose", "release", "tag", "forget",
                                    "load-sets", "audit"])
    ap.add_argument("--conf", default="/etc/ctdc-dnsleak/dnsleak.conf")
    ap.add_argument("--file")
    ap.add_argument("--seconds", type=int, default=120)
    ap.add_argument("--host")
    # 2026-12-06 (operator): `release --host --all` was read as two options (a usage error); --all is its own flag
    ap.add_argument("--all", action="store_true")
    a = ap.parse_args(argv)
    if a.cmd == "check-resolvers":
        nets, bad = parse_resolvers(Path(a.file).read_text())
        print(f"dns-leak-watch: resolver list: {len(nets)} entries, {bad} unparsable line(s) skipped")
        return 0 if len(nets) >= 10 else 1
    try:
        c = parse_conf(Path(a.conf).read_text())
    except (OSError, ConfError) as e:
        print(f"dns-leak-watch: config: {e}", file=sys.stderr)
        return 2
    if a.cmd == "render-nft":
        sys.stdout.write(render_nft(c))
        return 0
    if a.cmd == "refresh-resolvers":
        return refresh_resolvers(c)
    if a.cmd == "load-sets":
        return load_sets(c)
    if a.cmd == "forget":                    # root only: drop a STALE device record (gone from the tailnet)
        if not a.host or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,62}", a.host):
            print("dns-leak-watch: forget needs --host NAME or TAG", file=sys.stderr)
            return 2
        return forget(c, a.host)
    if a.cmd == "tag":                       # root only: the tag of the device known by NAME (prints only the tag)
        if not a.host or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,62}", a.host):
            print("dns-leak-watch: tag needs --host NAME", file=sys.stderr)
            return 2
        sp = Path(c["OUT_DIR"]) / "state.json"
        st = json.loads(sp.read_text()) if sp.exists() else {}
        _TAG_KEY["key"] = load_tag_key(c)
        want = a.host.lower()
        hits = [k for k, d in st.get("devices", {}).items()
                if want in ((d.get("host") or k).lower(), *(n.lower() for n in d.get("names") or []))]
        if not hits:
            print("dns-leak-watch: no device by that name")
            return 1
        print("\n".join(sorted(tag_of(k) for k in hits)))
        return 0
    if a.cmd == "release":
        if a.all and not a.host:
            return release(c, "--all")
        if a.all or not a.host or not (a.host == "--all" or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,62}", a.host)):
            print("dns-leak-watch: release needs --host NAME, or --all", file=sys.stderr)
            return 2
        return release(c, a.host)
    if a.cmd == "audit":                     # root only (it reads root's state): read-only, tags only
        rows, summary = audit(c)
        p = write_audit(c, rows, summary)
        print(f"{summary}; rows: {p}")
        return 0
    if a.cmd == "diagnose":
        return diagnose(c, max(10, min(a.seconds, 1800)))
    if a.cmd == "status":
        sp = Path(c["OUT_DIR"]) / "state.json"
        st = json.loads(sp.read_text()) if sp.exists() else {}
        t = class_totals(st)
        print(f"dns-leak-watch: {len(st.get('seen', {}))} destinations; hard-coded {t['hardcoded']['destinations']}; "
              f"bypass evidence {sum(t[k]['destinations'] for k in BYPASS)}; since {st.get('since', '-')}")
        _TAG_KEY["key"] = load_tag_key(c)
        held = [(tag_of(h), d) for h, d in sorted(st.get("devices", {}).items()) if _held(d)]
        print("dns-leak-watch: held: " + (", ".join(
            f"{t_} ({'+'.join(w for w, on in (('captive', d.get('captive_quarantine')), ('quarantine', d.get('quarantined'))) if on)})"
            for t_, d in held) or "none") + "   release: apply.sh release <name or tag>")
        return 0
    r = run(c)
    print(f"dns-leak-watch: {r['new']} new destination(s): {r['hardcoded']} hard-coded, {r['bypass_evidence']} bypass evidence; "
          f"{r['destinations']} total" + (" (first run: baseline, no push)" if r["first_run"] else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
