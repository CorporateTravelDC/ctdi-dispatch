#!/usr/bin/env python3
"""config/uplink-meter/meter.py -- per-device upload/download volume per destination SDK (operator 2026-12-12,
per SDK 2026-12-24).

Why: Uber's export shows its Record My Ride machinery (validation, state machine, an audio upload worker) running on
every driving day while phone recording is not set up and the microphone is denied. The export cannot say whether
anything was uploaded. The phone leaves through this box (Tailscale exit node), so the box can measure what it
sends: an audio upload is a burst of UPLOAD volume (roughly 1 MB per recorded minute).

Operator 2026-12-24: the meter is not specific to one company. It counts per device and per SDK: the owner of each
destination, from sdk-map.json. An app can then not hide a low-and-slow upload inside traffic to big shared services.
The box cannot see which APP opened a flow. That needs the phone's own data (a separate tool in the agentic repo).

How (root, every minute, from /usr/local/libexec/ctdc-uplink-meter):
  1. resolve: read the new lines of Pi-hole's query log (pihole.log; this FTL build has no nftset support). For each
     answer, find the SDK of the queried name (longest suffix in sdk-map.json, else the first mapped name in its
     CNAME chain). Put the address in ONE category set (fp, cloud, cover, other) and in "seen" (every answered
     address). An address that a shared entry answered for, or that a CNAME chain through a shared entry gave, goes
     in "cloud". An address in two categories goes in the wider one (cloud > cover > other > fp). Each answer
     refreshes the 2 h timeout (destroy and add in one nft transaction; a plain re-add does not refresh it).
  2. count: uplink-meter.nft counts bytes per client in both directions per category set, for "seen", and for all
     destinations (forward hook, after every other filter, so only traffic that was let through).
  3. log: the per-minute change per device goes to /var/lib/ctdc-uplink-meter/<UTC day>.jsonl, with the device's
     DNS answers per SDK in that minute ("dns") and, for each category with bytes, the SDKs that held addresses in
     that category for the device ("cand", from answers in the last 2 h). Devices appear only as dev-<tag>: the DNS
     leak watch's keyed tag of the device's identity (Tailscale machine key, else stable node ID). Never a name or
     address.
  --report [DAY] gives bytes per device, per category and per SDK (see report()).
Attribution rule: the bytes of a category in a minute go to one SDK only when exactly one SDK held addresses in that
category for that device. Else they go to "shared/ambiguous". Shared addresses serve many services, so the box
cannot split their bytes by owner.
Measurement only: no verdict, no new outbound request.
Limits: only traffic through the exit node (not the home Wi-Fi path). A lead is a lead to check against trip times
and the export's events. It is not proof of content.
"""
from __future__ import annotations

import datetime
import hashlib
import hmac
import ipaddress
import json
import os
import re
import statistics
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
TABLE = "ctdc_uplink_meter"
NFT = os.environ.get("UPLINK_METER_NFT", "/usr/sbin/nft")
NFT_FILE = Path(os.environ.get("UPLINK_METER_NFT_FILE", "/etc/nftables.d/ctdc-uplink-meter.nft"))
LOG = Path(os.environ.get("UPLINK_METER_PIHOLE_LOG", "/var/log/pihole/pihole.log"))
STATE_DIR = Path(os.environ.get("UPLINK_METER_STATE", "/var/lib/ctdc-uplink-meter"))
MAP_FILE = Path(os.environ.get("UPLINK_METER_SDK_MAP", str(HERE / "sdk-map.json")))
TAG_KEY = Path(os.environ.get("DNSLEAK_TAG_KEY", "/var/lib/ctdc-dnsleak/hold-tag.key"))
BURST_BYTES = 256 * 1024
ADDR_TIMEOUT_S = 2 * 3600            # the same 2 h as the nft address sets
ROW_VERSION = 2                      # rows from 2026-12-24 on; a row with no "v" is a 2026-12-12 watch-list row


def _env_bytes(name: str, default: int) -> int:
    """A positive whole number of bytes from the environment. A bad or missing value gives the default."""
    try:
        v = int(os.environ.get(name, "").strip())
    except ValueError:
        return default
    return v if v > 0 else default


