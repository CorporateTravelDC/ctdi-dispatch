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

  release_sshd.py add HOST KEYFILE            the public key line on stdin -> KEYFILE. A device holds at most ONE FILE
                                              key (ssh-ed25519; a new one replaces it) and TWO FIDO keys
                                              (sk-ssh-ed25519; two YubiKeys or other FIDO2 keys, told apart by the key's
                                              comment: a new FIDO key with the same comment replaces that one, a third
                                              is refused until one is removed). 2026-11-29, operator: plan for two FIDO
                                              keys + a local file key per device; one FIDO key + the file key for now.
  release_sshd.py remove HOST [file|fido|COMMENT] KEYFILE   drop HOST's keys: all, one kind, or the one comment
  release_sshd.py known HOST                  exit 0 when HOST is a device on the tailnet (`tailscale status`); add
                                              refuses any other name, because the gate identifies a key's device by
                                              that name (an invented name such as <device>-sk is unpinned: a release
                                              through it fails the tailnet pass and locks that name)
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


MAX_FILE, MAX_FIDO = 1, 2


class KeyError_(ValueError):
    pass


def parse_line(line: str, gate: str = GATE) -> dict | None:
    """{host, type, key, opts} for a gate line of exactly the allowed shape, else None."""
    m = line_re(gate).fullmatch(line.strip())
    if not m:
        return None
    return {"host": m.group(1), "type": m.group(2), "key": m.group(3), "comment": m.group(4) or "",
            "kind": "fido" if m.group(2).startswith("sk-") else "file",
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
        raise KeyError_("the same key twice")
    for host in {e["host"] for e in entries}:
        mine = [e for e in entries if e["host"] == host]
        if sum(e["kind"] == "file" for e in mine) > MAX_FILE or sum(e["kind"] == "fido" for e in mine) > MAX_FIDO:
            raise KeyError_(f"{host}: too many keys (at most {MAX_FILE} file key and {MAX_FIDO} FIDO keys per device)")
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text("".join(e["line"] + "\n" for e in entries))
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def merge(entries: list[dict], new: dict) -> list[dict]:
    """ENTRIES with NEW added under the per-device rules: one file key (a new one replaces it); up to two FIDO keys, a
    new one with the same comment replacing that one; the same key again is refreshed in place; a key that belongs to
    another device, or a third FIDO key, is refused."""
    host = new["host"]
    if any(e["key"] == new["key"] and e["host"] != host for e in entries):
        raise KeyError_("this key is already another device's release key")
    out = [e for e in entries if e["key"] != new["key"]]
    if new["kind"] == "file":
        out = [e for e in out if not (e["host"] == host and e["kind"] == "file")]
    elif new["comment"]:
        out = [e for e in out if not (e["host"] == host and e["kind"] == "fido" and e["comment"] == new["comment"])]
    if new["kind"] == "fido" and sum(e["host"] == host and e["kind"] == "fido" for e in out) >= MAX_FIDO:
        raise KeyError_(f"{host} already has {MAX_FIDO} FIDO keys: remove one first (apply.sh remove {host} <comment>)")
    return out + [new]


def add(host: str, pubkey: str, path: Path, gate: str = GATE) -> str:
    line = make_line(host, pubkey, gate)
    new = parse_line(line, gate)
    new["line"] = line
    write_lines(path, merge(read_lines(path, gate), new))
    return f"{host} ({new['kind']} key{(' ' + new['comment']) if new['comment'] else ''})"


def remove(host: str, which: str | None, path: Path, gate: str = GATE) -> int:
    """Drop HOST's keys: all (None), one kind ('file' / 'fido'), or the key with that comment."""
    if which is not None and not re.fullmatch(COMMENT_RE, which):
        raise KeyError_("remove HOST [file|fido|COMMENT]")
    entries = read_lines(path, gate)
    def hit(e):
        return e["host"] == host and (which is None or which in (e["kind"], e["comment"]))
    keep = [e for e in entries if not hit(e)]
    write_lines(path, keep)
    return len(entries) - len(keep)


def sync(src: Path, path: Path, gate: str = GATE) -> list[str]:
    """Copy only the gate lines from SRC, under the same rules as add; every other line in SRC (ordinary login keys) is
    ignored, never copied, and a line the rules refuse is skipped."""
    current = read_lines(path, gate)
    for raw in src.read_text().splitlines():
        p = parse_line(raw, gate)
        if p is None:
            continue
        p["line"] = raw.strip()
        try:
            current = merge(current, p)
        except KeyError_:
            continue
    write_lines(path, current)
    return sorted({f"{e['host']} ({e['kind']})" for e in current})


def tailnet_hosts(status_json: str) -> set[str]:
    """Every peer's host name and the first label of its MagicDNS name, from `tailscale status --json`."""
    import json
    try:
        st = json.loads(status_json or "{}")
    except ValueError:
        return set()
    names = set()
    for p in list((st.get("Peer") or {}).values()) + [st.get("Self") or {}]:
        for n in (p.get("HostName") or "", (p.get("DNSName") or "").split(".")[0]):
            if n:
                names.add(n.lower())
    return names


def known(host: str, runner=None) -> bool:
    run = runner or (lambda cmd: subprocess.run(cmd, capture_output=True, text=True, timeout=15).stdout)
    return host.lower() in tailnet_hosts(run(["tailscale", "status", "--json"]))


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
        elif a[:1] == ["known"] and len(a) == 2:
            return 0 if known(a[1]) else 1
        elif a[:1] == ["remove"] and len(a) in (3, 4):
            n = remove(a[1], a[2] if len(a) == 4 else None, Path(a[-1]))
            print(f"removed {n} key(s) for {a[1]}")
        elif a[:1] == ["check"] and len(a) == 2:
            for e in read_lines(Path(a[1])):
                label = f" [{e['comment']}]" if e["comment"] else ""
                print(f"{e['host']}: {e['kind']} key, {e['type']}{' (PIN required)' if e['verify_required'] else ''}{label}")
        elif a[:1] == ["listen"] and len(a) == 3:
            Path(a[1]).write_text(listen_conf(int(a[2]), tailnet_ips()))
        elif a[:1] == ["force"]:
            return force()
        else:
            print("usage: release_sshd.py add HOST KEYFILE | remove HOST [file|fido] KEYFILE | sync SRC KEYFILE | "
                  "check KEYFILE | listen OUT PORT | force",
                  file=sys.stderr)
            return 2
    except KeyError_ as e:
        print(f"release-sshd: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
