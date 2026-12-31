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
        "TS_LOGIN_LIST", "OFFLINE_HOLD_MIN"}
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
            # 2026-12-31 (operator): key expiry is off, so a pinned device that is not connected (offline) or not
            # signed in (gone) for this many minutes is HELD (gate-only until a signed pass). Held only: no lock.
            "OFFLINE_HOLD_MIN": "15"}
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
              "TS_API_TOKEN_FILE", "TAG_KEY_FILE", "TS_LOGIN_LIST"):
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
    """[{host, ips, machine, nodekey}] for every peer, or None when Tailscale cannot be read."""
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
            node = json.loads(run(["tailscale", "whois", "--json", ips[0]]) or "{}").get("Node") or {}
        except (ValueError, Exception):
            node = {}
        # machine key when given, else the stable node ID (whois exposes no peer machine key here, 2026-11-28)
        out.append({"host": p.get("HostName") or "", "ips": ips,
                    "alias": (p.get("DNSName") or "").split(".")[0].strip().lower(), "online": bool(p.get("Online", True)),
                    "machine": node.get("Machine") or node.get("StableID") or p.get("ID") or "",
                    "nodekey": node.get("Key") or "", "id": p.get("ID") or ""})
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


def _notice(c: dict, text: str, event: str = "") -> None:
    """The notice, sent through the gate as OWNER (it has the dispatch env); never as root, never a shell.
    2026-12-30 (operator, after a silent re-login hold): EVENT names this one event (kind, device tag, the event's own
    start time). The gate makes it the push identity and emails it, so a second hold is never suppressed as a repeat
    of the first."""
    try:
        subprocess.run(["runuser", "-u", c["OWNER"], "--", c["GATE"], "notice", text[:600], *([event] if event else [])],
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
#   a pinned node not connected (offline) or not signed in (gone from the tailnet) for OFFLINE_HOLD_MIN minutes
#       -> HELD like a re-login (2026-12-31, operator: key expiry is off, so this is evidence, not maintenance)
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
    binds, rh, off = led.setdefault("bindings", {}), led.setdefault("rebind", {}), led.setdefault("offline", {})
    led.pop("gone", None)                                     # the pre-12-31 quiet alert; replaced by the hold
    hold_s = int(c.get("OFFLINE_HOLD_MIN", DEFAULTS["OFFLINE_HOLD_MIN"])) * 60
    live = {p["machine"]: p for p in peers if p.get("machine")}
    notes, replaced = [], ""
    for h, v in pins.items():
        p = live.get(v["machine"])
        down = "gone" if p is None else ("" if p.get("online", True) else "offline")
        if down:
            first = off.setdefault(h, {"since": now, "why": down})
            first["why"] = down
            if now - float(first["since"]) >= hold_s and h not in rh:
                rh[h] = {"since": now, "b": binds.get(h, {}).get("b", ""), "why": down}
                _mark_rebind(c, h, now)
                what = ("not signed in to Tailscale (gone from the tailnet)" if down == "gone"
                        else "not connected to Tailscale (offline)")
                send(c, f"{tg(h)}: {what} for {hold_s // 60} min or more. HELD: gate-only until a pass is signed on "
                        f"the device (ctdc-release), or: sudo config/device-access/apply.sh release {tg(h)}",
                     f"{down}:{tg(h)}:{int(now)}")
            if p is None:
                continue
        else:
            off.pop(h, None)
        if not p.get("nodekey"):
            continue
        cur = _binding(key, v["machine"], p["nodekey"])
        if h not in binds:
            binds[h] = {"b": cur, "at": now}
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
            off.pop(h, None)                                  # a signed pass restarts the offline clock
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
    led_notes += bind["notes"]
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
        if ok and not (boot.exists() and boot.read_text() == text):
            _write_root(boot, text)          # loaded at boot before tailscaled (ctdc-devaccess-boot.service)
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