SUSTAINED_HOUR_BYTES = _env_bytes("UPLINK_METER_SUSTAINED_HOUR_BYTES", 2 * 1024 * 1024)
# COVER TRAFFIC: an hour with at least COVER_HOUR_BYTES received from the cover category. The note shows when, in
# that hour, the upload to shared clouds and unattributed destinations is at least COVER_RISE_BYTES and at least
# 2 times the device's median for its other hours of the day.
COVER_HOUR_BYTES = _env_bytes("UPLINK_METER_COVER_HOUR_BYTES", 20 * 1024 * 1024)
COVER_RISE_BYTES = _env_bytes("UPLINK_METER_COVER_RISE_BYTES", 1024 * 1024)

# Category slots in nft. The map's category text gives the slot (Entry.slot).
SLOTS = ("fp", "cloud", "cover", "other")
SLOT_LABEL = {"fp": "first-party", "cloud": "shared-cloud", "cover": "cover", "other": "other-known",
              "unmapped": "names not in the map", "nohost": "no hostname"}
SLOT_RANK = {"fp": 0, "other": 1, "cover": 2, "cloud": 3}          # an address in two categories takes the wider
# nft counter set -> (row field prefix, direction). "seen" = every address in any DNS answer; "all" = every forwarded
# byte of a tailnet client to and from addresses outside the tailnet.
COUNTER_SETS = {f"{s}{d}{f}": (s, d) for s in SLOTS + ("seen", "all") for d in ("up", "down") for f in ("4", "6")}
KEEP_DAYS = 120
MAX_READ = 64 * 1024 * 1024          # never read more than this per tick (a first run starts at the end)

# dnsmasq/FTL log lines: "... reply NAME is ADDR", "... cached NAME is ADDR", "... query[A] NAME from CLIENT"
_ANSWER = re.compile(r"\b(?:reply|cached|cached-stale)\s+(\S+)\s+is\s+(\S+)")
_QUERY = re.compile(r"\bquery\[[A-Za-z0-9]+\]\s+(\S+)\s+from\s+(\S+)")
_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
_SUFFIX = re.compile(r"^(?:[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?\.)+[a-z0-9-]{2,63}$")


# ---- the SDK map (sdk-map.json) ----
class MapError(ValueError):
    """sdk-map.json is not valid. The message names the entry and the field."""


@dataclass(frozen=True)
class Entry:
    id: str
    name: str
    owner: str
    category: str
    domains: tuple
    shared: bool

    @property
    def slot(self) -> str:
        """The nft category set. "cover" stays cover. A shared entry or "shared-cloud" goes to cloud.
        "first-party" goes to fp. Every other category word goes to other."""
        if self.category == "cover":
            return "cover"
        if self.shared or self.category == "shared-cloud":
            return "cloud"
        return "fp" if self.category == "first-party" else "other"


class SdkMap:
    def __init__(self, entries):
        self.entries = {e.id: e for e in entries}
        self.by_suffix = {d: e for e in entries for d in e.domains}

    def match(self, name: str) -> Entry | None:
        """The entry with the longest suffix that matches NAME (the suffix itself or a subdomain of it)."""
        labels = name.lower().rstrip(".").split(".")
        for i in range(len(labels)):
            e = self.by_suffix.get(".".join(labels[i:]))
            if e:
                return e
        return None


def parse_map(data) -> SdkMap:
    """Check the JSON shape and give an SdkMap. Shape: {"entries": [{id, name, owner, category, domains, shared}]};
    a bare list of entries is also accepted. Other keys are ignored, so a fuller map in the same shape loads."""
    entries = data.get("entries") if isinstance(data, dict) else data
    if not isinstance(entries, list) or not entries:
        raise MapError("the map has no entries list")
    out, ids, seen_suffix = [], set(), {}
    for i, raw in enumerate(entries):
        where = f"entry {i}"
        if not isinstance(raw, dict):
            raise MapError(f"{where}: not an object")
        eid = raw.get("id")
        if not isinstance(eid, str) or not _ID.match(eid):
            raise MapError(f"{where}: id must be lower-case letters, digits and '-'")
        where = f"entry {eid!r}"
        if eid in ids:
            raise MapError(f"{where}: the id is used two times")
        ids.add(eid)
        for k in ("name", "owner", "category"):
            if not isinstance(raw.get(k), str) or not raw[k].strip():
                raise MapError(f"{where}: {k} must be a text value")
        if not isinstance(raw.get("shared"), bool):
            raise MapError(f"{where}: shared must be true or false")
        doms = raw.get("domains")
        if not isinstance(doms, list) or not doms:
            raise MapError(f"{where}: domains must be a list with one or more suffixes")
        norm = []
        for d in doms:
            if not isinstance(d, str):
                raise MapError(f"{where}: a domain is not text")
            d = d.strip().lower().rstrip(".")
            if not _SUFFIX.match(d):
                raise MapError(f"{where}: {d!r} is not a domain suffix with a dot")
            if d in seen_suffix:
                raise MapError(f"{where}: {d!r} is also in entry {seen_suffix[d]!r}")
            seen_suffix[d] = eid
            norm.append(d)
        out.append(Entry(eid, raw["name"].strip(), raw["owner"].strip(), raw["category"].strip().lower(),
                         tuple(norm), raw["shared"]))
    return SdkMap(out)


