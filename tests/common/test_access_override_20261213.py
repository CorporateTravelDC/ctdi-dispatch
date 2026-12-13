"""Presence lock, account block and presence from proof (operator 2026-12-13).

The gateway's operator dead-man tripped because mosh logins never reached the login records it read, while signed
approvals counted for nothing. Presence now comes from proof; and an admin gets two switches a rogue user or agent
cannot undo by logging in again: a signed PRESENCE LOCK and a signed per-account BLOCK (kill-order quorum)."""
from __future__ import annotations

import json
import time

import pytest

from common import access_override as ao
from common import presence

NOW = 1_797_000_000


def _o(action, issuer, target, ts, role="member", name=None):
    doc = ao.make_order(action, issuer, target, "test reason", ts)
    return {"doc": doc, "role": role, "name": name or f"{issuer}.{ts}"}


# ---------------------------------------------------------------------------------------------------------- orders

def test_orders_must_be_canonical_and_well_formed():
    good = ao.canonical(ao.make_order("block", "ops1", "bot1", "r", NOW))
    assert ao.parse_order(good)["target"] == "bot1"
    assert ao.parse_order(good.replace(b'"ts"', b' "ts"')) is None            # not the canonical bytes
    assert ao.parse_order(ao.canonical({"action": "lock", "issuer": "ops1", "reason": "r", "target": "bot1",
                                        "ts": NOW})) is None                  # a lock targets "*" only
    with pytest.raises(ao.OverrideError):
        ao.make_order("block", "ops1", "*", "r", NOW)                         # a block names one account


def test_quorum_is_the_kill_order_rule():
    assert ao.quorum_met({"adm1": "admin"}, "member")
    assert not ao.quorum_met({"ops1": "member"}, "member")                   # one non-admin alone: never
    assert ao.quorum_met({"ops1": "member", "ops2": "member"}, "member")
    assert not ao.quorum_met({"adm1": "admin"}, "admin")                     # an admin target needs two issuers
    assert ao.quorum_met({"adm1": "admin", "ops1": "member"}, "admin")
    assert not ao.quorum_met({"ops1": "member"}, None)                       # a lock: one admin or two non-admins
    assert ao.quorum_met({"adm1": "admin"}, None)


def test_order_validity_rules():
    st = ao.empty_state()
    doc = ao.make_order("block", "ops1", "bot1", "r", NOW)
    ok = {"state": "active", "role": "admin"}
    assert ao.order_problem(doc, NOW, ok, True, st) is None
    assert "signature" in ao.order_problem(doc, NOW, ok, False, st)
    assert "no active signer" in ao.order_problem(doc, NOW, {"state": "inactive"}, True, st)
    assert "inert" in ao.order_problem(doc, NOW, {**ok, "inert": True}, True, st)
    assert "stale" in ao.order_problem(doc, NOW + 8 * 86400, ok, True, st)
    op = ao.make_order("block", "ops1", ao.OPERATOR, "r", NOW)
    assert "root of trust" in ao.order_problem(op, NOW, ok, True, st)
    blocked = {**st, "blocked": {"ops1": {"since": NOW - 10, "issuers": ["adm1"], "reason": "x"}}}
    assert "is blocked" in ao.order_problem(doc, NOW, ok, True, blocked)     # a blocked admin cannot issue


def test_one_non_admin_cannot_block_or_lock_alone():
    st, res = ao.decide(ao.empty_state(), [_o("block", "ops1", "bot1", NOW), _o("lock", "ops1", "*", NOW)], {}, NOW)
    assert st["blocked"] == {} and st["lock"] is None
    assert {r["outcome"] for r in res} == {"pending"}


