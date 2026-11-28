#!/usr/bin/env python3
"""device-release-gate -- the ONLY thing a device's release key may run on the box (2026-11-28, operator).

A device (laptop, phone, tablet) held by the DNS leak watch releases itself with its own ctdc-release shortcut. Its SSH
key is pinned in the operator's authorized_keys to this gate, with the device's name baked in:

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
A LOCK is a file per device in LOCK_DIR; every later attempt from that device is refused until the operator, in his
own shell (never through a device key), runs `device-release-gate.sh unlock <host>`. Each lock is pushed to
the private hold topic at priority 1 (DEVICE_RELEASE_NOTICE_TOPIC) and posted on the board. The passphrase is never printed, logged or put on a command line.

  device-release-gate.sh HOST            forced command (SSH_ORIGINAL_COMMAND: release | status)
  device-release-gate.sh pin HOST        operator only: record HOST's Tailscale machine key (the silent tailnet pass)
  device-release-gate.sh unlock HOST     operator only, not through a device key
  device-release-gate.sh locks           list the locked devices
"""
from __future__ import annotations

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
SIGN_TIMEOUT_S = 120
HOST_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,62}")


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


def _by_name_or_tag(arg: str, names) -> str | None:
    """The device name in NAMES that ARG is (its name, any case, or its tag), or None."""
    for n in names:
        if arg.lower() == n.lower() or arg == tag_of(n):
            return n
    return None


def locked(host: str) -> str | None:
    p = LOCK_DIR / host
    try:
        return p.read_text().strip() or "locked"
    except OSError:
        return None


def lock(host: str, why: str, notify=None) -> None:
    LOCK_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(LOCK_DIR, 0o700)
    (LOCK_DIR / host).write_text(f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {why}\n")
    (notify or _notify)(host, why)


def _notify(host: str, why: str) -> None:
    t = tag_of(host)
    body = f"{t}: closed ({why}). Unlock in your own shell: scripts/device-release-gate.sh unlock {t}"
    try:
        sys.path.insert(0, str(REPO / "src"))
        from common import db, ntfy_push
        ntfy_push.send(NOTICE_TOPIC, body, title=f"{t}: closed", priority=NOTICE_PRIORITY, tags="lock",
                       kind="device_release_locked", vertical="platform_ops", entity=t, detail={"host": t})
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


def pinned(host: str) -> str:
    try:
        for line in PINS.read_text().splitlines():
            f = line.split()
            if len(f) == 2 and f[0] == host:
                return f[1]
    except OSError:
        pass
    return ""


def tailnet_pass(host: str, client_ip: str, runner=None) -> str:
    """'' when the connection is from HOST's pinned machine; otherwise why not (never printed to the device)."""
    want = pinned(host)
    if not want:
        return "unpinned"
    if not (TAILNET_V4.match(client_ip or "") or (client_ip or "").lower().startswith("fd7a:115c:a1e0:")):
        return "not from the tailnet"
    node = (_whois(client_ip, runner).get("Node") or {})
    if not node.get("Machine"):
        return "tailnet lookup failed"
    return "" if node["Machine"] == want else "machine key does not match the pin"


def pin(host: str, runner=None) -> int:
    """Look up HOST in `tailscale status`, then its machine key with `tailscale whois`, and record it in PINS
    (0600). Prints only the last 6 characters, so you can tell two pins apart without the key being shown."""
    import json
    run = runner or (lambda cmd: subprocess.run(cmd, capture_output=True, text=True, timeout=15).stdout)
    try:
        st = json.loads(run(["tailscale", "status", "--json"]) or "{}")
    except ValueError:
        st = {}
    ips = [ip for p in (st.get("Peer") or {}).values() if (p.get("HostName") or "").lower() == host.lower()
           for ip in p.get("TailscaleIPs") or []]
    if not ips:
        say("no tailnet peer by that name")
        return 1
    mk = (_whois(ips[0], runner).get("Node") or {}).get("Machine") or ""
    if not mk:
        say(f"could not read {tag_of(host)}'s machine key")
        return 1
    rows = [l for l in (PINS.read_text().splitlines() if PINS.exists() else []) if l.split()[:1] != [host]]
    PINS.parent.mkdir(parents=True, exist_ok=True)
    tmp = PINS.with_name(PINS.name + ".tmp")
    tmp.write_text("".join(f"{r}\n" for r in rows) + f"{host} {mk}\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, PINS)
    say(f"pinned {tag_of(host)} (machine key ...{mk[-6:]})")
    return 0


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


def release(host: str, stream=None, runner=None, spawn=None, notify=None, client_ip=None, whois_runner=None) -> int:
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
    rid = request_id(host, runner)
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
    say("signed")
    return 0


def main(argv=None) -> int:
    a = list(sys.argv[1:] if argv is None else argv)
    forced = "SSH_ORIGINAL_COMMAND" in os.environ
    if a[:1] == ["unlock"] and len(a) == 2 and HOST_RE.fullmatch(a[1]):
        if forced:
            say("refused: unlock runs only in the operator's own shell")
            return 1
        held = [q.name for q in LOCK_DIR.glob("*") if q.is_file()] if LOCK_DIR.is_dir() else []
        name = _by_name_or_tag(a[1], held)
        if name is None:
            say(f"no locked device by that name or tag (locked now: {', '.join(sorted(tag_of(n) for n in held)) or 'none'})")
            return 0
        (LOCK_DIR / name).unlink(missing_ok=True)
        say(f"unlocked {tag_of(name)}")
        return 0
    if a[:1] == ["pin"] and len(a) == 2 and HOST_RE.fullmatch(a[1]):
        if forced:
            say("refused: pin runs only in the operator's own shell")
            return 1
        return pin(a[1])
    if a == ["locks"] and not forced:
        for p in sorted(LOCK_DIR.glob("*")) if LOCK_DIR.is_dir() else []:
            say(f"{tag_of(p.name):<16} {p.read_text().strip()}")
        return 0
    if len(a) != 1 or not HOST_RE.fullmatch(a[0]) or not forced:
        say("usage: forced command for one device key (see the docstring)")
        return 1
    want = (os.environ.get("SSH_ORIGINAL_COMMAND") or "").strip()
    if want == "status":
        say("locked" if locked(a[0]) else "open")
        return 0
    if want != "release":
        say("refused")
        return 1
    return release(a[0])


if __name__ == "__main__":
    sys.exit(main())