def load_map(path: Path = MAP_FILE) -> SdkMap:
    try:
        data = json.loads(path.read_text())
    except ValueError as e:
        raise MapError(f"{path.name}: not valid JSON ({e.msg}, line {getattr(e, 'lineno', '?')})") from None
    return parse_map(data)


# ---- DNS answers ----
@dataclass(frozen=True)
class Answer:
    client: str | None      # the query's client address, or None when no query line came before the answer
    sdk: str | None         # the SDK id, or None for a name that is not in the map
    slot: str | None        # the category set, or None (the address goes in "seen" only)
    addr: str


def _address(ans: str):
    """A usable address, or None: not an address, or a blocked answer (0.0.0.0 or ::)."""
    try:
        a = ipaddress.ip_address(ans)
    except ValueError:
        return None
    return None if a.is_unspecified else a


def parse_answers(lines, sdkmap: SdkMap) -> list[Answer]:
    """One Answer for each address in the log lines. The SDK is the entry of the queried name, else the first
    mapped name in its CNAME chain. A chain through a shared entry makes the address shared (slot cloud), except
    for the cover category. A query line starts a new chain."""
    out = []
    cur = {"client": None, "owner": None, "shared": False}
    for line in lines:
        q = _QUERY.search(line)
        if q:
            e = sdkmap.match(q.group(1))
            cur = {"client": q.group(2), "owner": e, "shared": bool(e and e.shared)}
            continue
        m = _ANSWER.search(line)
        if not m:
            continue
        name, ans = m.group(1), m.group(2)
        e = sdkmap.match(name)
        if e:
            if cur["owner"] is None:
                cur["owner"] = e
            cur["shared"] = cur["shared"] or e.shared
        if ans == "<CNAME>":
            continue
        a = _address(ans)
        if a is None:
            continue
        owner = cur["owner"]
        slot = None
        if owner:
            slot = owner.slot
            if cur["shared"] and slot != "cover":
                slot = "cloud"
        out.append(Answer(cur["client"], owner.id if owner else None, slot, str(a)))
    return out


def plan_ops(answers, addrs: dict, now_ts: float) -> tuple[str, dict]:
    """The nft batch for this tick's answers, as one transaction (nft -f -), and counts for the state.
    ADDRS (state, changed in place): address -> [slot, expiry]. Each address goes in ONE category set, the widest of
    its unexpired slot and this tick's answers. The batch first destroys the address in every category set of its
    family, then adds it again with a new 2 h timeout. So the timeout refreshes and no address is in two sets."""
    for a in [a for a, (_, exp) in addrs.items() if exp <= now_ts]:
        del addrs[a]
    seen, slot_of = set(), {}
    for ans in answers:
        seen.add(ans.addr)
        if ans.slot:
            old = slot_of.get(ans.addr) or (addrs.get(ans.addr) or [None])[0]
            slot_of[ans.addr] = ans.slot if old is None or SLOT_RANK[ans.slot] >= SLOT_RANK[old] else old
    destroy, add = {}, {}
    for a in sorted(seen):
        fam = "6" if ":" in a else "4"
        destroy.setdefault(f"seen{fam}", []).append(a)
        add.setdefault(f"seen{fam}", []).append(a)
        s = slot_of.get(a)
        if s:
            for other in SLOTS:
                destroy.setdefault(f"{other}{fam}", []).append(a)
            add.setdefault(f"{s}{fam}", []).append(a)
            addrs[a] = [s, now_ts + ADDR_TIMEOUT_S]
    lines = [f"destroy element inet {TABLE} {s} {{ {', '.join(v)} }}" for s, v in sorted(destroy.items())]
    lines += [f"add element inet {TABLE} {s} {{ {', '.join(f'{a} timeout 2h' for a in v)} }}"
              for s, v in sorted(add.items())]
    counts = {s: 0 for s in SLOTS + ("seen",)}
    counts["seen"] = len(seen)
    for s in slot_of.values():
        counts[s] += 1
    return ("\n".join(lines) + "\n") if lines else "", counts


