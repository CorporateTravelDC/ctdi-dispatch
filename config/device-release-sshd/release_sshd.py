#!/usr/bin/env python3
"""release_sshd.py -- the release gate's own sshd: its key list, its listen addresses and its forced command
(2026-11-29, operator; docs/DEVICE_RELEASE_SSHD.md).

Why it exists: Tailscale SSH (RunSSH, the box's primary admin path) answers every SSH connection to the box's tailnet
addresses on port 22 and authorizes it from tailnet identity and the tailnet policy. It never reads authorized_keys, so a
device's release key line (restrict,command="<gate> HOST") never applied: the Pixel's 2026-11-29 test got a plain shell.
The gate now has its own sshd on PORT (2242), on the tailnet addresses only, which accepts nothing but release keys and
runs nothing but the gate.

Two locks, either one enough on its own:
  1 the key list (KEYS_DIR/<account>, root 0644) holds ONLY lines of exactly this shape, checked here on every write:
        restrict[,verify-required],command="<GATE> <HOST>" ssh-ed25519|sk-ssh-ed25519@openssh.com <base64> [comment]
  2 sshd's ForceCommand is `release_sshd.py force`: it reads the key that actually authenticated (ExposeAuthInfo,
    $SSH_USER_AUTH), finds that key's line in the key list, takes the HOST from it and execs the gate for that HOST.
    A key without a gate line, more than one match, or anything unexpected: refused, nothing run.

Root runs the installed copy (/usr/local/libexec/ctdc-release-sshd/), never the checkout.

  release_sshd.py add HOST KEYFILE            the public key line on stdin -> KEYFILE (replaces HOST's old line)
  release_sshd.py sync SRC KEYFILE            copy the gate lines (only) from SRC, e.g. the operator's authorized_keys
  release_sshd.py check KEYFILE               validate every line; print hosts and key types (never key material)
  release_sshd.py listen OUT PORT             write sshd ListenAddress lines for this box's tailnet addresses
  release_sshd.py force                       sshd ForceCommand (runs as the logged-in account)
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

GATE = os.environ.get("CTDC_RELEASE_GATE",
                      "/opt/corporatetraveldc/private/ctdi-dispatch-internal/scripts/device-release-gate.sh")
KEYS_DIR = Path(os.environ.get("CTDC_RELEASE_KEYS_DIR", "/etc/ctdc-release-sshd/keys"))
HOST_RE = r"[A-Za-z0-9][A-Za-z0-9-]{0,62}"
TYPE_RE = r"(?:ssh-ed25519|sk-ssh-ed25519@openssh\.com)"
B64_RE = r"[A-Za-z0-9+/]{40,}={0,2}"
COMMENT_RE = r"[A-Za-z0-9._@:+-]{0,64}"


def line_re(gate: str = GATE) -> re.Pattern:
    return re.compile(r"restrict(?:,verify-required)?,command=\"" + re.escape(gate) + r" (" + HOST_RE + r")\" ("
                      + TYPE_RE + r") (" + B64_RE + r")(?: (" + COMMENT_RE + r"))?")


class KeyError_(ValueError):
    pass


def parse_line(line: str, gate: str = GATE) -> dict | None:
    """{host, type, key, opts} for a gate line of exactly the allowed shape, else None."""
    m = line_re(gate).fullmatch(line.strip())
    if not m:
        return None
    return {"host": m.group(1), "type": m.group(2), "key": m.group(3),
            "verify_required": line.strip().startswith("restrict,verify-required,")}


def make_line(host: str, pubkey: str, gate: str = GATE) -> str:
    """The gate line for HOST from a public key line (TYPE BASE64 [comment]). A FIDO2 key gets verify-required."""
    if not re.fullmatch(HOST_RE, host or ""):
        raise KeyError_("HOST: a tailnet host name")
    parts = (pubkey or "").strip().split()
    if len(parts) < 2 or not re.fullmatch(TYPE_RE, parts[0]) or not re.fullmatch(B64_RE, parts[1]):
        raise KeyError_("not an ed25519 public key line (ssh-ed25519 / sk-ssh-ed25519@openssh.com)")
    if len(parts) > 3 or (len(parts) == 3 and not re.fullmatch(COMMENT_RE, parts[2])):
        raise KeyError_("one key per line, with at most a plain comment")
    comment = parts[2] if len(parts) == 3 else ""
    opts = "restrict,verify-required" if parts[0].startswith("sk-") else "restrict"
    line = f'{opts},command="{gate} {host}" {parts[0]} {parts[1]}' + (f" {comment}" if comment else "")
    assert parse_line(line, gate), line
    return line


def read_lines(path: Path, gate: str = GATE) -> list[dict]:
    """Every line of a key list, each validated; any other line is an error (the list is root's own)."""
    out = []
    if not path.exists():
        return out
    for n, raw in enumerate(path.read_text().splitlines(), 1):
        if not raw.strip():
            continue
        p = parse_line(raw, gate)
        if p is None:
            raise KeyError_(f"{path}:{n}: not a gate line; the list is refused")
        p["line"] = raw.strip()
        out.append(p)
    return out


def write_lines(path: Path, entries: list[dict]) -> None:
    keys = [e["key"] for e in entries]
    if len(keys) != len(set(keys)):
        raise KeyError_("the same key twice: one device, one release key")
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text("".join(e["line"] + "\n" for e in entries))
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def add(host: str, pubkey: str, path: Path, gate: str = GATE) -> str:
    line = make_line(host, pubkey, gate)
    new = parse_line(line, gate)
    new["line"] = line
    entries = [e for e in read_lines(path, gate) if e["host"] != host]
    if any(e["key"] == new["key"] for e in entries):
        raise KeyError_("this key is already another device's release key")
    write_lines(path, entries + [new])
    return host


def sync(src: Path, path: Path, gate: str = GATE) -> list[str]:
    """Copy only the gate lines from SRC; every other line in SRC (ordinary login keys) is ignored, never copied."""
    entries, seen = [], set()
    for raw in src.read_text().splitlines():
        p = parse_line(raw, gate)
        if p is None:
            continue
        p["line"] = raw.strip()
        if p["host"] in seen:   # the last line for a host wins (a re-added key replaces the old one)
            entries = [e for e in entries if e["host"] != p["host"]]
        seen.add(p["host"])
        entries.append(p)
    current = {e["host"]: e for e in read_lines(path, gate)}
    current.update({e["host"]: e for e in entries})
    write_lines(path, list(current.values()))
    return sorted(current)


def tailnet_ips(runner=None) -> list[str]:
    run = runner or (lambda cmd: subprocess.run(cmd, capture_output=True, text=True, timeout=10).stdout)
    ips = []
    for fam in ("-4", "-6"):
        for ip in (run(["tailscale", "ip", fam]) or "").split():
            if re.fullmatch(r"100\.\d{1,3}\.\d{1,3}\.\d{1,3}", ip) or re.fullmatch(r"fd7a:115c:a1e0:[0-9a-f:]+", ip):
                ips.append(ip)
    return ips


def listen_conf(port: int, ips: list[str]) -> str:
    if not ips:
        raise KeyError_("no tailnet address yet: refusing to start (sshd would otherwise listen on every address)")
    return "".join(f"ListenAddress {('[' + ip + ']') if ':' in ip else ip}:{port}\n" for ip in ips)


def force(env=None, gate: str = GATE, execv=os.execv, keys_dir: Path = KEYS_DIR) -> int:
    """ForceCommand: exec the gate for the host whose line holds the key that authenticated; else refuse."""
    env = os.environ if env is None else env
    def refuse() -> int:
        print("refused", flush=True)
        return 1
    auth = env.get("SSH_USER_AUTH") or ""
    try:
        first = Path(auth).read_text().splitlines()[0].split() if auth else []
    except (OSError, IndexError):
        return refuse()
    if len(first) < 3 or first[0] != "publickey" or not re.fullmatch(TYPE_RE, first[1]):
        return refuse()
    account = env.get("USER") or env.get("LOGNAME") or ""
    if not re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", account):
        return refuse()
    try:
        matches = [e for e in read_lines(keys_dir / account, gate) if e["type"] == first[1] and e["key"] == first[2]]
    except (OSError, KeyError_):
        return refuse()
    if len(matches) != 1:
        return refuse()
    host = matches[0]["host"]
    execv(gate, [gate, host])   # SSH_ORIGINAL_COMMAND (release | status) passes through to the gate
    return 1


def main(argv: list[str] | None = None) -> int:
    a = list(sys.argv[1:] if argv is None else argv)
    try:
        if a[:1] == ["add"] and len(a) == 3:
            print(f"release key set for {add(a[1], sys.stdin.readline(), Path(a[2]))}")
        elif a[:1] == ["sync"] and len(a) == 3:
            print("release keys: " + (", ".join(sync(Path(a[1]), Path(a[2]))) or "none"))
        elif a[:1] == ["check"] and len(a) == 2:
            for e in read_lines(Path(a[1])):
                print(f"{e['host']}: {e['type']}{' (PIN required)' if e['verify_required'] else ''}")
        elif a[:1] == ["listen"] and len(a) == 3:
            Path(a[1]).write_text(listen_conf(int(a[2]), tailnet_ips()))
        elif a[:1] == ["force"]:
            return force()
        else:
            print("usage: release_sshd.py add HOST KEYFILE | sync SRC KEYFILE | check KEYFILE | listen OUT PORT | force",
                  file=sys.stderr)
            return 2
    except KeyError_ as e:
        print(f"release-sshd: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
