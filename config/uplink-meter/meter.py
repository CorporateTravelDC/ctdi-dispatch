#!/usr/bin/env python3
"""config/uplink-meter/meter.py -- per-device upload/download volume to watched domains (operator 2026-12-12).

Why: Uber's export shows its Record My Ride machinery (validation, state machine, an audio upload worker) running on
every driving day while phone recording is not set up and the microphone is denied. The export cannot say whether
anything was uploaded. The phone leaves through this box (Tailscale exit node), so the box can measure what it
sends: an audio upload is a burst of UPLOAD volume to the vendor's addresses (roughly 1 MB per recorded minute).

How (root, every minute, from /usr/local/libexec/ctdc-uplink-meter):
  1. resolve: read the new lines of Pi-hole's query log (pihole.log; this FTL build has no nftset support) and add
     every address answered for a watched domain -- or for a CNAME target it led to -- to the nft sets watch4/watch6
     (2 h timeout, refreshed on every answer);
  2. count: uplink-meter.nft counts bytes per client in both directions for forwarded traffic to/from those
     addresses (forward hook, after every other filter, so only traffic that was let through);
  3. log: the per-minute change per device goes to /var/lib/ctdc-uplink-meter/<UTC day>.jsonl. Devices appear only
     as dev-<tag>: the DNS leak watch's keyed tag of the device's identity (Tailscale machine key, else stable node
     ID; 2026-12-12 -- before that, the name), so a device has the same tag in both. Never a name or address.
  --report [DAY] prints per-device totals, per hour, and UPLOAD BURSTS: minutes with at least BURST_BYTES sent and
  more sent than received. Watched domains: watch-domains.txt (one suffix per line; a suffix matches itself and every
  subdomain).
Limits: only traffic through the exit node (not the home Wi-Fi path); a CDN address shared with other services is
counted while it is in the set (2 h), so a burst is a lead to check against trip times, not proof of content.
"""
from __future__ import annotations

import datetime
import hashlib
import hmac
import json
import os
import re
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
TABLE = "ctdc_uplink_meter"
NFT = os.environ.get("UPLINK_METER_NFT", "/usr/sbin/nft")
NFT_FILE = Path(os.environ.get("UPLINK_METER_NFT_FILE", "/etc/nftables.d/ctdc-uplink-meter.nft"))
LOG = Path(os.environ.get("UPLINK_METER_PIHOLE_LOG", "/var/log/pihole/pihole.log"))
STATE_DIR = Path(os.environ.get("UPLINK_METER_STATE", "/var/lib/ctdc-uplink-meter"))
DOMAINS_FILE = Path(os.environ.get("UPLINK_METER_DOMAINS", str(HERE / "watch-domains.txt")))
TAG_KEY = Path(os.environ.get("DNSLEAK_TAG_KEY", "/var/lib/ctdc-dnsleak/hold-tag.key"))
BURST_BYTES = 256 * 1024
KEEP_DAYS = 120
MAX_READ = 64 * 1024 * 1024          # never read more than this per tick (a first run starts at the end)

# dnsmasq/FTL log lines: "... reply NAME is ADDR", "... cached NAME is ADDR", "... query[A] NAME from CLIENT"
_ANSWER = re.compile(r"\b(?:reply|cached|cached-stale)\s+(\S+)\s+is\s+(\S+)")
_QUERY = re.compile(r"\bquery\[[A-Z0-9]+\]\s")
_V4 = re.compile(r"^\d{1,3}(?:\.\d{1,3}){3}$")
_V6 = re.compile(r"^[0-9a-fA-F:]+:[0-9a-fA-F:.]*$")


def load_domains(path: Path = DOMAINS_FILE) -> tuple[str, ...]:
    out = []
    for line in path.read_text().splitlines():
        line = line.split("#", 1)[0].strip().lower().rstrip(".")
        if line:
            out.append(line)
    return tuple(out)


def watched(name: str, suffixes) -> bool:
    n = name.lower().rstrip(".")
    return any(n == s or n.endswith("." + s) for s in suffixes)


def parse_answers(lines, suffixes) -> tuple[set, set]:
    """Addresses answered for watched names, following a CNAME chain until the next query line."""
    v4, v6 = set(), set()
    chain = False
    for line in lines:
        if _QUERY.search(line):
            chain = False
            continue
        m = _ANSWER.search(line)
        if not m:
            continue
        name, ans = m.group(1), m.group(2)
        hit = chain or watched(name, suffixes)
        if not hit:
            continue
        if ans == "<CNAME>":
            chain = True
        elif ans in ("0.0.0.0", "::"):          # a blocked answer, not an address the app can reach
            continue
        elif _V4.match(ans):
            v4.add(ans)
        elif _V6.match(ans) and ":" in ans:
            v6.add(ans)
    return v4, v6