def update_cands(cands: dict, answers, dev_of, now_ts: float, addrs: dict | None = None) -> dict:
    """CANDS (state, changed in place): dev -> slot -> sdk -> expiry. The slot is the address's set after plan_ops
    (ADDRS), so the SDK is a candidate in the set that counts its bytes. An answer to a client that is not a tailnet
    device goes under "*", which counts for every device. Gives this tick's DNS answers per device and SDK."""
    for dev in list(cands):
        for slot in list(cands[dev]):
            cands[dev][slot] = {k: v for k, v in cands[dev][slot].items() if v > now_ts}
            if not cands[dev][slot]:
                del cands[dev][slot]
        if not cands[dev]:
            del cands[dev]
    dns = {}
    for ans in answers:
        if not ans.sdk:
            continue
        dev = dev_of(ans.client)
        slot = ((addrs or {}).get(ans.addr) or [ans.slot])[0]
        cands.setdefault(dev, {}).setdefault(slot, {})[ans.sdk] = now_ts + ADDR_TIMEOUT_S
        if dev != "*":
            dns.setdefault(dev, {}).setdefault(ans.sdk, 0)
            dns[dev][ans.sdk] += 1
    return dns


def cands_for(cands: dict, dev: str) -> dict:
    """slot -> sorted SDK ids that held addresses in that category for DEV (its own answers and those under "*")."""
    out = {}
    for d in (dev, "*"):
        for slot, sdks in (cands.get(d) or {}).items():
            out.setdefault(slot, set()).update(sdks)
    return {s: sorted(v) for s, v in out.items()}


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


def _tag_key() -> bytes:
    try:
        return bytes.fromhex(TAG_KEY.read_text().strip())
    except (OSError, ValueError):
        return b""


def tag_of(name: str, key: bytes | None = None) -> str:
    """The dns-leak watch's tag (scripts/device-release-gate.py tag_of): keyed when the key file exists."""
    if key is None:
        key = _tag_key()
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


def read_counters(sets=tuple(COUNTER_SETS)) -> dict:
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


def rows_for_minute(d: dict, names: dict, minute: str, key: bytes | None = None, dns: dict | None = None,
                    cands: dict | None = None) -> list[dict]:
    """NAMES: address -> identity to tag (device_idents). Fields: <slot>_up_b/_down_b/_up_p/_down_p for each
    category, seen_* and all_* (COUNTER_SETS). DNS: dev -> sdk -> answers this minute. CANDS: the state's candidate
    SDKs (update_cands). A row gets "cand" only for the categories with bytes in that minute."""
    per = {}

    def row(dev):
        return per.setdefault(dev, {"t": minute, "dev": dev, "v": ROW_VERSION})
    for s, clients in d.items():
        prefix, direction = COUNTER_SETS[s]
        for ip, (b, p) in clients.items():
            r = row(tag_of(names.get(ip, ip), key))
            r[f"{prefix}_{direction}_b"] = r.get(f"{prefix}_{direction}_b", 0) + b
            r[f"{prefix}_{direction}_p"] = r.get(f"{prefix}_{direction}_p", 0) + p
    for dev, counts in (dns or {}).items():
        row(dev)["dns"] = dict(sorted(counts.items()))
    for dev, r in per.items():
        active = [s for s in SLOTS if r.get(f"{s}_up_b") or r.get(f"{s}_down_b")]
        if active:
            c = cands_for(cands or {}, dev)
            r["cand"] = {s: c.get(s, []) for s in active}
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
    rc = 0
    try:
        sdkmap = load_map()
        state.pop("map_error", None)
    except (OSError, MapError) as e:
        # Count on with an empty map: every address goes in "seen" only, and the tick reports the error.
        print(f"uplink-meter: sdk map not usable: {e}", file=sys.stderr)
        state["map_error"] = str(e)
        sdkmap, rc = SdkMap([]), 1
    ts = now.timestamp()
    names = device_idents(state, ts)
    key = _tag_key()
    lines = read_new_lines(state)
    answers = parse_answers(lines, sdkmap)
    batch, counts = plan_ops(answers, state.setdefault("addrs", {}), ts)
    if batch and nft("-f", "-", input_text=batch).returncode != 0:
        print("uplink-meter: the nft element batch failed; no address was added this tick", file=sys.stderr)
        rc = 1
    dns = update_cands(state.setdefault("cands", {}), answers,
                       lambda c: tag_of(names[c], key) if c in names else "*", ts, state["addrs"])
    cur = read_counters()
    rows = rows_for_minute(deltas(state.get("counters", {}), cur), names, now.strftime("%Y-%m-%dT%H:%MZ"), key,
                           dns, state["cands"])
    if rows:
        with open(STATE_DIR / f"{now:%Y-%m-%d}.jsonl", "a") as f:
            for r in rows:
                f.write(json.dumps(r) + "\n")
    state["counters"] = {s: {ip: list(v) for ip, v in c.items()} for s, c in cur.items()}
    state["last_tick"] = now.isoformat()
    state["addresses_added_last_tick"] = counts
    tmp = sp.with_suffix(".tmp")
    tmp.write_text(json.dumps(state))
    os.chmod(tmp, 0o600)
    tmp.replace(sp)
    cutoff = (now - datetime.timedelta(days=KEEP_DAYS)).strftime("%Y-%m-%d")
    for p in STATE_DIR.glob("*.jsonl"):
        if p.stem < cutoff:
            p.unlink(missing_ok=True)
    return rc