def test_block_then_lift_needs_quorum_signed_after_the_block():
    st, _ = ao.decide(ao.empty_state(), [_o("block", "adm1", "bot1", NOW, "admin")], {"bot1": "member"}, NOW)
    assert ao.blocked("bot1", st)["issuers"] == ["adm1"]
    since = st["blocked"]["bot1"]["since"]
    # an unblock signed BEFORE the block took effect does not count
    st2, res = ao.decide(st, [_o("unblock", "adm2", "bot1", since - 5, "admin")], {"bot1": "member"}, NOW + 60)
    assert ao.blocked("bot1", st2) and res[0]["outcome"] == "superseded"
    # one non-admin unblock alone: pending; a second non-admin completes it
    st3, res = ao.decide(st, [_o("unblock", "ops1", "bot1", since + 10)], {"bot1": "member"}, NOW + 60)
    assert ao.blocked("bot1", st3) and res[0]["outcome"] == "pending"
    st4, _ = ao.decide(st, [_o("unblock", "ops1", "bot1", since + 10), _o("unblock", "ops2", "bot1", since + 20)],
                       {"bot1": "member"}, NOW + 60)
    assert not ao.blocked("bot1", st4)


def test_a_block_order_while_blocked_changes_nothing():
    st, _ = ao.decide(ao.empty_state(), [_o("block", "adm1", "bot1", NOW, "admin")], {}, NOW)
    st2, res = ao.decide(st, [_o("block", "adm2", "bot1", NOW + 5, "admin")], {}, NOW + 10)
    assert st2["blocked"]["bot1"]["issuers"] == ["adm1"] and res[0]["outcome"] == "superseded"


def test_state_file_reader_fails_closed_on_tampering(tmp_path):
    p = tmp_path / "s.json"
    assert ao.load_state(p) == ao.empty_state()                              # missing: fresh install, nothing set
    p.write_text("{not json")
    assert ao.locked(ao.load_state(p))                                       # corrupt: treated as a lock
    q = tmp_path / "link.json"
    q.symlink_to(tmp_path / "elsewhere.json")
    assert ao.locked(ao.load_state(q))                                       # symlink: treated as a lock


# ---------------------------------------------------------------------------------------------------------- presence

def test_presence_prefers_proof_and_can_ignore_logins(tmp_path):
    found = {"signed_approval": NOW - 5 * 86400, "presence_mark": NOW - 9 * 86400, "login": NOW - 3600}
    cfg = presence.config(tmp_path / "none.json", tmp_path / "none2.json")
    assert presence.newest(found, cfg) == (NOW - 3600, "login")
    strict = {**cfg, "login_counts_as_presence": False}
    assert presence.newest(found, strict) == (NOW - 5 * 86400, "signed_approval")    # a login cannot reset it
    assert presence.newest({"login": NOW}, strict) == (0, "none")


def test_root_config_wins_and_a_non_root_etc_file_is_ignored(tmp_path, monkeypatch):
    import os
    root_cfg, repo_cfg = tmp_path / "etc.json", tmp_path / "repo.json"
    root_cfg.write_text(json.dumps({"login_counts_as_presence": False}))
    repo_cfg.write_text(json.dumps({"login_counts_as_presence": True}))
    monkeypatch.setenv("PRESENCE_ROOT_UID", str(os.getuid()))
    assert presence.config(root_cfg, repo_cfg)["login_counts_as_presence"] is False
    monkeypatch.setenv("PRESENCE_ROOT_UID", str(os.getuid() + 1))           # /etc file not root-owned: ignored
    assert presence.config(root_cfg, repo_cfg)["login_counts_as_presence"] is True


def test_mosh_and_ssh_sessions_in_wtmp_count():
    text = ("ops1     pts/7        mosh [3345148]   2026-12-13T11:35:10+00:00 - 2026-12-13T11:40:00+00:00  (00:04)\n"
            "ops1     pts/14       192.0.2.10       2026-12-13T11:36:30+00:00   still logged in\n"
            "other    pts/3        198.51.100.7     2026-12-13T12:00:00+00:00   still logged in\n"
            "reboot   system boot  6.18.0           2026-12-01T02:51:08+00:00   still running\n"
            "\nwtmp begins 2026-12-01T02:51:08+00:00\n")
    assert presence.parse_last(text, "ops1") == 1797161790                  # 2026-12-13 11:36:30Z, the newest
    assert presence.parse_last(text, "nobody") == 0


