#!/usr/bin/env python3
"""sni_watch.py -- 2027-01-01 (operator): record the TLS server name (SNI) of every new connection that leaves this
box as a Tailscale exit node, as root.

Why: on 2026-12-31 the Uber driver app kept working through lookalike names (cn-cloudflare.pidetupop.com,
cn-dc1.oojoovae.org) when its own names were blocked. Pi-hole sees only the DNS question. It cannot see which name a
connection actually used, nor a connection made to a cached address with no question first. The SNI in the first
TLS packet (TCP) or in the QUIC Initial packet names the server the app connected to. The operator chose (2027-01-01)
all exit-node devices, 90 days, and the same backup treatment as the LADD tables (local-only, stamped `#`).

Parts:
  * ctdc-sniwatch-capture.service: dumpcap on IFACE with a capture filter (render-bpf): packets FROM the tailnet
    (CLIENT_NETS) TO port 443, TCP and UDP, never to a tailnet address, never from EXCLUDE_SRC (this host). Upload
    direction only, in a ring of RING_FILES files of RING_SECONDS each under RING_DIR (0700 root).
  * ctdc-sniwatch.timer -> this script `run` every 5 minutes:
      - waits for load headroom (common.load_baseline.bringup_bar, LOAD_FALLBACK as its fallback) or skips the run;
        the ring keeps RING_FILES * RING_SECONDS of capture, so a skipped run loses nothing unless the load stays
        high for that long.
      - runs tshark on each CLOSED ring file (never the newest one, never one written in the last 15 s) and keeps
        one row per ClientHello: time, client, destination, port, TCP or QUIC, SNI, ALPN, whether ECH was offered.
        tshark reassembles a ClientHello split over two TCP segments and decrypts the QUIC Initial to read it.
        Then it deletes the file. No payload is ever stored.
      - normalises a client's tailnet IPv6 address to its tailnet IPv4 address (tailscale status), so one device
        has one key, the same key Pi-hole logs.
      - joins Pi-hole (PIHOLE_DB, read-only): the seconds since that client last asked for that SNI, within
        DNS_WINDOW_S, and that query's FTL status. NULL means no question in the window: a cached address or a
        resolver other than Pi-hole.
      - flags rows: 1 destination in FLAG_RANGES, 2 SNI under FLAG_SUFFIXES, 4 the served certificate names
        FLAG_ORG. A row with flag 1 or 4 but without any FLAG_BRAND token in its SNI is "unbranded".
      - fetches the served certificate once per (SNI, destination), at most CERT_MAX_PER_RUN a run, again after
        CERT_REFRESH_DAYS: subject, organisation, issuer, serial, dates, SHA-256, CRL distribution points, and
        whether it verified against the system store.
      - deletes rows older than RETENTION_DAYS.
      - writes OUT_DIR/latest.json (schema 1): 24-hour counts, the flagged SNIs and the unbranded ones.
      - at most hourly, writes OUT_DIR/snapshot/sni.sqlite, a plain copy that the nightly backup can read.
  * DB (SQLite, 0640 root:READ_GROUP, plus a read ACL for each READ_USERS account). The nightly backup
    (scripts/backup/ctdi-backup.sh, the operator's account) snapshots it into the local-only `#` stamp.

  sni_watch.py render-bpf --conf FILE     print the capture filter (validates the conf)
  sni_watch.py capture --conf FILE        exec dumpcap with that filter into the ring (the capture unit)
  sni_watch.py run --conf FILE            one run (root)
  sni_watch.py status --conf FILE         a short summary of latest.json
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import fcntl
import grp
import hashlib
import ipaddress
import json
import os
import re
import socket
import sqlite3
import ssl
import subprocess
import sys
import time
from pathlib import Path

SCHEMA = 1
KEYS = {"IFACE", "CLIENT_NETS", "EXCLUDE_SRC", "PORTS", "RING_DIR", "RING_SECONDS", "RING_FILES", "DB", "OUT_DIR",
        "READ_GROUP", "READ_USERS", "RETENTION_DAYS", "FLAG_RANGES", "FLAG_SUFFIXES", "FLAG_BRAND", "FLAG_ORG",
        "PIHOLE_DB", "DNS_WINDOW_S", "CERT_FETCH", "CERT_SCOPE", "CERT_MAX_PER_RUN", "CERT_TIMEOUT_S",
        "CERT_REFRESH_DAYS", "MAX_FILES_PER_RUN", "LOAD_FALLBACK", "REPO_SRC", "TSHARK", "TAILSCALE", "TRACKER_LIST"}
DEFAULTS = {"IFACE": "tailscale0", "CLIENT_NETS": "100.64.0.0/10,fd7a:115c:a1e0::/48", "EXCLUDE_SRC": "",
            "PORTS": "443", "RING_DIR": "/var/lib/ctdc-sniwatch/ring", "RING_SECONDS": "300", "RING_FILES": "48",
            "DB": "/var/lib/ctdc-sniwatch/sni.db", "OUT_DIR": "/var/lib/ctdc-sniwatch", "READ_GROUP": "root",
            "READ_USERS": "", "RETENTION_DAYS": "90", "FLAG_RANGES": "", "FLAG_SUFFIXES": "", "FLAG_BRAND": "",
            "FLAG_ORG": "", "PIHOLE_DB": "/etc/pihole/pihole-FTL.db", "DNS_WINDOW_S": "900", "CERT_FETCH": "yes",
            "CERT_SCOPE": "all", "CERT_MAX_PER_RUN": "40", "CERT_TIMEOUT_S": "5", "CERT_REFRESH_DAYS": "7",
            "MAX_FILES_PER_RUN": "24", "LOAD_FALLBACK": "24",
            "REPO_SRC": "/opt/corporatetraveldc/private/ctdi-dispatch-internal/src",
            "TSHARK": "/usr/bin/tshark", "TAILSCALE": "/usr/sbin/tailscale",
            "TRACKER_LIST": "/usr/local/libexec/ctdc-sniwatch/tracker-firms.json"}
TAILNET = (ipaddress.ip_network("100.64.0.0/10"), ipaddress.ip_network("fd7a:115c:a1e0::/48"))
# Never a flag range: private, loopback, link-local or unspecified space. The documentation ranges stay allowed
# for tests. The check uses the ipaddress flags, so this file carries no address literals for the public scrub.
DOC = tuple(ipaddress.ip_network(n) for n in ("192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24", "2001:db8::/32"))


def _addr_local(a) -> bool:
    if any(a in d for d in DOC if d.version == a.version):
        return False
    return a.is_private or a.is_loopback or a.is_link_local or a.is_unspecified


def _net_local(n) -> bool:
    """True if any part of n is local space. IPv4 is checked per /24 (the smallest local block is a /24);
    an IPv6 flag range is at most a /28 and every local IPv6 block is larger, so its two ends decide."""
    if n.version == 4 and n.prefixlen < 24:
        return any(_addr_local(s.network_address) for s in n.subnets(new_prefix=24))
    return _addr_local(n.network_address) or _addr_local(n.broadcast_address)
NAME_RE = re.compile(r"^[a-z0-9_-]{1,32}$")
HOST_RE = re.compile(r"^(?=.{1,253}$)([a-z0-9_]([a-z0-9_-]{0,61}[a-z0-9])?\.)*[a-z0-9_]([a-z0-9_-]{0,61}[a-z0-9])?$")
ECH_TYPE = "65037"       # encrypted_client_hello extension
SETTLE_S = 15            # a ring file younger than this may still be written
TSHARK_FIELDS = ("frame.time_epoch", "ip.src", "ipv6.src", "ip.dst", "ipv6.dst", "tcp.srcport", "udp.srcport",
                 "tcp.dstport", "udp.dstport",
                 "tls.handshake.extensions_server_name", "tls.handshake.extensions_alpn_str",
                 "tls.handshake.extension.type")
TSHARK_FILTER = "tls.handshake.type == 1"

DDL = """
CREATE TABLE IF NOT EXISTS hello (
  id INTEGER PRIMARY KEY, ts REAL NOT NULL, client TEXT NOT NULL, sport INTEGER, dst TEXT NOT NULL, dport INTEGER,
  proto TEXT NOT NULL, sni TEXT, alpn TEXT, ech INTEGER NOT NULL DEFAULT 0, flagged INTEGER NOT NULL DEFAULT 0,
  dns_prior_s REAL, dns_status INTEGER, src_file TEXT);
