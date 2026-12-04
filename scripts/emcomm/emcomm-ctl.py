#!/usr/bin/env python3
"""scripts/emcomm/emcomm-ctl.py -- secrets and runtime config for the EMCOMM radio containers (operator
2026-11-27; docs/deployment-profiles/compositions/EMCOMM-RADIO-CONTAINERS.md).

Subcommands (none prints a secret value; none takes one on the command line):
  check            names, modes and states only, one line per secrets file; exit 1 on any problem
  set SVC          prompt (no echo) for SVC's values and write them IN PLACE into its secrets file;
                   SVC = winlink | aprs-igate | fldigi (fldigi's VNC password is generated, not asked)
  render UNIT      write UNIT's runtime config (0600) under $XDG_RUNTIME_DIR/ctdc-emcomm/UNIT/ from the
                   tracked template and the secrets file; run by each unit's ExecStartPre=
                   UNIT = pat | aprs-igate | direwolf | fldigi

The secrets files live in /etc/corporatetraveldc (root:corporatetraveldc 0750), so only
`sudo install -m 600 -o corporatetraveldc -g corporatetraveldc config/<svc>-secrets.env.example
/etc/corporatetraveldc/<svc>-secrets.env` creates one (a hand step, like the office skeletons); this tool
checks the mode and owner and never changes them. EMCOMM_SECRETS_DIR / EMCOMM_RUNTIME_DIR override the paths
(tests only). Files are parsed verbatim (KEY=value), never sourced.

Callsigns are validated as callsigns; the APRS-IS passcode is checked against the callsign with the
published APRS-IS hash, so a typo is caught before the iGate logs in. A Maidenhead locator is accepted at
4 characters only: 6 would put the station within a few kilometres, and receiver coordinates are protected.
Exit: 0 ok, 1 check failure, 2 usage or file state.
"""
from __future__ import annotations