def test_deadman_states():
    cfg = {**presence.DEFAULTS, "from": "t"}
    assert presence.deadman_state(NOW - 5 * 86400, NOW, cfg) == "ok"
    assert presence.deadman_state(NOW - 12 * 86400, NOW, cfg) == "warn"
    assert presence.deadman_state(NOW - 15 * 86400, NOW, cfg) == "tripped"
    assert presence.deadman_state(0, NOW, cfg) == "tripped"


# ---------------------------------------------------------------------------------------------------------- enforcement

@pytest.fixture
def state_file(tmp_path, monkeypatch):
    p = tmp_path / "access-overrides.json"
    monkeypatch.setattr(ao, "STATE_FILE", p)
    ao._CACHE.update(key=None, state=None)
    return p


def _write(p, lock=None, blocked=None):
    ao.write_state({**ao.empty_state(), "lock": lock, "blocked": blocked or {}}, p)
    ao._CACHE.update(key=None, state=None)


def test_a_presence_lock_refuses_refresh_call_and_new_links_whatever_the_presence(state_file, monkeypatch, tmp_path):
    from common import agent_gateway as gw
    seen = tmp_path / "operator-last-login"
    seen.write_text(f"{int(time.time())}\n")                                 # the operator was just here
    monkeypatch.setattr(gw, "OPERATOR_SEEN_FILE", str(seen))
    assert gw.operator_seen_ok()[0] is True
    _write(state_file, lock={"since": NOW, "issuers": ["adm1"], "reason": "test"})
    ok, why = gw.operator_seen_ok()
    assert not ok and "presence lock" in why                                 # a fresh login does not clear it
    assert gw.presence_lock()[0] is False
    _write(state_file)
    assert gw.operator_seen_ok()[0] is True


def _key(tmp_path, name):
    import subprocess
    k = tmp_path / name
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "ops9@test", "-f", str(k)], check=True)
    return (tmp_path / f"{name}.pub").read_text().strip()


def test_a_blocked_account_is_not_live_and_its_signers_read_inactive(state_file, monkeypatch, tmp_path):
    from common import agent_gateway as gw
    from common import db, governance
    db.init_db()
    with db.conn() as c:
        governance.ensure(c)
    board, appr, rekey = _key(tmp_path, "b"), _key(tmp_path, "a"), _key(tmp_path, "r")
    db.board_signer_upsert("ops9", board, "ops9@test", "test", "member", "human")
    governance.approval_signer_upsert("ops9", appr, "ops9@test")
    assert db.board_signer_get("ops9")["active"] is True
    assert governance.approval_signer_get("ops9")["active"] is True
    _write(state_file, blocked={"ops9": {"since": NOW, "issuers": ["adm1"], "reason": "rogue"}})
    ok, why = gw.account_live("ops9")
    assert not ok and "blocked" in why
    row = db.board_signer_get("ops9")
    assert row["active"] is False and row["blocked"] is True
    assert governance.approval_signer_get("ops9")["active"] is False          # its approvals never verify
    # re-keying or re-activating the row does not bring it back
    db.board_signer_upsert("ops9", rekey, "ops9@test", "re-key", "member", "human")
    db.board_signer_set_active("ops9", True, "reactivated")
    assert db.board_signer_get("ops9")["active"] is False


def test_operator_pages_warn_trip_and_lock(state_file, tmp_path):
    from common import connector_quiet as cq
    seen = tmp_path / "seen"
    seen.write_text(f"{NOW - 12 * 86400}\n")
    rows = cq.operator_rows(NOW, str(seen))
    assert [(r["state"], r["priority"]) for r in rows] == [("presence-warn", 4)]
    seen.write_text(f"{NOW - 15 * 86400}\n")
    assert [(r["state"], r["priority"]) for r in cq.operator_rows(NOW, str(seen))] == [("presence-tripped", 5)]
    seen.write_text(f"{NOW - 86400}\n")
    _write(state_file, lock={"since": NOW, "issuers": ["adm1"], "reason": "test"})
    rows = cq.operator_rows(NOW, str(seen))
    assert [(r["state"], r["priority"], r["kind"]) for r in rows] == [("presence-lock", 5, "operator_presence")]


def test_the_quiet_config_turns_off_the_idle_connectors():
    from common import connector_quiet as cq
    assert {"claude", "claude-code", "codex", "grok"} <= cq._config()["off"]