# ---- the report ----
LEGACY_SDK = "legacy-watch-list"


def normalise(r: dict) -> dict:
    """A 2026-12-12 row (no "v") counted only the Uber watch list in up_*/down_*. It reads as first-party bytes of
    the SDK "legacy-watch-list". Its all_* fields stay. It has no seen_* fields, so it gives no no-hostname bytes."""
    if r.get("v"):
        return r
    out = {k: v for k, v in r.items() if k.startswith("all_") or k in ("t", "dev")}
    for f in ("up_b", "down_b", "up_p", "down_p"):
        if r.get(f):
            out[f"fp_{f}"] = r[f]
    if out.get("fp_up_b") or out.get("fp_down_b"):
        out["cand"] = {"fp": [LEGACY_SDK]}
    return out


def split_minute(r: dict) -> dict:
    """One normalised row -> scope -> (sent, received). Scopes: "cat:<slot>" for each category, "cat:unmapped"
    (seen minus the categories: names not in the map), "cat:nohost" (all minus seen: no DNS answer had the address),
    and "sdk:<id>" or "sdk:ambiguous:<slot>" by the attribution rule: one candidate SDK gets the category's bytes,
    no candidate or more than one gives shared/ambiguous."""
    out = {}
    cat_up = cat_down = 0
    for s in SLOTS:
        up, down = r.get(f"{s}_up_b", 0), r.get(f"{s}_down_b", 0)
        if not (up or down):
            continue
        cat_up += up
        cat_down += down
        out[f"cat:{s}"] = (up, down)
        c = (r.get("cand") or {}).get(s) or []
        k = f"sdk:{c[0]}" if len(c) == 1 else f"sdk:ambiguous:{s}"
        pu, pd = out.get(k, (0, 0))
        out[k] = (pu + up, pd + down)
    if r.get("v"):
        su, sd = r.get("seen_up_b", 0), r.get("seen_down_b", 0)
        au, ad = r.get("all_up_b", 0), r.get("all_down_b", 0)
        un = (max(0, su - cat_up), max(0, sd - cat_down))
        nh = (max(0, au - su), max(0, ad - sd))
        if any(un):
            out["cat:unmapped"] = un
        if any(nh):
            out["cat:nohost"] = nh
    return out


def _mb(b: int) -> str:
    return f"{b / 1e6:.2f} MB"


def hour_stats(rows, prefix: str = "") -> dict:
    """UTC hour "HH" -> [sent, received, upload minutes] for one scope (PREFIX: "" or a row field prefix).
    An upload minute is a minute with any upload > 0: a steady trickle shows as many small minutes."""
    out = {}
    for r in rows:
        up, down = r.get(f"{prefix}up_b", 0), r.get(f"{prefix}down_b", 0)
        if not (up or down):
            continue
        h = out.setdefault(r["t"][11:13], [0, 0, 0])
        h[0] += up
        h[1] += down
        h[2] += 1 if up > 0 else 0
    return out


