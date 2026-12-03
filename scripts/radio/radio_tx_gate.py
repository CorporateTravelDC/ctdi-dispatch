#!/usr/bin/env python3
"""scripts/radio/radio_tx_gate.py -- the signed gate on amateur transmit (2026-11-27, operator).

A radio unit may key its transmitter only inside an attended session the operator has SIGNED: an
approval_requests row of kind `radio-tx`, pattern `radio-tx-<unit>`, resolved `allowed` with a human SSH
signature (scripts/approve.sh). The request names the call sign, the unit, the band and mode and the session
length (at most MAX_MINUTES). The call sign is checked against the FCC ULS data (common/radio_license.py) three
times, each failing closed:

  1. here, before a request is even created;
  2. in governance.resolve_signed, before an ALLOW is accepted;
  3. here again (`check`), when the unit starts, together with the session window.

An agent can create a request (an agent account is a requester like any other) and can never sign one: the
signature needs the operator's passphrase-protected approval key (the same rule as every approval kind).

  radio_tx_gate.py request --callsign CALL --unit UNIT --band 2m --mode packet --minutes 60
  radio_tx_gate.py check   --unit UNIT [--callsign CALL]    exit 0 + "ok ..." | exit 1 + the reason
  radio_tx_gate.py status  --unit UNIT

The radio units call `check` from ExecStartPre (docs/deployment-profiles/compositions/EMCOMM-RADIO-CONTAINERS.md,
"Safety"): no valid session, no start, so PTT can never be keyed outside one. `--callsign` (or RADIO_CALLSIGN from
the unit's own secrets file) must also equal the call sign in the signed request. Run it through
scripts/with-dispatch-env.sh with PYTHONPATH=src, like scripts/backup/sync_gate.py.
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import sys
import time

MAX_MINUTES = 240
UNITS = ("direwolf", "pat", "ardopcf", "rigctld", "fldigi")   # the EMCOMM units that can key a radio
_BAND_RE = re.compile(r"^[0-9]{1,4}(\.[0-9]{1,3})?(m|cm|mm)$")
_MODE_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,23}$")


class GateError(Exception):
    pass


def _pattern(unit: str) -> str:
    if unit not in UNITS:
        raise GateError(f"unit must be one of {', '.join(UNITS)}")
    return f"radio-tx-{unit}"


def spec(callsign: str, unit: str, band: str, mode: str, minutes: int) -> str:
    """The exact command text that is signed: canonical JSON, so the approver signs every field."""
    from common import radio_license
    call = radio_license.normalize_call(callsign)
    _pattern(unit)
    if not _BAND_RE.fullmatch(band or ""):
        raise GateError("band like 2m, 70cm or 40m")
    if not _MODE_RE.fullmatch(mode or ""):
        raise GateError("mode like packet, ardop, psk31, olivia")
    if not (1 <= int(minutes) <= MAX_MINUTES):
        raise GateError(f"minutes must be 1..{MAX_MINUTES}")
    return json.dumps({"callsign": call, "unit": unit, "band": band, "mode": mode, "minutes": int(minutes)},
                      sort_keys=True, separators=(",", ":"))


def request(callsign: str, unit: str, band: str, mode: str, minutes: int, requester: str | None = None) -> dict:
    from common import governance, radio_license
    cmd = spec(callsign, unit, band, mode, minutes)
    ok, why = radio_license.validate(callsign)
    if not ok:
        raise GateError(f"not requested: {why}")
    s = json.loads(cmd)
    r = governance.create_approval(
        _pattern(unit), cmd, kind="radio-tx", requester=requester or f"operator:{getpass.getuser()}",
        reasoning=(f"attended transmit: {s['callsign']} on {s['band']} {s['mode']} via {unit} for {s['minutes']} min; "
                   f"identify per 47 CFR 97.119; no encryption (97.113(a)(4)); control operator present"),
        ttl_seconds=governance.approval_ttl("radio-tx"))
    return {"id": r["id"], "spec": s}


def check(unit: str, callsign: str | None = None, now: float | None = None) -> tuple[bool, str]:
    """(True, "ok <id> until <ts>") only inside the newest signed, allowed session for `unit`, with the call sign
    still valid in the FCC ULS data. Never raises."""
    now = time.time() if now is None else now
    try:
        from common import db, governance, radio_license
        pattern = _pattern(unit)
        governance._ensure_approvals()
        with db.conn() as c:
            r = c.execute("SELECT id, command, resolved_at, resolved_by FROM approval_requests WHERE kind = 'radio-tx'"
                          " AND command_pattern = ? AND status = 'allowed' AND resolved_by IS NOT NULL"
                          " AND resolution_sig IS NOT NULL AND resolved_at >= ? ORDER BY resolved_at DESC LIMIT 1",
                          (pattern, now - MAX_MINUTES * 60)).fetchone()
        if not r:
            return False, f"no signed radio-tx session for {unit}"
        r = dict(r)
        s = json.loads(r["command"])
        if s.get("unit") != unit:
            return False, "signed session names a different unit"
        until = float(r["resolved_at"]) + int(s["minutes"]) * 60
        if now >= until:
            return False, f"the signed session for {unit} ended"
        want = callsign or os.environ.get("RADIO_CALLSIGN") or ""
        if want and radio_license.normalize_call(want) != s["callsign"]:
            return False, "the unit's call sign does not match the signed session"
        ok, why = radio_license.validate(s["callsign"], now=now)
        if not ok:
            return False, why
        return True, f"ok {r['id']} until {int(until)} ({why})"
    except Exception as e:  # noqa: BLE001 -- any error is a refusal
        return False, f"check failed: {type(e).__name__}"


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    q = sub.add_parser("request")
    q.add_argument("--callsign", required=True); q.add_argument("--unit", required=True, choices=UNITS)
    q.add_argument("--band", required=True); q.add_argument("--mode", required=True)
    q.add_argument("--minutes", type=int, default=60)
    for name in ("check", "status"):
        c = sub.add_parser(name); c.add_argument("--unit", required=True, choices=UNITS); c.add_argument("--callsign")
    a = ap.parse_args(argv)
    if a.cmd == "request":
        try:
            r = request(a.callsign, a.unit, a.band, a.mode, a.minutes)
        except Exception as e:  # noqa: BLE001
            print(f"radio-tx: {e}", file=sys.stderr)
            return 1
        print(f"requested {r['id']}; sign with: scripts/approve.sh allow {r['id']}")
        return 0
    ok, why = check(a.unit, a.callsign)
    print(why)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
