#!/usr/bin/env python3
"""device_access.py -- the box's device-access firewall over Tailscale (2026-11-28, operator; docs/DEVICE_ACCESS.md).

Root, every minute (and at once when the gate changes its state). It reads the state the release gate
(scripts/device-release-gate.py) keeps -- pinned machine keys, locked devices, lockdown passes, the lockdown
record -- maps each live tailnet peer to its machine and node key with `tailscale status` + `tailscale whois`, and
writes one nft table, inet ctdc_devaccess, on the Tailscale interface (input and forward):

  cut      a LOCKED pinned device: every packet from it dropped (A), its open sessions too
  gate     in a LOCKDOWN, a pinned device without a pass: only SSH to this box (which reaches only the release gate)
  allow    the ALLOWLIST (ALLOWLIST=yes): only peers whose machine key is pinned (devices and admin pins) get in;
           replies to connections this box opened always pass
In a lockdown every peer that is not a pinned, passed device is dropped, allowlist or not. A pinned device passes
with its signed pass, or when its node key differs from the one recorded when the lockdown began (it was
re-authenticated through Tailscale; REAUTH_PASSES=no turns that route off, so only a signed pass counts -- Tailnet
Lock in the Tailscale admin console makes a re-authentication itself need a trusted signature). A peer with a pinned
NAME but another machine key is treated as unpinned. An admin who EXPIRES a device's key in the Tailscale console cuts
it off from every network at once; its re-authentication (a new node key, same machine key) brings it back.

Fail-safe: if Tailscale cannot be read, the previous table stays. The allowlist is never applied when it would
resolve to zero addresses (that would cut every device off); the report says so instead.

The FIREWALL LEDGER (LEDGER, root-only, 2026-11-28 operator: "lock it at the firewall on the box"). The gate's state is
the operator's; the ledger is root's own copy, so a lock holds even if the gate's files are edited:
  locks     sticky: a lock stays cut until the gate's lock is gone AND a signed unlock receipt verifies here
  lockdown  sticky the same way (a signed thaw receipt); in a lockdown a pass counts only with a verified pass receipt
  pins      adopted from the gate outside a lockdown; frozen during one (a removal still applies: tightening)
Receipts are the signed approvals themselves (the gate copies them to STATE_DIR/receipts); this engine re-verifies each
with ssh-keygen against SIGNERS, the approval signers pinned under /etc, never against anything the gate supplies.
BIND=yes ties the ledger to this box (a hash of its hardware serial and machine id). A ledger on another box (a
migrated or cloned install), or a missing ledger beside an installed Tailnet Lock pin, starts a device lockdown.
BOOT_TABLE: the last applied table, loaded at boot before tailscaled (ctdc-devaccess-boot.service).
EDGE_EXPIRE: like the honeypot jail's Cloudflare push, the lock also goes to the edge: the Tailscale API expires the
locked device's key (locked) and, in a lockdown, every unpinned peer's too (all), so it is cut off on every network.

  device_access.py run --conf FILE          one pass (the units run this)
  device_access.py render --conf FILE       print the table the next pass would load (no changes)
  device_access.py status --conf FILE       the last pass's report
  device_access.py bind --conf FILE         create the ledger for this box (apply.sh install / rebind)
  device_access.py release HOST|--thaw      root drops a ledger lock or lockdown by hand (apply.sh release / thaw)
  device_access.py window open|captive|bypass|travel HOST [--minutes N] [--allow D1,D2 | --all] [--lan IP]
                   --reason TEXT [--i-understand-no-records] [--override-policy]
  device_access.py window close HOST | window status | window policy
                                            a timed PRIVACY WINDOW for one device (2027-01-01, operator; see below)

PRIVACY WINDOW (2027-01-01, operator). One pinned device, for a set time, with no effect on any other device:
  captive  at most 10 minutes (a hotel Wi-Fi portal). Through Pi-hole, logged, but no block for that device (the
           default); --allow (5 names) keeps its blocks and allows only those names.
  open     at most 30 minutes (a demo, research on a few sites). --allow (25 names) or --all.
  bypass   at most 30 minutes. The WHOLE device is out of the stack: nothing on this box records its DNS or traffic
           (an executive on their own VPN, or who does not trust our DNS filter). Needs --i-understand-no-records.
  travel   at most 24 hours (1440 minutes), like bypass: a long trip or a long board meeting over the device's VPN.
  Every tier: a re-login on THAT device (same node ID, new node key) is accepted, not held, until the window ends.
  Bypass and travel close at once when the device has a different Tailscale login. Never during a lockdown; a
  lockdown closes every window (a travel window with an urgent notice). One window per device. At most two
  captive, open or bypass windows on the box (one bypass); travel windows count apart (TRAVEL_MAX_CONCURRENT).
  --allow / --all: Pi-hole answers THAT device's addresses (its tailnet addresses, and --lan for its home-LAN
  address) from a group of its own, ctdc-window-<tag>. The operator's deny entries and adlists are never edited.
  Bypass and travel: a table of its own per device (ctdc_privwin_dev_<hex>) that REFUSES to carry the device's
  traffic off the tailnet (so it never leaves through our public address) and refuses everything to this box but the
  release gate (DNS included); an accept first in each recorder chain (DNS lock, DNS leak watch, exit-node DoH drops,
  uplink meter); and a runtime exclude for the SNI capture. The minute pass puts back what a reload removed. Proof
  kept: the sha256 of the egress table as installed and as removed, with both times. For use OFF the home network:
  on home Wi-Fi the router sends the traffic out our IP (a priority notice when Tailscale shows it there). No --lan.
  POLICY (WINDOW_POLICY, window-policy.conf): the class of each device, by device, user, tag or group, much like
  DHCP classes. Bypass and travel need a compound line (device + user, device + group, or all three). A device
  opens its own window through the release gate (SSH command "window TIER [MINUTES]") when its class has self=yes;
  a class can ask for the operator's signature first. --override-policy (operator only) is recorded.
  The close is this engine's minute pass (the ctdc-devaccess timer). A close that fails is retried each pass and
  sends an urgent notice. Ledger: captive and open keep tags, times, counts and a hash of the reason. Bypass and
  travel keep only the times, the Tailscale login, the device tag, the approval and the reason (as text).
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

TABLE = "ctdc_devaccess"
KEYS = {"STATE_DIR", "LOCK_DIR", "PINS", "IFACE", "ALLOWLIST", "SSH_PORT", "REPORT", "READ_GROUP", "REAUTH_PASSES",
        "LOCK_PIN", "OWNER", "GATE", "LEDGER", "SIGNERS", "BIND", "BOOT_TABLE", "EDGE_EXPIRE", "TS_API_TOKEN_FILE", "TAG_KEY_FILE",
        "TS_LOGIN_LIST", "OFFLINE_HOLD_MIN", "PIHOLE_GRAVITY_DB", "PIHOLE_CMD", "WINDOW_POLICY", "PRIVWIN_RUN_DIR",
        "NFT_CMD", "SYSTEMCTL_CMD", "TRAVEL_MAX_CONCURRENT", "HOME_LAN_NETS"}
DEFAULTS = {"STATE_DIR": "/var/lib/corporatetraveldc/device-access",
            "LOCK_DIR": "/var/lib/corporatetraveldc/device-release-locks",
            "PINS": "/var/lib/corporatetraveldc/device-release-pins.conf", "IFACE": "tailscale0", "ALLOWLIST": "no",
            "SSH_PORT": "2242", "REPORT": "/var/lib/corporatetraveldc/device-access-firewall.json", "READ_GROUP": "root",
            "REAUTH_PASSES": "no", "LOCK_PIN": "/etc/ctdc-devaccess/tailnet-lock.pin", "OWNER": "corporatetraveldc",
            "GATE": "/opt/corporatetraveldc/private/ctdi-dispatch-internal/scripts/device-release-gate.sh",
            "LEDGER": "/etc/ctdc-devaccess/ledger.json", "SIGNERS": "/etc/ctdc-devaccess/approval-signers",
            "BIND": "yes", "BOOT_TABLE": "/etc/ctdc-devaccess/boot.nft", "EDGE_EXPIRE": "no",
            "TS_API_TOKEN_FILE": "/etc/ctdc-devaccess/tailscale-api.token",
            "TAG_KEY_FILE": "/var/lib/ctdc-dnsleak/hold-tag.key",
            "TS_LOGIN_LIST": "/etc/ctdc-dnsleak/tailscale-login.txt",
            # RETIRED 2026-12-31 (operator: "the tablet is almost never on ... the laptop also can go a day or two
            # without being on. Those should not inherently lock it."). Still parsed so an existing config loads;
            # nothing reads it. A device that is off or signed out is never held.
            "OFFLINE_HOLD_MIN": "15",
            # 2027-01-01 (operator): the privacy window's Pi-hole side (a rehearsal points both at copies)
            "PIHOLE_GRAVITY_DB": "/etc/pihole/gravity.db", "PIHOLE_CMD": "/usr/local/sbin/pihole",
            # the window policy, the bypass runtime files (the SNI watch reads the excludes) and the two tools
            "WINDOW_POLICY": "/etc/ctdc-devaccess/window-policy.conf", "PRIVWIN_RUN_DIR": "/run/ctdc-privwin",
            "NFT_CMD": "/usr/sbin/nft", "SYSTEMCTL_CMD": "/usr/bin/systemctl", "TRAVEL_MAX_CONCURRENT": "4",
            "HOME_LAN_NETS": "auto"}
HOST_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,62}")
IDENTITY_SOURCES = ("/sys/firmware/devicetree/base/serial-number", "/etc/machine-id")
TS_API = "https://api.tailscale.com/api/v2"
APPROVAL_NAMESPACE = "corporatetraveldc-approval"   # = governance.NAMESPACE_APPROVAL (a test holds them equal)
EDGE_RETRY_S = 600


class ConfError(ValueError):
    pass


def parse_conf(text: str) -> dict:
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
        c[k] = v
    for k in ("STATE_DIR", "LOCK_DIR", "PINS", "REPORT", "LOCK_PIN", "GATE", "LEDGER", "SIGNERS", "BOOT_TABLE",
              "TS_API_TOKEN_FILE", "TAG_KEY_FILE", "TS_LOGIN_LIST", "PIHOLE_GRAVITY_DB", "PIHOLE_CMD", "WINDOW_POLICY",
              "PRIVWIN_RUN_DIR", "NFT_CMD", "SYSTEMCTL_CMD"):
        if not c[k].startswith("/") or ".." in c[k].split("/"):
            raise ConfError(f"{k}: an absolute path")
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,15}", c["IFACE"]):
        raise ConfError("IFACE: an interface name")
    for k in ("ALLOWLIST", "REAUTH_PASSES", "BIND"):
        if c[k] not in ("yes", "no"):
            raise ConfError(f"{k}: yes or no")
    if c["EDGE_EXPIRE"] not in ("no", "locked", "all"):
        raise ConfError("EDGE_EXPIRE: no, locked or all")
    if not re.fullmatch(r"\d{1,4}", c["OFFLINE_HOLD_MIN"]) or int(c["OFFLINE_HOLD_MIN"]) > 1440:
        raise ConfError("OFFLINE_HOLD_MIN: 0-1440 minutes")
    if not re.fullmatch(r"\d{1,2}", c["TRAVEL_MAX_CONCURRENT"]) or not 1 <= int(c["TRAVEL_MAX_CONCURRENT"]) <= 20:
        raise ConfError("TRAVEL_MAX_CONCURRENT: 1-20")
    if c["HOME_LAN_NETS"] not in ("auto", "none"):
        import ipaddress
        try:
            [ipaddress.ip_network(n, strict=False) for n in c["HOME_LAN_NETS"].split(",") if n]
        except ValueError:
            raise ConfError("HOME_LAN_NETS: auto, none, or networks like 10.x.x.x/24") from None
    if not re.fullmatch(r"\d{1,5}", c["SSH_PORT"]) or not 1 <= int(c["SSH_PORT"]) <= 65535:
        raise ConfError("SSH_PORT: 1-65535")
    c["SSH_PORT"] = int(c["SSH_PORT"])
    for k in ("READ_GROUP", "OWNER"):
        if not re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", c[k]):
            raise ConfError(f"{k}: a user or group name")
    return c


# ----------------------------------------------------------------------------------------------- tags --
# 2026-11-28 (operator): the report, apply.sh status and every message name a device only as dev-<10 hex>, the DNS
# leak watch's HMAC of its name under the same key (TAG_KEY_FILE; dns_leak_watch.tag_of, a test holds them equal).
def tag_of(name: str, key: bytes | None = None, path: str = DEFAULTS["TAG_KEY_FILE"]) -> str:
    import hmac
    if key is None:
        try:
            key = bytes.fromhex(Path(path).read_text().strip())
        except (OSError, ValueError):
            key = b""
    n = (name or "").strip().lower().encode()
    h = hmac.new(key, n, "sha256").hexdigest() if key else hashlib.sha256(b"ctdc-dnsleak-tag\n" + n).hexdigest()
    return "dev-" + h[:10]


def tagged_peers(peers: list[dict], key_path: str, live: list[dict] | None = None, pins: dict | None = None) -> list[dict]:
    """decide()'s peer list for the report: tags in place of names -- each device's machine-key tag (as the DNS leak
    watch keys it; LIVE is the tailnet peer list in the same order), else the tag of its name."""
    out = []
    for i, p in enumerate(peers):
        mk = (live[i].get("machine") if live and i < len(live) else "") or ""
        pk = ((pins or {}).get(p["pinned_as"]) or {}).get("machine", "") if p["pinned_as"] else ""
        out.append({"tag": tag_of(mk or p["host"], path=key_path) if (mk or p["host"]) else "",
                    "pinned_as": tag_of(pk or p["pinned_as"], path=key_path) if p["pinned_as"] else "",
                    "state": p["state"]})
    return out


# ---------------------------------------------------------------------------------------------- state --
def read_pins(path: Path) -> dict:
    out = {}
    try:
        for line in path.read_text().splitlines():
            f = line.split()
            if len(f) in (2, 3) and HOST_RE.fullmatch(f[0]):
                out[f[0]] = {"machine": f[1], "role": f[2] if len(f) == 3 else "device"}
    except OSError:
        pass
    return out


def read_state(c: dict) -> dict:
    sd, ld = Path(c["STATE_DIR"]), Path(c["LOCK_DIR"])
    try:
        lockdown = json.loads((sd / "lockdown.json").read_text())
    except (OSError, ValueError):
        lockdown = None
    return {"pins": read_pins(Path(c["PINS"])),
            "locked": sorted(p.name for p in ld.glob("*") if p.is_file()) if ld.is_dir() else [],
            "passes": sorted(p.name for p in (sd / "passes").glob("*") if p.is_file()) if (sd / "passes").is_dir() else [],
            "lockdown": lockdown}


def tailnet_peers(run=None) -> list[dict] | None:
    """[{host, ips, machine, nodekey, user, tags}] for every peer, or None when Tailscale cannot be read."""
    run = run or (lambda cmd: subprocess.run(cmd, capture_output=True, text=True, timeout=20).stdout)
    try:
        st = json.loads(run(["tailscale", "status", "--json"]) or "")
    except (ValueError, Exception):
        return None
    out = []
    for p in (st.get("Peer") or {}).values():
        ips = [ip for ip in p.get("TailscaleIPs") or [] if ip]
        if not ips:
            continue
        try:
            who = json.loads(run(["tailscale", "whois", "--json", ips[0]]) or "{}")
        except (ValueError, Exception):
            who = {}
        node = who.get("Node") or {}
        # 2027-01-01: the login and the ACL tags, for the window policy (and a bypass window's login-change close)
        user = str((who.get("UserProfile") or {}).get("LoginName") or "")
        # machine key when given, else the stable node ID (whois exposes no peer machine key here, 2026-11-28)
        out.append({"host": p.get("HostName") or "", "ips": ips,
                    "alias": (p.get("DNSName") or "").split(".")[0].strip().lower(), "online": bool(p.get("Online", True)),
                    "machine": node.get("Machine") or node.get("StableID") or p.get("ID") or "",
                    "nodekey": node.get("Key") or "", "id": p.get("ID") or "", "user": user,
                    "tags": [t for t in node.get("Tags") or [] if isinstance(t, str)],
                    # Tailscale's current direct endpoint (host only): the home-network presence check of a window
                    "endpoint": (p.get("CurAddr") or "").rsplit(":", 1)[0].strip("[]")})
    return out


def decide(state: dict, peers: list[dict], allowlist: bool, reauth_passes: bool = True, rebind=()) -> dict:
    """{allow, cut, gate, dropped, notes}: address lists per set, and who each peer is."""
    pins, locked, passes, ld = state["pins"], set(state["locked"]), set(state["passes"]), state["lockdown"]
    by_machine = {v["machine"]: h for h, v in pins.items()}
    snap = (ld or {}).get("nodekeys") or {}
    allow, cut, gate, notes, peers_out = [], [], [], [], []
    names_of = {}
    for h, v in pins.items():
        names_of.setdefault(v["machine"], []).append(h)
    for p in peers:
        host = by_machine.get(p["machine"]) if p["machine"] else None
        who = {"host": p["host"], "pinned_as": host or "", "state": ""}
        # 2026-11-28: if one node is pinned under several names, a lock, pass or hold under ANY of them is the node's
        alln = set(names_of.get(p["machine"], [])) if host else set()
        if host and (alln & locked):
            cut += p["ips"]; who["state"] = "LOCKED: cut off"
            peers_out.append(who)
            continue
        if host and (alln & set(rebind)) and not (alln & passes):
            gate += p["ips"]; who["state"] = "HELD: re-logged in, gate-only until a signed pass"
            peers_out.append(who)
            continue
        if host and (alln & passes):
            host = sorted(alln & passes)[0]
        if host is None:
            who["state"] = "unpinned" + (" (a pinned NAME on another machine)" if p["host"] in pins else "")
            if ld is not None:
                cut += p["ips"]; who["state"] += ", dropped (lockdown)"
            elif allowlist:
                who["state"] += ", dropped (allowlist)"
            peers_out.append(who)
            continue
        if host in locked:
            cut += p["ips"]; who["state"] = "LOCKED: cut off"
        elif host in rebind and host not in passes:
            gate += p["ips"]; who["state"] = "HELD: re-logged in, gate-only until a signed pass"
        elif ld is not None:
            reauth = (reauth_passes and bool(snap.get(host)) and bool(p["nodekey"])
                      and p["nodekey"] != snap.get(host))         # a new node key: re-authenticated through Tailscale
            if host in passes or reauth:
                allow += p["ips"]; who["state"] = "passed (" + ("signed pass" if host in passes else "re-authenticated") + ")"
            else:
                gate += p["ips"]; who["state"] = "gate-only (lockdown)"
        else:
            allow += p["ips"]; who["state"] = "allowed"
        peers_out.append(who)
    effective_allowlist = allowlist or ld is not None
    if effective_allowlist and not allow and not gate:
        notes.append("allowlist NOT applied: it would resolve to zero addresses and cut every device off")
        effective_allowlist = False
    return {"allow": sorted(set(allow)), "cut": sorted(set(cut)), "gate": sorted(set(gate)),
            "allowlist": effective_allowlist, "peers": peers_out, "notes": notes}


# ------------------------------------------------------------------------------------ Tailnet Lock pin --
# LOCK_PIN (root-owned, outside the repo, like the manifest signing pin): the tailnet's trusted Tailnet Lock signing
# keys as `name tlpub:<64 hex>` lines, one named pi5 for this box. The live set must equal it exactly and this box's
# own key must be the pi5 line, or a device lockdown starts (a rogue signer, a removed one, or Tailnet Lock off).
TLPUB = re.compile(r"tlpub:[0-9a-f]{64}")


def read_lock_pin(path: Path) -> dict | None:
    try:
        text = path.read_text()
    except OSError:
        return None
    out = {}
    for line in text.splitlines():
        f = line.split()
        if len(f) == 2 and not f[0].startswith("#") and TLPUB.fullmatch(f[1]):
            out[f[0]] = f[1]
    return out


def lock_status(run=None) -> dict | None:
    """{enabled, trusted: set, self} from `tailscale lock status`, or None when it cannot be read."""
    run = run or (lambda cmd: subprocess.run(cmd, capture_output=True, text=True, timeout=20).stdout)
    try:
        text = run(["tailscale", "lock", "status"]) or ""
    except Exception:
        return None
    if not text.strip():
        return None
    enabled = bool(re.search(r"Tailnet Lock is ENABLED", text))
    trusted = set(TLPUB.findall(text.split("Trusted signing keys:", 1)[1])) if "Trusted signing keys:" in text else set()
    m = re.search(r"This node's tailnet-lock key: (tlpub:[0-9a-f]{64})", text)
    return {"enabled": enabled, "trusted": trusted, "self": m.group(1) if m else ""}


def lock_problems(pin: dict, st: dict) -> list[str]:
    """What differs from the pin, by count only (keys are never put in a report or a notice)."""
    probs = []
    if not st["enabled"]:
        probs.append("Tailnet Lock is not enabled")
    want = set(pin.values())
    if st["trusted"] - want:
        probs.append(f"{len(st['trusted'] - want)} trusted signing key(s) not in the pin")
    if want - st["trusted"]:
        probs.append(f"{len(want - st['trusted'])} pinned signing key(s) no longer trusted")
    if pin.get("pi5") and st["self"] != pin["pi5"]:
        probs.append("this box's own Tailnet Lock key is not the pinned pi5 key")
    return probs


def start_lockdown(c: dict, peers: list[dict], pins: dict, why: str, now: float, notify=None) -> None:
    """Root starts the device lockdown (the record the gate and this firewall read), owned by OWNER like the gate's."""
    by_machine = {v["machine"]: h for h, v in pins.items()}
    snap = {by_machine[p["machine"]]: p["nodekey"] for p in peers if p["machine"] in by_machine}
    sd = Path(c["STATE_DIR"])
    sd.mkdir(parents=True, exist_ok=True)
    f = sd / "lockdown.json"
    tmp = f.with_name(f.name + ".tmp")
    tmp.write_text(json.dumps({"start": now, "nodekeys": snap, "reason": why, "by": "device-access firewall"}))
    os.chmod(tmp, 0o600)
    if os.geteuid() == 0:
        import pwd
        pw = pwd.getpwnam(c["OWNER"])
        os.chown(tmp, pw.pw_uid, pw.pw_gid)
    os.replace(tmp, f)
    for p in (sd / "passes").glob("*") if (sd / "passes").is_dir() else []:
        p.unlink(missing_ok=True)
    (notify or _notice)(c, f"device LOCKDOWN started automatically: {why}. Every pinned device is gate-only. "
                           f"End it (signed): scripts/device-release-gate.sh thaw", f"lockdown:{int(now)}")