def sustained_hours(hours: dict, threshold: int = SUSTAINED_HOUR_BYTES) -> list[str]:
    """The UTC hours with at least THRESHOLD bytes sent and more sent than received."""
    return sorted(h for h, (up, down, _) in hours.items() if up >= threshold and up > down)


def hour_runs(flagged) -> list[list[str]]:
    """Runs of 2 or more consecutive flagged UTC hours in one day ("03", "04", "05" is one run of 3)."""
    runs, cur = [], []
    for h in sorted(flagged, key=int):
        if cur and int(h) == int(cur[-1]) + 1:
            cur.append(h)
        else:
            if len(cur) >= 2:
                runs.append(cur)
            cur = [h]
    if len(cur) >= 2:
        runs.append(cur)
    return runs


def ratio_line(sent: int, received: int, label: str = "day ratio sent/received") -> str:
    """The day's sent/received ratio. A ratio above 1 means the device sent more than it received."""
    if received:
        return f"{label}: {sent / received:.2f} (sent {_mb(sent)}, received {_mb(received)})"
    if sent:
        return f"{label}: no bytes received (sent {_mb(sent)})"
    return f"{label}: no traffic"


def share_pct(part: int, whole: int) -> str:
    return f"{100.0 * part / whole:.1f}%" if whole else "n/a"


def _hour_span(day: str, first: str, last: str, zone) -> str:
    """ "03:00Z-04:59Z (22:00 EST-23:59 EST)": UTC with ET beside it, from the system zone database."""
    a = datetime.datetime.strptime(f"{day}T{first}:00Z", "%Y-%m-%dT%H:%MZ").replace(tzinfo=datetime.timezone.utc)
    b = datetime.datetime.strptime(f"{day}T{last}:59Z", "%Y-%m-%dT%H:%MZ").replace(tzinfo=datetime.timezone.utc)
    return f"{first}:00Z-{last}:59Z ({a.astimezone(zone):%H:%M %Z}-{b.astimezone(zone):%H:%M %Z})"


def _sustained_lines(day: str, hours: dict, zone, threshold: int, ind: str) -> list[str]:
    L = []
    flagged = sustained_hours(hours, threshold)
    L.append(f"{ind}upload minutes per hour (UTC, minutes with any upload > 0): " + (", ".join(
        f"{h}:00 {n}" for h, (_, _, n) in sorted(hours.items())) or "none"))
    for h in flagged:
        up, down, n = hours[h]
        L.append(f"{ind}SUSTAINED UPLOAD {_hour_span(day, h, h, zone)}: sent {_mb(up)}, received {_mb(down)}, "
                 f"{n} upload minutes")
    for run in hour_runs(flagged):
        up = sum(hours[h][0] for h in run)
        down = sum(hours[h][1] for h in run)
        L.append(f"{ind}SUSTAINED RUN {_hour_span(day, run[0], run[-1], zone)}, {len(run)} hours in a row: "
                 f"sent {_mb(up)}, received {_mb(down)}")
    if not flagged:
        L.append(f"{ind}no sustained upload hours (>= {threshold / 1048576:.1f} MiB sent in a UTC hour, "
                 f"more sent than received)")
    return L


def scope_block(day: str, title: str, srows: list, zone, threshold: int, ind: str = "      ") -> list[str]:
    """One scope (a category or an SDK): totals, per hour, upload bursts, upload minutes, sustained hours and
    runs, and the day ratio. SROWS: [{"t", "up_b", "down_b"}], one for each minute with bytes."""
    up, down = sum(r["up_b"] for r in srows), sum(r["down_b"] for r in srows)
    L = [f"    {title}: sent {_mb(up)}, received {_mb(down)} over {len(srows)} active minutes"]
    hours = hour_stats(srows)
    L.append(f"{ind}per hour (UTC, sent/received MB): " + (", ".join(
        f"{h}:00 {u / 1e6:.2f}/{d / 1e6:.2f}" for h, (u, d, _) in sorted(hours.items())) or "none"))
    bursts = [r for r in srows if r["up_b"] >= BURST_BYTES and r["up_b"] > r["down_b"]]
    for r in bursts:
        t = datetime.datetime.strptime(r["t"], "%Y-%m-%dT%H:%MZ").replace(tzinfo=datetime.timezone.utc)
        L.append(f"{ind}UPLOAD BURST {r['t']} ({t.astimezone(zone):%H:%M %Z}): sent {r['up_b'] / 1024:.0f} KiB, "
                 f"received {r['down_b'] / 1024:.0f} KiB")
    if not bursts:
        L.append(f"{ind}no upload bursts (>= {BURST_BYTES // 1024} KiB sent in a minute, more sent than received)")
    L.extend(_sustained_lines(day, hours, zone, threshold, ind))
    L.append(ind + ratio_line(up, down))
    return L


