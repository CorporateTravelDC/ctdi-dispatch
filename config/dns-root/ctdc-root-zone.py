#!/usr/bin/env python3
"""ctdc-root-zone.py -- 2026-12-01 (operator): keep a local, verified copy of the DNS root zone for Unbound (RFC 8806),
pulled at install and checked for a new version every 6 hours (operator 2026-12-01), the way the FAA registry is pulled.

  ctdc-root-zone.py pull [--force] [--no-reload]   fetch, check, install, reload the root zone in Unbound, receipt
  ctdc-root-zone.py status                          what is loaded, from where, how old

Runs as the unbound user (ctdc-root-zone.service), so the DNS lock (only Unbound's user sends DNS off the box) lets its
fallback zone transfer out, and the file it writes in /var/lib/unbound is Unbound's own.

What it checks before a file is used (the cryptographic check is Unbound's own, on load: the ZONEMD digest, with the SOA
and ZONEMD signatures verified against the DNSSEC trust anchor):
  - the first record is the root SOA, the serial parses, and a ZONEMD record carries the same serial;
  - the zone is signed (RRSIG present) and lists the root name servers;
  - size within 1-20 MB; the serial is never older than the one already loaded (no rollback).
After the reload the root SOA must come back from Unbound with the new serial and the DNSSEC "ad" flag; if it does not
(for example a ZONEMD failure), the previous file is put back and reloaded. Either way Unbound keeps resolving: a zone
it cannot use is skipped and it asks the root servers instead (fallback-enabled).

Sources, in order: https://www.internic.net/domain/root.zone (conditional on Last-Modified), then a zone transfer from
ICANN's public transfer servers (lax.xfr.dns.icann.org, iad.xfr.dns.icann.org) with kdig.
Every pull leaves a receipt line in STATE_DIR/receipts.jsonl (time, source, serial, sha256, result). ASCII output only.

Interception canary (operator 2026-12-01: "bypassing them, without some way for them to get back in"): each run also
asks 192.0.2.1 (TEST-NET-1, RFC 5737: no DNS server exists there) for the root SOA over UDP and TCP. No answer is the
only correct result; any answer means something on the path (an ISP or a hotspot) is answering port-53 traffic that
was not addressed to it, so the unsigned part of the namespace could be answered for us. DNSSEC already turns a forged
answer for a signed name into a failure. A positive canary is a receipt, a loud line and a non-zero exit (the unit
fails, so the platform's failed-unit checks see it).
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ZONE = Path(os.environ.get("ROOTZONE_FILE", "/var/lib/unbound/root.zone"))
STATE_DIR = Path(os.environ.get("ROOTZONE_STATE_DIR", "/var/lib/ctdc-dnsroot"))
URL = os.environ.get("ROOTZONE_URL", "https://www.internic.net/domain/root.zone")
XFR = [s for s in os.environ.get("ROOTZONE_XFR", "lax.xfr.dns.icann.org iad.xfr.dns.icann.org").split() if s]
UNBOUND_CONF = os.environ.get("ROOTZONE_UNBOUND_CONF", "/etc/unbound/unbound.conf")
RESOLVER = os.environ.get("ROOTZONE_RESOLVER", "127.0.0.1")
RESOLVER_PORT = os.environ.get("ROOTZONE_RESOLVER_PORT", "5335")
MIN_BYTES, MAX_BYTES = 1_000_000, 20_000_000
STALE_DAYS = 3


class ZoneError(ValueError):
    pass


def check_zone(text: str) -> int:
    """Structural checks on a root zone file; returns its SOA serial or raises ZoneError."""
    n = len(text.encode())
    if not MIN_BYTES <= n <= MAX_BYTES:
        raise ZoneError(f"size {n} bytes is outside {MIN_BYTES}-{MAX_BYTES}")
    first = next((l for l in text.splitlines() if l.strip() and not l.startswith(";")), "")
    f = first.split()
    if len(f) < 7 or f[0] != "." or f[2:4] != ["IN", "SOA"]:       # owner TTL class TYPE: the type itself, not RRSIG SOA
        raise ZoneError("the first record is not the root SOA")
    try:
        serial = int(f[6])
    except (IndexError, ValueError):
        raise ZoneError("the SOA serial does not parse") from None
    zonemd = [l.split() for l in text.splitlines() if re.match(r"^\.\s+\d+\s+IN\s+ZONEMD\s", l)]
    if not zonemd:
        raise ZoneError("no ZONEMD record at the apex")
    if not any(z[4] == str(serial) for z in zonemd if len(z) > 4):
        raise ZoneError("the ZONEMD serial does not match the SOA serial")
    if not re.search(r"^\.\s+\d+\s+IN\s+RRSIG\s+SOA\s", text, re.M):
        raise ZoneError("the zone is not signed (no RRSIG over the SOA)")
    if len(re.findall(r"^\.\s+\d+\s+IN\s+NS\s+[a-m]\.root-servers\.net\.", text, re.M)) < 13:
        raise ZoneError("the root name servers are not all listed")
    return serial


def _state() -> dict:
    try:
        return json.loads((STATE_DIR / "state.json").read_text())
    except (OSError, ValueError):
        return {}


def _save_state(s: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = STATE_DIR / "state.json.tmp"
    tmp.write_text(json.dumps(s, indent=1))
    tmp.replace(STATE_DIR / "state.json")


def _receipt(**kw) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    kw["at"] = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with open(STATE_DIR / "receipts.jsonl", "a") as f:
        f.write(json.dumps(kw, sort_keys=True) + "\n")


def fetch_https(last_modified: str | None) -> tuple[str | None, str | None]:
    """(text or None if not modified, Last-Modified)."""
    req = urllib.request.Request(URL, headers={"User-Agent": "ctdc-root-zone/1"})
    if last_modified:
        req.add_header("If-Modified-Since", last_modified)
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            body = r.read(MAX_BYTES + 1)
            return body.decode("ascii", "strict"), r.headers.get("Last-Modified")
    except urllib.error.HTTPError as e:
        if e.code == 304:
            return None, last_modified
        raise


def fetch_axfr(server: str) -> str:
    r = subprocess.run(["kdig", "+tcp", "+nocomments", "+nostats", "+noidn", "-t", "AXFR", ".", f"@{server}"],
                       capture_output=True, text=True, timeout=180)
    if r.returncode != 0:
        raise ZoneError(f"zone transfer from {server} failed (rc {r.returncode})")
    lines = [l for l in r.stdout.splitlines() if l.strip() and not l.startswith(";")]
    if len(lines) > 1 and lines[-1].split()[3:4] == ["SOA"]:
        lines = lines[:-1]                                   # AXFR repeats the SOA at the end
    return "\n".join(lines) + "\n"


def loaded_serial() -> int | None:
    """The root SOA serial Unbound answers with, if validated (ad); None if not."""
    try:
        out = subprocess.run(["dig", "+tries=1", "+time=3", "-p", RESOLVER_PORT, f"@{RESOLVER}", ".", "SOA"],
                             capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    if not re.search(r"flags:[^;]*\bad\b", out):
        return None
    m = re.search(r"^\.\s+\d+\s+IN\s+SOA\s+\S+\s+\S+\s+(\d+)", out, re.M)
    return int(m.group(1)) if m else None


def control(*args: str) -> int:
    return subprocess.run(["unbound-control", "-c", UNBOUND_CONF, *args], capture_output=True, text=True,
                          timeout=60).returncode


def auth_zone_serial() -> int | None:
    """The serial of the "." auth zone Unbound actually holds (unbound-control list_auth_zones), or None.

    2026-12-11 root cause (31 of 35 loads "rejected" since 12-01): the check asked Unbound for ". SOA", and Unbound
    answered from its message cache (TTL counting down from 86400) with the OLD serial, so a good new zone looked
    rejected and the previous file was put back. Only when the cached SOA happened to expire did a load pass."""
    try:
        out = subprocess.run(["unbound-control", "-c", UNBOUND_CONF, "list_auth_zones"], capture_output=True,
                             text=True, timeout=30).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    for line in out.splitlines():
        parts = line.split()
        if parts and parts[0] == ".":
            m = re.search(r"\bserial\s+(\d+)", line)
            return int(m.group(1)) if m else None
    return None


def wait_for_serial(want: int, seconds: int = 30) -> bool:
    end = time.time() + seconds
    while time.time() < end:
        if loaded_serial() == want:
            return True
        time.sleep(2)
    return False


def install(text: str, serial: int, source: str, reload: bool) -> int:
    ZONE.parent.mkdir(parents=True, exist_ok=True)
    prev = ZONE.with_name(ZONE.name + ".prev")
    fd, tmp = tempfile.mkstemp(dir=ZONE.parent, prefix=".root.zone.")
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.chmod(tmp, 0o644)
    if ZONE.exists():
        os.replace(ZONE, prev)
    os.replace(tmp, ZONE)
    sha = hashlib.sha256(text.encode()).hexdigest()
    if not reload:
        _receipt(result="installed (no reload)", source=source, serial=serial, sha256=sha)
        print(f"root-zone: serial {serial} written to {ZONE} (not reloaded)")
        return 0
    if control("auth_zone_reload", ".") != 0:
        print("root-zone: !! unbound-control auth_zone_reload failed (is the control socket configured?)")
    # The cached ". SOA" answer would still carry the old serial for up to a day: drop it before asking.
    control("flush_type", ".", "SOA")
    held = auth_zone_serial()
    if held is not None and held != serial:
        print(f"root-zone: Unbound holds serial {held}, not {serial}, after the reload (ZONEMD or load refused)")
    elif wait_for_serial(serial):
        _receipt(result="loaded", source=source, serial=serial, sha256=sha)
        print(f"root-zone: serial {serial} loaded and validated (ad), from {source}")
        return 0
    if prev.exists():
        os.replace(prev, ZONE)
        control("auth_zone_reload", ".")
        control("flush_type", ".", "SOA")
    _receipt(result="rejected after load (previous restored)", source=source, serial=serial, sha256=sha)
    print(f"root-zone: !! Unbound did not answer with serial {serial} and ad after the reload (ZONEMD or signature "
          f"check?); the previous file is back. Unbound keeps resolving (falls back to the root servers if needed).")
    return 1


CANARY = os.environ.get("ROOTZONE_CANARY", "192.0.2.1")


def interception_canary() -> bool:
    """True if something answered a DNS query sent to an address where no DNS server exists."""
    hit = False
    for proto in ("+notcp", "+tcp"):
        try:
            out = subprocess.run(["dig", proto, "+tries=1", "+time=2", f"@{CANARY}", ".", "SOA"],
                                 capture_output=True, text=True, timeout=10).stdout
        except (OSError, subprocess.TimeoutExpired):
            continue
        if "->>HEADER<<-" in out:
            hit = True
            st = re.search(r"status: ([A-Z]+)", out)
            _receipt(result="INTERCEPTION", canary=CANARY, proto=proto.lstrip("+"), status=st.group(1) if st else "?")
            print(f"root-zone: !! DNS INTERCEPTION: {CANARY} ({proto.lstrip('+')}) answered with "
                  f"{st.group(1) if st else 'a reply'}; something on the path answers port 53")
    if not hit:
        _receipt(result="canary clean", canary=CANARY)
    return hit


def run(force: bool, reload: bool) -> int:
    rc = pull(force, reload)
    return 2 if interception_canary() else rc


def pull(force: bool, reload: bool) -> int:
    st = _state()
    current = loaded_serial() if reload else None
    floor = max(x for x in (current, st.get("serial")) if x is not None) if (current or st.get("serial")) else 0
    text, lm, source = None, st.get("last_modified"), None
    try:
        text, lm = fetch_https(None if force else lm)
        source = URL
        if text is None:
            print(f"root-zone: not modified since {st.get('last_modified')}; loaded serial {current}")
            _receipt(result="not modified", source=URL, serial=current)
            return _age_check(st)
    except Exception as e:                                      # noqa: BLE001 -- any failure falls to the transfer
        print(f"root-zone: HTTPS fetch failed ({type(e).__name__}); trying a zone transfer")
        for s in XFR:
            try:
                text, source = fetch_axfr(s), f"axfr:{s}"
                break
            except Exception as e2:                             # noqa: BLE001
                print(f"root-zone: {e2}")
    if text is None:
        _receipt(result="fetch failed", source="all")
        print("root-zone: !! no source answered; the loaded zone stays")
        return 1
    try:
        serial = check_zone(text)
    except ZoneError as e:
        _receipt(result=f"refused: {e}", source=source)
        print(f"root-zone: !! refused the new file: {e}; the loaded zone stays")
        return 1
    if serial < floor or (serial == floor and not force and ZONE.exists()):
        _receipt(result="already current" if serial == floor else "older than loaded, refused", source=source, serial=serial)
        print(f"root-zone: serial {serial} {'is already loaded' if serial == floor else f'is older than {floor}; refused'}")
        st.update({"last_modified": lm, "checked_at": time.time()})
        _save_state(st)
        return 0 if serial == floor else 1
    rc = install(text, serial, source, reload)
    if rc == 0:
        st.update({"serial": serial, "source": source, "last_modified": lm, "loaded_at": time.time(), "checked_at": time.time(),
                   "sha256": hashlib.sha256(text.encode()).hexdigest()})
        _save_state(st)
    return rc


def _age_check(st: dict) -> int:
    st["checked_at"] = time.time()
    _save_state(st)
    age = (time.time() - st.get("loaded_at", 0)) / 86400
    if st.get("loaded_at") and age > STALE_DAYS:
        print(f"root-zone: !! the loaded zone is {age:.1f} days old (signatures last about 13 days)")
        return 1
    return 0


def status() -> int:
    st = _state()
    print(f"root-zone: file {ZONE} {'present' if ZONE.exists() else 'MISSING'}")
    print(f"  Unbound answers serial {loaded_serial()} (validated) ; state serial {st.get('serial')} from {st.get('source')}")
    for k in ("loaded_at", "checked_at"):
        if st.get(k):
            print(f"  {k}: {dt.datetime.fromtimestamp(st[k], dt.timezone.utc).strftime('%Y-%m-%d %H:%MZ')}")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("pull"); p.add_argument("--force", action="store_true"); p.add_argument("--no-reload", action="store_true")
    sub.add_parser("status")
    a = ap.parse_args(argv)
    if a.cmd == "pull":
        return run(a.force, not a.no_reload)
    return status()


if __name__ == "__main__":
    sys.exit(main())