def _notice(c: dict, text: str, event: str = "", urgent: bool = False) -> None:
    """The notice, sent through the gate as OWNER (it has the dispatch env); never as root, never a shell.
    2026-12-30 (operator, after a silent re-login hold): EVENT names this one event (kind, device tag, the event's own
    start time). The gate makes it the push identity and emails it, so a second hold is never suppressed as a repeat
    of the first."""
    try:
        extra = [event] if event else []
        if urgent and event:                  # 2027-01-01: a failed privacy-window close (the gate raises the priority)
            extra.append("urgent")
        subprocess.run(["runuser", "-u", c["OWNER"], "--", c["GATE"], "notice", text[:600], *extra],
                       capture_output=True,
                       timeout=60, stdin=subprocess.DEVNULL)
    except Exception:
        pass


# ---------------------------------------------------------------------------------- the firewall ledger --
def box_identity(sources=IDENTITY_SOURCES) -> str:
    """A hash of this box's hardware serial and machine id ('' when neither can be read). Never printed."""
    parts = []
    for s in sources:
        try:
            parts.append(Path(s).read_bytes().strip(b"\0\n "))
        except OSError:
            parts.append(b"")
    return hashlib.sha256(b"\n".join(parts)).hexdigest() if any(parts) else ""


def _write_root(path: Path, text: str, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text)
    os.chmod(tmp, mode)
    if os.geteuid() == 0:
        os.chown(tmp, 0, 0)
    os.replace(tmp, path)


def load_ledger(c: dict) -> dict | None:
    try:
        led = json.loads(Path(c["LEDGER"]).read_text())
    except (OSError, ValueError):
        return None
    return led if isinstance(led, dict) else None


def save_ledger(c: dict, led: dict) -> None:
    led["used"] = (led.get("used") or [])[-200:]
    _write_root(Path(c["LEDGER"]), json.dumps(led, sort_keys=True, indent=1))


def new_ledger(c: dict, identity: str) -> dict:
    return {"identity": identity if c["BIND"] == "yes" else "", "pins": {}, "locks": {}, "lockdown": None,
            "edge": {}, "used": []}


def _canonical(rec: dict) -> bytes:
    """governance.approval_canonical(row, "allow"), rebuilt here (root never imports the checkout; a test holds the two
    byte-for-byte equal)."""
    h = lambda s: hashlib.sha256((s or "").encode("utf-8")).hexdigest()
    return "\n".join(["corporatetraveldc-approval v2", f"id: {rec['id']}", "action: allow",
                      f"kind: {rec.get('kind') or 'sudo'}", f"requester: {rec.get('requester') or '-'}",
                      f"expires_at: {int(rec['expires_at'])}", f"command-sha256: {h(rec['command'])}",
                      f"pattern-sha256: {h(rec.get('command_pattern') or '')}",
                      f"reason-sha256: {h(rec.get('reasoning') or '')}"]).encode("utf-8")


def ssh_verify(signers: Path, principal: str, armored: str, message: bytes) -> bool:
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        sig = Path(td) / "sig"
        sig.write_text(armored)
        try:
            r = subprocess.run(["ssh-keygen", "-Y", "verify", "-f", str(signers), "-I", principal, "-n",
                                APPROVAL_NAMESPACE, "-s", str(sig)], input=message, capture_output=True, timeout=20)
        except Exception:
            return False
    return r.returncode == 0