def cover_notes(day: str, per_minute: list, zone, cover_bytes: int = COVER_HOUR_BYTES,
                rise_bytes: int = COVER_RISE_BYTES) -> list[str]:
    """COVER TRAFFIC: an hour with at least COVER_BYTES received from the cover category, in which the upload to
    shared clouds plus unattributed destinations (names not in the map, no hostname) is at least RISE_BYTES and at
    least 2 times the median of the device's other active hours. PER_MINUTE: [(t, split_minute())]."""
    hours = {}
    for t, sp in per_minute:
        h = hours.setdefault(t[11:13], {"cover_down": 0, "cloud": 0, "unmapped": 0, "nohost": 0})
        h["cover_down"] += sp.get("cat:cover", (0, 0))[1]
        h["cloud"] += sp.get("cat:cloud", (0, 0))[0]
        h["unmapped"] += sp.get("cat:unmapped", (0, 0))[0]
        h["nohost"] += sp.get("cat:nohost", (0, 0))[0]
    L = []
    for hh in sorted(hours):
        h = hours[hh]
        if h["cover_down"] < cover_bytes:
            continue
        up = h["cloud"] + h["unmapped"] + h["nohost"]
        others = [v["cloud"] + v["unmapped"] + v["nohost"] for k, v in hours.items() if k != hh]
        base = statistics.median(others) if others else 0
        if up >= rise_bytes and up >= 2 * base:
            L.append(f"    COVER TRAFFIC {_hour_span(day, hh, hh, zone)}: received {_mb(h['cover_down'])} from the "
                     f"cover category; sent {_mb(h['cloud'])} to shared clouds and {_mb(h['unmapped'] + h['nohost'])}"
                     f" to unattributed destinations (names not in the map {_mb(h['unmapped'])}, no hostname "
                     f"{_mb(h['nohost'])}); median of the other hours {_mb(int(base))}. A lead to check, not proof.")
    if not L:
        L.append(f"    no cover traffic notes (>= {cover_bytes / 1048576:.1f} MiB from cover in a UTC hour, with "
                 f"upload to shared clouds or unattributed destinations >= {rise_bytes / 1048576:.1f} MiB and "
                 f">= 2x the median of the other hours)")
    return L


def _sdk_title(sid: str, sdkmap: SdkMap) -> str:
    if sid.startswith("ambiguous:"):
        slot = sid.split(":", 1)[1]
        return (f"SDK shared/ambiguous in {SLOT_LABEL[slot]} (no SDK, or more than one, held addresses in this "
                f"category for the device in that minute)")
    if sid == LEGACY_SDK:
        return f"SDK {LEGACY_SDK} (the watch list before 2026-12-24: Uber's domains only)"
    e = sdkmap.entries.get(sid)
    if not e:
        return f"SDK {sid} (not in the current map)"
    return f"SDK {sid} ({e.name}; owner {e.owner}; {e.category}{'; shared' if e.shared else ''})"