def read_new_lines(state: dict, log: Path = LOG) -> list[str]:
    """The log lines added since the last tick. Rotation (a new inode) reads the rest of the old file
    (pihole.log.1) first. The first run starts at the end: no backfill."""
    try:
        st = log.stat()
    except OSError:
        return []
    ino, off = state.get("inode"), state.get("offset", 0)
    chunks = []
    if ino is None:
        state.update(inode=st.st_ino, offset=st.st_size)
        return []
    if ino != st.st_ino:
        old = log.with_name(log.name + ".1")
        try:
            if old.stat().st_ino == ino:
                with open(old, "rb") as f:
                    f.seek(off)
                    chunks.append(f.read(MAX_READ))
        except OSError:
            pass
        off = 0
    elif st.st_size < off:      # truncated in place
        off = 0
    with open(log, "rb") as f:
        f.seek(off)
        data = f.read(MAX_READ)
        chunks.append(data)
        state.update(inode=st.st_ino, offset=off + len(data))
    return b"".join(chunks).decode("utf-8", "replace").splitlines()


def tag_of(name: str, key: bytes | None = None) -> str:
    """The dns-leak watch's tag (scripts/device-release-gate.py tag_of): keyed when the key file exists."""
    if key is None:
        try:
            key = bytes.fromhex(TAG_KEY.read_text().strip())
        except (OSError, ValueError):
            key = b""
    n = (name or "").strip().lower().encode()
    h = hmac.new(key, n, "sha256").hexdigest() if key else hashlib.sha256(b"ctdc-dnsleak-tag\n" + n).hexdigest()
    return "dev-" + h[:10]


_ID_RE = re.compile(r"(?:mkey:[0-9a-f]{64}|n[A-Za-z0-9]{6,40}CNTRL)")


def device_idents(state: dict, now_ts: float, runner=None) -> dict:
    """tailnet address -> the identity the DNS leak watch tags (config/dns-leak-watch device_id): the device's
    Tailscale machine key from `tailscale whois`, else its stable node ID, else its name. Cached in STATE for a day,
    like the leak watch, so the same device carries the same dev-<tag> in both. Identities never leave this module."""
    run = runner or (lambda cmd: subprocess.run(cmd, capture_output=True, text=True, timeout=20).stdout)
    try:
        j = json.loads(run(["tailscale", "status", "--json"]) or "{}")
    except (OSError, ValueError, subprocess.SubprocessError):
        j = {}
    cache = state.setdefault("idents", {})
    out = {}
    for node in [j.get("Self") or {}] + list((j.get("Peer") or {}).values()):
        name = node.get("HostName") or node.get("DNSName") or ""
        sid = str(node.get("ID") or "")
        for ip in node.get("TailscaleIPs") or []:
            c = cache.get(ip) or {}
            if not c or now_ts - c.get("at", 0) >= 86400:
                try:
                    w = json.loads(run(["tailscale", "whois", "--json", ip]) or "{}").get("Node") or {}
                    mk = str(w.get("Machine") or w.get("StableID") or "")
                except (OSError, ValueError, subprocess.SubprocessError):
                    mk = ""
                c = {"id": mk, "at": now_ts}
                cache[ip] = c
            ident = next((v for v in (c.get("id"), sid) if v and _ID_RE.fullmatch(v)), "") or name or ip
            out[ip] = ident
    return out