import getpass
import json
import os
import re
import secrets
import stat
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
TEMPLATES = REPO / "config/emcomm"
SECRETS_DIR = Path(os.environ.get("EMCOMM_SECRETS_DIR", "/etc/corporatetraveldc"))
RUNTIME = Path(os.environ.get("EMCOMM_RUNTIME_DIR") or os.path.join(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"), "ctdc-emcomm"))

CALLSIGN_RE = re.compile(r"^[A-Z0-9]{1,3}[0-9][A-Z0-9]{0,3}[A-Z]$")
LOCATOR_RE = re.compile(r"^[A-R]{2}[0-9]{2}$")
SERVICES = {
    "winlink": {"file": "winlink-secrets.env", "ask": ["WINLINK_CALLSIGN", "WINLINK_PASSWORD"], "optional": ["WINLINK_LOCATOR"]},
    "aprs-igate": {"file": "aprs-igate-secrets.env", "ask": ["APRSIS_CALLSIGN", "APRSIS_PASSCODE"], "optional": []},
    "fldigi": {"file": "fldigi-secrets.env", "ask": [], "generate": ["FLDIGI_VNC_PASSWORD"], "optional": []},
}
UNITS = {"pat": "winlink", "aprs-igate": "aprs-igate", "direwolf": "aprs-igate", "fldigi": "fldigi"}
PLACEHOLDER = "CHANGE_ME"


def aprs_passcode(call: str) -> int:
    """The published APRS-IS passcode hash of the base callsign (no SSID)."""
    base = call.split("-", 1)[0].upper()
    h = 0x73E2
    for i in range(0, len(base), 2):
        h ^= ord(base[i]) << 8
        if i + 1 < len(base):
            h ^= ord(base[i + 1])
    return h & 0x7FFF


def parse(path: Path) -> dict[str, str]:
    out = {}
    for line in path.read_text().splitlines():
        if not line.strip() or line.lstrip().startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip()
    return out


def file_problems(svc: str) -> list[str]:
    spec = SERVICES[svc]
    p = SECRETS_DIR / spec["file"]
    if not p.is_file() or p.is_symlink():
        return [f"{spec['file']}: missing (create it from config/{spec['file']}.example with sudo install -m 600)"]
    st = p.stat()
    probs = []
    if stat.S_IMODE(st.st_mode) != 0o600:
        probs.append(f"{spec['file']}: mode {oct(stat.S_IMODE(st.st_mode))}, expected 0o600")
    if st.st_uid != os.getuid():
        probs.append(f"{spec['file']}: not owned by this account")
    vals = parse(p)
    for k in spec["ask"] + spec.get("generate", []):
        v = vals.get(k, "")
        if not v or v == PLACEHOLDER:
            probs.append(f"{spec['file']}: {k} not set")
        elif v[:1] in "\"'":
            probs.append(f"{spec['file']}: {k} is quoted (values are taken verbatim)")
    for k in vals:
        if k not in spec["ask"] + spec.get("generate", []) + spec["optional"]:
            probs.append(f"{spec['file']}: unexpected name {k}")
    if not probs:
        probs += validate(svc, vals)
    return probs


def validate(svc: str, vals: dict[str, str]) -> list[str]:
    probs = []
    for k in ("WINLINK_CALLSIGN", "APRSIS_CALLSIGN"):
        if k in vals and not CALLSIGN_RE.match(vals[k]):
            probs.append(f"{k}: not a callsign (base call only, no SSID)")
    if svc == "aprs-igate" and not probs:
        if not vals["APRSIS_PASSCODE"].isdigit() or int(vals["APRSIS_PASSCODE"]) != aprs_passcode(vals["APRSIS_CALLSIGN"]):
            probs.append("APRSIS_PASSCODE: does not match the callsign")
    if vals.get("WINLINK_LOCATOR") and not LOCATOR_RE.match(vals["WINLINK_LOCATOR"]):
        probs.append("WINLINK_LOCATOR: 4-character Maidenhead only (e.g. two letters, two digits)")
    return probs


def cmd_check() -> int:
    rc = 0
    for svc in SERVICES:
        probs = file_problems(svc)
        print(f"{svc}: {'ok' if not probs else 'PROBLEM'}")
        for pr in probs:
            print(f"   {pr}")
        rc |= bool(probs)
    return rc


def write_in_place(p: Path, vals: dict[str, str]) -> None:
    lines, seen = [], set()
    for line in p.read_text().splitlines():
        k = line.split("=", 1)[0].strip() if "=" in line and not line.lstrip().startswith("#") else None
        if k in vals:
            lines.append(f"{k}={vals[k]}")
            seen.add(k)
        else:
            lines.append(line)
    lines += [f"{k}={v}" for k, v in vals.items() if k not in seen]
    with open(p, "r+") as f:
        f.seek(0)
        f.write("\n".join(lines) + "\n")
        f.truncate()


def cmd_set(svc: str) -> int:
    spec = SERVICES[svc]
    p = SECRETS_DIR / spec["file"]
    pre = [x for x in file_problems(svc) if "missing" in x or "mode" in x or "owned" in x]
    if pre:
        print("\n".join(pre))
        return 2
    new = {}
    for k in spec["ask"]:
        v = getpass.getpass(f"{k}: ").strip()
        new[k] = v.upper() if k.endswith("CALLSIGN") else v
    for k in spec["optional"]:
        v = getpass.getpass(f"{k} (optional, Enter to skip): ").strip()
        if v:
            new[k] = v.upper()[:2] + v[2:4]
    for k in spec.get("generate", []):
        cur = parse(p).get(k, "")
        if not cur or cur == PLACEHOLDER:
            new[k] = secrets.token_hex(4)          # x11vnc uses the first 8 characters of a password
    probs = validate(svc, {**parse(p), **new})
    if probs:
        print("\n".join(probs) + "\nnothing written")
        return 1
    write_in_place(p, new)
    print(f"{spec['file']}: {len(new)} value(s) written (names: {', '.join(sorted(new))})")
    return 0


def _out(unit: str, name: str, text: str) -> None:
    d = RUNTIME / unit
    d.mkdir(parents=True, exist_ok=True)
    os.chmod(RUNTIME, 0o700)
    os.chmod(d, 0o700)
    f = d / name
    fd = os.open(f, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(text)


def cmd_render(unit: str) -> int:
    svc = UNITS[unit]
    probs = file_problems(svc)
    if probs:
        print("\n".join(probs), file=sys.stderr)
        return 1
    vals = parse(SECRETS_DIR / SERVICES[svc]["file"])
    if unit == "pat":
        cfg = json.loads((TEMPLATES / "pat-config.json").read_text())
        cfg["mycall"] = vals["WINLINK_CALLSIGN"]
        cfg["secure_login_password"] = vals["WINLINK_PASSWORD"]
        cfg["locator"] = vals.get("WINLINK_LOCATOR", "")
        _out(unit, "config.json", json.dumps(cfg, indent=2) + "\n")
    elif unit in ("aprs-igate", "direwolf"):
        tpl = (TEMPLATES / f"direwolf-{'igate' if unit == 'aprs-igate' else 'radio'}.conf").read_text()
        text = tpl.replace("CALLSIGN", vals["APRSIS_CALLSIGN"]).replace("PASSCODE", vals["APRSIS_PASSCODE"])
        _out(unit, "direwolf.conf", text)
    elif unit == "fldigi":
        _out(unit, "vncpasswd", vals["FLDIGI_VNC_PASSWORD"] + "\n")
    print(f"emcomm-ctl: rendered {unit}")
    return 0


def main(argv: list[str]) -> int:
    if argv[:1] == ["check"] and len(argv) == 1:
        return cmd_check()
    if len(argv) == 2 and argv[0] == "set" and argv[1] in SERVICES:
        return cmd_set(argv[1])
    if len(argv) == 2 and argv[0] == "render" and argv[1] in UNITS:
        return cmd_render(argv[1])
    print(__doc__.split("\n\n")[1], file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