def report(day: str | None = None, tz: str = "America/New_York", state_dir: Path = STATE_DIR,
           sustained_bytes: int | None = None, map_path: Path | None = None) -> str:
    """For one UTC day (default today), per device: all destinations, the share of upload to shared clouds, the
    no-hostname upload, COVER TRAFFIC notes, then each category and each SDK with totals, per hour, upload bursts,
    upload minutes, SUSTAINED UPLOAD hours and runs, and the day ratio."""
    from zoneinfo import ZoneInfo
    threshold = sustained_bytes or SUSTAINED_HOUR_BYTES
    day = day or datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
    p = state_dir / f"{day}.jsonl"
    if not p.exists():
        return f"uplink-meter: no data for {day} (UTC)"
    try:
        sdkmap = load_map(map_path or MAP_FILE)
        map_line = f"  map: {len(sdkmap.entries)} SDK entries, {sum(e.shared for e in sdkmap.entries.values())} shared"
    except (OSError, MapError) as e:
        sdkmap, map_line = SdkMap([]), f"  map: not usable ({e}); SDK names are not shown"
    rows = [normalise(json.loads(line)) for line in p.read_text().splitlines() if line.strip()]
    zone = ZoneInfo(tz)
    L = [f"uplink-meter {day} (UTC day; ET beside each time): per-device traffic through the exit node, per "
         f"category and per SDK",
         f"  bars: burst >= {BURST_BYTES // 1024} KiB sent in a minute; sustained >= {threshold / 1048576:.1f} MiB "
         f"sent in a UTC hour; both need more sent than received",
         map_line]
    for dev in sorted({r["dev"] for r in rows}):
        mine = [r for r in rows if r["dev"] == dev]
        per_minute = [(r["t"], split_minute(r)) for r in mine]
        scopes = {}
        for t, sp in per_minute:
            for k, (u, d) in sp.items():
                scopes.setdefault(k, []).append({"t": t, "up_b": u, "down_b": d})
        all_up = sum(r.get("all_up_b", 0) for r in mine)
        all_down = sum(r.get("all_down_b", 0) for r in mine)
        cloud_up = sum(x["up_b"] for x in scopes.get("cat:cloud", []))
        nh_up = sum(x["up_b"] for x in scopes.get("cat:nohost", []))
        nh_down = sum(x["down_b"] for x in scopes.get("cat:nohost", []))
        L.append(f"  {dev}:")
        if all_up or all_down:
            L.append(f"    all destinations: sent {_mb(all_up)}, received {_mb(all_down)}")
            L.append(f"    share of upload to shared clouds: {share_pct(cloud_up, all_up)} "
                     f"(sent {_mb(cloud_up)} of {_mb(all_up)})")
            L.append(f"    no-hostname upload (addresses never seen in a DNS answer): sent {_mb(nh_up)} "
                     f"({share_pct(nh_up, all_up)} of all upload), received {_mb(nh_down)}")
        else:
            L.append("    all destinations: no data (the counter starts at the 2026-12-24 install)")
        L.extend(cover_notes(day, per_minute, zone))
        for s in SLOTS + ("unmapped", "nohost"):
            if scopes.get(f"cat:{s}"):
                L.extend(scope_block(day, f"category {SLOT_LABEL[s]}", scopes[f"cat:{s}"], zone, threshold))
        dns = {}
        for r in mine:
            for sid, n in (r.get("dns") or {}).items():
                dns[sid] = dns.get(sid, 0) + n
        sdks = sorted((k[4:] for k in scopes if k.startswith("sdk:")), key=lambda s: (s.startswith("ambiguous:"), s))
        for sid in sdks:
            title = _sdk_title(sid, sdkmap)
            if sid in dns:
                title += f", {dns[sid]} DNS answers"
            L.extend(scope_block(day, title, scopes[f"sdk:{sid}"], zone, threshold))
        quiet = {k: v for k, v in dns.items() if f"sdk:{k}" not in scopes}
        if quiet:
            L.append("    DNS answers with no bytes given to the SDK: " + ", ".join(
                f"{k} {v}" for k, v in sorted(quiet.items())))
    return "\n".join(L)


if __name__ == "__main__":
    a = sys.argv[1:]
    if a[:1] == ["--tick"]:
        sys.exit(tick())
    if a[:1] == ["--report"]:
        print(report(a[1] if len(a) > 1 else None))
        sys.exit(0)
    if a[:1] == ["--check-map"]:
        try:
            m = load_map(Path(a[1]) if len(a) > 1 else MAP_FILE)
        except (OSError, MapError) as e:
            print(f"uplink-meter: map not usable: {e}", file=sys.stderr)
            sys.exit(1)
        print(f"uplink-meter: map ok, {len(m.entries)} entries, {len(m.by_suffix)} suffixes")
        sys.exit(0)
    print("usage: meter.py --tick | --report [YYYY-MM-DD] | --check-map [FILE]", file=sys.stderr)
    sys.exit(64)
