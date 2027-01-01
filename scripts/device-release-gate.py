#!/usr/bin/env python3
"""device-release-gate -- the ONLY thing a device's release key may run on the box (2026-11-28, operator).

A device (laptop, phone, tablet) held by the DNS leak watch releases itself with its own ctdc-release shortcut. Its SSH
key is pinned to this gate, with the device's name baked in, in the key list of the gate's own sshd (tcp/2242,
config/device-release-sshd, 2026-11-29; Tailscale SSH owns port 22 and never applied an authorized_keys line):

  restrict,command="/opt/corporatetraveldc/private/ctdi-dispatch-internal/scripts/device-release-gate.sh <host>" <key>
  (laptop, FIDO2 key: add verify-required, so the key's PIN is required too)

The device runs `ssh <op>@<box> release` and sends ONE line on stdin: the operator's approval-key passphrase, typed into
a blank box on the device. The gate then:
  0 the silent tailnet pass: the connection must come from this device's Tailscale address, and that address's
    machine key must match the one pinned for it (`pin HOST`); a mismatch LOCKS silently
  1 refuses at once if this device is LOCKED (below)
  2 finds or files the device's signed captive-portal release request (captive-release-gate.sh request)
  3 waits at most TIMEOUT_S (600, 10 minutes) for the passphrase line; none, or an empty line = no response -> LOCK
  4 signs THAT request with scripts/approve.sh allow, in a private pseudo-terminal: it confirms ALLOW for this one
    request (the passphrase the human typed is the consent) and passes the passphrase to ssh-keygen's prompt
  5 a refused signature (wrong passphrase, or anything else that fails) -> LOCK
A LOCK is a file per device in LOCK_DIR. The device-access firewall (config/device-access, a root unit) then CUTS that
device off from the box entirely over Tailscale (A). It is lifted only by the operator's SIGNED unlock: an approval of
kind `device-access`, pattern device-access-unlock-<host> (`unlock HOST` files it; `approve.sh allow` signs it; `unlock
HOST` again applies it). Each lock is pushed to the private hold topic at priority 1 and posted on the board. The
passphrase is never printed, logged or put on a command line.

DEVICE LOCKDOWN (`lockdown on`, operator shell): every pinned device drops to GATE-ONLY (its Tailscale traffic to the
box is dropped except SSH, which reaches only this gate), and any failure from any device locks it AND takes every
other device's pass away (B). A device gets full access back during the lockdown with BOTH its pinned machine key
(the silent tailnet pass) AND either a pass signed through this gate (`release` in lockdown files and signs
device-access-pass-<host>) or a Tailscale re-authentication (its node key differs from the one recorded when the
lockdown began, which takes the operator's Tailscale login). `thaw` ends the lockdown, SIGNED (device-access-thaw).

  device-release-gate.sh HOST              forced command (SSH_ORIGINAL_COMMAND: release | status |
                                           window TIER [MINUTES]: the device asks for its own privacy window)
  device-release-gate.sh pin HOST [admin]  operator: record HOST's Tailscale machine key (the allowlist; the tailnet pass)
  device-release-gate.sh unlock HOST       operator: request, then (once signed) apply a device unlock
  device-release-gate.sh lockdown on       operator: start the device lockdown (records each pinned node key)
  device-release-gate.sh thaw              operator: request, then (once signed) end the device lockdown
  device-release-gate.sh locks             list the locked devices, passes and the lockdown state
"""
from __future__ import annotations

import hashlib
import os
import pty
import re
import select
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
LOCK_DIR = Path(os.environ.get("DEVICE_RELEASE_LOCK_DIR", "/var/lib/corporatetraveldc/device-release-locks"))
TIMEOUT_S = int(os.environ.get("DEVICE_RELEASE_TIMEOUT_S", "600"))
# subtle by default (operator 2026-11-28): the lock notice goes to the private hold topic at priority 1 (no sound, no
# status-bar icon), because the device that just got locked may be the phone itself
NOTICE_TOPIC = os.environ.get("DEVICE_RELEASE_NOTICE_TOPIC", "device-hold")
NOTICE_PRIORITY = int(os.environ.get("DEVICE_RELEASE_NOTICE_PRIORITY", "1"))
NOTICE_URGENT_PRIORITY = 4   # 2027-01-01: a privacy window that failed to close (device_access.py, "urgent")
SIGN_TIMEOUT_S = 120
HOST_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,62}")
EVENT_RE = re.compile(r"[a-z]{2,16}(:[A-Za-z0-9-]{1,64}){1,2}")   # notice event key: kind:tag:start or kind:start


