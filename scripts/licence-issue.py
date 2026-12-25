#!/usr/bin/env python3
"""scripts/licence-issue.py -- the developer side of the CTDI Dispatch licence key (operator-run, offline, 2026-12-24).

    licence-issue.py ask   --request REQ.json [--checkin CHK.json] --kind licence|refresh [--term T]
                           [--requester ACCOUNT]
        Check the request (and the check-in), then raise one signed `licence-issue` approval request for exactly
        that issue. It prints the approval id. A human signs it with scripts/approve.sh.

    licence-issue.py issue --request REQ.json [--checkin CHK.json] --kind licence|refresh [--term T]
                           --approval ID --signing-key PATH --out FILE [--seats N]
        Refuse unless that approval is ALLOWED, is of kind licence-issue, binds this exact issue (command sha256),
        was signed by someone other than its requester, and was not used before. Then write the signed key or
        refresh token to FILE. The holder gets it by email.

The signing key is the developer's offline Ed25519 key (PKCS8 PEM). The operator gives its path on the command line.
This script never makes, copies or prints a signing key. It sends nothing.

Check-in checks (design v0.2): the install signature, the licence id and the fingerprint, and the chain against the
last accepted head in the ledger (--ledger, default ~/.local/state/ctdc/licence-issue). A break, a rewind or a count
drop refuses the issue and is reported as grounds for a revocation review. Exit codes: 0 done, 2 usage, 3 refused.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from common import licence as L            # noqa: E402
from common import licence_usage as U      # noqa: E402

KIND = "licence-issue"
DEFAULT_REQUESTER_PREFIX = "licence-request:"
_ACCT_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")
LEDGER = Path(os.environ.get("LICENCE_ISSUE_LEDGER", str(Path.home() / ".local/state/ctdc/licence-issue")))


class Refused(Exception):
    pass


class Approvals:
    """The governance calls this script needs. Tests replace it."""

    def create(self, pattern: str, command: str, reasoning: str, requester: str) -> str:
        from common import governance
        r = governance.create_approval(pattern, command, kind=KIND, requester=requester, reasoning=reasoning,
                                       ttl_seconds=governance.approval_ttl(KIND))
        return r["id"]

    def view(self, request_id: str) -> dict | None:
        from common import governance
        return governance.approval_view(request_id)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def load_request(path: Path) -> tuple[dict, str]:
    doc = json.loads(Path(path).read_text())
    body = L.verify_document(doc, "licence-request")
    L.validate_request(body)
    return body, _sha(L.canonical(doc))


def load_checkin(path: Path, req: dict) -> tuple[dict, str]:
    doc = json.loads(Path(path).read_text())
    body = L.verify_document(doc, "checkin", L.unb64u(req["install_public_key"]))
    if body["fingerprint"] != req["fingerprint"]:
        raise Refused("the check-in comes from a different machine than the request")
    return body, _sha(L.canonical(doc))


def licence_id_for(req: dict) -> str:
    return "lic-" + _sha(f"{req['request_id']}|{req['fingerprint']}".encode())[:16]


def term_for(req: dict, kind: str, term: str | None, checkin: dict | None) -> str:
    cls = req["class"]
    if kind == "refresh":
        if cls not in L.NAMED_CLASSES:
            raise Refused("only a commercial or api licence takes refresh tokens")
        if checkin is None:
            raise Refused("a refresh token needs a verified check-in")
        return "-"
    want = {"personal": "perpetual", "research": "annual"}.get(cls, term or "provisional")
    if term and term != want:
        raise Refused(f"a {cls} key has the term {want}")
    if cls in L.NAMED_CLASSES and want == "annual" and checkin is None:
        raise Refused("a full (annual) commercial key needs a verified check-in after the provisional term")
    if cls in L.NAMED_CLASSES and want not in ("provisional", "annual"):
        raise Refused("a commercial or api key is provisional or annual")
    return want


def approval_command(req: dict, req_sha: str, chk_sha: str | None, kind: str, term: str) -> str:
    """The exact text the approval binds. issue rebuilds it and compares the sha256."""
    return "\n".join([
        "licence-issue v1",
        f"kind: {kind}",
        f"request-id: {req['request_id']}",
        f"request-sha256: {req_sha}",
        f"checkin-sha256: {chk_sha or '-'}",
        f"licence-id: {licence_id_for(req)}",
        f"holder: {req['holder']}",
        f"class: {req['class']}",
        f"term: {term}",
        f"capabilities: {','.join(req['capabilities'])}",
        f"fingerprint: {req['fingerprint']}",
    ])


def pattern_for(req: dict) -> str:
    return f"licence-issue-{req['request_id']}"


# -- the ledger of accepted check-ins (developer side) ---------------------------------------------------------

def ledger_load(ledger: Path, lid: str) -> dict:
    try:
        d = json.loads((ledger / f"{lid}.json").read_text())
    except (OSError, ValueError):
        d = {}
    d.setdefault("accepted", [])
    d.setdefault("used_approvals", [])
    return d


def ledger_save(ledger: Path, lid: str, d: dict) -> None:
    ledger.mkdir(parents=True, exist_ok=True)
    tmp = ledger / f"{lid}.json.tmp"
    tmp.write_text(json.dumps(d, sort_keys=True, indent=1))
    tmp.replace(ledger / f"{lid}.json")


def checkin_findings(chk: dict, accepted: list[dict], lid: str) -> list[str]:
    """Tamper and continuity findings for a check-in against the accepted heads (pure)."""
    found = []
    if chk["licence_id"] != lid:
        found.append("wrong_licence")
    if not chk.get("log_verifies", False):
        found.append("break")
    genesis = {"head": U.GENESIS, "count": 0, "totals": {}}
    last = accepted[-1] if accepted else genesis
    base_ref = chk.get("base") or {}
    base = next((h for h in [genesis, *accepted] if h["head"] == base_ref.get("head")
                 and h["count"] == base_ref.get("count")), None)
    new = {"head": chk["head"], "count": chk["count"], "totals": chk["totals"]}
    if base is None:
        found.append("break")     # the install's base is not a head we accepted
        found += U.compare_heads(last, new)
    else:
        found += U.compare_heads(last, new, chk.get("since") or [], since_base=base)
    return sorted(set(found))


# -- commands -------------------------------------------------------------------------------------------------

def _load_all(a):
    req, req_sha = load_request(Path(a.request))
    chk, chk_sha = (load_checkin(Path(a.checkin), req) if a.checkin else (None, None))
    term = term_for(req, a.kind, a.term, chk)
    return req, req_sha, chk, chk_sha, term


def cmd_ask(a, appr: Approvals, ledger: Path) -> int:
    req, req_sha, chk, chk_sha, term = _load_all(a)
    lid = licence_id_for(req)
    if chk is not None:
        found = checkin_findings(chk, ledger_load(ledger, lid)["accepted"], lid)
        if found:
            raise Refused(f"the check-in fails: {', '.join(found)} (grounds for a revocation review)")
    requester = a.requester or f"{DEFAULT_REQUESTER_PREFIX}{req['request_id']}"
    if not (requester.startswith(DEFAULT_REQUESTER_PREFIX) or _ACCT_RE.match(requester)):
        raise Refused("requester must be an account name or licence-request:<request id>")
    command = approval_command(req, req_sha, chk_sha, a.kind, term)
    reasoning = (f"Issue a CTDI Dispatch {a.kind} ({req['class']}, {term}) to {req['holder']} for machine "
                 f"{req['fingerprint']}. Use statement: {req['use_statement']}")
    rid = appr.create(pattern_for(req), command, reasoning, requester)
    print(f"approval request {rid} (kind {KIND}, requester {requester}). A human other than the requester signs it "
          "with scripts/approve.sh. Then run issue with --approval.")
    return 0


def check_approval(row: dict | None, req: dict, command: str, used: list[str]) -> None:
    if not row:
        raise Refused("no such approval")
    if (row.get("kind") or "sudo") != KIND:
        raise Refused(f"the approval is not of kind {KIND}")
    if row.get("status") != "allowed":
        raise Refused(f"the approval is {row.get('status')}, not allowed")
    if row.get("command_pattern") != pattern_for(req):
        raise Refused("the approval is for a different request")
    if row.get("command_sha256") != hashlib.sha256(command.encode()).hexdigest():
        raise Refused("the approval does not bind this exact issue (request, check-in, kind, term)")
    signer, requester = row.get("resolved_by"), row.get("requester")
    if not signer:
        raise Refused("the approval has no signer")
    if requester and signer == requester:
        raise Refused("two-party lock: the requester signed its own approval")
    if row.get("id") in used:
        raise Refused("the approval was used before")


def cmd_issue(a, appr: Approvals, ledger: Path) -> int:
    req, req_sha, chk, chk_sha, term = _load_all(a)
    lid = licence_id_for(req)
    led = ledger_load(ledger, lid)
    command = approval_command(req, req_sha, chk_sha, a.kind, term)
    check_approval(appr.view(a.approval), req, command, led["used_approvals"])
    if chk is not None:
        found = checkin_findings(chk, led["accepted"], lid)
        if found:
            raise Refused(f"the check-in fails: {', '.join(found)} (grounds for a revocation review)")
    now = datetime.now(timezone.utc).replace(microsecond=0)
    if a.kind == "refresh":
        payload = {"v": 1, "typ": "refresh", "licence_id": lid, "fingerprint": req["fingerprint"],
                   "issued": L.iso(now), "checkin_head": chk["head"], "checkin_count": chk["count"]}
    else:
        not_after = {"perpetual": None, "annual": L.add_calendar_year(now),
                     "provisional": now + timedelta(days=L.PROVISIONAL_DAYS)}[term]
        renew_by = None
        if req["class"] in L.NAMED_CLASSES:
            renew_by = min(not_after, now + timedelta(days=L.STALE_DAYS))
        payload = {"v": 1, "typ": "licence", "licence_id": lid, "holder": req["holder"], "class": req["class"],
                   "term": term, "capabilities": req["capabilities"], "fingerprint": req["fingerprint"],
                   "seats": a.seats, "issued": L.iso(now), "not_after": L.iso(not_after) if not_after else None,
                   "renew_by": L.iso(renew_by) if renew_by else None}
    token = L.encode_token(payload, Path(a.signing_key))
    out = Path(a.out)
    fd = os.open(str(out), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    with os.fdopen(fd, "w") as f:
        f.write(token + "\n")
    led["used_approvals"].append(a.approval)
    if chk is not None:
        led["accepted"].append({"head": chk["head"], "count": chk["count"], "totals": chk["totals"],
                                "at": L.iso(now)})
    ledger_save(ledger, lid, led)
    print(f"wrote {a.kind} {lid} ({req['class']}, {term}) to {out}. Send it to the holder by email.")
    return 0


def main(argv=None, appr: Approvals | None = None) -> int:
    ap = argparse.ArgumentParser(prog="licence-issue.py", description="CTDI Dispatch licence issue (developer side)")
    ap.add_argument("--ledger", help=f"accepted check-ins and used approvals (default {LEDGER})")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("ask", "issue"):
        p = sub.add_parser(name)
        p.add_argument("--request", required=True)
        p.add_argument("--checkin")
        p.add_argument("--kind", required=True, choices=("licence", "refresh"))
        p.add_argument("--term", choices=L.TERMS)
        if name == "ask":
            p.add_argument("--requester")
        else:
            p.add_argument("--approval", required=True)
            p.add_argument("--signing-key", required=True)
            p.add_argument("--out", required=True)
            p.add_argument("--seats", type=int, default=1)
    a = ap.parse_args(argv)
    appr = appr or Approvals()
    ledger = Path(a.ledger) if a.ledger else LEDGER
    try:
        return (cmd_ask if a.cmd == "ask" else cmd_issue)(a, appr, ledger)
    except (Refused, L.LicenceError, OSError, ValueError, KeyError) as e:
        print(f"!! refused: {e}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main())
