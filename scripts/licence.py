#!/usr/bin/env python3
"""scripts/licence.py -- the install side of the CTDI Dispatch licence key (phase 1, report only, 2026-12-24).

Run it through scripts/licence.sh. Design: docs/LICENCE_KEYS.md.

    licence.sh request --holder NAME --class personal|research|commercial|api --use "STATEMENT"
                       [--capabilities a,b]     write a request file; print the contact address
    licence.sh import FILE                      verify and store a licence key, a refresh token or a revocation list
    licence.sh checkin                          write a signed check-in file
    licence.sh export-log                       write a signed export of the usage log (counts only)
    licence.sh status                           the verdict for each capability, and the log head

This script sends NOTHING. The holder sends each file by email to the contact address. The state dir is
LICENCE_STATE_DIR, else <DISPATCH_STATE_DIR>/licence. The install key pair is made locally on the first request.
It never prints the private key.
"""
from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from common import licence as L            # noqa: E402
from common import licence_usage as U      # noqa: E402

KEY_NAME = "install-key.pem"


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def _write_new(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    with os.fdopen(fd, "w") as f:
        f.write(text)


def ensure_install(sd: Path) -> dict:
    """The install key pair and install.json. Made once, on the first request."""
    inst = L.load_install(sd)
    key = sd / KEY_NAME
    if inst and key.exists():
        if L.fingerprint_of(L.public_raw_of(key)) != inst["fingerprint"]:
            raise L.LicenceError("install.json does not match the install key")
        return inst
    if key.exists() or (sd / "install.json").exists():
        raise L.LicenceError("the install key or install.json is damaged; stop and ask the developer")
    sd.mkdir(parents=True, exist_ok=True)
    os.chmod(sd, 0o750)
    raw = L.generate_keypair(key)
    inst = {"v": 1, "fingerprint": L.fingerprint_of(raw), "public_key": L.b64u(raw), "created": L.iso(_now())}
    _write_new(sd / "install.json", json.dumps(inst, sort_keys=True, indent=1) + "\n")
    return inst


def cmd_request(a, sd: Path) -> int:
    inst = ensure_install(sd)
    cls = a.licence_class
    caps = sorted(set(c.strip() for c in (a.capabilities or "").split(",") if c.strip())) if cls in L.NAMED_CLASSES \
        else [L.ALL]
    body = {"v": 1, "typ": "licence-request", "request_id": "req-" + secrets.token_hex(8), "created": L.iso(_now()),
            "holder": a.holder.strip(), "class": cls, "use_statement": a.use.strip(), "capabilities": caps,
            "fingerprint": inst["fingerprint"], "install_public_key": inst["public_key"],
            "attestation": L.ATTESTATION, "contact": L.contact()}
    L.validate_request(body)
    doc = L.sign_document(body, sd / KEY_NAME)
    out = sd / "requests" / f"{body['request_id']}.json"
    _write_new(out, json.dumps(doc, sort_keys=True, indent=1) + "\n")
    print(f"request file: {out}")
    print(f"class: {cls}; capabilities: {', '.join(caps)}; machine fingerprint: {inst['fingerprint']}")
    print("The request carries this attestation:")
    print(f"  {L.ATTESTATION}")
    print(f"Send the request file by email to {L.contact()}. Nothing was sent.")
    return 0


def cmd_import(a, sd: Path) -> int:
    inst = L.load_install(sd)
    if not inst:
        raise L.LicenceError("no install key here: run licence.sh request first")
    token = Path(a.file).read_text().strip()
    p = L.decode_token(token)
    if p["typ"] == "licence":
        if p["fingerprint"] != inst["fingerprint"]:
            raise L.LicenceError("the key names a different machine fingerprint")
        (sd / "licence.token").write_text(token + "\n")
        print(f"imported licence {p['licence_id']}: {p['class']}, {p['term']}, not after {p['not_after'] or 'never'}")
    elif p["typ"] == "refresh":
        cur = L.load(sd)
        if not cur.licence or cur.licence["licence_id"] != p["licence_id"] or p["fingerprint"] != inst["fingerprint"]:
            raise L.LicenceError("the refresh token is for a different licence or machine")
        if cur.refresh and L.parse_iso(cur.refresh["issued"]) >= L.parse_iso(p["issued"]):
            raise L.LicenceError("the refresh token is not newer than the one stored")
        (sd / "refresh.token").write_text(token + "\n")
        print(f"imported refresh token for {p['licence_id']}: check-in accepted at head count {p['checkin_count']}")
    else:
        rdir = sd / "revocations"
        rdir.mkdir(parents=True, exist_ok=True)
        (rdir / f"{L.token_sha256(token)[:16]}.token").write_text(token + "\n")
        print(f"imported a revocation list issued {p['issued']}")
    return 0


def _base(sd: Path, log: U.UsageLog) -> dict:
    """The last accepted head, from the stored refresh token, else the start of the log."""
    st = L.load(sd)
    ents = log.entries()
    if st.refresh and 0 < st.refresh["checkin_count"] <= len(ents):
        n = st.refresh["checkin_count"]
        return {"head": st.refresh["checkin_head"], "count": n, "totals": U.totals_of(ents[:n])}
    return {"head": U.GENESIS, "count": 0, "totals": {}}


def cmd_checkin(a, sd: Path) -> int:
    st = L.load(sd)
    if not st.licence:
        raise L.LicenceError(st.problem or "no licence key is stored here")
    log = U.UsageLog(sd)
    now = _now()
    log.close_days(now)
    ok, why = log.verify()
    if not ok:
        print(f"!! the usage log does not verify ({why}); the check-in says so", file=sys.stderr)
    head, base, ents = log.head(), _base(sd, log), log.entries()
    body = {"v": 1, "typ": "checkin", "licence_id": st.licence["licence_id"], "fingerprint": st.fingerprint,
            "created": L.iso(now), "head": head["head"], "count": head["count"], "totals": head["totals"],
            "base": {"head": base["head"], "count": base["count"]}, "since": ents[base["count"]:],
            "open_day": log.open_day(), "last_use": L.load_last_use(sd), "log_verifies": ok}
    doc = L.sign_document(body, sd / KEY_NAME)
    out = sd / "checkins" / f"checkin-{now.strftime('%Y%m%dT%H%M%SZ')}.json"
    _write_new(out, json.dumps(doc, sort_keys=True, indent=1) + "\n")
    print(f"check-in file: {out} (head count {head['count']}, {len(body['since'])} entries since the last accepted one)")
    print(f"Send it by email to {L.contact()}. Nothing was sent.")
    return 0


def cmd_export(a, sd: Path) -> int:
    inst = L.load_install(sd)
    if not inst:
        raise L.LicenceError("no install key here: run licence.sh request first")
    log = U.UsageLog(sd)
    now = _now()
    log.close_days(now)
    ok, why = log.verify()
    head = log.head()
    body = {"v": 1, "typ": "usage-export", "fingerprint": inst["fingerprint"], "created": L.iso(now),
            "head": head["head"], "count": head["count"], "totals": head["totals"], "entries": log.entries(),
            "log_verifies": ok}
    doc = L.sign_document(body, sd / KEY_NAME)
    out = Path(a.out) if a.out else sd / "exports" / f"usage-{now.strftime('%Y%m%dT%H%M%SZ')}.json"
    _write_new(out, json.dumps(doc, sort_keys=True, indent=1) + "\n")
    print(f"usage log export: {out} ({head['count']} entries, counts by type and capability only"
          f"{'' if ok else '; the chain does NOT verify: ' + why})")
    return 0


def cmd_status(a, sd: Path) -> int:
    st = L.load(sd)
    now = _now()
    print(f"state dir: {sd}")
    print(f"machine fingerprint: {st.fingerprint or 'none (no install key yet)'}")
    if st.licence:
        lic = st.licence
        print(f"licence: {lic['licence_id']} {lic['class']} {lic['term']}, not after {lic['not_after'] or 'never'}, "
              f"last accepted check-in {L.iso(st.last_checkin) if st.last_checkin else '-'}")
    elif st.problem:
        print(f"licence: {st.problem}")
    else:
        print("licence: none (unlicensed, report only)")
    for cap in L.CAPABILITIES:
        v = L.evaluate(cap, now, sd)
        print(f"  {cap:13s} {v.state:14s} {'would allow' if v.allowed else 'would refuse'}  ({v.reason})")
    log = U.UsageLog(sd)
    ok, why = log.verify()
    h = log.head()
    print(f"usage log: {h['count']} entries, head {h['head'][:16]}, chain {'verifies' if ok else 'BROKEN: ' + why}")
    print("phase 1: report only. Nothing is blocked. Privacy guards are never behind the key.")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="licence.sh", description="CTDI Dispatch licence key, install side (phase 1)")
    ap.add_argument("--state-dir", help="default: LICENCE_STATE_DIR, else <DISPATCH_STATE_DIR>/licence")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("request")
    r.add_argument("--holder", required=True)
    r.add_argument("--class", dest="licence_class", required=True, choices=L.CLASSES)
    r.add_argument("--use", required=True, help="the use statement, one paragraph")
    r.add_argument("--capabilities", help="commercial and api: a comma list from: " + ", ".join(L.CAPABILITIES))
    i = sub.add_parser("import")
    i.add_argument("file")
    sub.add_parser("checkin")
    e = sub.add_parser("export-log")
    e.add_argument("--out")
    sub.add_parser("status")
    a = ap.parse_args(argv)
    sd = Path(a.state_dir) if a.state_dir else L.state_dir()
    fn = {"request": cmd_request, "import": cmd_import, "checkin": cmd_checkin, "export-log": cmd_export,
          "status": cmd_status}[a.cmd]
    try:
        return fn(a, sd)
    except (L.LicenceError, OSError) as e:
        print(f"!! {e}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main())