def say(msg: str) -> None:
    print(msg, flush=True)


# Device TAGS (2026-11-28, operator): every push, board post and listing names a device only as dev-<10 hex>, the
# leak watch's HMAC of its name (dns_leak_watch.tag_of; a test holds the two equal). The key is root:READ_GROUP beside
# the leak watch's reports; this gate runs as the operator, in that group. Unreadable key: an unkeyed hash, still no
# name. unlock takes a name or a tag.
TAG_KEY = Path(os.environ.get("DNSLEAK_TAG_KEY", "/var/lib/ctdc-dnsleak/hold-tag.key"))


def tag_of(name: str, key: bytes | None = None) -> str:
    import hashlib
    import hmac
    if key is None:
        try:
            key = bytes.fromhex(TAG_KEY.read_text().strip())
        except (OSError, ValueError):
            key = b""
    n = (name or "").strip().lower().encode()
    h = hmac.new(key, n, "sha256").hexdigest() if key else hashlib.sha256(b"ctdc-dnsleak-tag\n" + n).hexdigest()
    return "dev-" + h[:10]


def dev_tag(host: str) -> str:
    """The device's tag: of its pinned machine key (as the leak watch keys it), else of its name."""
    try:
        mk = (pins().get(host) or {}).get("machine", "")
    except Exception:        # noqa: BLE001 -- no pins yet
        mk = ""
    return tag_of(mk or host)


def _by_name_or_tag(arg: str, names) -> str | None:
    """The device name in NAMES that ARG is (its name, any case, or its tag), or None."""
    for n in names:
        if arg.lower() == n.lower() or arg in (dev_tag(n), tag_of(n)):
            return n
    return None


def locked(host: str) -> str | None:
    p = LOCK_DIR / host
    try:
        return p.read_text().strip() or "locked"
    except OSError:
        return None


ACCESS_DIR = Path(os.environ.get("DEVICE_ACCESS_DIR", "/var/lib/corporatetraveldc/device-access"))
KIND = "device-access"


def _passes() -> Path:
    return ACCESS_DIR / "passes"


def _lockdown_file() -> Path:
    return ACCESS_DIR / "lockdown.json"