def nft(*args, input_text: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run([NFT, *args], input=input_text, capture_output=True, text=True, timeout=20)


def ensure_table() -> bool:
    if nft("list", "table", "inet", TABLE).returncode == 0:
        return True
    return NFT_FILE.exists() and nft("-f", str(NFT_FILE)).returncode == 0


def add_addresses(v4, v6) -> None:
    for setname, addrs in (("watch4", v4), ("watch6", v6)):
        if addrs:
            elems = ", ".join(f"{a} timeout 2h" for a in sorted(addrs))
            nft("add", "element", "inet", TABLE, setname, "{ " + elems + " }")


def read_counters(sets=("up4", "down4", "up6", "down6")) -> dict:
    out = {}
    for s in sets:
        r = nft("-j", "list", "set", "inet", TABLE, s)
        try:
            j = json.loads(r.stdout or "{}")
        except ValueError:
            continue
        for item in j.get("nftables", []):
            for e in (item.get("set") or {}).get("elem", []) or []:
                el = e.get("elem", e) if isinstance(e, dict) else {}
                val, c = el.get("val"), el.get("counter") or {}
                if isinstance(val, str):
                    out.setdefault(s, {})[val] = (int(c.get("bytes", 0)), int(c.get("packets", 0)))
    return out


def deltas(prev: dict, cur: dict) -> dict:
    """Per set and client: bytes/packets since the last tick. A smaller value means the table was reloaded:
    the current value is the delta."""
    out = {}
    for s, clients in cur.items():
        for ip, (b, p) in clients.items():
            pb, pp = (prev.get(s, {}).get(ip) or (0, 0))
            db, dp = (b - pb, p - pp) if b >= pb else (b, p)
            if db or dp:
                out.setdefault(s, {})[ip] = (db, dp)
    return out


def rows_for_minute(d: dict, names: dict, minute: str, key: bytes | None = None) -> list[dict]:
    """NAMES: address -> identity to tag (device_idents)."""
    per = {}
    for s, clients in d.items():
        direction = "up" if s.startswith("up") else "down"
        for ip, (b, p) in clients.items():
            dev = tag_of(names.get(ip, ip), key)
            r = per.setdefault(dev, {"t": minute, "dev": dev, "up_b": 0, "down_b": 0, "up_p": 0, "down_p": 0})
            r[f"{direction}_b"] += b
            r[f"{direction}_p"] += p
    return sorted(per.values(), key=lambda r: r["dev"])


def tick(now: datetime.datetime | None = None) -> int:
    now = now or datetime.datetime.now(datetime.timezone.utc)
    STATE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    sp = STATE_DIR / "state.json"
    try:
        state = json.loads(sp.read_text())
    except (OSError, ValueError):
        state = {}
    if not ensure_table():
        print("uplink-meter: nft table missing and could not be loaded", file=sys.stderr)
        return 1
    v4, v6 = parse_answers(read_new_lines(state), load_domains())
    add_addresses(v4, v6)
    cur = read_counters()
    rows = rows_for_minute(deltas(state.get("counters", {}), cur), device_idents(state, now.timestamp()),
                           now.strftime("%Y-%m-%dT%H:%MZ"))
    if rows:
        with open(STATE_DIR / f"{now:%Y-%m-%d}.jsonl", "a") as f:
            for r in rows:
                f.write(json.dumps(r) + "\n")
    state["counters"] = {s: {ip: list(v) for ip, v in c.items()} for s, c in cur.items()}
    state["last_tick"] = now.isoformat()
    state["addresses_added_last_tick"] = len(v4) + len(v6)
    tmp = sp.with_suffix(".tmp")
    tmp.write_text(json.dumps(state))
    os.chmod(tmp, 0o600)
    tmp.replace(sp)
    cutoff = (now - datetime.timedelta(days=KEEP_DAYS)).strftime("%Y-%m-%d")
    for p in STATE_DIR.glob("*.jsonl"):
        if p.stem < cutoff:
            p.unlink(missing_ok=True)
    return 0


def report(day: str | None = None, tz: str = "America/New_York", state_dir: Path = STATE_DIR) -> str:
    """Per-device totals, per-hour (UTC) volume and upload bursts for one UTC day (default today)."""
    from zoneinfo import ZoneInfo
    day = day or datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
    p = state_dir / f"{day}.jsonl"
    if not p.exists():
        return f"uplink-meter: no data for {day} (UTC)"
    rows = [json.loads(line) for line in p.read_text().splitlines() if line.strip()]
    zone = ZoneInfo(tz)
    L = [f"uplink-meter {day} (UTC day; ET beside each burst): watched-domain traffic through the exit node"]
    for dev in sorted({r["dev"] for r in rows}):
        mine = [r for r in rows if r["dev"] == dev]
        up, down = sum(r["up_b"] for r in mine), sum(r["down_b"] for r in mine)
        L.append(f"  {dev}: sent {up / 1e6:.2f} MB, received {down / 1e6:.2f} MB over {len(mine)} active minutes")
        hours = {}
        for r in mine:
            h = hours.setdefault(r["t"][11:13], [0, 0])
            h[0] += r["up_b"]
            h[1] += r["down_b"]
        L.append("    per hour (UTC, sent/received MB): " + ", ".join(
            f"{h}:00 {u / 1e6:.2f}/{d / 1e6:.2f}" for h, (u, d) in sorted(hours.items())))
        bursts = [r for r in mine if r["up_b"] >= BURST_BYTES and r["up_b"] > r["down_b"]]
        for r in bursts:
            t = datetime.datetime.strptime(r["t"], "%Y-%m-%dT%H:%MZ").replace(tzinfo=datetime.timezone.utc)
            L.append(f"    UPLOAD BURST {r['t']} ({t.astimezone(zone):%H:%M %Z}): sent {r['up_b'] / 1024:.0f} KiB, "
                     f"received {r['down_b'] / 1024:.0f} KiB")
        if not bursts:
            L.append(f"    no upload bursts (>= {BURST_BYTES // 1024} KiB sent in a minute, more sent than received)")
    return "\n".join(L)


if __name__ == "__main__":
    a = sys.argv[1:]
    if a[:1] == ["--tick"]:
        sys.exit(tick())
    if a[:1] == ["--report"]:
        print(report(a[1] if len(a) > 1 else None))
        sys.exit(0)
    print("usage: meter.py --tick | --report [YYYY-MM-DD]", file=sys.stderr)
    sys.exit(64)