def receipt_ok(c: dict, what: str, host: str, since: float, verify=None) -> str:
    """The approval id of a verified signed device-access WHAT [HOST] receipt made after SINCE, or ''."""
    signers = Path(c["SIGNERS"])
    if not signers.is_file():
        return ""
    try:
        rec = json.loads((Path(c["STATE_DIR"]) / "receipts" / (f"{what}-{host}" if host else what)).read_text())
        cmd = json.loads(rec["command"])
        armored = base64.b64decode(rec["resolution_sig"], validate=True).decode("ascii")
        signer, expires = str(rec["resolved_by"]), float(rec["expires_at"])
    except (OSError, ValueError, KeyError, TypeError):
        return ""
    pattern = f"device-access-{what}" + (f"-{host}" if host else "")
    if (rec.get("kind") != "device-access" or cmd != {"type": "device-access", "what": what, "host": host}
            or rec.get("command_pattern") != pattern or not re.fullmatch(r"[A-Za-z0-9_.@-]{1,64}", signer)
            or rec.get("requester") == signer or expires <= since):
        return ""
    return str(rec["id"]) if (verify or ssh_verify)(signers, signer, armored, _canonical(rec)) else ""


def merge(c: dict, state: dict, led: dict, now: float, verify=None) -> tuple[dict, list[str]]:
    """The state the firewall enforces: the gate's, held by the ledger (LED is updated in place)."""
    notes = []
    ok = lambda what, host, since: receipt_ok(c, what, host, since, verify)
    gl, rl = state["lockdown"], led.get("lockdown")
    frozen = rl is not None                     # pins freeze from the pass AFTER a lockdown began, not mid-pass
    if gl is not None and rl is None:
        led["lockdown"] = rl = dict(gl)
    elif gl is None and rl is not None:
        rid = ok("thaw", "", float(rl.get("start", 0)))
        if rid and rid not in led["used"]:
            led["used"].append(rid)
            led["lockdown"] = rl = None
            notes.append("lockdown ended at the firewall (signed thaw verified)")
        else:
            notes.append("lockdown HELD at the firewall: the gate's record is gone, no verified signed thaw")
    gp, rp = state["pins"], led.setdefault("pins", {})
    if not frozen:
        led["pins"] = rp = {h: dict(v) for h, v in gp.items()}
    else:
        changed = [h for h, v in gp.items() if h not in rp or rp[h]["machine"] != v["machine"]]
        if changed:
            notes.append(f"{len(changed)} pin change(s) ignored during the lockdown")
        led["pins"] = rp = {h: v for h, v in rp.items() if h in gp}
    rk = led.setdefault("locks", {})
    for h in state["locked"]:
        rk.setdefault(h, {"since": now})
    held = 0
    for h in sorted(set(rk) - set(state["locked"])):
        rid = ok("unlock", h, float(rk[h]["since"]))
        if rid and rid not in led["used"]:
            led["used"].append(rid)
            del rk[h]
            notes.append("a lock ended at the firewall (signed unlock verified)")
        else:
            held += 1
    if held:
        notes.append(f"{held} lock(s) HELD at the firewall: removed in the gate without a verified signed unlock")
    passes = []
    if rl is not None:
        passes = [h for h in state["passes"] if ok("pass", h, float(rl.get("start", 0)))]
        if len(passes) < len(state["passes"]):
            notes.append(f"{len(state['passes']) - len(passes)} pass(es) without a verified receipt: still gate-only")
    return {"pins": rp, "locked": sorted(rk), "passes": passes, "lockdown": rl}, notes


# ------------------------------------------------------------------------------------- the edge (Tailscale API) --
def read_token(path: Path) -> str:
    """The Tailscale API token: a regular root-owned file, no group/other access, no symlink. Read here only, sent
    only as a request header; never on a command line, in a report or a log."""
    try:
        st = path.lstat()
    except OSError:
        return ""
    import stat
    if not stat.S_ISREG(st.st_mode) or st.st_uid != 0 or st.st_mode & 0o077:
        return ""
    return path.read_text().strip()