def lockdown_state() -> dict | None:
    import json
    try:
        return json.loads(_lockdown_file().read_text())
    except (OSError, ValueError):
        return None


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def lock(host: str, why: str, notify=None) -> None:
    LOCK_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(LOCK_DIR, 0o700)
    (LOCK_DIR / host).write_text(f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {why}\n")
    if lockdown_state() is not None:                      # B: in a lockdown one failure takes every pass away
        for p in (_passes().glob("*") if _passes().is_dir() else []):
            p.unlink(missing_ok=True)
        why = f"{why}; lockdown: every device's pass revoked"
    (notify or _notify)(host, why)


def _notify(host: str, why: str) -> None:
    t = dev_tag(host)
    body = f"{t}: closed ({why}). Signed unlock, in your own shell: scripts/device-release-gate.sh unlock {t}"
    try:
        sys.path.insert(0, str(REPO / "src"))
        from common import db, ntfy_push
        ntfy_push.send(NOTICE_TOPIC, body, title=f"{t}: closed", priority=NOTICE_PRIORITY, tags="lock", email=True,
                       kind="device_release_locked", vertical="platform_ops", entity=t,
                       detail={"host": t, "event": f"lock:{t}:{int(time.time())}"})
        db.board_insert(from_side="dispatch", to_side="dispatch", thread="coord", subject=f"device release locked: {t}",
                        body=body)
    except Exception as e:   # noqa: BLE001 -- the lock itself already holds
        print(f"(notice not sent: {type(e).__name__})", file=sys.stderr)


# -- the silent tailnet pass (2026-11-28) ------------------------------------------------------------------------
# The connection must come from the device's own Tailscale address, and `tailscale whois` for that address must name
# the machine key pinned for this device (`device-release-gate.sh pin HOST`, once, in the operator's own shell). The
# machine key changes only if Tailscale is reinstalled (node keys rotate; machine keys do not). Any mismatch, a lookup
# that fails, or a connection from outside the tailnet is a SILENT lock: the device sees only "locked".
PINS = Path(os.environ.get("DEVICE_RELEASE_PINS", str(LOCK_DIR.parent / "device-release-pins.conf")))
TAILNET_V4 = re.compile(r"^100\.(6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}$")


def _whois(ip: str, runner=None) -> dict:
    import json
    cmd = ["tailscale", "whois", "--json", ip]
    try:
        out = runner(cmd) if runner else subprocess.run(cmd, capture_output=True, text=True, timeout=15,
                                                        stdin=subprocess.DEVNULL).stdout
        return json.loads(out or "{}")
    except Exception:
        return {}


def pins() -> dict[str, dict]:
    """host -> {machine, role}; role 'device' (a release device) or 'admin' (allowlisted, e.g. a signing workstation)."""
    out = {}
    try:
        for line in PINS.read_text().splitlines():
            f = line.split()
            if len(f) in (2, 3) and HOST_RE.fullmatch(f[0]):
                out[f[0]] = {"machine": f[1], "role": f[2] if len(f) == 3 else "device"}
    except OSError:
        pass
    return out


def pinned(host: str) -> str:
    return (pins().get(host) or {}).get("machine", "")


def peer_ips(host: str, runner=None) -> list[str]:
    import json
    run = runner or (lambda cmd: subprocess.run(cmd, capture_output=True, text=True, timeout=15).stdout)
    try:
        st = json.loads(run(["tailscale", "status", "--json"]) or "{}")
    except ValueError:
        st = {}
    # 2026-11-28: the host name (stripped: Tailscale keeps leading spaces verbatim) OR the tailnet name (the first
    # label of its MagicDNS name); a pin by the console's Machine name found nothing before
    want = host.strip().lower()
    return [ip for p in (st.get("Peer") or {}).values()
            if want in ((p.get("HostName") or "").strip().lower(), (p.get("DNSName") or "").split(".")[0].strip().lower())
            for ip in p.get("TailscaleIPs") or []]


def tailnet_pass(host: str, client_ip: str, runner=None) -> str:
    """'' when the connection is from HOST's pinned machine; otherwise why not (never printed to the device)."""
    want = pinned(host)
    if not want:
        return "unpinned"
    if not (TAILNET_V4.match(client_ip or "") or (client_ip or "").lower().startswith("fd7a:115c:a1e0:")):
        return "not from the tailnet"
    node = (_whois(client_ip, runner).get("Node") or {})
    have = node.get("Machine") or node.get("StableID") or ""
    if not have:
        return "tailnet lookup failed"
    return "" if have == want else "machine identity does not match the pin"


def pin(host: str, runner=None, role: str = "device") -> int:
    """Look up HOST in `tailscale status`, then its machine key with `tailscale whois`, and record it in PINS
    (0600). Prints only the last 6 characters, so you can tell two pins apart without the key being shown."""
    ips = peer_ips(host, runner)
    if not ips:
        say("no tailnet peer by that name")
        return 1
    # 2026-11-28: `tailscale whois` exposes no machine key for a peer, so a device's identity is its machine key
    # when given, else Tailscale's STABLE NODE ID (Node.StableID = status Peer.ID): stable through renames and
    # re-logins, new on a reinstall (which, with Tailnet Lock on, needs a trusted signature to join).
    node = _whois(ips[0], runner).get("Node") or {}
    mk = node.get("Machine") or node.get("StableID") or ""
    if not mk:
        say(f"could not read {dev_tag(host)}'s machine key")
        return 1
    rows = [l for l in (PINS.read_text().splitlines() if PINS.exists() else []) if l.split()[:1] != [host]]
    # 2026-11-28: one name per node. Two names on one node let a lock under one name miss the firewall's other name.
    same = [l.split()[0] for l in rows if len(l.split()) >= 2 and l.split()[1] == mk]
    if same:
        say(f"refused: that device is already pinned as {dev_tag(same[0])}; unpin it first (device-release-gate.sh unpin {dev_tag(same[0])})")
        return 1
    PINS.parent.mkdir(parents=True, exist_ok=True)
    tmp = PINS.with_name(PINS.name + ".tmp")
    tmp.write_text("".join(f"{r}\n" for r in rows) + f"{host} {mk}" + (" admin" if role == "admin" else "") + "\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, PINS)
    say(f"pinned {dev_tag(host)} as {role} (machine key ...{mk[-6:]})")
    return 0


# -- signed device access: thaw, unlock, lockdown pass (approval kind device-access) ------------------------------
def _access_command(what: str, host: str = "") -> str:
    import json
    return json.dumps({"type": KIND, "what": what, "host": host}, sort_keys=True, separators=(",", ":"))


def access_request(what: str, host: str = "", requester: str | None = None) -> str:
    """File (or reuse the pending) device-access approval for WHAT (thaw | unlock | pass) [HOST]. Returns its id."""
    import getpass
    sys.path.insert(0, str(REPO / "src"))
    from common import db, governance
    pat = f"{KIND}-{what}" + (f"-{host}" if host else "")
    governance._ensure_approvals()
    with db.conn() as c:
        ids = [x["id"] for x in c.execute("SELECT id FROM approval_requests WHERE kind = ? AND command_pattern = ? "
                                          "AND status = 'pending' ORDER BY created_at DESC", (KIND, pat)).fetchall()]
    for i in ids:
        row = governance.approval_view(i)
        if row and row["status"] == "pending":
            return row["id"]
    r = governance.create_approval(pat, _access_command(what, host), kind=KIND,
                                   requester=requester or f"operator:{getpass.getuser()}",
                                   reasoning=f"device access: {what} {host}".strip(), ttl_seconds=governance.approval_ttl(KIND))
    return r["id"]


def access_signed(what: str, host: str, since: float) -> str:
    """The id of a human-signed device-access WHAT [HOST] approval resolved after SINCE, re-verified like the captive
    release gate (active human approval signer, not the requester, approval key apart from every board key, signature
    over the canonical allow), or ''."""
    import json
    sys.path.insert(0, str(REPO / "src"))
    from common import board_sign, db, governance
    pat = f"{KIND}-{what}" + (f"-{host}" if host else "")
    governance._ensure_approvals()
    with db.conn() as c:
        rows = [dict(r) for r in c.execute(
            "SELECT * FROM approval_requests WHERE kind = ? AND command_pattern = ? AND status = 'allowed' "
            "AND resolved_by IS NOT NULL AND resolution_sig IS NOT NULL AND resolved_at >= ? ORDER BY resolved_at DESC LIMIT 5",
            (KIND, pat, float(since))).fetchall()]
    for row in rows:
        try:
            cmd = json.loads(row.get("command") or "")
        except ValueError:
            continue
        if cmd.get("what") != what or cmd.get("host", "") != host:
            continue
        signer, sig = row.get("resolved_by"), row.get("resolution_sig")
        appr = governance.approval_signer_get(signer)
        board = db.board_signer_get(signer)
        if not (appr and appr["active"] and board and board.get("active") and board.get("kind") == "human"):
            continue
        if row.get("requester") == signer:
            continue
        try:
            _, ablob, _ = board_sign.pubkey_line_to_blob(appr["pubkey"])
            if ablob in governance._board_pubkey_blobs():
                continue
            if board_sign.verify(appr["pubkey"], sig, governance.approval_canonical(row, "allow"), signer,
                                 namespace=governance.NAMESPACE_APPROVAL):
                _receipt(row, what, host)
                return row["id"]
        except board_sign.BoardSignError:
            continue
    return ""


RECEIPT_FIELDS = ("id", "kind", "requester", "expires_at", "command", "command_pattern", "reasoning", "resolved_by",
                  "resolution_sig", "resolved_at")


def _receipt(row: dict, what: str, host: str) -> None:
    """The signed approval, copied for the root firewall (config/device-access), which re-verifies it on its own
    against its pinned approval signers before it lets a lock, a pass or a lockdown go. Public data only."""
    import json
    try:
        _write(ACCESS_DIR / "receipts" / (f"{what}-{host}" if host else what),
               json.dumps({k: row.get(k) for k in RECEIPT_FIELDS}, sort_keys=True))
    except OSError as e:
        say(f"(receipt not written: {type(e).__name__}; the firewall keeps holding it)")


def approval_signers_lines() -> list[str]:
    """allowed_signers lines (public keys only) for every active human approval signer whose key is apart from every
    board key: what the root firewall pins to re-verify receipts (apply.sh signers)."""
    sys.path.insert(0, str(REPO / "src"))
    from common import board_sign, db, governance
    governance._ensure_approvals()
    with db.conn() as c:
        # every account; "active" is checked below through approval_signer_get (2026-11-28: comparing it to the
        # integer 1 failed on PostgreSQL, where the column is a boolean, so no signer was ever pinned)
        names = [r["account"] for r in c.execute("SELECT account FROM approval_signers").fetchall()]
    boards = governance._board_pubkey_blobs()
    out = []
    for n in sorted(names):
        appr, board = governance.approval_signer_get(n), db.board_signer_get(n)
        if not (appr and appr["active"] and board and board.get("active") and board.get("kind") == "human"):
            continue
        f = appr["pubkey"].split()
        if len(f) < 2 or board_sign.pubkey_line_to_blob(appr["pubkey"])[1] in boards:
            continue
        out.append(f'{n} namespaces="{governance.NAMESPACE_APPROVAL}" {f[0]} {f[1]}')
    return out


def unpin(arg: str) -> int:
    """Remove the pin of the device named ARG (its name, or its tag). Tightening: no signature needed (the device can
    no longer pass the silent tailnet pass, and the firewall drops it from the allowlist)."""
    rows = PINS.read_text().splitlines() if PINS.exists() else []
    name = _by_name_or_tag(arg, [l.split()[0] for l in rows if l.split()])
    if name is None:
        say("no pinned device by that name or tag")
        return 1
    tag = dev_tag(name)
    tmp = PINS.with_name(PINS.name + ".tmp")
    tmp.write_text("".join(f"{l}\n" for l in rows if l.split()[:1] != [name]))
    os.chmod(tmp, 0o600)
    os.replace(tmp, PINS)
    say(f"unpinned {tag}")
    return 0


def node_key(host: str, runner=None) -> str:
    ips = peer_ips(host, runner)
    return ((_whois(ips[0], runner).get("Node") or {}).get("Key") or "") if ips else ""


def lockdown_on(runner=None) -> int:
    """Start the device lockdown: record each pinned device's current node key (a later, different one means it was
    re-authenticated through Tailscale) and take every pass away."""
    import json
    if lockdown_state() is not None:
        say("already in lockdown")
        return 0
    snap = {h: node_key(h, runner) for h in pins()}
    _write(_lockdown_file(), json.dumps({"start": time.time(), "nodekeys": snap}))
    for p in (_passes().glob("*") if _passes().is_dir() else []):
        p.unlink(missing_ok=True)
    say(f"lockdown on: {len(snap)} pinned device(s) are gate-only until each passes or you thaw")
    return 0


def _signed_step(what: str, host: str, since: float, apply, signed=None, requester=None) -> int:
    """Apply WHAT once a signed approval exists; otherwise file the request and say how to sign it."""
    rid = (signed or access_signed)(what, host, since)
    if rid:
        apply()
        return 0
    rid = (requester or access_request)(what, host)
    say(f"requested {rid}: sign it with scripts/approve.sh allow {rid}, then run this command again")
    return 2


def unlock(host: str, signed=None, requester=None) -> int:
    """HOST: the device's name (any case) or its tag. The signed request names the device (the signature needs it);
    everything printed names it by tag."""
    held = [q.name for q in LOCK_DIR.glob("*") if q.is_file()] if LOCK_DIR.is_dir() else []
    name = _by_name_or_tag(host, held)
    if name is None:
        say(f"no locked device by that name or tag (locked now: {', '.join(sorted(dev_tag(n) for n in held)) or 'none'})")
        return 0
    lk = LOCK_DIR / name
    def apply():
        lk.unlink(missing_ok=True)
        say(f"unlocked {dev_tag(name)}")
    return _signed_step("unlock", name, lk.stat().st_mtime, apply, signed, requester)


def thaw(signed=None, requester=None) -> int:
    st = lockdown_state()
    if st is None:
        say("not in lockdown")
        return 0
    def apply():
        _lockdown_file().unlink(missing_ok=True)
        for p in (_passes().glob("*") if _passes().is_dir() else []):
            p.unlink(missing_ok=True)
        say("thawed: the lockdown is over")
    return _signed_step("thaw", "", float(st.get("start", 0)), apply, signed, requester)


def request_id(host: str, runner=None) -> str:
    cmd = [str(REPO / "scripts/captive-release-gate.sh"), "request", "--host", host, "--reason", "signed from the device"]
    out = runner(cmd) if runner else subprocess.run(cmd, capture_output=True, text=True, timeout=60,
                                                    stdin=subprocess.DEVNULL).stdout
    m = re.match(r"(?:requested|already pending) ([A-Za-z0-9_-]{4,64});", (out or "").strip())
    return m.group(1) if m else ""


def read_line(timeout: float, stream=None) -> str | None:
    """One line from stdin within `timeout` seconds; None on timeout or EOF without data."""
    stream = stream or sys.stdin
    r, _, _ = select.select([stream], [], [], timeout)
    if not r:
        return None
    line = stream.readline()
    return line.rstrip("\r\n") if line else None


def sign(rid: str, passphrase: str, spawn=None) -> bool:
    """approve.sh allow RID in a private pty: confirm ALLOW, answer ssh-keygen's passphrase prompt, wait for the end."""
    if spawn:
        return spawn(rid, passphrase)
    pid, fd = pty.fork()
    if pid == 0:                                            # child: the pty is its controlling terminal (/dev/tty)
        os.execv(str(REPO / "scripts/approve.sh"), [str(REPO / "scripts/approve.sh"), "allow", rid])
    buf, sent_allow, sent_pass, end = b"", False, False, time.time() + SIGN_TIMEOUT_S
    status = None
    try:
        while time.time() < end:
            r, _, _ = select.select([fd], [], [], 1)
            if r:
                try:
                    chunk = os.read(fd, 4096)
                except OSError:
                    break
                if not chunk:
                    break
                buf += chunk
                low = buf.lower()
                if not sent_allow and b"type allow" in low:
                    os.write(fd, b"ALLOW\n"); sent_allow = True; buf = b""
                elif sent_allow and not sent_pass and b"passphrase" in low:
                    os.write(fd, passphrase.encode() + b"\n"); sent_pass = True; buf = b""
                elif sent_pass and b"passphrase" in low:      # asked again: wrong passphrase
                    break
            done, st = os.waitpid(pid, os.WNOHANG)
            if done:
                status = st
                break
        if status is None:                                  # the pty closed (EIO): collect the exit, briefly
            for _ in range(50):
                done, st = os.waitpid(pid, os.WNOHANG)
                if done:
                    status = st
                    break
                time.sleep(0.1)
    finally:
        if status is None:
            try:
                os.kill(pid, 9)
                os.waitpid(pid, 0)
            except (OSError, ChildProcessError):
                pass
        os.close(fd)
    return status is not None and os.waitstatus_to_exitcode(status) == 0 and sent_pass


def release(host: str, stream=None, runner=None, spawn=None, notify=None, client_ip=None, whois_runner=None,
            access_requester=None, access_receipt=None) -> int:
    """Outside a lockdown: sign this device's captive-portal release. In a lockdown: sign its device-access PASS
    (full access back for this one device), recorded in ACCESS_DIR/passes/<host> for the firewall."""
    if locked(host):
        say("locked")
        return 3
    ip = client_ip if client_ip is not None else (os.environ.get("SSH_CLIENT") or "").split(" ")[0]
    why = tailnet_pass(host, ip, whois_runner)
    if why == "unpinned":
        say("refused")                                     # not set up yet: no lock, the operator has not pinned it
        return 6
    if why:
        lock(host, why, notify)                            # silent: the device only ever sees "locked"
        say("locked")
        return 7
    rebind = ACCESS_DIR / "rebind" / host                 # the firewall holds this device after a re-login
    since = float((lockdown_state() or {}).get("start", 0)) if lockdown_state() is not None else (
        rebind.stat().st_mtime if rebind.exists() else None)
    in_lockdown = since is not None                         # either way, the device signs a device-access pass
    rid = (access_requester or access_request)("pass", host) if in_lockdown else request_id(host, runner)
    if not rid:
        say("no request")
        return 2
    say("ready")
    passphrase = read_line(TIMEOUT_S, stream)
    if not passphrase:
        lock(host, f"no response within {TIMEOUT_S // 60} min", notify)
        say("locked")
        return 4
    ok = sign(rid, passphrase, spawn)
    passphrase = ""
    if not ok:
        lock(host, "the signature was refused (wrong passphrase, or signing failed)", notify)
        say("locked")
        return 5
    if in_lockdown:
        _write(_passes() / host, f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} signed pass {rid}\n")
        try:                                               # the receipt the root firewall re-verifies
            (access_receipt or access_signed)("pass", host, since)
        except Exception:                                  # noqa: BLE001 -- no receipt = the firewall keeps it gate-only
            pass
    say("signed")
    return 0


# -------------------------------------------------------------------------------------- privacy window --
# 2027-01-01 (operator): a device may open its own privacy window when its class in the window policy says self=yes
# (config/device-access/window-policy.conf.example). The gate checks the silent tailnet pass and the policy, asks for
# the operator's signature when the class needs one, and files the request. The root firewall pass checks it all
# again (the policy, the age, the signed receipt, once only), opens the window and writes the result, which
# `status` shows. The gate never opens a window itself.
WINDOW_POLICY = Path(os.environ.get("DEVICE_WINDOW_POLICY", "/etc/ctdc-devaccess/window-policy.conf"))
WINDOW_TIERS = ("captive", "open", "bypass", "travel")


def _engine():
    import importlib.util
    spec = importlib.util.spec_from_file_location("ctdc_device_access", REPO / "config/device-access/device_access.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def window_precheck(host: str, tier: str, minutes, client_ip: str, whois_runner=None) -> tuple[bool, str]:
    """(needs the operator's signature, refusal or ''), from the same policy code the root pass runs."""
    eng = _engine()
    who = _whois(client_ip, whois_runner)
    peer = {"user": str((who.get("UserProfile") or {}).get("LoginName") or ""),
            "tags": [t for t in (who.get("Node") or {}).get("Tags") or [] if isinstance(t, str)]}
    try:
        pol = eng.parse_policy(WINDOW_POLICY.read_text())
        req = eng.window_args(tier, minutes, None, False, None, "self-opened through the device gate", self_=True)
        res = eng.resolve_policy(pol, host, dev_tag(host), peer)
        return eng.check_policy(res, req, True), ""
    except OSError:
        return False, "no window policy on this box"
    except (eng.PolicyError, eng.WindowError) as e:
        return False, str(e)


def window_self(host: str, tier: str, minutes, stream=None, spawn=None, notify=None, client_ip=None,
                whois_runner=None, access_requester=None, access_receipt=None, precheck=None) -> int:
    import json
    if locked(host):
        say("locked")
        return 3
    ip = client_ip if client_ip is not None else (os.environ.get("SSH_CLIENT") or "").split(" ")[0]
    why = tailnet_pass(host, ip, whois_runner)
    if why == "unpinned":
        say("refused")
        return 6
    if why:
        lock(host, why, notify)                            # silent: the device only ever sees "locked"
        say("locked")
        return 7
    if lockdown_state() is not None:
        say("refused: a device lockdown is on")
        return 8
    if tier not in WINDOW_TIERS or (minutes is not None and not re.fullmatch(r"\d{1,4}", minutes)):
        say("usage: window captive|open|bypass|travel [MINUTES]")
        return 1
    needs, refusal = (precheck or window_precheck)(host, tier, minutes, ip, whois_runner)
    if refusal:
        say(f"refused: {refusal}")
        return 9
    at = time.time()
    approval = ""
    if needs:
        rid = (access_requester or access_request)("window", host, requester=f"device:{dev_tag(host)}")
        if not rid:
            say("no request")
            return 2
        say("ready")
        passphrase = read_line(TIMEOUT_S, stream)
        if not passphrase:
            lock(host, f"no response within {TIMEOUT_S // 60} min", notify)
            say("locked")
            return 4
        ok = sign(rid, passphrase, spawn)
        passphrase = ""
        if not ok:
            lock(host, "the signature was refused (wrong passphrase, or signing failed)", notify)
            say("locked")
            return 5
        try:
            approval = (access_receipt or access_signed)("window", host, at)
        except Exception:                                  # noqa: BLE001 -- no receipt = the firewall refuses it
            approval = ""
        if not approval:
            say("refused: the signature could not be verified")
            return 5
    _write(ACCESS_DIR / "window-requests" / host, json.dumps({"tier": tier, "minutes": minutes, "at": at,
                                                              "approval": approval}))
    say("requested: the box opens it within a minute (ask status for the result)")
    return 0


def window_result(host: str) -> str:
    import json
    try:
        r = json.loads((ACCESS_DIR / "window-results" / host).read_text())
        return f"window {time.strftime('%m-%d %H:%MZ', time.gmtime(float(r['at'])))}: {r['text']}"
    except (OSError, ValueError, KeyError, TypeError):
        return ""


def main(argv=None) -> int:
    a = list(sys.argv[1:] if argv is None else argv)
    forced = "SSH_ORIGINAL_COMMAND" in os.environ
    operator_cmds = {"unlock", "pin", "unpin", "lockdown", "thaw", "locks", "notice", "signers"}
    urgent = len(a) == 4 and a[:1] == ["notice"] and a[3] == "urgent"   # 2027-01-01: a failed privacy-window close
    if urgent:
        a = a[:3]
    if a[:1] == ["notice"] and len(a) in (2, 3) and not forced:     # the firewall's notice (run as the operator)
        # 2026-12-30 (operator, after a re-login hold at 20:57Z went to the board only): the push identity was the
        # constant "device-access", so the push policy suppressed every notice after the first one ever. EVENT
        # (kind:tag:start, from device_access.py) is now the identity, and every notice is also emailed.
        text = " ".join(a[1].split())[:600]
        event = a[2] if len(a) == 3 and EVENT_RE.fullmatch(a[2]) else f"text:{hashlib.sha256(text.encode()).hexdigest()[:16]}"
        try:
            sys.path.insert(0, str(REPO / "src"))
            from common import db, ntfy_push
            ntfy_push.send(NOTICE_TOPIC, text, title="device access",
                           priority=max(NOTICE_PRIORITY, NOTICE_URGENT_PRIORITY) if urgent else NOTICE_PRIORITY,
                           tags="lock", email=True,
                           kind="device_release_locked", vertical="platform_ops", entity="device-access",
                           detail={"host": "device-access", "event": event})
            db.board_insert(from_side="dispatch", to_side="dispatch", thread="coord", subject="device access", body=text)
        except Exception as e:   # noqa: BLE001
            print(f"(notice not sent: {type(e).__name__})", file=sys.stderr)
            return 1
        return 0
    if a[:1] and a[0] in operator_cmds and forced:
        say(f"refused: {a[0]} runs only in the operator's own shell")
        return 1
    if a[:1] == ["unlock"] and len(a) == 2 and HOST_RE.fullmatch(a[1]):
        return unlock(a[1])
    if a[:1] == ["pin"] and len(a) in (2, 3) and HOST_RE.fullmatch(a[1]) and a[2:] in ([], ["admin"]):
        return pin(a[1], role="admin" if a[2:] == ["admin"] else "device")
    if a[:1] == ["unpin"] and len(a) == 2 and HOST_RE.fullmatch(a[1]):
        return unpin(a[1])
    if a == ["lockdown", "on"]:
        return lockdown_on()
    if a == ["thaw"]:
        return thaw()
    if a == ["signers"]:
        lines = approval_signers_lines()
        print("\n".join(lines))
        return 0 if lines else 1
    if a == ["locks"]:
        st = lockdown_state()
        say(f"lockdown: {'ON since ' + time.strftime('%Y-%m-%d %H:%MZ', time.gmtime(st['start'])) if st else 'off'}")
        for p in sorted(LOCK_DIR.glob("*")) if LOCK_DIR.is_dir() else []:
            say(f"locked {dev_tag(p.name):<16} {p.read_text().strip()}")
        for p in sorted(_passes().glob("*")) if _passes().is_dir() else []:
            say(f"pass   {dev_tag(p.name):<16} {p.read_text().strip()}")
        for h, v in sorted(pins().items()):
            say(f"pinned {dev_tag(h):<16} {v['role']} ...{v['machine'][-6:]}")
        return 0
    if len(a) != 1 or not HOST_RE.fullmatch(a[0]) or not forced:
        say("usage: forced command for one device key (see the docstring)")
        return 1
    want = (os.environ.get("SSH_ORIGINAL_COMMAND") or "").strip()
    if want == "status":
        say("locked" if locked(a[0]) else ("lockdown" if lockdown_state() is not None else "open"))
        res = window_result(a[0])
        if res:
            say(res)
        return 0
    w = want.split()
    if w[:1] == ["window"] and len(w) in (2, 3):
        return window_self(a[0], w[1], w[2] if len(w) == 3 else None)
    if want != "release":
        say("refused")
        return 1
    return release(a[0])


if __name__ == "__main__":
    sys.exit(main())
