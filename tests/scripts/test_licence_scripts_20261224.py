"""2026-12-24 (operator): scripts/licence.py (install side) and scripts/licence-issue.py (developer side), phase 1.
The request carries the attestation and no secret, the check-in is signed and verifies, issue refuses without an
allowed licence-issue approval and refuses when the requester signed its own, and tampered check-ins are refused.
Throwaway Ed25519 keys in tmp_path only. Synthetic holders. No network, no email."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from common import board_sign as bs
from common import db
from common import governance as gov
from common import licence as L
from common import licence_usage as U

ROOT = Path(__file__).resolve().parents[2]


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


lic_cli = _load("licence_cli", "scripts/licence.py")
iss = _load("licence_issue", "scripts/licence-issue.py")

USE = "Internal test use of the dispatch panel for a synthetic example company."


class FakeApprovals:
    def __init__(self):
        self.rows = {}

    def create(self, pattern, command, reasoning, requester):
        rid = f"req-{len(self.rows) + 1}"
        self.rows[rid] = {"id": rid, "kind": "licence-issue", "status": "pending", "command_pattern": pattern,
                          "command_sha256": hashlib.sha256(command.encode()).hexdigest(), "requester": requester,
                          "resolved_by": None, "reasoning": reasoning}
        return rid

    def allow(self, rid, signer="op"):
        self.rows[rid].update(status="allowed", resolved_by=signer)

    def view(self, rid):
        return self.rows.get(rid)


@pytest.fixture
def env(tmp_path, monkeypatch):
    dev_key = tmp_path / "dev" / "dev-test.pem"
    raw = L.generate_keypair(dev_key)
    keys = tmp_path / "trusted.txt"
    keys.write_text(f"test {L.b64u(raw)}\n")
    monkeypatch.setenv("LICENCE_TRUSTED_KEYS_FILE", str(keys))
    sd = tmp_path / "state"
    monkeypatch.setenv("LICENCE_STATE_DIR", str(sd))
    monkeypatch.delenv("LICENCE_CONTACT", raising=False)
    return {"dev_key": dev_key, "sd": sd, "ledger": tmp_path / "ledger", "appr": FakeApprovals(), "tmp": tmp_path}


def request(env, cls="commercial", caps="watchlists,api", capsys=None):
    args = ["request", "--holder", "Example Holder", "--class", cls, "--use", USE]
    if caps and cls in L.NAMED_CLASSES:
        args += ["--capabilities", caps]
    assert lic_cli.main(args) == 0
    return next((env["sd"] / "requests").glob("req-*.json"))


def issue(env, req, kind="licence", term=None, checkin=None, signer="op", requester=None, out=None):
    common = ["--request", str(req), "--kind", kind] + (["--term", term] if term else []) + \
             (["--checkin", str(checkin)] if checkin else [])
    ask = ["--ledger", str(env["ledger"]), "ask", *common] + (["--requester", requester] if requester else [])
    assert iss.main(ask, env["appr"]) == 0
    rid = list(env["appr"].rows)[-1]
    if signer:
        env["appr"].allow(rid, signer)
    out = out or env["tmp"] / f"out-{rid}.token"
    rc = iss.main(["--ledger", str(env["ledger"]), "issue", *common, "--approval", rid,
                   "--signing-key", str(env["dev_key"]), "--out", str(out)], env["appr"])
    return rc, out, rid


def test_request_file_has_the_attestation_and_no_secret(env, capsys):
    req = request(env)
    out = capsys.readouterr().out
    assert L.DEFAULT_CONTACT in out and L.contact() == L.DEFAULT_CONTACT and "Nothing was sent" in out
    text = req.read_text()
    doc = json.loads(text)
    body = L.verify_document(doc, "licence-request")
    assert body["attestation"] == L.ATTESTATION and L.ATTESTATION in out
    assert "I will not use the software to locate, follow or monitor a person" in body["attestation"]
    assert body["capabilities"] == ["api", "watchlists"] and body["class"] == "commercial"
    assert "PRIVATE" not in text and "BEGIN" not in text
    assert L.b64u((env["sd"] / "install-key.pem").read_bytes()) not in text
    assert (env["sd"] / "install-key.pem").stat().st_mode & 0o077 == 0
    # a changed attestation is refused by the developer side
    doc["body"]["attestation"] = "I request a key."
    req.write_text(json.dumps(doc))
    with pytest.raises(L.LicenceError):
        iss.load_request(req)


def test_contact_setting(env, monkeypatch, capsys):
    monkeypatch.setenv("LICENCE_CONTACT", "swimuser@example.com")
    request(env, cls="personal")
    assert "swimuser@example.com" in capsys.readouterr().out


def test_full_commercial_flow_and_signed_checkin(env, capsys):
    req = request(env)
    rc, tok, _ = issue(env, req)
    assert rc == 0
    assert lic_cli.main(["import", str(tok)]) == 0
    now = datetime.now(timezone.utc)
    v = L.evaluate("watchlists", now)
    assert v.state == "provisional" and v.allowed and not v.enforced
    assert L.evaluate("positions", now).state == "capability_off"
    U.UsageLog(env["sd"]).record("watch_add_flight", now - timedelta(days=2))
    U.UsageLog(env["sd"]).record("admin_action", now - timedelta(days=1))
    assert lic_cli.main(["checkin"]) == 0
    chk = next((env["sd"] / "checkins").glob("checkin-*.json"))
    body, _sha = iss.load_checkin(chk, iss.load_request(req)[0])
    assert body["count"] == 2 and body["base"]["count"] == 0 and len(body["since"]) == 2
    assert body["open_day"]["counts"] == {} and body["log_verifies"] is True
    assert set(body["last_use"]) <= set(L.CAPABILITIES)
    # a forged check-in does not verify
    doc = json.loads(chk.read_text()); doc["body"]["count"] = 99
    bad = env["tmp"] / "bad.json"; bad.write_text(json.dumps(doc))
    with pytest.raises(L.LicenceError, match="signature"):
        iss.load_checkin(bad, iss.load_request(req)[0])
    # the refresh and the full (annual) key both need the check-in and pass its chain checks
    rc, rtok, _ = issue(env, req, kind="refresh", checkin=chk)
    assert rc == 0 and lic_cli.main(["import", str(rtok)]) == 0
    rc, atok, _ = issue(env, req, kind="licence", term="annual", checkin=chk)
    assert rc == 0 and lic_cli.main(["import", str(atok)]) == 0
    assert L.evaluate("api", datetime.now(timezone.utc)).state == "active"
    assert lic_cli.main(["status"]) == 0 and "report only" in capsys.readouterr().out
    assert lic_cli.main(["export-log"]) == 0


def test_issue_refuses_without_an_allowed_approval(env, capsys):
    req = request(env, cls="personal")
    rc, out, rid = issue(env, req, signer=None)
    assert rc == 3 and not out.exists() and "not allowed" in capsys.readouterr().err
    env["appr"].rows[rid]["kind"] = "sudo"; env["appr"].allow(rid)
    rc, out, _ = 0, env["tmp"] / "x.token", None
    assert iss.main(["--ledger", str(env["ledger"]), "issue", "--request", str(req), "--kind", "licence",
                     "--approval", rid, "--signing-key", str(env["dev_key"]), "--out", str(out)], env["appr"]) == 3
    assert iss.main(["--ledger", str(env["ledger"]), "issue", "--request", str(req), "--kind", "licence",
                     "--approval", "req-404", "--signing-key", str(env["dev_key"]), "--out", str(out)],
                    env["appr"]) == 3
    assert not out.exists()


def test_issue_refuses_when_the_requester_approved_its_own(env, capsys):
    req = request(env, cls="personal")
    rc, out, _ = issue(env, req, requester="op", signer="op")
    assert rc == 3 and not out.exists() and "two-party lock" in capsys.readouterr().err


def test_issue_refuses_a_changed_request_and_a_reused_approval(env, capsys):
    req = request(env, cls="personal")
    rc, out, rid = issue(env, req)
    assert rc == 0
    again = env["tmp"] / "again.token"
    assert iss.main(["--ledger", str(env["ledger"]), "issue", "--request", str(req), "--kind", "licence",
                     "--approval", rid, "--signing-key", str(env["dev_key"]), "--out", str(again)], env["appr"]) == 3
    assert "used before" in capsys.readouterr().err
    rc, out2, rid2 = issue(env, req, signer=None)
    env["appr"].allow(rid2)
    # a term that the approval does not name is refused
    assert iss.main(["--ledger", str(env["ledger"]), "issue", "--request", str(req), "--kind", "licence",
                     "--term", "annual", "--approval", rid2, "--signing-key", str(env["dev_key"]),
                     "--out", str(env["tmp"] / "t.token")], env["appr"]) == 3


def test_tampered_checkin_is_refused(env, capsys):
    req = request(env)
    rc, tok, _ = issue(env, req)
    lic_cli.main(["import", str(tok)])
    now = datetime.now(timezone.utc)
    log = U.UsageLog(env["sd"])
    log.record("watch_add_flight", now - timedelta(days=3)); log.record("admin_action", now - timedelta(days=2))
    lic_cli.main(["checkin"])
    chk1 = sorted((env["sd"] / "checkins").glob("*.json"))[-1]
    rc, rtok, _ = issue(env, req, kind="refresh", checkin=chk1)
    assert rc == 0 and lic_cli.main(["import", str(rtok)]) == 0
    # rewrite history: drop the log and rebuild it with fewer counts, then check in again
    (env["sd"] / "usage.jsonl").unlink()
    (env["sd"] / "refresh.token").unlink()
    log.record("admin_action", now - timedelta(days=1)); log.close_days(now)
    import time; time.sleep(1)
    lic_cli.main(["checkin"])
    chk2 = sorted((env["sd"] / "checkins").glob("*.json"))[-1]
    assert chk2 != chk1
    capsys.readouterr()
    assert iss.main(["--ledger", str(env["ledger"]), "ask", "--request", str(req), "--kind", "refresh",
                     "--checkin", str(chk2)], env["appr"]) == 3
    err = capsys.readouterr().err
    assert "revocation review" in err and ("break" in err or "rewind" in err or "count_drop" in err)


def test_personal_import_wrong_machine_is_refused(env, tmp_path, capsys, monkeypatch):
    req = request(env, cls="personal")
    rc, tok, _ = issue(env, req)
    other = tmp_path / "other-state"
    monkeypatch.setenv("LICENCE_STATE_DIR", str(other))
    assert lic_cli.main(["request", "--holder", "Example Holder", "--class", "personal", "--use", USE]) == 0
    assert lic_cli.main(["import", str(tok)]) == 3
    assert "different machine" in capsys.readouterr().err


# -- governance: the licence-issue kind and the two-party lock ---------------------------------------------------

def _key(tmp_path, name):
    k = tmp_path / name
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", f"{name}@x", "-f", str(k)], check=True)
    return str(k), (tmp_path / f"{name}.pub").read_text().strip()


@pytest.fixture
def g(tmp_path):
    db.init_db()
    gov._ensure_approvals()
    with db.conn() as c:
        c.execute("DELETE FROM approval_requests"); c.execute("DELETE FROM approval_signers")
    priv, pub = _key(tmp_path, "appr")
    db.board_signer_upsert("op", _key(tmp_path, "op")[1], "op@x", role="admin", kind="human")
    gov.approval_signer_upsert("op", pub)
    return {"priv": priv}


def _sign(g, rid, action, signer="op"):
    with db.conn() as c:
        row = dict(c.execute("SELECT * FROM approval_requests WHERE id = ?", (rid,)).fetchone())
    sig = bs.sign_with_ssh_keygen(g["priv"], gov.approval_canonical(row, action), gov.NAMESPACE_APPROVAL)
    return gov.resolve_signed(rid, action, signer, sig)


def test_licence_issue_kind_is_registered_and_bounded():
    assert "licence-issue" in gov.APPROVAL_KINDS and "licence-issue" not in gov.NO_EXPIRY_KINDS
    assert gov.approval_ttl("licence-issue") == 3600
    assert gov.MAX_TTL_S["licence-issue"] <= gov.MAX_BOUNDED_TTL_S


def test_real_governance_allow_then_issue_and_requester_cannot_sign(g, env):
    req = request(env, cls="personal")
    real = iss.Approvals()
    assert iss.main(["--ledger", str(env["ledger"]), "ask", "--request", str(req), "--kind", "licence"], real) == 0
    rid = gov.approvals_pending()[0]["id"]
    assert gov.approval_view(rid)["requester"].startswith("licence-request:")
    assert _sign(g, rid, "allow")["status"] == "allowed"
    out = env["tmp"] / "real.token"
    assert iss.main(["--ledger", str(env["ledger"]), "issue", "--request", str(req), "--kind", "licence",
                     "--approval", rid, "--signing-key", str(env["dev_key"]), "--out", str(out)], real) == 0
    assert L.decode_token(out.read_text())["class"] == "personal"
    # the operator as requester can never approve their own licence issue
    assert iss.main(["--ledger", str(env["ledger"]), "ask", "--request", str(req), "--kind", "licence",
                     "--requester", "op"], real) == 0
    rid2 = gov.approvals_pending()[0]["id"]
    with pytest.raises(gov.GovernanceError) as e:
        _sign(g, rid2, "allow")
    assert e.value.status == 403 and "own request" in e.value.detail