def ts_expire(device_id: str, token: str) -> int:
    import urllib.error
    import urllib.request
    req = urllib.request.Request(f"{TS_API}/device/{device_id}/expire", method="POST", data=b"",
                                 headers={"Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except Exception:
        return 0


def edge_push(c: dict, eff: dict, peers: list[dict], led: dict, now: float, post=None) -> dict:
    """Expire at the Tailscale edge, once per device and node key: every LOCKED pinned device (locked), plus every
    unpinned peer during a lockdown (all). A re-authenticated node key while still locked is expired again."""
    mode = c["EDGE_EXPIRE"]
    if mode == "no":
        return {"mode": "no"}
    token = read_token(Path(c["TS_API_TOKEN_FILE"]))
    if not token:
        return {"mode": mode, "ok": False, "why": "no usable API token file (root, 0600)"}
    by_machine = {v["machine"]: h for h, v in eff["pins"].items()}
    targets = []
    for p in peers:
        host = by_machine.get(p["machine"]) if p["machine"] else None
        if (host is not None and host in eff["locked"]) or (mode == "all" and host is None and eff["lockdown"]):
            targets.append(p)
    edge, sent, failed = led.setdefault("edge", {}), 0, 0
    for p in targets:
        if not re.fullmatch(r"[A-Za-z0-9]{1,64}", p.get("id") or ""):
            failed += 1
            continue
        mark = edge.get(p["id"]) or {}
        if mark.get("nodekey") == p["nodekey"] and (mark.get("ok") or now - float(mark.get("at", 0)) < EDGE_RETRY_S):
            continue
        code = (post or ts_expire)(p["id"], token)
        good = 200 <= code < 300
        edge[p["id"]] = {"nodekey": p["nodekey"], "at": now, "ok": good, "code": code}
        sent, failed = sent + good, failed + (not good)
    return {"mode": mode, "ok": failed == 0, "targets": len(targets), "expired_now": sent, "failed": failed}


# ------------------------------------------------------------------------------------ binding tripwire --
# 2026-11-28 (operator): the ledger keeps, per pinned device, a keyed hash (the tag key) of its node ID + node key.
#   same node ID, new node key (a re-login: a key renewal, a sign-in, or someone with the device unlocked)
#       -> HELD: gate-only until a pass is signed on the device (ctdc-release); REAUTH_PASSES defaults to no
#   a pinned name (host or tailnet name) on a DIFFERENT node ID (a reinstall, or another device)
#       -> device LOCKDOWN (start_lockdown): every device gate-only until a signed thaw
#   a pinned node that is offline or signed out is NOT held (2026-12-31, operator: devices that are off for days
#       must not lock). A device that comes back with a new node key is still held, by the re-login rule above.
#       Holds that the retired offline rule placed (why = offline / gone) are released on the next pass.
# Only hashes are stored; no node key or ID appears in a report or a notice (tags only).
def _binding(key: bytes, node_id: str, nodekey: str) -> str:
    import hmac
    return hmac.new(key or b"ctdc-devaccess-binding", f"{node_id}|{nodekey}".encode(), "sha256").hexdigest()[:32]


def check_bindings(c: dict, eff: dict, peers: list[dict], led: dict, now: float, notify=None, verify=None) -> dict:
    """{rebind: hosts held, replaced: reason or '', notes}. Updates LED in place."""
    try:
        key = bytes.fromhex(Path(c["TAG_KEY_FILE"]).read_text().strip())
    except (OSError, ValueError):
        key = b""
    tg = lambda h: tag_of(eff["pins"][h]["machine"] or h, path=c["TAG_KEY_FILE"])
    send = notify or _notice
    pins = eff["pins"]
    binds, rh = led.setdefault("bindings", {}), led.setdefault("rebind", {})
    led.pop("gone", None)                                     # the pre-12-31 quiet alert; replaced by the hold
    live = {p["machine"]: p for p in peers if p.get("machine")}
    notes, replaced = [], ""
    led.pop("offline", None)                                  # the retired offline clock (2026-12-31)
    for h in [h for h, v in rh.items() if v.get("why") in ("offline", "gone")]:
        del rh[h]
        _mark_rebind(c, h, None)
        notes.append(f"{tg(h) if h in pins else h}: offline hold released (the offline rule is retired)")
    for h, v in pins.items():
        p = live.get(v["machine"])
        if p is None:                                         # signed out or removed: no hold; a return with a
            continue                                          # new node key is a re-login, held below
        if not p.get("nodekey"):
            continue
        cur = _binding(key, v["machine"], p["nodekey"])
        if h not in binds:
            binds[h] = {"b": cur, "at": now}
        elif binds[h]["b"] != cur and h not in rh and window_active(led, h, now) and (
                not led["windows"][h].get("bp") or (p.get("user") or "").lower() == led["windows"][h].get("user")):
            # (bypass and travel: only the SAME Tailscale login; a different one is held, and the sweep closes it)
            # 2027-01-01 (operator): a re-login inside this device's own privacy window is accepted, not held
            binds[h] = {"b": cur, "at": now}
            led["windows"][h]["accepted"] = int(led["windows"][h].get("accepted", 0)) + 1
            notes.append(f"{tg(h)}: re-login accepted inside its privacy window")
        elif binds[h]["b"] != cur and h not in rh:
            rh[h] = {"since": now, "b": cur}
            _mark_rebind(c, h, now)
            send(c, f"{tg(h)}: re-logged in to Tailscale (a new node key). HELD: gate-only until a pass is signed on "
                    f"the device (ctdc-release), or: sudo config/device-access/apply.sh release {tg(h)}",
                 f"rebind:{tg(h)}:{int(now)}")
    for h in list(rh):
        if receipt_ok(c, "pass", h, float(rh[h]["since"]), verify):
            p = live.get(pins[h]["machine"]) if h in pins else None
            cur = _binding(key, pins[h]["machine"], p["nodekey"]) if p and p.get("nodekey") else ""
            binds[h] = {"b": cur or rh[h].get("b", binds.get(h, {}).get("b", "")), "at": now}
            del rh[h]
            _mark_rebind(c, h, None)
            notes.append(f"{tg(h)}: re-login accepted (signed pass verified)")
    names = {n.lower(): n for n in pins}
    for p in peers:                 # only an ONLINE node: a stale offline entry from an old install is no threat
        if not p.get("machine") or not p.get("online", True) or p["machine"] in {v["machine"] for v in pins.values()}:
            continue
        for n in {(p.get("host") or "").strip().lower(), p.get("alias") or ""}:
            if n and n in names:
                replaced = (f"the name of pinned device {tg(names[n])} is on a different Tailscale node "
                            f"(a reinstall, or another device)")
    return {"rebind": sorted(rh), "replaced": replaced, "notes": notes}


def _mark_rebind(c: dict, host: str, since: float | None) -> None:
    """The marker the release gate reads: STATE_DIR/rebind/<host> (owned by OWNER, like the gate's own state)."""
    d = Path(c["STATE_DIR"]) / "rebind"
    f = d / host
    if since is None:
        f.unlink(missing_ok=True)
        (Path(c["STATE_DIR"]) / "passes" / host).unlink(missing_ok=True)
        return
    d.mkdir(parents=True, exist_ok=True)
    f.write_text(f"{since}\n")
    os.chmod(f, 0o600)
    if os.geteuid() == 0:
        import pwd
        pw = pwd.getpwnam(c["OWNER"])
        for x in (d, f):
            os.chown(x, pw.pw_uid, pw.pw_gid)


# ------------------------------------------------------------------------------------------- privacy window --
# 2027-01-01 (operator): "a privacy window in multiple phases": captive (at most 10 minutes) and open (at most 30).
# "Without making the entire network a target. Also, if something happens, it limits it just to that specific device."
# Later the same day:
#   - captive: "everything goes through the Pi-hole, but it's not blocked" (no block for that device is the default);
#   - bypass: "completely outside of Pi-hole, with zero records ... truly an anonymous run" (an executive who does not
#     trust our DNS blocking, or who needs their own VPN). "If bypass or travel is enabled, it is a full device or full
#     user on-device split tunnel. Beyond the time, the user, and the approval reason, nothing during that period is
#     tracked whatsoever on Pi-hole or anything.";
#   - travel: "a 24-hour window ... a long trip or a long board meeting that needs to go over VPN while they're in
#     transport ... Keep that by device and user or device and group";
#   - a POLICY: "per device, per username, or group identifier ... much like a DHCP would allow certain devices to be
#     able to do certain things or use specific resources" (window-policy.conf; docs/DEVICE_ACCESS.md).
WINDOW_TIERS = {
    "captive": {"default": 10, "cap": 10, "all": True, "default_all": True, "max_allow": 5, "bypass": False},
    "open": {"default": 30, "cap": 30, "all": True, "default_all": False, "max_allow": 25, "bypass": False},
    "bypass": {"default": 30, "cap": 30, "all": False, "default_all": False, "max_allow": 0, "bypass": True},
    "travel": {"default": 1440, "cap": 1440, "all": False, "default_all": False, "max_allow": 0, "bypass": True}}
WINDOW_MAX = 2                     # captive, open and bypass windows open at the same time, box-wide (travel apart)
BYPASS_MAX = 1                     # bypass windows at the same time, box-wide (travel has TRAVEL_MAX_CONCURRENT)
TRAVEL_REMIND_S = 3600             # a quiet reminder one hour before a travel window closes
REQUEST_MAX_AGE_S = 600            # a device's own request older than this is refused
WINDOW_GROUP = "ctdc-window-"      # + the device tag: the Pi-hole group the window's device answers from
WINDOW_COMMENT = "ctdc window"     # every Pi-hole row the window creates carries it; the close deletes only these
BYPASS_COMMENT = "ctdc-privwin"    # + the device tag: every runtime nft rule a bypass or travel window inserts
BYPASS_TABLE = "ctdc_privwin"      # + _dev_<hex>: one table per device: its egress refused, DNS to this box refused
SNI_CAPTURE_UNIT = "ctdc-sniwatch-capture.service"
# Each table and chain on this box that records a device's DNS or traffic, or blocks its own DNS or VPN. A bypass or
# travel window puts an accept for the WHOLE device first in each chain that is loaded, and takes it out at the close.
# The minute pass puts back any that a reload of that table removed.
BYPASS_GUARDS = (("ctdc_dnslock", "pre", ("src",)),                     # tailnet port 53 redirected to Pi-hole
                 ("ctdc_dnsleak", "pre_dns", ("src",)),                 # records every DNS destination a device uses
                 ("ctdc_dnsleak", "forward_main", ("src",)),            # records new flows; blocks 53/853/DoH
                 ("ctdc_exitnode", "forward_aggressive_dns_ip", ("src",)),   # DoT/DoQ/DoH drops and their log lines
                 ("ctdc_uplink_meter", "count_flows", ("src", "dst")))  # per-device byte counters, both directions
WINDOW_LOG = 50
DOMAIN_RE = re.compile(r"(?=.{1,253}$)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)(\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+")
LAN_NETS = ("10.x.x.x/8", "172.x.x.x/12", "192.168.x.x/16")


class WindowError(ValueError):
    pass


def window_active(led: dict, host: str, now: float) -> bool:
    w = (led.get("windows") or {}).get(host)
    return bool(w) and float(w.get("end", 0)) > now


def _utc(t: float) -> str:
    return time.strftime("%H:%MZ", time.gmtime(t))


def _utc_long(t: float) -> str:
    return time.strftime("%m-%d %H:%MZ", time.gmtime(t))


def window_args(tier: str, minutes, allow: str | None, all_: bool, lan: str | None, reason: str,
                confirm: bool = False, self_: bool = False) -> dict:
    """Validate a window request. Raises WindowError with the operator's reason text never echoed."""
    import ipaddress
    if tier not in WINDOW_TIERS:
        raise WindowError("the tier is captive, open, bypass or travel")
    t = WINDOW_TIERS[tier]
    m = t["default"] if minutes in (None, "") else minutes
    try:
        m = int(m)
    except (TypeError, ValueError):
        raise WindowError("--minutes: a whole number") from None
    if not 1 <= m <= t["cap"]:
        raise WindowError(f"--minutes: 1-{t['cap']} for a {tier} window")
    names = [x.strip().lower().rstrip(".") for x in (allow or "").split(",") if x.strip()]
    if t["bypass"] and (names or all_):
        raise WindowError(f"a {tier} window takes no --allow or --all: it takes the whole device out of the stack")
    if tier == "bypass" and not confirm and not self_:
        raise WindowError("a bypass window keeps no traffic records: add --i-understand-no-records")
    if all_ and names:
        raise WindowError("--allow and --all together: pick one")
    if all_ and not t["all"]:
        raise WindowError(f"--all is not for a {tier} window")
    if t["default_all"] and not names:
        all_ = True                                          # captive: through Pi-hole, but nothing blocked
    if len(names) > t["max_allow"]:
        raise WindowError(f"--allow: at most {t['max_allow']} names for a {tier} window")
    bad = [n for n in names if "*" in n or not DOMAIN_RE.fullmatch(n) or "." not in n]
    if bad:
        raise WindowError(f"--allow: {len(bad)} name(s) are not exact domain names (no wildcards, no regex)")
    if lan:
        try:
            a = ipaddress.ip_address(lan)
        except ValueError:
            raise WindowError("--lan: an IP address") from None
        if a.version != 4 or not any(a in ipaddress.ip_network(n) for n in LAN_NETS):
            raise WindowError("--lan: a home-LAN IPv4 address (10/8, 172.16/12, 192.168/16)")
        if t["bypass"]:
            raise WindowError(f"--lan is refused for {tier}: bypass and travel are for use OFF the home network (on "
                              f"home Wi-Fi the traffic leaves through our IP and is not covered)")
        if not (names or all_):
            raise WindowError("--lan only matters with --allow or --all")
    r = " ".join((reason or "").split())
    if not 3 <= len(r) <= 300 or any(ord(ch) < 32 for ch in r):
        raise WindowError("--reason: 3-300 characters, one line")
    out = {"tier": tier, "minutes": m, "allow": sorted(set(names)), "all": bool(all_), "lan": lan or "",
           "reason_sha": hashlib.sha256(r.encode()).hexdigest()}
    if t["bypass"]:
        out["reason"] = r          # 2027-01-01 (operator): bypass and travel keep the reason as TEXT (root ledger)
    return out


# -- the window policy ------------------------------------------------------------------------------------------------
CLASS_KEYS = {"tiers", "max_min", "travel_max_min", "self", "approve_bypass", "approve_travel"}
NAME_RE = re.compile(r"[a-z][a-z0-9_-]{0,31}")
LOGIN_RE = re.compile(r"[A-Za-z0-9._%+@-]{1,128}")
TSTAG_RE = re.compile(r"tag:[a-z0-9][a-z0-9-]{0,62}")
REF_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,62}")
MEMBER_RE = re.compile(r"device\s+(\S+)((?:\s*\+\s*(?:user|group)\s+\S+)*)\s*=\s*(\S+)")
PRECEDENCE = ("device+user+group", "device+user", "device+group", "device", "user", "tag", "group")


class PolicyError(ValueError):
    pass


def parse_policy(text: str) -> dict:
    """window-policy.conf. Fails closed: any line it does not understand is an error (the whole file is refused)."""
    pol = {"classes": {}, "lines": [], "members": {},
           "deny": {"device": set(), "user": set(), "tag": set(), "group": set()}}
    seen = set()
    for n, raw in enumerate(text.splitlines(), 1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        m = re.fullmatch(r"class\s+([a-z][a-z0-9_-]{0,31})\s*:(.*)", line)
        if m:
            name = m.group(1)
            if name in pol["classes"]:
                raise PolicyError(f"line {n}: class {name} twice")
            cls = {"tiers": set(), "max_min": 10, "travel_max_min": 1440, "self": False, "approve_bypass": "operator",
                   "approve_travel": "none"}
            for kv in m.group(2).split():
                if "=" not in kv:
                    raise PolicyError(f"line {n}: {kv!r} is not key=value")
                k, v = kv.split("=", 1)
                if k not in CLASS_KEYS:
                    raise PolicyError(f"line {n}: unknown key {k}")
                if k == "tiers":
                    cls["tiers"] = {x for x in v.split(",") if x}
                    if not cls["tiers"] <= set(WINDOW_TIERS):
                        raise PolicyError(f"line {n}: tiers: captive, open, bypass, travel")
                elif k in ("max_min", "travel_max_min"):
                    cap = 30 if k == "max_min" else 1440
                    if not re.fullmatch(r"\d{1,4}", v) or not 1 <= int(v) <= cap:
                        raise PolicyError(f"line {n}: {k}: 1-{cap}")
                    cls[k] = int(v)
                elif k == "self":
                    if v not in ("yes", "no"):
                        raise PolicyError(f"line {n}: self: yes or no")
                    cls[k] = v == "yes"
                else:
                    if v not in ("operator", "none"):
                        raise PolicyError(f"line {n}: {k}: operator or none")
                    cls[k] = v
            pol["classes"][name] = cls
            continue
        m = MEMBER_RE.fullmatch(line)
        if m:
            parts = re.findall(r"\+\s*(user|group)\s+(\S+)", m.group(2))
            kinds = [k for k, _ in parts]
            if len(kinds) != len(set(kinds)):
                raise PolicyError(f"line {n}: one user and one group at most")
            d = dict(parts)
            ref = m.group(1)
            if not REF_RE.fullmatch(ref):
                raise PolicyError(f"line {n}: {ref!r} is not a pinned name or a dev- tag")
            if "user" in d and not LOGIN_RE.fullmatch(d["user"]):
                raise PolicyError(f"line {n}: not a login name")
            if "group" in d and not NAME_RE.fullmatch(d["group"]):
                raise PolicyError(f"line {n}: not a group name")
            kind = "device" + ("+user" if "user" in d else "") + ("+group" if "group" in d else "")
            _add_line(pol, seen, n, kind, (kind, ref.lower(), d.get("user", "").lower(), d.get("group", "")),
                      m.group(3))
            continue
        m = re.fullmatch(r"(user|tag|group)\s+(\S+)\s*=\s*(\S+)", line)
        if m:
            kind, val = m.group(1), m.group(2)
            if not {"user": LOGIN_RE, "tag": TSTAG_RE, "group": NAME_RE}[kind].fullmatch(val):
                raise PolicyError(f"line {n}: not a {kind} name")
            _add_line(pol, seen, n, kind, (kind, val.lower() if kind == "user" else val), m.group(3))
            continue
        m = re.fullmatch(r"members\s+([a-z][a-z0-9_-]{0,31})\s*=\s*(\S+)", line)
        if m:
            refs = [x for x in m.group(2).split(",") if x]
            if not refs or any(not REF_RE.fullmatch(r) for r in refs):
                raise PolicyError(f"line {n}: members are pinned names or dev- tags")
            pol["members"].setdefault(m.group(1), set()).update(r.lower() for r in refs)
            continue
        m = re.fullmatch(r"deny\s+(device|user|tag|group)\s+(\S+)", line)
        if m:
            pol["deny"][m.group(1)].add(m.group(2).lower() if m.group(1) in ("device", "user") else m.group(2))
            continue
        raise PolicyError(f"line {n}: not understood (class, device, user, tag, group, members or deny)")
    if "default" not in pol["classes"]:
        raise PolicyError("no default class")
    for ln in pol["lines"]:
        if ln["class"] not in pol["classes"]:
            raise PolicyError(f"line {ln['n']}: no class {ln['class']}")
        grp = ln["key"][1] if ln["kind"] == "group" else (ln["key"][3] if "group" in ln["kind"] else "")
        if grp and grp not in pol["members"]:
            raise PolicyError(f"line {ln['n']}: group {grp} has no members line")
    return pol


def _add_line(pol: dict, seen: set, n: int, kind: str, key: tuple, cls: str) -> None:
    if key in seen:
        raise PolicyError(f"line {n}: the same membership twice")
    seen.add(key)
    pol["lines"].append({"n": n, "kind": kind, "key": key, "class": cls})


def load_policy(c: dict) -> dict:
    p = Path(c["WINDOW_POLICY"])
    try:
        return parse_policy(p.read_text())
    except OSError:
        raise WindowError(f"no window policy at {p} (apply.sh install puts the template there), or --override-policy"
                          ) from None
    except PolicyError as e:
        raise WindowError(f"the window policy is refused ({e}); fix it, or --override-policy") from None


def resolve_policy(pol: dict, host: str, tag: str, peer: dict | None) -> dict:
    """The class for one device: {name, class, source, line}. Most specific first: device + user + group, device +
    user, device + group, device, user, tag, group, then default. A deny line wins over everything."""
    refs = {host.lower(), tag.lower()}
    groups = {g for g, mem in pol["members"].items() if mem & refs}
    user = ((peer or {}).get("user") or "").lower()
    tags = set((peer or {}).get("tags") or [])
    dn = pol["deny"]
    if refs & dn["device"]:
        raise WindowError("refused by the window policy (a deny line for this device)")
    if groups & dn["group"]:
        raise WindowError("refused by the window policy (a deny line for a group of this device)")
    if peer is None and (dn["user"] or dn["tag"]):
        raise WindowError("the device is not on the tailnet, so its user and tag deny lines cannot be checked")
    if user and user in dn["user"]:
        raise WindowError("refused by the window policy (a deny line for this user)")
    if tags & dn["tag"]:
        raise WindowError("refused by the window policy (a deny line for a tag of this device)")

    def hit(ln: dict) -> bool:
        k = ln["key"]
        if ln["kind"].startswith("device"):
            return (k[1] in refs and ("user" not in ln["kind"] or (bool(user) and k[2] == user))
                    and ("group" not in ln["kind"] or k[3] in groups))
        if ln["kind"] == "user":
            return bool(user) and k[1] == user
        if ln["kind"] == "tag":
            return k[1] in tags
        return k[1] in groups

    for kind in PRECEDENCE:
        found = [ln for ln in pol["lines"] if ln["kind"] == kind and hit(ln)]
        if not found:
            continue
        if len({ln["class"] for ln in found}) > 1:
            raise WindowError(f"the window policy is ambiguous for this device: two {kind} lines give two classes")
        return {"name": found[0]["class"], "class": pol["classes"][found[0]["class"]], "source": kind,
                "line": found[0]["n"]}
    return {"name": "default", "class": pol["classes"]["default"], "source": "default", "line": 0}


def check_policy(res: dict, req: dict, self_: bool) -> bool:
    """Whether the class allows this request; True when it needs the operator's signature. Raises with the reason."""
    cls, tier, name = res["class"], req["tier"], res["name"]
    if tier not in cls["tiers"]:
        raise WindowError(f"the window policy (class {name}, from a {res['source']} line) does not allow {tier}")
    if WINDOW_TIERS[tier]["bypass"] and "+" not in res["source"]:
        raise WindowError(f"{tier} needs a compound membership line (device + user + group, device + user, or device "
                          f"+ group); this device matched a {res['source']} line")
    cap = cls["travel_max_min"] if tier == "travel" else cls["max_min"]
    if req["minutes"] > cap:
        raise WindowError(f"--minutes: class {name} allows at most {cap} for {tier}")
    if self_ and not cls["self"]:
        raise WindowError(f"class {name} does not let a device open its own window")
    return self_ and ((tier == "bypass" and cls["approve_bypass"] == "operator")
                      or (tier == "travel" and cls["approve_travel"] == "operator"))


def _pihole(c: dict, args: list[str], runner=None) -> bool:
    """`pihole reloaddns` after each change: it re-reads the lists AND flushes the DNS cache, so the device gets
    its window answers at once, and at the close no answer cached during the window outlives it (reloadlists keeps
    the cache)."""
    runner = runner or (lambda cmd: subprocess.run(cmd, capture_output=True, text=True, timeout=180,
                                                   stdin=subprocess.DEVNULL).returncode)
    try:
        return runner([c["PIHOLE_CMD"], *args]) == 0
    except Exception:
        return False


def _gdb(c: dict):
    import sqlite3
    db = sqlite3.connect(c["PIHOLE_GRAVITY_DB"], timeout=30)
    db.execute("PRAGMA foreign_keys = ON")
    return db


def _keep_owner(c: dict) -> None:
    """Root wrote Pi-hole's database: any -journal/-wal/-shm file it left keeps the database's own owner, so
    pihole-FTL (user pihole) can still write it."""
    g = Path(c["PIHOLE_GRAVITY_DB"])
    try:
        st = g.stat()
    except OSError:
        return
    for suf in ("-journal", "-wal", "-shm"):
        f = g.with_name(g.name + suf)
        try:
            if f.exists() and f.stat().st_uid != st.st_uid and os.geteuid() == 0:
                os.chown(f, st.st_uid, st.st_gid)
        except OSError:
            pass


def ph_open(c: dict, tag: str, ips: list[str], allow: list[str], all_: bool, runner=None) -> dict:
    """Put the device's addresses in a Pi-hole group of their own. Returns the record the close needs: row numbers
    only (no address, no name). One transaction; on any failure nothing stays and WindowError is raised."""
    name = WINDOW_GROUP + tag
    db = _gdb(c)
    try:
        with db:
            if db.execute('SELECT 1 FROM "group" WHERE name = ?', (name,)).fetchone():
                raise WindowError(f"a Pi-hole group {name} is left from an earlier window: close that first")
            cur = db.execute('INSERT INTO "group" (enabled, name, description) VALUES (1, ?, ?)',
                             (name, "privacy window (device access): deleted automatically at the close"))
            gid = cur.lastrowid
            clients, prior = [], set()
            for ip in ips:
                row = db.execute("SELECT id FROM client WHERE ip = ?", (ip,)).fetchone()
                if row:
                    cid = row[0]
                    was = [g for (g,) in db.execute("SELECT group_id FROM client_by_group WHERE client_id = ? "
                                                    "ORDER BY group_id", (cid,))]
                    clients.append({"id": cid, "prior": was, "created": False})
                else:
                    cid = db.execute("INSERT INTO client (ip, comment) VALUES (?, ?)",
                                     (ip, f"{WINDOW_COMMENT} {tag}")).lastrowid
                    was = [0]                                # Pi-hole's trigger put it in Default
                    clients.append({"id": cid, "prior": [], "created": True})
                prior.update(was)
                db.execute("DELETE FROM client_by_group WHERE client_id = ?", (cid,))
                db.execute("INSERT INTO client_by_group (client_id, group_id) VALUES (?, ?)", (cid, gid))
            prior = sorted(prior) or [0]
            if not all_:                                     # every block the device had, in its own group
                q = ",".join("?" * len(prior))
                db.execute(f"INSERT OR IGNORE INTO adlist_by_group (adlist_id, group_id) SELECT DISTINCT adlist_id, ? "
                           f"FROM adlist_by_group WHERE group_id IN ({q})", (gid, *prior))
                db.execute(f"INSERT OR IGNORE INTO domainlist_by_group (domainlist_id, group_id) SELECT DISTINCT "
                           f"domainlist_id, ? FROM domainlist_by_group WHERE group_id IN ({q})", (gid, *prior))
            domains = []
            for d in allow:
                row = db.execute("SELECT id FROM domainlist WHERE domain = ? AND type = 0", (d,)).fetchone()
                if row:                                      # an allow that exists already: only add our group to it
                    db.execute("INSERT OR IGNORE INTO domainlist_by_group (domainlist_id, group_id) VALUES (?, ?)",
                               (row[0], gid))
                    domains.append({"id": row[0], "created": False})
                else:
                    did = db.execute("INSERT INTO domainlist (type, domain, enabled, comment) VALUES (0, ?, 1, ?)",
                                     (d, f"{WINDOW_COMMENT} {tag}")).lastrowid
                    # Pi-hole's trigger gave the new row to Default (everyone): take it back in the same transaction
                    db.execute("DELETE FROM domainlist_by_group WHERE domainlist_id = ?", (did,))
                    db.execute("INSERT INTO domainlist_by_group (domainlist_id, group_id) VALUES (?, ?)", (did, gid))
                    domains.append({"id": did, "created": True})
    except WindowError:
        db.close()
        raise
    except Exception as e:                                   # noqa: BLE001
        db.close()
        raise WindowError(f"Pi-hole's database could not be changed ({type(e).__name__}); nothing changed") from None
    db.close()
    _keep_owner(c)
    rec = {"gid": gid, "name": name, "clients": clients, "prior": prior, "domains": domains, "all": bool(all_)}
    if not _pihole(c, ["reloaddns"], runner):
        ok, _ = ph_close(c, rec, runner)
        raise WindowError("pihole reloaddns failed; the window's Pi-hole change was undone"
                          + ("" if ok else " (the undo ALSO failed: run window status)"))
    return rec


def ph_close(c: dict, rec: dict, runner=None) -> tuple[bool, str]:
    """Undo ph_open exactly. Safe to run again after a partial close: every step checks what is there first."""
    try:
        db = _gdb(c)
        with db:
            g = db.execute('SELECT name FROM "group" WHERE id = ?', (rec["gid"],)).fetchone()
            gid = rec["gid"] if g and g[0] == rec["name"] else None
            for d in rec.get("domains") or []:
                if d["created"]:
                    db.execute("DELETE FROM domainlist WHERE id = ? AND type = 0 AND comment LIKE ?",
                               (d["id"], WINDOW_COMMENT + " %"))
                elif gid is not None:
                    db.execute("DELETE FROM domainlist_by_group WHERE domainlist_id = ? AND group_id = ?", (d["id"], gid))
            groups = {x for (x,) in db.execute('SELECT id FROM "group"')}
            for cl in rec.get("clients") or []:
                if cl["created"]:
                    db.execute("DELETE FROM client WHERE id = ? AND comment LIKE ?", (cl["id"], WINDOW_COMMENT + " %"))
                    continue
                db.execute("DELETE FROM client_by_group WHERE client_id = ?", (cl["id"],))
                for pg in cl.get("prior") or []:
                    if pg in groups and pg != gid:
                        db.execute("INSERT OR IGNORE INTO client_by_group (client_id, group_id) VALUES (?, ?)",
                                   (cl["id"], pg))
            if gid is not None:
                db.execute('DELETE FROM "group" WHERE id = ?', (gid,))
        db.close()
        _keep_owner(c)
    except Exception as e:                                   # noqa: BLE001
        return False, f"Pi-hole's database could not be changed ({type(e).__name__})"
    if not _pihole(c, ["reloaddns"], runner):
        return False, "pihole reloaddns failed"
    return True, "Pi-hole group removed and the device's groups restored"


def _window_log(led: dict, entry: dict) -> None:
    led["window_log"] = ((led.get("window_log") or []) + [entry])[-WINDOW_LOG:]


def _find_pinned(c: dict, led: dict, ref: str) -> str | None:
    pins = led.get("pins") or {}
    mtag = lambda h: tag_of((pins.get(h) or {}).get("machine") or h, path=c["TAG_KEY_FILE"])
    return next((h for h in sorted(pins) if ref.lower() == h.lower() or ref in (mtag(h), tag_of(h, path=c["TAG_KEY_FILE"]))),
                None)


def _tag(c: dict, led: dict, host: str) -> str:
    return tag_of(((led.get("pins") or {}).get(host) or {}).get("machine") or host, path=c["TAG_KEY_FILE"])


# -- bypass and travel: the whole device out of every recorder on this box --------------------------------------------
def _nft(c: dict, args: list[str], text: str | None = None) -> tuple[int, str]:
    run = c.get("_nft_runner")
    if run:
        return run(args, text)
    try:
        p = subprocess.run([c["NFT_CMD"], *args], input=text, capture_output=True, text=True, timeout=30)
        return p.returncode, p.stdout
    except Exception:
        return 1, ""


def _sys(c: dict, args: list[str]) -> int:
    run = c.get("_sys_runner")
    if run:
        return run(args)
    try:
        return subprocess.run([c["SYSTEMCTL_CMD"], *args], capture_output=True, timeout=60,
                              stdin=subprocess.DEVNULL).returncode
    except Exception:
        return 1


def _fam(ip: str) -> str:
    return "ip6" if ":" in ip else "ip"


def bp_rules(tag: str, ips: list[str], dirs=("src",)) -> list[str]:
    """The accept rules one guard chain gets for one device (every address, each direction the chain records)."""
    return [f'{_fam(ip)} {"saddr" if d == "src" else "daddr"} {ip} accept comment "{BYPASS_COMMENT} {tag}"'
            for ip in ips for d in dirs]


HANDLE_RE = re.compile(r'^\s*(.*?)\s*comment "' + re.escape(BYPASS_COMMENT) + r' (dev-[0-9a-f]{4,32})"\s*# handle (\d+)\s*$')


def _guard_lines(c: dict, table: str, chain: str) -> list[tuple[int, str, str]] | None:
    """[(handle, tag, rule)] for every privacy-window rule in one chain; None when the chain is not loaded."""
    rc, out = _nft(c, ["-a", "list", "chain", "inet", table, chain])
    if rc != 0:
        return None
    rows = []
    for line in out.splitlines():
        m = HANDLE_RE.match(line)
        if m:
            rows.append((int(m.group(3)), m.group(2), m.group(1)))
    return rows


def _norm(rule: str) -> str:
    return " ".join(rule.split(' comment "', 1)[0].split())


def bp_assert(c: dict, tag: str, ips: list[str]) -> tuple[bool, int]:
    """Every loaded guard chain has this device's accept rules first. (ok, chains guarded). A chain whose table is
    not loaded is skipped (nothing there records); the minute pass puts the rules back after a reload."""
    ok, n = True, 0
    for table, chain, dirs in BYPASS_GUARDS:
        rows = _guard_lines(c, table, chain)
        if rows is None:
            continue
        want = bp_rules(tag, ips, dirs)
        have = sorted(_norm(r) for _, t, r in rows if t == tag)
        if have == sorted(_norm(r) for r in want):
            n += 1
            continue
        text = "".join(f"delete rule inet {table} {chain} handle {h}\n" for h, t, _ in rows if t == tag)
        text += "".join(f"insert rule inet {table} {chain} {r}\n" for r in reversed(want))
        rc, _ = _nft(c, ["-f", "-"], text)
        ok = ok and rc == 0
        n += rc == 0
    return ok, n


def bp_remove(c: dict, keep: set[str] = frozenset()) -> bool:
    """Delete every privacy-window rule whose tag is not in KEEP (the close, and orphans after a crash)."""
    ok = True
    for table, chain, _ in BYPASS_GUARDS:
        rows = _guard_lines(c, table, chain)
        if not rows:
            continue
        text = "".join(f"delete rule inet {table} {chain} handle {h}\n" for h, t, _ in rows if t not in keep)
        if text:
            ok = _nft(c, ["-f", "-"], text)[0] == 0 and ok
    return ok


def _run_dir(c: dict) -> Path:
    return Path(c["PRIVWIN_RUN_DIR"])


def bp_excludes(c: dict) -> dict[str, dict]:
    """tag -> {tag, ips, start} from the runtime exclude files (the SNI watch reads the same files)."""
    out = {}
    d = _run_dir(c)
    for p in sorted(d.glob("exclude-dev-*.json")) if d.is_dir() else []:
        try:
            e = json.loads(p.read_text())
            if isinstance(e, dict) and isinstance(e.get("ips"), list) and e.get("tag") == p.stem[len("exclude-"):]:
                out[e["tag"]] = e
        except (OSError, ValueError):
            continue
    return out


def _write_exclude(c: dict, tag: str, ips: list[str], start: float) -> None:
    d = _run_dir(c)
    d.mkdir(parents=True, exist_ok=True)
    os.chmod(d, 0o755)
    _write_root(d / f"exclude-{tag}.json", json.dumps({"tag": tag, "ips": ips, "start": start}), 0o644)


TAILNET_NETS = ("100.64.0.0/10", "fd7a:115c:a1e0::/48")


def bp_table(tag: str) -> str:
    return f"{BYPASS_TABLE}_{tag.replace('-', '_')}"


def bp_table_text(tag: str, ips: list[str], gate_port: int) -> str:
    """The egress refusal for ONE device (2027-01-01, operator: "if ... the DMCA or anything similar comes down on that
    IP address, we can prove that nothing on our sanctioned network ever went to ... whatever is on the list"):
      - forward: the device's traffic to or from anything off the tailnet is dropped, at a priority ahead of every
        other forward chain, so it never reaches the exit node's MASQUERADE (postrouting) and never leaves through
        this box's public address;
      - input: only the release gate's SSH port is open to it (to close the window, or to sign); everything else to
        this box, DNS included, is refused, so Pi-hole and Unbound never see it.
    No counter and no log statement: the rules keep no record of traffic."""
    v4 = ", ".join(sorted(i for i in ips if ":" not in i))
    v6 = ", ".join(sorted(i for i in ips if ":" in i))
    t = bp_table(tag)
    rules_in, rules_fw = [], []
    for fam, el, net in (("ip", v4, TAILNET_NETS[0]), ("ip6", v6, TAILNET_NETS[1])):
        if not el:
            continue
        rules_in += [f"{fam} saddr {{ {el} }} tcp dport {gate_port} accept", f"{fam} saddr {{ {el} }} reject"]
        rules_fw += [f"{fam} saddr {{ {el} }} {fam} daddr != {net} drop",
                     f"{fam} daddr {{ {el} }} {fam} saddr != {net} drop"]
    body = lambda rs: "".join(f"        {r}\n" for r in rs)
    return (f"table inet {t}\ndelete table inet {t}\ntable inet {t} {{\n"
            f"    chain input {{\n        type filter hook input priority filter - 5; policy accept;\n{body(rules_in)}    }}\n"
            f"    chain forward {{\n        type filter hook forward priority filter - 30; policy accept;\n"
            f"{body(rules_fw)}    }}\n}}\n")


def bp_proof(c: dict, tag: str) -> str:
    """sha256 of the installed egress table as nft prints it (`nft list table`), or '' when it is not loaded."""
    rc, out = _nft(c, ["list", "table", "inet", bp_table(tag)])
    return hashlib.sha256(out.encode()).hexdigest() if rc == 0 and out.strip() else ""


def bp_table_install(c: dict, tag: str, ips: list[str]) -> str:
    if _nft(c, ["-f", "-"], bp_table_text(tag, ips, int(c["SSH_PORT"])))[0] != 0:
        return ""
    return bp_proof(c, tag)


def bp_table_remove(c: dict, tag: str) -> bool:
    rc, _ = _nft(c, ["list", "table", "inet", bp_table(tag)])
    return rc != 0 or _nft(c, ["delete", "table", "inet", bp_table(tag)])[0] == 0


def bp_stray_tables(c: dict, active: set[str]) -> None:
    rc, out = _nft(c, ["list", "tables"])
    want = {bp_table(t) for t in active}
    for m in re.finditer(r"^table inet (" + re.escape(BYPASS_TABLE) + r"_dev_[0-9a-f]{4,32})\s*$", out if rc == 0 else "",
                         re.M):
        if m.group(1) not in want:
            _nft(c, ["delete", "table", "inet", m.group(1)])


def bp_boot_text(c: dict, led: dict) -> str:
    """Every open bypass or travel window's egress table, appended to the boot table, so it is in place at a reboot
    before tailscaled starts (the minute pass removes it if the window ended meanwhile)."""
    return "".join(bp_table_text(_tag(c, led, h), w["ips"], int(c["SSH_PORT"]))
                   for h, w in sorted((led.get("windows") or {}).items()) if w.get("bp") and w.get("ips"))


def _sni_restart(c: dict) -> None:
    _sys(c, ["try-restart", SNI_CAPTURE_UNIT])     # the capture filter is rendered at start: excludes go in now


def quarantined(c: dict, ips: list[str]) -> bool:
    for s in ("quar4", "quar6"):
        rc, out = _nft(c, ["list", "set", "inet", "ctdc_dnsleak", s])
        if rc == 0 and any(re.search(r"(?<![0-9a-fA-F:.])" + re.escape(ip) + r"(?![0-9a-fA-F:.])", out) for ip in ips):
            return True
    return False


def bp_open(c: dict, tag: str, ips: list[str], start: float) -> dict:
    """Egress refused, every recorder guarded, the SNI capture told. Returns the egress proof; raises (undone)."""
    sha = bp_table_install(c, tag, ips)
    ok, _ = bp_assert(c, tag, ips) if sha else (False, 0)
    if ok:
        _write_exclude(c, tag, ips, start)
    if not (sha and ok):
        bp_close(c, tag)
        raise WindowError("the firewall change failed and was undone: nothing changed")
    _sni_restart(c)
    return {"table": bp_table(tag), "sha256": sha, "installed_at": start}


def bp_close(c: dict, tag: str, keep: set[str] = frozenset()) -> tuple[bool, str]:
    """(ok, sha256 of the egress table as it stood just before it was removed)."""
    sha = bp_proof(c, tag)
    (_run_dir(c) / f"exclude-{tag}.json").unlink(missing_ok=True)
    ok = bp_remove(c, set(keep) - {tag})
    ok = bp_table_remove(c, tag) and ok
    _sni_restart(c)
    return ok, sha


def home_nets(c: dict) -> list:
    """The home LAN networks: HOME_LAN_NETS, or (auto) this box's own private IPv4 networks off the tailnet."""
    import ipaddress
    v = c["HOME_LAN_NETS"]
    if v == "none":
        return []
    if v != "auto":
        return [ipaddress.ip_network(n, strict=False) for n in v.split(",") if n]
    run = c.get("_ip_runner") or (lambda: subprocess.run(["ip", "-j", "-4", "addr", "show"], capture_output=True,
                                                         text=True, timeout=10).stdout)
    try:
        out = []
        for ifc in json.loads(run() or "[]"):
            if ifc.get("ifname") in (c["IFACE"], "lo"):
                continue
            for a in ifc.get("addr_info") or []:
                n = ipaddress.ip_network(f"{a['local']}/{a['prefixlen']}", strict=False)
                if any(n.subnet_of(ipaddress.ip_network(x)) for x in LAN_NETS):
                    out.append(n)
        return out
    except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError):
        return []


def on_home_network(c: dict, peer: dict | None, nets: list) -> bool:
    """A presence check, not a traffic record: Tailscale's current direct endpoint for the device is on the home
    LAN (so its traffic leaves through the home router and our public address, which a window cannot cover)."""
    import ipaddress
    ep = (peer or {}).get("endpoint") or ""
    try:
        a = ipaddress.ip_address(ep)
    except ValueError:
        return False
    return any(a.version == n.version and a in n for n in nets)


def _peer_of(led: dict, host: str, peers: list[dict] | None) -> dict | None:
    mach = ((led.get("pins") or {}).get(host) or {}).get("machine")
    return next((x for x in peers or [] if mach and x.get("machine") == mach), None)


def _receipt_at(c: dict, host: str) -> float:
    try:
        return float(json.loads((Path(c["STATE_DIR"]) / "receipts" / f"window-{host}").read_text())["resolved_at"])
    except (OSError, ValueError, KeyError, TypeError):
        return 0.0


def window_open(c: dict, ref: str, req: dict, now: float | None = None, peers_run=None, notify=None,
                pihole_run=None, peers: list[dict] | None = None, self_: bool = False, override: bool = False,
                receipt: str = "") -> str:
    """Open a window (root). Returns the message; raises WindowError when refused (nothing changed)."""
    now = now or time.time()
    led = load_ledger(c)
    if led is None:
        raise WindowError("no firewall ledger (apply.sh install)")
    state = read_state(c)
    if state["lockdown"] is not None or led.get("lockdown") is not None:
        raise WindowError("refused: a device lockdown is on (a window never opens during one)")
    host = _find_pinned(c, led, ref)
    if host is None:
        raise WindowError("no pinned device by that name or tag")
    tag = _tag(c, led, host)
    if host in (led.get("locks") or {}) or host in state["locked"]:
        raise WindowError(f"{tag} is LOCKED: a window is not a way round a lock")
    if host in (led.get("rebind") or {}):
        raise WindowError(f"{tag} is HELD after a re-login: release it first (ctdc-release or apply.sh release)")
    tier = req["tier"]
    bp = WINDOW_TIERS[tier]["bypass"]
    wins = led.setdefault("windows", {})
    if host in wins:
        raise WindowError(f"{tag} already has a window (until {_utc_long(float(wins[host]['end']))}): close it first")
    count = lambda pred: sum(1 for w in wins.values() if pred(w.get("tier")))
    if tier == "travel":
        if count(lambda t: t == "travel") >= int(c["TRAVEL_MAX_CONCURRENT"]):
            raise WindowError(f"{c['TRAVEL_MAX_CONCURRENT']} travel windows are open already (TRAVEL_MAX_CONCURRENT)")
    elif count(lambda t: t != "travel") >= WINDOW_MAX:
        raise WindowError(f"{WINDOW_MAX} windows are open already (the box-wide limit; travel windows apart)")
    if tier == "bypass" and count(lambda t: t == "bypass") >= BYPASS_MAX:
        raise WindowError(f"{BYPASS_MAX} bypass window is open already (the box-wide limit)")
    if peers is None and (bp or req["allow"] or req["all"] or not override):
        peers = tailnet_peers(peers_run)
    p = _peer_of(led, host, peers)
    if override:
        approval = "operator (policy override)"
        policy = "override"
    else:
        res = resolve_policy(load_policy(c), host, tag, p)
        needs = check_policy(res, req, self_)
        if needs:
            used = set(led.get("window_receipts") or [])
            if not receipt or receipt in used:
                raise WindowError(f"class {res['name']} needs the operator's signature for {tier}: none was verified")
            led["window_receipts"] = (list(led.get("window_receipts") or []) + [receipt])[-200:]
        approval = (f"signed {receipt} (self, " if needs else "self (" if self_ else "operator (") + \
                   f"{res['source']} line {res['line']}, class {res['name']})"
        policy = res["name"]
    if (bp or req["allow"] or req["all"]) and p is None:
        raise WindowError(f"{tag} is not on the tailnet now, so its addresses are unknown: nothing changed")
    end = now + 60 * req["minutes"]
    if bp:
        ips = sorted(set(p["ips"]))                                    # tailnet addresses only (no --lan)
        if quarantined(c, ips):
            raise WindowError(f"{tag} is in the DNS leak quarantine: a {tier} window is not a way round it")
        egress = bp_open(c, tag, ips, now)
        # 2027-01-01 (operator): "Beyond the time, the user, and the approval reason, nothing during that period is
        # tracked." The ledger keeps those, the tier, the addresses the close must take out again, and the egress
        # proof: the sha256 of the installed egress table and when it went in (and, at the close, when it came out).
        wins[host] = {"tier": tier, "start": now, "end": end, "user": (p.get("user") or "").lower(), "approval": approval,
                      "reason": req["reason"], "bp": True, "ips": ips, "accepted": 0, "egress": egress}
        _window_log(led, {"tag": tag, "tier": tier, "start": now, "end": end, "event": "open",
                          "user": wins[host]["user"], "approval": approval})
    else:
        ph = None
        if req["allow"] or req["all"]:
            ph = ph_open(c, tag, list(p["ips"]) + ([req["lan"]] if req["lan"] else []), req["allow"], req["all"],
                         pihole_run)
        wins[host] = {"tier": tier, "start": now, "end": end, "reason_sha": req["reason_sha"], "accepted": 0,
                      "allow_n": len(req["allow"]), "all": req["all"], "lan": bool(req["lan"]), "ph": ph,
                      "approval": approval, "policy": policy}
        _window_log(led, {"tag": tag, "tier": tier, "start": now, "end": end, "event": "open",
                          "allow_n": len(req["allow"]), "all": req["all"], "approval": approval})
    save_ledger(c, led)
    who = f" Self-opened by {tag}." if self_ else ""
    if bp:
        what = ("The whole device is outside the DNS filter and every record on this box, and this box refuses to "
                "carry its traffic: it uses its own path (carrier, hotel network or its own VPN) and its own resolver. "
                "Bypass and travel are for use OFF the home network: on home Wi-Fi the traffic leaves through our IP "
                "and is not covered.")
    else:
        what = ("Pi-hole: no block for this device" if req["all"] else
                f"Pi-hole: {len(req['allow'])} name(s) allowed for this device only" if req["allow"] else
                "Pi-hole unchanged") + "."
    msg = (f"{tag}: privacy window OPEN ({tier}, {req['minutes']} min, {_utc_long(now)} to {_utc_long(end)}).{who} "
           f"{what} A re-login on this device is not held until then. Close early: "
           f"sudo config/device-access/apply.sh window close {tag}")
    (notify or _notice)(c, msg, f"window:{tag}:{int(now)}")
    return msg


def window_close(c: dict, led: dict, host: str, why: str, now: float, peers: list[dict] | None, notify=None,
                 pihole_run=None, urgent: bool = False) -> bool:
    """Close one window (LED updated in place; the caller saves it). False = the undo failed (retried each pass)."""
    w = (led.get("windows") or {}).get(host)
    if not w:
        return True
    pins = led.get("pins") or {}
    tag = _tag(c, led, host)
    send = notify or _notice
    bp = bool(w.get("bp"))
    if bp or w.get("ph"):
        if bp:
            keep = {_tag(c, led, h) for h, x in led["windows"].items() if x.get("bp") and h != host}
            ok, sha = bp_close(c, tag, keep)
            detail = "the firewall rules could not be removed"
            eg = w.setdefault("egress", {})
            if sha and not eg.get("sha256_close"):
                eg["sha256_close"] = sha                                  # as it stood just before the removal
        else:
            ok, detail = ph_close(c, w["ph"], pihole_run)
        if not ok:
            n = int(w.get("close_failed", 0)) + 1
            w["close_failed"] = n
            if n == 1 or n % 10 == 0:
                send(c, f"{tag}: privacy window close FAILED ({detail}); retried every minute. See: sudo "
                        f"config/device-access/apply.sh window status", f"winfail:{tag}:{int(float(w['start']))}",
                     urgent=True)
            return False
    key_note = "its key is unchanged"
    if why == "login changed":
        key_note = "the new login is HELD as a re-login until a pass is signed"
    elif host in pins and peers is not None:
        try:
            k = bytes.fromhex(Path(c["TAG_KEY_FILE"]).read_text().strip())
        except (OSError, ValueError):
            k = b""
        p = next((x for x in peers if x.get("machine") == pins[host]["machine"]), None)
        if p is not None and p.get("nodekey"):
            led.setdefault("bindings", {})[host] = {"b": _binding(k, pins[host]["machine"], p["nodekey"]), "at": now}
            key_note = "its current key is the recorded one"
        else:
            key_note = "it is not on the tailnet now: a later re-login with a new key is held as usual"
    del led["windows"][host]
    entry = {"tag": tag, "tier": w["tier"], "start": w["start"], "end": w["end"], "closed": now, "event": "close",
             "why": why, "accepted": int(w.get("accepted", 0))}
    if bp:
        eg = dict(w.get("egress") or {})
        eg["removed_at"] = now
        entry.update({"user": w.get("user", ""), "approval": w.get("approval", ""), "reason": w.get("reason", ""),
                      "egress": eg})
    _window_log(led, entry)
    extra = " Pi-hole group removed." if w.get("ph") else " Firewall exemptions removed." if bp else ""
    send(c, f"{tag}: privacy window CLOSED ({w['tier']}, {why}) at {_utc_long(now)}. Re-logins accepted: "
            f"{int(w.get('accepted', 0))}; {key_note}.{extra}", f"window:{tag}:{int(float(w['start']))}c",
         urgent=urgent)
    return True


def sweep_windows(c: dict, led: dict, now: float, peers: list[dict] | None, lockdown: bool, notify=None,
                  pihole_run=None) -> list[str]:
    """Each pass: close what has ended (all of it in a lockdown), close a bypass or travel window whose device has a
    different Tailscale login, remind one hour before a travel window ends, and put back any bypass rule that a
    table reload removed. Returns notes (tags only)."""
    notes = []
    send = notify or _notice
    cache = []
    nets = lambda: cache[0] if cache else (cache.append(home_nets(c)) or cache[0])
    for h in sorted(led.get("windows") or {}):
        w = led["windows"][h]
        tag = _tag(c, led, h)
        p = _peer_of(led, h, peers)
        if lockdown:
            why, urgent = "lockdown", w.get("tier") == "travel"
        elif float(w.get("end", 0)) <= now:
            why, urgent = ("expired" if not w.get("close_failed") else "expired, retry"), False
        elif w.get("bp") and p is not None and (p.get("user") or "").lower() != w.get("user", ""):
            why, urgent = "login changed", True
        else:
            why = ""
        if why:
            if not window_close(c, led, h, why, now, peers, notify, pihole_run, urgent=urgent):
                notes.append("a privacy window close FAILED (retried next pass)")
            continue
        if w.get("tier") == "travel" and not w.get("reminded") and float(w["end"]) - now <= TRAVEL_REMIND_S:
            w["reminded"] = True
            send(c, f"{tag}: travel window closes at {_utc_long(float(w['end']))} (about "
                    f"{max(1, int((float(w['end']) - now) // 60))} min).", f"winremind:{tag}:{int(float(w['start']))}")
        if w.get("bp"):
            eg = w.setdefault("egress", {})
            if not bp_proof(c, tag):                                 # removed by hand, or a reboot without the boot table
                sha = bp_table_install(c, tag, w["ips"])
                if sha:
                    eg.setdefault("reinstalled", []).append({"at": now, "sha256": sha})
                    send(c, f"{tag}: the {w['tier']} window's egress refusal was missing and is back "
                            f"({_utc_long(now)}).", f"winegress:{tag}:{int(now)}", urgent=True)
                else:
                    notes.append(f"{tag}: the egress refusal could not be put back (retried next pass)")
            ex = bp_excludes(c).get(tag)
            if ex is None or sorted(ex.get("ips") or []) != sorted(w["ips"]):
                _write_exclude(c, tag, w["ips"], float(w["start"]))     # /run is empty after a reboot
                _sni_restart(c)
            ok, _ = bp_assert(c, tag, w["ips"])
            if not ok:
                notes.append(f"{tag}: a bypass rule could not be put back (retried next pass)")
            # 2027-01-01 (operator): on home Wi-Fi the traffic leaves through our IP, which a window cannot cover
            if not w.get("home_notice") and on_home_network(c, p, nets()):
                w["home_notice"] = True
                send(c, f"{tag}: device on home network during {w['tier']}", f"winhome:{tag}:{int(float(w['start']))}",
                     urgent=True)
    active = {_tag(c, led, h) for h, w in (led.get("windows") or {}).items() if w.get("bp")}
    stray = [t for t in bp_excludes(c) if t not in active]
    for t in stray:                                              # after a crash: nothing outlives its window
        (_run_dir(c) / f"exclude-{t}.json").unlink(missing_ok=True)
    bp_remove(c, active)
    bp_stray_tables(c, active)
    if stray:
        _sni_restart(c)
    if led.get("windows"):
        notes.append(f"{len(led['windows'])} privacy window(s) open")
    return notes


def window_status(c: dict, now: float | None = None) -> str:
    now = now or time.time()
    led = load_ledger(c) or {}
    out = []
    for h, w in sorted((led.get("windows") or {}).items()):
        left = max(0, int((float(w["end"]) - now) // 60))
        if w.get("bp"):
            dns = "whole device outside the stack"
        else:
            dns = ("no block" if w.get("all") else f"{w.get('allow_n', 0)} allowed" if w.get("allow_n")
                   else "Pi-hole unchanged")
        out.append(f"OPEN   {_tag(c, led, h)}  {w['tier']:7s} {_utc_long(float(w['start']))}-{_utc_long(float(w['end']))}"
                   f"  {left} min left  {dns}  re-logins accepted {int(w.get('accepted', 0))}"
                   + (f"  CLOSE FAILED x{w['close_failed']}" if w.get("close_failed") else ""))
    if not out:
        out.append("no privacy window open")
    for e in (led.get("window_log") or [])[-10:]:
        out.append(f"log    {e['tag']}  {e['tier']:7s} {e['event']:5s} {_utc_long(float(e.get('closed', e['start'])))}"
                   + (f"  ({e['why']}, re-logins {e.get('accepted', 0)})" if e["event"] == "close" else ""))
    return "\n".join(out)


def window_policy_report(c: dict, peers_run=None) -> str:
    """The resolved class for each pinned device, by tag only (apply.sh window policy)."""
    led = load_ledger(c) or {}
    try:
        pol = load_policy(c)
    except WindowError as e:
        return f"window policy: {e}"
    peers = tailnet_peers(peers_run)
    out = [f"window policy {c['WINDOW_POLICY']}: {len(pol['classes'])} class(es), {len(pol['lines'])} membership line(s)"]
    for h in sorted(led.get("pins") or {}):
        tag = _tag(c, led, h)
        p = _peer_of(led, h, peers)
        try:
            r = resolve_policy(pol, h, tag, p)
            cl = r["class"]
            travel = "" if "travel" not in cl["tiers"] else f" travel<={cl['travel_max_min']}m"
            out.append(f"{tag}  class {r['name']} ({r['source']} line {r['line']}): {','.join(sorted(cl['tiers']))}"
                       f" <={cl['max_min']}m{travel} self={'yes' if cl['self'] else 'no'}"
                       f"{' (offline: user and tag lines not checked)' if p is None else ''}")
        except WindowError as e:
            out.append(f"{tag}  {e}")
    return "\n".join(out)


def _write_result(c: dict, host: str, ok: bool, text: str, now: float) -> None:
    d = Path(c["STATE_DIR"]) / "window-results"
    d.mkdir(parents=True, exist_ok=True)
    f = d / host
    f.write_text(json.dumps({"at": now, "ok": ok, "text": text[:400]}))
    os.chmod(f, 0o600)
    if os.geteuid() == 0:
        import pwd
        pw = pwd.getpwnam(c["OWNER"])
        for x in (d, f):
            os.chown(x, pw.pw_uid, pw.pw_gid)


def process_window_requests(c: dict, now: float, peers: list[dict] | None, notify=None, pihole_run=None,
                            verify=None) -> list[str]:
    """A device's own request, filed by the release gate (STATE_DIR/window-requests/<host>). Each is read once and
    deleted; the answer goes to STATE_DIR/window-results/<host>, which the gate's status shows."""
    d = Path(c["STATE_DIR"]) / "window-requests"
    notes = []
    for f in sorted(d.glob("*")) if d.is_dir() else []:
        host = f.name
        try:
            r = json.loads(f.read_text())
        except (OSError, ValueError):
            r = None
        f.unlink(missing_ok=True)
        if not HOST_RE.fullmatch(host) or not isinstance(r, dict):
            continue
        try:
            at = float(r.get("at", 0))
            if not now - REQUEST_MAX_AGE_S <= at <= now + 60:
                raise WindowError("the request is too old")
            req = window_args(str(r.get("tier")), r.get("minutes"), None, False, None,
                              "self-opened through the device gate", self_=True)
            rid = ""
            if r.get("approval"):
                rid = receipt_ok(c, "window", host, at, verify)
                if rid and (rid != r["approval"] or _receipt_at(c, host) < at):
                    rid = ""
            msg = window_open(c, host, req, now, notify=notify, pihole_run=pihole_run, peers=peers, self_=True,
                              receipt=rid)
            _write_result(c, host, True, msg.split(" Close early")[0], now)
            notes.append("a device opened its own privacy window")
        except WindowError as e:
            _write_result(c, host, False, f"refused: {e}", now)
            notes.append("a device's own window request was refused")
    return notes


def window_main(c: dict, argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="device_access.py window")
    ap.add_argument("action", choices=("open", "captive", "bypass", "travel", "close", "status", "policy"))
    ap.add_argument("host", nargs="?")
    ap.add_argument("--minutes")
    ap.add_argument("--allow")
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--lan")
    ap.add_argument("--reason")
    ap.add_argument("--i-understand-no-records", dest="confirm", action="store_true")
    ap.add_argument("--override-policy", dest="override", action="store_true")
    a = ap.parse_args(argv)
    if a.action == "status":
        print(window_status(c))
        return 0
    if a.action == "policy":
        print(window_policy_report(c))
        return 0
    if not a.host or not HOST_RE.fullmatch(a.host):
        print("device-access: window open|captive|bypass|travel|close HOST (a pinned name or its dev- tag)",
              file=sys.stderr)
        return 2
    try:
        if a.action == "close":
            led = load_ledger(c)
            host = _find_pinned(c, led or {}, a.host) if led else None
            if not host or host not in (led.get("windows") or {}):
                print("device-access: no open privacy window for that device")
                return 1
            ok = window_close(c, led, host, "closed by hand", time.time(), tailnet_peers())
            save_ledger(c, led)
            print("device-access: window closed" if ok else "device-access: the close FAILED; it is retried every minute")
            return 0 if ok else 1
        req = window_args(a.action, a.minutes, a.allow, a.all, a.lan, a.reason or "", confirm=a.confirm)
        print("device-access: " + window_open(c, a.host, req, override=a.override))
        return 0
    except WindowError as e:
        print(f"device-access: {e}", file=sys.stderr)
        return 1


# ------------------------------------------------------------------------------------------------ nft --
# 2026-12-06 (operator): Tailscale's login/control hosts, resolved by the DNS leak watch's daily refresh into
# TS_LOGIN_LIST (TS_LOGIN_HOSTS there). A GATE-ONLY device may still reach them over HTTP(S) through this box, ahead
# of the gate-only forward drop, so it can re-authenticate; a LOCKED (cut) device may not. Missing file = empty sets.
NOT_LOGIN = ("10.x.x.x/8", "100.64.0.0/10", "172.x.x.x/12", "192.168.x.x/16", "fc00::/7", "::ffff:0:0/96")


def login_addrs(path: str) -> tuple[list, list]:
    """(IPv4, IPv6) single host addresses from TS_LOGIN_LIST; never a LAN, tailnet, loopback or link-local entry."""
    import ipaddress
    never = [ipaddress.ip_network(n) for n in NOT_LOGIN]
    v4, v6 = set(), set()
    try:
        lines = Path(path).read_text().splitlines()
    except OSError:
        return [], []
    for line in lines:
        t = line.split("#", 1)[0].strip()
        try:
            n = ipaddress.ip_network(t, strict=True)
        except ValueError:
            continue
        a = n.network_address
        if n.num_addresses != 1 or a.is_loopback or a.is_link_local or a.is_multicast or a.is_unspecified \
                or any(a.version == x.version and a in x for x in never):
            continue
        (v6 if a.version == 6 else v4).add(str(a))
    return sorted(v4), sorted(v6)


def render(c: dict, d: dict, login: tuple | None = None) -> str:
    v4 = lambda xs: [x for x in xs if ":" not in x]
    v6 = lambda xs: [x for x in xs if ":" in x]
    def st(name, typ, xs):
        return f"    set {name} {{ type {typ};" + (f" elements = {{ {', '.join(xs)} }};" if xs else "") + " }\n"
    i, port = c["IFACE"], c["SSH_PORT"]
    l4, l6 = login if login is not None else login_addrs(c["TS_LOGIN_LIST"])
    allow_rules = (f'        iifname "{i}" ip saddr != @allow4 counter drop\n'
                   f'        iifname "{i}" ip6 saddr != @allow6 counter drop\n') if d["allowlist"] else ""
    return (f"# RENDERED by device_access.py; do not edit (docs/DEVICE_ACCESS.md)\n"
            f"table inet {TABLE}\ndelete table inet {TABLE}\ntable inet {TABLE} {{\n"
            + st("allow4", "ipv4_addr", v4(d["allow"])) + st("allow6", "ipv6_addr", v6(d["allow"]))
            + st("cut4", "ipv4_addr", v4(d["cut"])) + st("cut6", "ipv6_addr", v6(d["cut"]))
            + st("gate4", "ipv4_addr", v4(d["gate"])) + st("gate6", "ipv6_addr", v6(d["gate"]))
            + st("tslogin4", "ipv4_addr", l4) + st("tslogin6", "ipv6_addr", l6)
            + f"""    chain input_main {{
        type filter hook input priority filter - 15; policy accept;
        iifname "{i}" ip saddr @cut4 counter drop
        iifname "{i}" ip6 saddr @cut6 counter drop
        iifname "{i}" ip saddr @gate4 tcp dport {port} accept
        iifname "{i}" ip6 saddr @gate6 tcp dport {port} accept
        iifname "{i}" ip saddr @gate4 counter drop
        iifname "{i}" ip6 saddr @gate6 counter drop
        iifname "{i}" ct state established,related accept
{allow_rules}    }}
    chain forward_main {{
        type filter hook forward priority filter - 30; policy accept;
        iifname "{i}" ip saddr @cut4 counter drop
        iifname "{i}" ip6 saddr @cut6 counter drop
        iifname "{i}" ip saddr @gate4 ip daddr @tslogin4 tcp dport {{ 80, 443 }} accept
        iifname "{i}" ip6 saddr @gate6 ip6 daddr @tslogin6 tcp dport {{ 80, 443 }} accept
        iifname "{i}" ip saddr @gate4 counter drop
        iifname "{i}" ip6 saddr @gate6 counter drop
        iifname "{i}" ct state established,related accept
{allow_rules}    }}
}}
""")


def apply_nft(text: str) -> bool:
    try:
        return subprocess.run(["nft", "-f", "-"], input=text, capture_output=True, text=True, timeout=30).returncode == 0
    except Exception:
        return False


def run(c: dict, peers_run=None, nft=None, now: float | None = None, lock_run=None, notify=None, verify=None,
        identity=None, post=None) -> dict:
    now = now or time.time()
    state = read_state(c)
    peers = tailnet_peers(peers_run)
    probs = []
    lock_rep = {"pinned": False}
    pin = read_lock_pin(Path(c["LOCK_PIN"]))
    if pin:
        st = lock_status(lock_run)
        if st is None:
            lock_rep = {"pinned": True, "read": False}
        else:
            lp = lock_problems(pin, st)
            lock_rep = {"pinned": True, "read": True, "enabled": st["enabled"], "trusted": len(st["trusted"]),
                        "pinned_keys": len(pin), "matches": not lp, "problems": lp}
            probs += lp
    ident = box_identity() if identity is None else identity
    # 2027-01-01: a device's own window request (filed by the release gate) first; it loads and saves the ledger
    win_notes = (process_window_requests(c, now, peers, notify, verify=verify)
                 if peers is not None and state["lockdown"] is None else [])
    led = load_ledger(c)
    if led is None:
        if pin:      # apply.sh install binds the ledger before the first pass: missing now = removed, or a copied install
            probs.append("the firewall ledger is missing beside an installed Tailnet Lock pin")
        led = new_ledger(c, ident)
    led.setdefault("used", [])
    bound = c["BIND"] == "yes" and bool(led.get("identity"))
    if c["BIND"] == "yes" and led.get("identity") and led["identity"] != ident:
        probs.append("this install is not on the box its firewall ledger was bound to (migrated or cloned)")
    if probs and state["lockdown"] is None and led.get("lockdown") is None and peers is not None:
        start_lockdown(c, peers, state["pins"], "; ".join(probs), now, notify)
        state = read_state(c)
    eff, led_notes = merge(c, state, led, now, verify)
    bind = check_bindings(c, eff, peers, led, now, notify, verify) if peers is not None else {"rebind": [], "replaced": "", "notes": []}
    if bind["replaced"] and state["lockdown"] is None and led.get("lockdown") is None:
        start_lockdown(c, peers, state["pins"], bind["replaced"], now, notify)
        state = read_state(c)
        eff, more = merge(c, state, led, now, verify)
        led_notes += more
    led_notes += bind["notes"] + win_notes
    # 2027-01-01: close every privacy window that has ended (or all of them once a lockdown is on): fail closed
    led_notes += sweep_windows(c, led, now, peers, state["lockdown"] is not None or led.get("lockdown") is not None,
                               notify)
    save_ledger(c, led)
    rp = Path(c["REPORT"])
    if peers is None:
        rep = {"generated": now, "ok": False, "why": "Tailscale could not be read: the previous table stays"}
    else:
        d = decide(eff, peers, c["ALLOWLIST"] == "yes", c["REAUTH_PASSES"] == "yes", set(bind["rebind"]))
        text = render(c, d)
        last = rp.with_suffix(".nft")
        if last.exists() and last.read_text() == text:
            ok = True
        else:
            ok = (nft or apply_nft)(text)
            if ok:
                last.write_text(text)
        boot = Path(c["BOOT_TABLE"])
        btext = text + bp_boot_text(c, led)      # 2027-01-01: an open bypass/travel window's egress refusal too
        if ok and not (boot.exists() and boot.read_text() == btext):
            _write_root(boot, btext)          # loaded at boot before tailscaled (ctdc-devaccess-boot.service)
        edge = edge_push(c, eff, peers, led, now, post)
        save_ledger(c, led)
        rep = {"generated": now, "ok": ok, "lockdown": eff["lockdown"] is not None, "allowlist": d["allowlist"],
               "tailnet_lock": lock_rep,
               "ledger": {"bound": bound, "locks": len(eff["locked"]), "pins": len(eff["pins"]),
                          "lockdown": eff["lockdown"] is not None, "signers_pinned": Path(c["SIGNERS"]).is_file()},
               "edge": edge,
               "allow": len(d["allow"]), "cut": len(d["cut"]), "gate": len(d["gate"]),
               "peers": tagged_peers(d["peers"], c["TAG_KEY_FILE"], peers, eff["pins"]),
               "notes": led_notes + d["notes"]}
    rp.parent.mkdir(parents=True, exist_ok=True)
    tmp = rp.with_name(rp.name + ".tmp")
    tmp.write_text(json.dumps(rep, indent=1))
    os.chmod(tmp, 0o640)
    if os.geteuid() == 0:
        import grp
        os.chown(tmp, 0, grp.getgrnam(c["READ_GROUP"]).gr_gid)
    os.replace(tmp, rp)
    return rep


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["window"]:                # 2027-01-01: the privacy window has its own arguments
        rest, conf = argv[1:], "/etc/ctdc-devaccess/devaccess.conf"
        if "--conf" in rest:
            i = rest.index("--conf")
            conf = rest[i + 1] if i + 1 < len(rest) else ""
            rest = rest[:i] + rest[i + 2:]
        try:
            c = parse_conf(Path(conf).read_text())
        except (OSError, ConfError) as e:
            print(f"device-access: config: {e}", file=sys.stderr)
            return 2
        return window_main(c, rest)
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=("run", "render", "status", "bind", "release"))
    ap.add_argument("host", nargs="?")
    ap.add_argument("--thaw", action="store_true")
    ap.add_argument("--conf", default="/etc/ctdc-devaccess/devaccess.conf")
    a = ap.parse_args(argv)
    try:
        c = parse_conf(Path(a.conf).read_text())
    except (OSError, ConfError) as e:
        print(f"device-access: config: {e}", file=sys.stderr)
        return 2
    if a.cmd == "bind":                       # a new ledger, or this box's identity on the existing one (rebind)
        led = load_ledger(c)
        ident = box_identity()
        if c["BIND"] == "yes" and not ident:
            print("device-access: this box's identity cannot be read; not bound", file=sys.stderr)
            return 1
        if led is None:
            led = new_ledger(c, ident)
        else:
            led["identity"] = ident if c["BIND"] == "yes" else ""
        save_ledger(c, led)
        print("device-access: ledger bound to this box" if c["BIND"] == "yes" else "device-access: ledger (unbound)")
        return 0
    if a.cmd == "release":                    # root's own hand release (sudo is the factor); the gate's state too
        led = load_ledger(c)
        if led is None:
            print("device-access: no ledger", file=sys.stderr)
            return 1
        if a.thaw:
            led["lockdown"] = None
            what = "the lockdown"
        elif a.host and HOST_RE.fullmatch(a.host):
            # 2026-12-06 (operator): search locks AND re-login holds. The re-login push names this command for a
            # device that is only HELD (no lock); searching locks alone answered "no ledger lock" (12-03 outage).
            locks = led.setdefault("locks", {})
            holds = led.get("rebind") or {}
            mtag = lambda h: tag_of(((led.get("pins") or {}).get(h) or {}).get("machine") or h, path=c["TAG_KEY_FILE"])
            cand = sorted(set(locks) | set(holds))
            name = next((h for h in cand if a.host.lower() == h.lower() or a.host in (mtag(h), tag_of(h, path=c["TAG_KEY_FILE"]))), None)
            if name is None:
                print("device-access: no ledger lock or re-login hold by that name or tag (locked: "
                      + (", ".join(sorted(mtag(h) for h in locks)) or "none") + "; held: "
                      + (", ".join(sorted(mtag(h) for h in holds)) or "none") + ")")
                return 1
            parts = []
            if name in locks:
                locks.pop(name, None)
                parts.append("lock")
            if name in holds:                                # a re-login hold: accept the device's new binding
                why = (led["rebind"].pop(name, None) or {}).get("why", "")
                led.get("bindings", {}).pop(name, None)
                led.get("offline", {}).pop(name, None)       # 12-31: a release restarts the offline clock
                _mark_rebind(c, name, None)
                parts.append({"offline": "offline hold", "gone": "not-signed-in hold"}.get(why, "re-login hold"))
            what = f"the {' and '.join(parts)} on {mtag(name)}"
        else:
            print("device-access: release HOST | release --thaw", file=sys.stderr)
            return 2
        save_ledger(c, led)
        print(f"device-access: {what} released in the firewall ledger (the gate's own record is the gate's: "
              f"if it still holds one, the next pass takes it back)")
        return 0
    if a.cmd == "status":
        p = Path(c["REPORT"])
        print(p.read_text() if p.exists() else "device-access: no pass yet")
        return 0
    if a.cmd == "render":
        peers = tailnet_peers()
        if peers is None:
            print("device-access: Tailscale could not be read", file=sys.stderr)
            return 1
        sys.stdout.write(render(c, decide(read_state(c), peers, c["ALLOWLIST"] == "yes", c["REAUTH_PASSES"] == "yes")))
        return 0
    r = run(c)
    print(f"device-access: ok={r.get('ok')} lockdown={r.get('lockdown')} allowlist={r.get('allowlist')} "
          f"allow={r.get('allow')} gate={r.get('gate')} cut={r.get('cut')}" + (f" notes={r['notes']}" if r.get("notes") else ""))
    return 0 if r.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
