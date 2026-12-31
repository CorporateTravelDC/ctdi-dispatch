"""2026-12-31 (operator): "anything over 50 or anything more than 10 an hour must be signed by a GPG-signed approval,
either for myself or on the public version, from a human account for pihole or other similar permissions slice work".

A change over the slice caps waits (awaiting-approval) in the actor's open batch; a human seals the batch, signs its
exact text with GPG and approves it with SSH; only then does the applier get it, with the proof it checks again.
The GPG check is a stand-in here (status lines in gpg's format); fingerprints are all-one-letter runs built at run
time. Reserved example names (RFC 2606/6761) only."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent.parent / "src"))

from common import db, governance  # noqa: E402
from common import pihole_requests as phr  # noqa: E402
from common import slice_overcap as so  # noqa: E402

REPO = Path(__file__).resolve().parents[2]
HUMAN = "A" * 40
AGENTK = "B" * 40
OTHER = "C" * 40


def vsig(fpr):
    return f"[GNUPG:] GOODSIG {fpr[-16:]} x\n[GNUPG:] VALIDSIG {fpr} 2026-12-31 0 4 0 22 10 00 {fpr}\n"


@pytest.fixture
def env(monkeypatch, tmp_path):
    db.init_db_all()
    with db.conn() as c:
        phr._ddl(c)
        so._ddl(c)
        c.execute("DELETE FROM pihole_requests")
        c.execute("DELETE FROM slice_batches")
    pushes = []
    monkeypatch.setattr(so, "notify_new", lambda *a: pushes.append(a))
    key = tmp_path / "owner.asc"
    key.write_text("stand-in public key\n")
    keys = [("owner", HUMAN, key)]
    return {"pushes": pushes, "keys": keys, "tmp": tmp_path}


def deny(i, actor="ctdc-agent-x"):
    return phr.create(actor, phr.validate("deny.add", {"domain": f"n{i}.example.com"}))


def approve(aid, status="allowed"):
    with db.conn() as c:
        c.execute("UPDATE approval_requests SET status = ? WHERE id = ?", (status, aid))


def test_the_eleventh_change_in_an_hour_waits_in_one_batch_and_tells_the_operator_once(env):
    rows = [deny(i) for i in range(12)]
    assert [r["state"] for r in rows[:10]] == ["pending"] * 10
    assert rows[10]["state"] == rows[11]["state"] == "awaiting-approval"
    assert rows[10]["batch_id"] == rows[11]["batch_id"] and so.BATCH_RE.fullmatch(rows[10]["batch_id"])
    assert "hourly cap" in rows[10]["result"]
    assert len(env["pushes"]) == 1 and env["pushes"][0][2] == rows[10]["batch_id"]
    assert len(phr.pending(50)) == 10                     # the held ones never reach the applier


def test_the_fifty_first_change_of_the_day_waits(env, monkeypatch):
    monkeypatch.setitem(so.SLICE_CAPS, "pihole", {"day": 50, "hour": 1000})
    rows = [deny(i) for i in range(51)]
    assert rows[49]["state"] == "pending" and rows[50]["state"] == "awaiting-approval"
    assert "daily cap" in rows[50]["result"]


def test_checks_and_refused_changes_do_not_use_the_caps(env, monkeypatch):
    monkeypatch.setitem(so.SLICE_CAPS, "pihole", {"day": 50, "hour": 2})
    for _ in range(5):
        assert phr.create("ctdc-agent-x", phr.validate("check", {"domain": "x.example.com"}))["state"] == "pending"
    a, b = deny(1), deny(2)
    phr.record_result(a["id"], "refused", "test")
    assert deny(3)["state"] == "pending" and deny(4)["state"] == "awaiting-approval"
    assert b["state"] == "pending"


def test_a_signed_batch_releases_exactly_its_listed_changes_with_the_proof(env):
    rows = [deny(i) for i in range(12)]
    bid = rows[10]["batch_id"]
    b = so.seal(bid, so.lines_for(bid), "operator")
    assert b["state"] == "sealed" and so.seal(bid, so.lines_for(bid), "operator")["approval_id"] == b["approval_id"]
    assert rows[10]["id"] in b["command"] and rows[11]["id"] in b["command"] and "changes 2" in b["command"]
    appr = governance.approval_view(b["approval_id"])
    assert appr["kind"] == "slice-overcap" and appr["command"] == b["command"] and appr["requester"] == "ctdc-agent-x"
    late = deny(99)                                          # arrives after the seal: a NEW batch, not this one
    assert late["state"] == "awaiting-approval" and late["batch_id"] != bid
    with pytest.raises(so.OverCapError) as e:
        so.attach_gpg(bid, "sig", verify=lambda d, s, k: vsig(OTHER), keys=env["keys"])
    assert e.value.status == 403
    so.attach_gpg(bid, "sig", verify=lambda d, s, k: vsig(HUMAN), keys=env["keys"])
    assert so.resolve(bid) == "waiting"                      # GPG alone is not enough: the SSH approval too
    approve(b["approval_id"])
    got = {r["id"]: r for r in phr.pending(50)}
    assert rows[10]["id"] in got and rows[11]["id"] in got and late["id"] not in got
    assert got[rows[10]["id"]]["batch"]["text"] == b["command"] and got[rows[10]["id"]]["batch"]["signature"] == "sig"
    assert so.get(bid)["state"] == "approved"


def test_an_ssh_approval_without_the_gpg_signature_releases_nothing(env):
    rows = [deny(i) for i in range(11)]
    bid = rows[10]["batch_id"]
    b = so.seal(bid, so.lines_for(bid), "operator")
    approve(b["approval_id"])
    assert rows[10]["id"] not in {r["id"] for r in phr.pending(50)} and so.resolve(bid) == "waiting"


def test_a_denied_or_expired_batch_refuses_its_changes(env):
    rows = [deny(i) for i in range(11)]
    bid = rows[10]["batch_id"]
    b = so.seal(bid, so.lines_for(bid), "operator")
    approve(b["approval_id"], "denied")
    phr.pending(50)
    assert phr.get(rows[10]["id"])["state"] == "refused" and "denied" in phr.get(rows[10]["id"])["result"]


def test_the_agent_key_and_agent_accounts_never_count_as_human(env, monkeypatch, tmp_path):
    from common import withheld
    sec = tmp_path / "security"
    (sec / "slice-approvers").mkdir(parents=True)
    (sec / "signing.env").write_text(f"SIGNING_KEY_FINGERPRINT={AGENTK}\nAGENT_SIGNING_KEY_FINGERPRINT={AGENTK}\n")
    (sec / "trusted.asc").write_text("k\n")
    (sec / "slice-approvers.conf").write_text(f"ctdc-agent-x {AGENTK}\nsome-human {OTHER}\nowner {OTHER}\n")
    for n in ("ctdc-agent-x", "some-human", "owner"):
        (sec / "slice-approvers" / f"{n}.asc").write_text("k\n")
    monkeypatch.setattr(withheld, "SIGNING_ENV", sec / "signing.env")
    monkeypatch.setattr(withheld, "SIGNING_PIN", sec / "no-pin")
    monkeypatch.setattr(withheld, "TRUSTED_KEY", sec / "trusted.asc")
    monkeypatch.setattr(so, "APPROVERS_CONF", sec / "slice-approvers.conf")
    monkeypatch.setattr(so, "APPROVERS_DIR", sec / "slice-approvers")
    keys = so.approver_keys()
    assert [(a, f) for a, f, _ in keys] == [("some-human", OTHER)]   # the pin was the agent key: dropped
    monkeypatch.setattr(so, "human_signer", lambda a: False)
    assert so.verify_signature("t", "s", verify=lambda d, s, k: vsig(OTHER)) == ("", "")
    monkeypatch.setattr(so, "human_signer", lambda a: a == "some-human")
    assert so.verify_signature("t", "s", verify=lambda d, s, k: vsig(OTHER)) == ("some-human", OTHER)


def test_the_kind_is_registered_with_a_bounded_ttl_and_a_screen_text():
    assert "slice-overcap" in governance.APPROVAL_KINDS and "slice-overcap" not in governance.NO_EXPIRY_KINDS
    assert governance.APPROVAL_TTL_POLICY["slice-overcap"][2] <= governance.MAX_BOUNDED_TTL_S
    assert '"slice-overcap": (' in (REPO / "scripts/approve.sh").read_text()
    from common import push_policy_registry as reg
    assert reg.KINDS[("platform_ops", "slice_overcap")].identity == ("batch",)


# ---------------------------------------------------------------------------------------- root applier --
spec = importlib.util.spec_from_file_location("pha_oc", REPO / "config/pihole-actions/applier.py")
ap = importlib.util.module_from_spec(spec); spec.loader.exec_module(ap)


def applier_box(tmp_path):
    d = tmp_path / "approvers"
    d.mkdir()
    (d / "owner.asc").write_text("k\n")
    (d / "approvers.conf").write_text(f"owner {HUMAN}\n")
    return {"APPROVERS": str(d), "GPG": "/bin/false"}


def test_the_applier_checks_the_signature_itself(tmp_path):
    c = applier_box(tmp_path)
    rid = "phr_00112233445566aa"
    req = {"id": rid, "batch": {"text": f"slice-overcap pihole batch x\n{rid} deny.add a.example.com exact\n",
                                "signature": "sig"}}
    good = lambda c_, t, s, k, r: vsig(HUMAN)
    assert ap.signed_over_cap(c, req, status_fn=good) == ""
    assert "does not verify" in ap.signed_over_cap(c, req, status_fn=lambda *a: vsig(OTHER))
    assert "not listed" in ap.signed_over_cap(c, {**req, "id": "phr_00112233445566bb"}, status_fn=good)
    assert "not in a signed batch" in ap.signed_over_cap(c, {"id": rid}, status_fn=good)
    assert "does not verify" in ap.signed_over_cap({**c, "APPROVERS": str(tmp_path / "none")}, req, status_fn=good)


def test_the_applier_hourly_cap_counts_every_account(tmp_path, monkeypatch):
    c = {**ap.cfg(), **applier_box(tmp_path), "HOUR_CAP": "2", "DAILY_CAP": "50"}
    monkeypatch.setitem(ap.ACTIONS, "deny.add", lambda c_, r, run: ("applied", "ok", {"changed": True}))
    led = {}
    mk = lambda i, a: {"id": f"phr_0011223344556{i:03x}", "actor": a, "action": "deny.add",
                       "domain": f"n{i}.example.com", "kind": "exact"}
    assert ap.handle(c, mk(1, "ctdc-agent-x"), led)[0] == "applied"
    assert ap.handle(c, mk(2, "ctdc-agent-y"), led)[0] == "applied"
    st, why, _ = ap.handle(c, mk(3, "ctdc-agent-x"), led)
    assert st == "refused" and "over the cap" in why
    signed = {**mk(4, "ctdc-agent-y"), "batch": {"text": f"x\n{mk(4, 'y')['id']} deny.add\n", "signature": "s"}}
    assert ap.handle(c, signed, led, status_fn=lambda *a: vsig(HUMAN))[0] == "applied"