CREATE INDEX IF NOT EXISTS hello_ts ON hello(ts);
CREATE INDEX IF NOT EXISTS hello_sni ON hello(sni);
CREATE INDEX IF NOT EXISTS hello_flagged ON hello(flagged, ts);
CREATE TABLE IF NOT EXISTS cert (
  sni TEXT NOT NULL, dst TEXT NOT NULL, fetched_at REAL NOT NULL, ok INTEGER NOT NULL, verified INTEGER,
  subject TEXT, subject_o TEXT, issuer TEXT, serial TEXT, not_before TEXT, not_after TEXT, sha256 TEXT, crl TEXT,
  err TEXT, PRIMARY KEY (sni, dst));
CREATE TABLE IF NOT EXISTS runs (
  ts REAL NOT NULL, files INTEGER, rows INTEGER, certs INTEGER, deleted INTEGER, skipped TEXT, err TEXT);
"""


class ConfError(ValueError):
    pass


def _nets(value: str, key: str, *, allow_v6: bool = True, max_v4: int = 8, max_v6: int = 32) -> list:
    out = []
    for part in filter(None, (p.strip() for p in value.split(","))):
        try:
            n = ipaddress.ip_network(part, strict=True)
        except ValueError as e:
            raise ConfError(f"{key}: {part}: {e}") from None
        if n.version == 6 and not allow_v6:
            raise ConfError(f"{key}: IPv6 is not allowed here ({part})")
        if n.prefixlen < (max_v4 if n.version == 4 else max_v6):
            raise ConfError(f"{key}: {part} is too wide")
        out.append(n)
    return out


def parse_conf(text: str) -> dict:
    raw = dict(DEFAULTS)
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        k, sep, v = line.partition("=")
        k, v = k.strip(), v.strip()
        if not sep or k not in KEYS:
            raise ConfError(f"unknown or malformed line: {k or line}")
        raw[k] = v
    c: dict = {"raw": raw}
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,15}", raw["IFACE"]):
        raise ConfError("IFACE: not an interface name")
    c["iface"] = raw["IFACE"]
    c["client_nets"] = _nets(raw["CLIENT_NETS"], "CLIENT_NETS")
    if not c["client_nets"]:
        raise ConfError("CLIENT_NETS is empty")
    for n in c["client_nets"]:
        if not any(n.subnet_of(t) for t in TAILNET if t.version == n.version):
            raise ConfError(f"CLIENT_NETS: {n} is outside the tailnet ranges")
    c["exclude_src"] = []
    for part in filter(None, (p.strip() for p in raw["EXCLUDE_SRC"].split(","))):
        try:
            c["exclude_src"].append(ipaddress.ip_address(part))
        except ValueError:
            raise ConfError(f"EXCLUDE_SRC: {part} is not an address") from None
    ports = []
    for p in filter(None, (x.strip() for x in raw["PORTS"].split(","))):
        if not p.isdigit() or not 0 < int(p) < 65536:
            raise ConfError(f"PORTS: {p}")
        ports.append(int(p))
    if not ports or len(ports) > 4:
        raise ConfError("PORTS: one to four ports")
    c["ports"] = ports
    ints = {"RING_SECONDS": (60, 3600), "RING_FILES": (4, 288), "RETENTION_DAYS": (1, 400), "DNS_WINDOW_S": (0, 86400),
            "CERT_MAX_PER_RUN": (0, 500), "CERT_TIMEOUT_S": (1, 30), "CERT_REFRESH_DAYS": (1, 90),
            "MAX_FILES_PER_RUN": (1, 288)}
    for k, (lo, hi) in ints.items():
        try:
            n = int(raw[k])
        except ValueError:
            raise ConfError(f"{k}: not a number") from None
        if not lo <= n <= hi:
            raise ConfError(f"{k}: {n} is outside {lo}..{hi}")
        c[k.lower()] = n
    try:
        c["load_fallback"] = float(raw["LOAD_FALLBACK"])
    except ValueError:
        raise ConfError("LOAD_FALLBACK: not a number") from None
    c["flag_ranges"] = _nets(raw["FLAG_RANGES"], "FLAG_RANGES", max_v4=12, max_v6=28)
    for n in c["flag_ranges"]:
        if _net_local(n) or any(n.overlaps(t) for t in TAILNET if t.version == n.version):
            raise ConfError(f"FLAG_RANGES: {n} is private or in the tailnet")
    c["flag_suffixes"] = []
    for s in filter(None, (x.strip().lower().lstrip(".") for x in raw["FLAG_SUFFIXES"].split(","))):
        if not HOST_RE.match(s) or "." not in s:
            raise ConfError(f"FLAG_SUFFIXES: {s} is not a domain")
        c["flag_suffixes"].append(s)
    c["flag_brand"] = [b for b in (x.strip().lower() for x in raw["FLAG_BRAND"].split(",")) if b]
    for b in c["flag_brand"]:
        if not re.fullmatch(r"[a-z0-9-]{2,32}", b):
            raise ConfError(f"FLAG_BRAND: {b}")
    c["flag_org"] = raw["FLAG_ORG"]
    if len(c["flag_org"]) > 80 or any(ch in c["flag_org"] for ch in "\n\r\t"):
        raise ConfError("FLAG_ORG: too long or has control characters")
    for k in ("CERT_FETCH",):
        if raw[k] not in ("yes", "no"):
            raise ConfError(f"{k}: yes or no")
    c["cert_fetch"] = raw["CERT_FETCH"] == "yes"
    if raw["CERT_SCOPE"] not in ("all", "flagged"):
        raise ConfError("CERT_SCOPE: all or flagged")
    c["cert_scope"] = raw["CERT_SCOPE"]
    if not NAME_RE.match(raw["READ_GROUP"]):
        raise ConfError("READ_GROUP: not a group name")
    c["read_group"] = raw["READ_GROUP"]
    c["read_users"] = [u for u in (x.strip() for x in raw["READ_USERS"].split(",")) if u]
    for u in c["read_users"]:
        if not re.fullmatch(r"[a-z_][a-z0-9_-]{0,63}", u):
            raise ConfError(f"READ_USERS: {u}")
    for k in ("RING_DIR", "DB", "OUT_DIR", "PIHOLE_DB", "REPO_SRC", "TSHARK", "TAILSCALE", "TRACKER_LIST"):
        if not raw[k].startswith("/") or ".." in raw[k].split("/"):
            raise ConfError(f"{k}: must be an absolute path")
        c[k.lower()] = Path(raw[k])
    c["trackers"], c["tracker_error"] = load_trackers(c["tracker_list"])
    return c


# 2027-01-02 (operator: LexisNexis ThreatMetrix, Sift and every similar tracking firm in the SNI traps). The list is
# config/trackers/tracker-firms.json, installed beside this script by apply.sh. Flag 8: the SNI is under a tracker
# firm's suffix. Flag 16: a flag-8 connection that had no ANSWERED DNS question for that name from that client within
# DNS_WINDOW_S: no question at all (a cached or built-in address, or DNS over HTTPS) or a blocked one. That is the
# trap: the app reached the tracker past the Pi-hole block.
TRACKER_FLAG, PAST_DNS_FLAG = 8, 16
ANSWERED = (2, 3, 12, 13, 14, 17)   # Pi-hole v6 statuses that answered the question


def load_trackers(path: Path) -> tuple[list[tuple[str, str, str]], str | None]:
    """[(suffix, firm, owner)], longest suffix first; a missing or bad list gives [] and the reason."""
    try:
        doc = json.loads(Path(path).read_text())
    except FileNotFoundError:
        return [], "no tracker list"
    except (OSError, ValueError) as e:
        return [], f"tracker list: {type(e).__name__}"
    out = []
    for f in doc.get("firms", []):
        for sfx in f.get("suffixes", []):
            sfx = str(sfx).strip().lower().lstrip(".")
            if HOST_RE.match(sfx) and "." in sfx:
                out.append((sfx, str(f.get("name", "")), str(f.get("owner", ""))))
    out.sort(key=lambda t: -len(t[0]))
    return out, None


def tracker_of(c: dict, sni: str | None) -> tuple[str, str] | None:
    name = (sni or "").lower()
    for sfx, firm, owner in c.get("trackers", ()):
        if name == sfx or name.endswith("." + sfx):
            return firm, owner
    return None


def mark_past_dns(rows: list[dict]) -> None:
    for r in rows:
        if r.get("flagged", 0) & TRACKER_FLAG and r.get("dns_status") not in ANSWERED:
            r["flagged"] |= PAST_DNS_FLAG


def load_conf(path: str | os.PathLike) -> dict:
    return parse_conf(Path(path).read_text())


# 2027-01-01 (operator): a bypass or travel privacy window (config/device-access/device_access.py) takes the WHOLE
# device out of every recorder on the box. The device-access engine writes one runtime file per open window,
# PRIVWIN_RUN_DIR/exclude-<tag>.json {tag, ips, start}, and restarts the capture, so the capture filter leaves the
# device out; the extraction also drops any row from those addresses at or after the window's start (a ring file
# written before the restart). The files are removed at the close.
PRIVWIN_RUN_DIR = Path(os.environ.get("CTDC_PRIVWIN_RUN_DIR", "/run/ctdc-privwin"))


def privwin_excludes(run_dir: Path | None = None) -> list[tuple]:
    """[(address, start)] from the open bypass and travel windows. A file that does not parse is skipped."""
    d = run_dir or PRIVWIN_RUN_DIR
    out = []
    for f in sorted(d.glob("exclude-dev-*.json")) if d.is_dir() else []:
        try:
            e = json.loads(f.read_text())
            start = float(e.get("start", 0))
            out += [(ipaddress.ip_address(a), start) for a in e.get("ips") or []]
        except (OSError, ValueError, TypeError, AttributeError):
            continue
    return out


def render_bpf(c: dict, run_dir: Path | None = None) -> str:
    ports = " or ".join(f"dst port {p}" for p in c["ports"])
    src = " or ".join(f"src net {n}" for n in c["client_nets"])
    dst_tailnet = " or ".join(f"dst net {n}" for n in TAILNET)
    expr = f"(tcp or udp) and ({ports}) and ({src}) and not ({dst_tailnet})"
    extra = [a for a, _ in privwin_excludes(run_dir)]
    for a in list(c["exclude_src"]) + [a for a in extra if a not in c["exclude_src"]]:
        expr += f" and not src host {a}"
    return expr


def drop_privwin(rows: list[dict], run_dir: Path | None = None) -> list[dict]:
    ex = privwin_excludes(run_dir)
    if not ex:
        return rows
    def hidden(r: dict) -> bool:
        try:
            a = ipaddress.ip_address(r["client"])
        except ValueError:
            return False
        return any(a == x and float(r["ts"]) >= s for x, s in ex)
    return [r for r in rows if not hidden(r)]


def dumpcap_argv(c: dict, dumpcap: str = "/usr/bin/dumpcap") -> list[str]:
    return [dumpcap, "-q", "-i", c["iface"], "-f", render_bpf(c), "-s", "2048",
            "-b", f"duration:{c['ring_seconds']}", "-b", f"files:{c['ring_files']}",
            "-w", str(c["ring_dir"] / "cap.pcapng")]


# --------------------------------------------------------------------------------------------------- extraction
def tshark_argv(c: dict, pcap: Path) -> list[str]:
    argv = [str(c["tshark"]), "-n", "-r", str(pcap), "-Y", TSHARK_FILTER, "-T", "fields",
            "-E", "separator=/t", "-E", "occurrence=a", "-E", "aggregator=,"]
    for f in TSHARK_FIELDS:
        argv += ["-e", f]
    return argv


def parse_tshark_line(line: str) -> dict | None:
    """One ClientHello row from tshark -T fields (TSHARK_FIELDS order). Returns None for an unusable line."""
    parts = line.rstrip("\n").split("\t")
    if len(parts) < len(TSHARK_FIELDS):
        parts += [""] * (len(TSHARK_FIELDS) - len(parts))
    ts, s4, s6, d4, d6, tsport, usport, tport, uport, sni, alpn, types = parts[:len(TSHARK_FIELDS)]
    try:
        t = float(ts.split(",")[0])
    except ValueError:
        return None
    src = (s4 or s6).split(",")[0]
    dst = (d4 or d6).split(",")[0]
    try:
        ipaddress.ip_address(src)
        ipaddress.ip_address(dst)
    except ValueError:
        return None
    proto, port, sport = ("tcp", tport, tsport) if tport else ("quic", uport, usport)
    port, sport = port.split(",")[0], sport.split(",")[0]
    name = sni.split(",")[0].strip().lower().rstrip(".") or None
    if name is not None and not HOST_RE.match(name):
        name = None
    return {"ts": t, "client": src, "dst": dst, "dport": int(port) if port.isdigit() else None,
            "sport": int(sport) if sport.isdigit() else None, "proto": proto,
            "sni": name, "alpn": alpn.split(",")[0] or None, "ech": int(ECH_TYPE in types.split(","))}


def dedupe(rows: list[dict]) -> list[dict]:
    """One row per connection: a retransmitted ClientHello or QUIC Initial repeats (client, sport, dst, proto)."""
    seen, out = set(), []
    for r in rows:
        k = (r["client"], r.get("sport"), r["dst"], r["proto"], r.get("sni"))
        if r.get("sport") is not None and k in seen:
            continue
        seen.add(k)
        out.append(r)
    return out


def closed_ring_files(ring_dir: Path, now: float | None = None) -> list[Path]:
    """Ring files that dumpcap has finished: all but the newest by name, and none modified in the last SETTLE_S."""
    now = time.time() if now is None else now
    files = sorted(p for p in ring_dir.glob("cap_*.pcapng") if p.is_file())
    if not files:
        return []
    return [p for p in files[:-1] if now - p.stat().st_mtime >= SETTLE_S]


def tailnet_map(c: dict, runner=subprocess.run) -> dict[str, str]:
    """IPv6 tailnet address -> IPv4 tailnet address of the same device (self and peers)."""
    try:
        r = runner([str(c["tailscale"]), "status", "--json"], capture_output=True, text=True, timeout=20)
        data = json.loads(r.stdout or "{}")
    except (OSError, subprocess.SubprocessError, ValueError):
        return {}
    out = {}
    nodes = [data.get("Self") or {}] + list((data.get("Peer") or {}).values())
    for n in nodes:
        ips = n.get("TailscaleIPs") or []
        v4 = next((i for i in ips if ":" not in i), None)
        if v4:
            for i in ips:
                if ":" in i:
                    out[str(ipaddress.ip_address(i))] = v4
    return out


def flag_row(c: dict, row: dict, cert_orgs: dict | None = None) -> int:
    f = 0
    try:
        a = ipaddress.ip_address(row["dst"])
        if any(a in n for n in c["flag_ranges"]):
            f |= 1
    except ValueError:
        pass
    name = row.get("sni") or ""
    if name and any(name == s or name.endswith("." + s) for s in c["flag_suffixes"]):
        f |= 2
    if c["flag_org"] and cert_orgs and cert_orgs.get(name) == c["flag_org"]:
        f |= 4
    if name and tracker_of(c, name):
        f |= TRACKER_FLAG
    return f


def unbranded(c: dict, sni: str | None, flagged: int) -> bool:
    if not sni or not flagged & (1 | 4):
        return False
    return not any(b in sni for b in c["flag_brand"])


def dns_join(rows: list[dict], queries: list[tuple], window: int) -> None:
    """Set dns_prior_s / dns_status on each row from Pi-hole queries (timestamp, client, domain, status)."""
    by_key: dict[tuple, list] = {}
    for ts, client, domain, status in queries:
        by_key.setdefault((client, (domain or "").lower().rstrip(".")), []).append((float(ts), status))
    for v in by_key.values():
        v.sort()
    for r in rows:
        r["dns_prior_s"], r["dns_status"] = None, None
        if not r.get("sni"):
            continue
        best = None
        for ts, st in by_key.get((r["client"], r["sni"]), ()):
            if ts <= r["ts"] + 1 and r["ts"] - ts <= window:
                best = (ts, st)
        if best:
            r["dns_prior_s"], r["dns_status"] = round(max(0.0, r["ts"] - best[0]), 3), best[1]


def pihole_queries(c: dict, rows: list[dict]) -> list[tuple]:
    names = sorted({r["sni"] for r in rows if r.get("sni")})
    clients = sorted({r["client"] for r in rows})
    if not names or not clients or c["dns_window_s"] == 0 or not c["pihole_db"].exists():
        return []
    lo = min(r["ts"] for r in rows) - c["dns_window_s"]
    hi = max(r["ts"] for r in rows) + 1
    out: list[tuple] = []
    con = sqlite3.connect(f"file:{c['pihole_db']}?mode=ro", uri=True, timeout=10)
    try:
        cq = ",".join("?" * len(clients))
        for i in range(0, len(names), 400):
            chunk = names[i:i + 400]
            q = (f"SELECT timestamp, client, domain, status FROM queries WHERE timestamp BETWEEN ? AND ? "
                 f"AND client IN ({cq}) AND domain IN ({','.join('?' * len(chunk))})")
            out += con.execute(q, [lo, hi, *clients, *chunk]).fetchall()
    finally:
        con.close()
    return out


# --------------------------------------------------------------------------------------------------- certificates
def parse_x509_text(text: str) -> dict:
    """openssl x509 -noout -subject -issuer -serial -startdate -enddate -ext crlDistributionPoints -nameopt RFC2253"""
    out = {"subject": None, "subject_o": None, "issuer": None, "serial": None, "not_before": None, "not_after": None,
           "crl": None}
    crl = []
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("subject="):
            out["subject"] = s[8:].strip()
        elif s.startswith("issuer="):
            out["issuer"] = s[7:].strip()
        elif s.startswith("serial="):
            out["serial"] = s[7:].strip()
        elif s.startswith("notBefore="):
            out["not_before"] = s[10:].strip()
        elif s.startswith("notAfter="):
            out["not_after"] = s[9:].strip()
        elif s.startswith("URI:"):
            crl.append(s[4:].strip())
    if out["subject"]:
        m = re.search(r"(?:^|,)O=((?:\\,|[^,])*)", out["subject"])
        out["subject_o"] = m.group(1).replace("\\,", ",") if m else None
    out["crl"] = ",".join(crl) or None
    return out


def fetch_cert(sni: str, dst: str, timeout: int, runner=subprocess.run) -> dict:
    res = {"ok": 0, "verified": None, "err": None}
    der = None
    for verify in (True, False):
        ctx = ssl.create_default_context()
        if not verify:
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        try:
            with socket.create_connection((dst, 443), timeout=timeout) as s, \
                    ctx.wrap_socket(s, server_hostname=sni) as t:
                der = t.getpeercert(binary_form=True)
            res["verified"] = int(verify)
            break
        except ssl.SSLCertVerificationError:
            continue
        except (OSError, ssl.SSLError) as e:
            res["err"] = type(e).__name__
            return res
    if not der:
        res["err"] = res["err"] or "no-certificate"
        return res
    r = runner(["openssl", "x509", "-inform", "DER", "-noout", "-subject", "-issuer", "-serial", "-startdate",
                "-enddate", "-ext", "crlDistributionPoints", "-nameopt", "RFC2253"], input=der, capture_output=True,
               timeout=10)
    res.update(parse_x509_text(r.stdout.decode("utf-8", "replace")))
    res["sha256"] = hashlib.sha256(der).hexdigest()
    res["ok"] = 1
    return res


# --------------------------------------------------------------------------------------------------- database
def open_db(c: dict) -> sqlite3.Connection:
    c["db"].parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(c["db"]), timeout=30)
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(DDL)
    return con


def insert_rows(con: sqlite3.Connection, rows: list[dict], src: str) -> int:
    con.executemany(
        "INSERT INTO hello (ts, client, sport, dst, dport, proto, sni, alpn, ech, flagged, dns_prior_s, dns_status,"
        " src_file) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        [(r["ts"], r["client"], r.get("sport"), r["dst"], r["dport"], r["proto"], r["sni"], r["alpn"], r["ech"], r["flagged"],
          r.get("dns_prior_s"), r.get("dns_status"), src) for r in rows])
    return len(rows)


def cert_orgs(con: sqlite3.Connection) -> dict:
    return {s: o for s, o in con.execute("SELECT sni, subject_o FROM cert WHERE ok = 1 AND subject_o IS NOT NULL")}


def certs_due(con: sqlite3.Connection, c: dict, now: float) -> list[tuple]:
    if not c["cert_fetch"] or c["cert_max_per_run"] == 0:
        return []
    cut = now - c["cert_refresh_days"] * 86400
    scope = "" if c["cert_scope"] == "all" else " AND h.flagged != 0"
    q = ("SELECT h.sni, h.dst FROM hello h LEFT JOIN cert k ON k.sni = h.sni AND k.dst = h.dst "
         f"WHERE h.sni IS NOT NULL AND h.proto = 'tcp' AND (k.sni IS NULL OR k.fetched_at < ?){scope} "
         "GROUP BY h.sni, h.dst ORDER BY MAX(h.flagged) DESC, MAX(h.ts) DESC LIMIT ?")
    return con.execute(q, (cut, c["cert_max_per_run"])).fetchall()


def store_cert(con: sqlite3.Connection, sni: str, dst: str, res: dict, now: float) -> None:
    con.execute(
        "INSERT OR REPLACE INTO cert (sni, dst, fetched_at, ok, verified, subject, subject_o, issuer, serial,"
        " not_before, not_after, sha256, crl, err) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (sni, dst, now, res.get("ok", 0), res.get("verified"), res.get("subject"), res.get("subject_o"),
         res.get("issuer"), res.get("serial"), res.get("not_before"), res.get("not_after"), res.get("sha256"),
         res.get("crl"), res.get("err")))


def reflag_by_org(con: sqlite3.Connection, c: dict, since: float) -> None:
    if not c["flag_org"]:
        return
    con.execute("UPDATE hello SET flagged = flagged | 4 WHERE ts >= ? AND flagged & 4 = 0 AND sni IN "
                "(SELECT sni FROM cert WHERE ok = 1 AND subject_o = ?)", (since, c["flag_org"]))


def prune(con: sqlite3.Connection, c: dict, now: float) -> int:
    cut = now - c["retention_days"] * 86400
    n = con.execute("DELETE FROM hello WHERE ts < ?", (cut,)).rowcount
    con.execute("DELETE FROM cert WHERE fetched_at < ?", (cut,))
    con.execute("DELETE FROM runs WHERE ts < ?", (cut,))
    return n


def report(con: sqlite3.Connection, c: dict, now: float) -> dict:
    since = now - 86400
    rows = con.execute("SELECT COUNT(*), COUNT(DISTINCT client), COUNT(DISTINCT sni) FROM hello WHERE ts >= ?",
                       (since,)).fetchone()
    flagged = con.execute(
        "SELECT sni, flagged, COUNT(*), SUM(dns_prior_s IS NULL), GROUP_CONCAT(DISTINCT proto), MAX(ts) FROM hello "
        "WHERE ts >= ? AND flagged != 0 GROUP BY sni, flagged ORDER BY COUNT(*) DESC LIMIT 200", (since,)).fetchall()
    fl = [{"sni": s, "flags": f, "count": n, "no_dns_before": nd, "proto": p,
           "last": dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
           "unbranded": unbranded(c, s, f)} for s, f, n, nd, p, t in flagged]
    tr = con.execute(
        "SELECT sni, MAX(flagged), COUNT(*), SUM(flagged & ?), GROUP_CONCAT(DISTINCT client), MAX(ts) FROM hello "
        "WHERE ts >= ? AND flagged & ? GROUP BY sni ORDER BY COUNT(*) DESC LIMIT 500",
        (PAST_DNS_FLAG, since, TRACKER_FLAG)).fetchall()
    trackers: dict[str, dict] = {}
    for s, f, n, past, clients, t in tr:
        firm, owner = tracker_of(c, s) or ("unknown", "")
        e = trackers.setdefault(firm, {"firm": firm, "owner": owner, "connections": 0, "past_dns": 0, "names": []})
        e["connections"] += n
        e["past_dns"] += (past or 0) // PAST_DNS_FLAG
        e["names"].append({"sni": s, "count": n, "past_dns": (past or 0) // PAST_DNS_FLAG,
                           "clients": len((clients or "").split(",")),
                           "last": dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")})
    last = con.execute("SELECT ts, files, rows, certs, skipped, err FROM runs ORDER BY ts DESC LIMIT 1").fetchone()
    return {"schema": SCHEMA, "generated": dt.datetime.fromtimestamp(now, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "window_h": 24, "connections": rows[0], "clients": rows[1], "names": rows[2],
            "flagged": fl, "unbranded": [x for x in fl if x["unbranded"]],
            "trackers": sorted(trackers.values(), key=lambda e: (-e["past_dns"], -e["connections"])),
            "tracker_list": c.get("tracker_error") or f"{len(c.get('trackers', ()))} suffixes",
            "last_run": dict(zip(("ts", "files", "rows", "certs", "skipped", "err"), last)) if last else None}


SNAPSHOT_EVERY_S = 3600


def snapshot(con: sqlite3.Connection, c: dict, now: float) -> str | None:
    """A plain (non-WAL) copy for the nightly backup, at most hourly: OUT_DIR/snapshot/sni.sqlite. The backup runs
    as the operator's account with read access only, and a WAL database cannot be read that way, so it copies this."""
    d = c["out_dir"] / "snapshot"
    dst = d / "sni.sqlite"
    if dst.exists() and now - dst.stat().st_mtime < SNAPSHOT_EVERY_S:
        return None
    d.mkdir(exist_ok=True)
    tmp = d / "sni.sqlite.tmp"
    with contextlib.suppress(FileNotFoundError):
        tmp.unlink()
    out = sqlite3.connect(str(tmp))
    try:
        con.backup(out)
        out.execute("PRAGMA journal_mode=DELETE")
    finally:
        out.close()
    os.replace(tmp, dst)
    os.utime(dst, (now, now))
    return dt.datetime.fromtimestamp(now, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def set_read_access(c: dict, paths: list[Path], runner=subprocess.run) -> None:
    try:
        gid = grp.getgrnam(c["read_group"]).gr_gid
    except KeyError:
        gid = 0
    for p in paths:
        if not p.exists():
            continue
        os.chown(p, 0, gid)
        os.chmod(p, 0o750 if p.is_dir() else 0o640)
        for u in c["read_users"]:
            runner(["setfacl", "-m", f"u:{u}:{'rx' if p.is_dir() else 'r'}", str(p)], capture_output=True)


def load_bar(c: dict) -> float:
    try:
        sys.path.insert(0, str(c["repo_src"]))
        from common.load_baseline import bringup_bar  # type: ignore
        return float(bringup_bar(c["load_fallback"]))
    except Exception:
        return c["load_fallback"]
    finally:
        with contextlib.suppress(ValueError):
            sys.path.remove(str(c["repo_src"]))


def run(c: dict, now: float | None = None, runner=subprocess.run, loadavg=os.getloadavg, fetch=fetch_cert) -> dict:
    now = time.time() if now is None else now
    c["out_dir"].mkdir(parents=True, exist_ok=True)
    lock = open(c["out_dir"] / ".lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return {"skipped": "another run holds the lock"}
    con = open_db(c)
    stats = {"files": 0, "rows": 0, "certs": 0, "deleted": 0, "skipped": None, "err": None}
    try:
        bar = load_bar(c)
        l1 = loadavg()[0]
        if l1 >= bar:
            stats["skipped"] = f"load {l1:.1f} >= {bar:g}"
        else:
            v6map = tailnet_map(c, runner)
            for pcap in closed_ring_files(c["ring_dir"], now)[:c["max_files_per_run"]]:
                r = runner(tshark_argv(c, pcap), capture_output=True, text=True, timeout=600)
                if r.returncode != 0 and not r.stdout:
                    bad = c["ring_dir"] / "bad"
                    bad.mkdir(mode=0o700, exist_ok=True)
                    olds = sorted(bad.glob("*.pcapng"))
                    for o in olds[:max(0, len(olds) - 19)]:
                        o.unlink()
                    pcap.rename(bad / pcap.name)
                    stats["err"] = f"tshark failed on {pcap.name}"
                    continue
                rows = drop_privwin(dedupe([x for x in map(parse_tshark_line, r.stdout.splitlines()) if x]))
                for x in rows:
                    x["client"] = v6map.get(str(ipaddress.ip_address(x["client"])), x["client"])
                orgs = cert_orgs(con)
                for x in rows:
                    x["flagged"] = flag_row(c, x, orgs)
                try:
                    dns_join(rows, pihole_queries(c, rows), c["dns_window_s"])
                except sqlite3.Error as e:
                    stats["err"] = f"pihole: {type(e).__name__}"
                mark_past_dns(rows)
                with con:
                    stats["rows"] += insert_rows(con, rows, pcap.name)
                pcap.unlink()
                stats["files"] += 1
            for sni, dst in certs_due(con, c, now):
                res = fetch(sni, dst, c["cert_timeout_s"])
                with con:
                    store_cert(con, sni, dst, res, now)
                stats["certs"] += 1
            with con:
                reflag_by_org(con, c, now - 86400 * 2)
        with con:
            stats["deleted"] = prune(con, c, now)
            con.execute("INSERT INTO runs (ts, files, rows, certs, deleted, skipped, err) VALUES (?,?,?,?,?,?,?)",
                        (now, stats["files"], stats["rows"], stats["certs"], stats["deleted"], stats["skipped"],
                         stats["err"]))
        rep = report(con, c, now)
        rep["snapshot"] = snapshot(con, c, now)
        tmp = c["out_dir"] / "latest.json.tmp"
        tmp.write_text(json.dumps(rep, indent=1) + "\n")
        os.replace(tmp, c["out_dir"] / "latest.json")
    finally:
        con.close()
        lock.close()
    if os.geteuid() == 0:
        db = c["db"]
        set_read_access(c, [c["out_dir"], db, Path(str(db) + "-wal"), Path(str(db) + "-shm"),
                            c["out_dir"] / "latest.json", c["out_dir"] / "snapshot",
                            c["out_dir"] / "snapshot" / "sni.sqlite"], runner)
    return stats


def status(c: dict) -> str:
    p = c["out_dir"] / "latest.json"
    if not p.exists():
        return "sni-watch: no report yet"
    r = json.loads(p.read_text())
    lr = r.get("last_run") or {}
    return (f"sni-watch: report {r['generated']}: 24 h {r['connections']} connections, {r['clients']} clients, "
            f"{r['names']} names; {len(r['flagged'])} flagged names, {len(r['unbranded'])} unbranded; "
            f"trackers: {sum(t['connections'] for t in r.get('trackers', []))} connections, "
            f"{sum(t['past_dns'] for t in r.get('trackers', []))} past DNS ({r.get('tracker_list', 'no list')}); "
            f"last run files={lr.get('files')} rows={lr.get('rows')} certs={lr.get('certs')} "
            f"skipped={lr.get('skipped')} err={lr.get('err')}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("cmd", choices=("render-bpf", "dumpcap-argv", "capture", "run", "status"))
    ap.add_argument("--conf", required=True)
    a = ap.parse_args(argv)
    try:
        c = load_conf(a.conf)
    except (OSError, ConfError) as e:
        print(f"sni-watch: conf: {e}", file=sys.stderr)
        return 2
    if a.cmd == "render-bpf":
        print(render_bpf(c))
    elif a.cmd == "dumpcap-argv":
        print(json.dumps(dumpcap_argv(c)))
    elif a.cmd == "capture":
        c["ring_dir"].mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(c["ring_dir"], 0o700)
        argv = dumpcap_argv(c)
        os.execv(argv[0], argv)
    elif a.cmd == "run":
        if os.geteuid() != 0:
            print("sni-watch: run needs root", file=sys.stderr)
            return 2
        print(json.dumps(run(c)))
    else:
        print(status(c))
    return 0


if __name__ == "__main__":
    sys.exit(main())
