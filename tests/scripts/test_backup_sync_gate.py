"""2026-11-22 (operator): the weekly signed gate on the Borg -> Proton sync (scripts/backup/sync_gate.py).
Same machinery as the liveness switch: a backup-sync approval resolved `allowed` with a human SSH signature
opens the sync for 7 days; nothing else does (not a pending, denied, unsigned or stale one)."""
from __future__ import annotations

import importlib.util
import subprocess
import time
from pathlib import Path

import pytest

from common import board_sign as bs
from common import db
from common import governance as gov

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("sync_gate", ROOT / "scripts/backup/sync_gate.py")
sync_gate = importlib.util.module_from_spec(_spec); _spec.loader.exec_module(sync_gate)


def _key(tmp_path, name):
    k = tmp_path / name
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", f"{name}@x", "-f", str(k)], check=True)
    return str(k), (tmp_path / f"{name}.pub").read_text().strip()


@pytest.fixture
def gate(tmp_path, monkeypatch):
    db.init_db()
    gov._ensure_approvals()
    with db.conn() as c:
        c.execute("DELETE FROM approval_requests"); c.execute("DELETE FROM approval_signers")
    priv, pub = _key(tmp_path, "appr")
    db.board_signer_upsert("op", _key(tmp_path, "op")[1], "op@x", role="admin", kind="human")
    gov.approval_signer_upsert("op", pub)
    pushes = []
    import common.ntfy_push as np
    monkeypatch.setattr(np, "send", lambda *a, **k: pushes.append(k))
    return {"priv": priv, "pushes": pushes}


def _resolve(g, rid, action="allow"):
    with db.conn() as c:
        row = dict(c.execute("SELECT * FROM approval_requests WHERE id = ?", (rid,)).fetchone())
    sig = bs.sign_with_ssh_keygen(g["priv"], gov.approval_canonical(row, action), gov.NAMESPACE_APPROVAL)
    return gov.resolve_signed(rid, action, "op", sig)


def test_backup_sync_is_a_registered_approval_kind_with_a_bounded_request_ttl():
    assert "backup-sync" in gov.APPROVAL_KINDS
    assert gov.approval_ttl("backup-sync") == 4 * 3600
    assert max(gov.MAX_TTL_S.values()) <= 4 * 3600            # the platform-wide cap holds


def test_no_signature_means_held_and_one_request_is_pending_at_a_time(gate):
    assert sync_gate.check() is None
    a = sync_gate.request("proton:ctdi-backup")
    b = sync_gate.request("proton:ctdi-backup")
    assert a["new"] and not b["new"] and a["id"] == b["id"]       # no second request while one waits
    assert len(gate["pushes"]) == 1 and "approve.sh allow" in gate["pushes"][0]["message"]
    assert sync_gate.check() is None                               # pending is not allowed


def test_a_signed_allow_opens_the_sync_for_seven_days_only(gate):
    rid = sync_gate.request("proton:ctdi-backup")["id"]
    _resolve(gate, rid, "allow")
    r = sync_gate.check()
    assert r and r["id"] == rid
    assert sync_gate.check(now=time.time() + 6.9 * 86400)
    assert sync_gate.check(now=time.time() + 7.1 * 86400) is None   # lapsed: held again
    assert sync_gate.request()["new"]                               # and a fresh request can be made


def test_a_denied_request_does_not_open_the_sync(gate):
    rid = sync_gate.request()["id"]
    _resolve(gate, rid, "deny")
    assert sync_gate.check() is None


def test_another_kind_or_pattern_never_counts(gate):
    r = gov.create_approval("liveness-reactivate-x", "team-liveness.sh --reactivate x", kind="liveness",
                            requester="operator:test", ttl_seconds=600)
    _resolve(gate, r["id"], "allow")
    assert sync_gate.check() is None


def test_cli_exit_codes(gate, capsys):
    assert sync_gate.main(["check"]) == 1 and "none" in capsys.readouterr().out
    rid = sync_gate.request()["id"]; _resolve(gate, rid)
    assert sync_gate.main(["check"]) == 0 and capsys.readouterr().out.startswith(f"ok {rid}")


# ── 2026-12-03 (operator): the automated sync needs liveness + a manual ALLOW within 30 days + a signature within 7 ──

@pytest.fixture
def live(tmp_path, monkeypatch):
    root = tmp_path / "root"
    root.mkdir()
    (root / "tailscale-status.json").write_text('{"BackendState": "Running"}')
    monkeypatch.setenv("SYNC_GATE_FAKE", str(root))
    return root


def _mark(root, path):
    p = Path(str(root) + path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("x")


def test_liveness_passes_only_when_every_check_does(live):
    assert sync_gate.liveness("op") == []
    for m in sync_gate.LOCKDOWN_MARKERS:
        _mark(live, m)
        assert any("lockdown active" in f for f in sync_gate.liveness("op")), m
        Path(str(live) + m).unlink()
    (live / "tailscale-status.json").write_text('{"BackendState": "NeedsLogin"}')
    assert sync_gate.liveness("op") == ["tailnet not running (BackendState NeedsLogin)"]
    (live / "tailscale-status.json").write_text("not json")
    assert sync_gate.liveness("op") == ["tailnet not running (BackendState unreadable)"]   # unreadable fails
    (live / "tailscale-status.json").write_text('{"BackendState": "Running"}')
    (live / "network-down").write_text("")
    assert sync_gate.liveness("op") == ["network down (no HTTPS probe answered)"]
    (live / "network-down").unlink()
    _mark(live, sync_gate.INERT_DIR + "/op")
    assert sync_gate.liveness("op") == ["account op is inert (team-liveness)"]


def test_the_automated_gate_needs_a_manual_allow_within_30_days(gate, live):
    ok, code, _ = sync_gate.gate(account="op")
    assert not ok and code == "manual-30d"
    rid = sync_gate.request(manual=True)["id"]
    _resolve(gate, rid, "allow")
    ok, code, text = sync_gate.gate(account="op")
    assert ok and code == "ok" and rid in text                    # the manual ALLOW is this week's signature too
    ok, code, _ = sync_gate.gate(now=time.time() + 8 * 86400, account="op")
    assert not ok and code == "weekly-signature"                  # 8 days on: the week lapsed, the month did not
    ok, code, _ = sync_gate.gate(now=time.time() + 31 * 86400, account="op")
    assert not ok and code == "manual-30d"


def test_a_weekly_signature_alone_is_not_enough_and_liveness_beats_any_signature(gate, live):
    _resolve(gate, sync_gate.request()["id"], "allow")             # weekly only
    assert sync_gate.gate(account="op")[1] == "manual-30d"
    _resolve(gate, sync_gate.request(manual=True)["id"], "allow")
    assert sync_gate.gate(account="op")[0]
    _mark(live, "/run/corporatetraveldc-lockdown-active")
    ok, code, text = sync_gate.gate(account="op")
    assert not ok and code == "liveness" and "lockdown" in text   # signed or not: LOCAL ONLY in a lockdown


def test_the_unattended_run_asks_at_most_once_a_day(gate):
    first = sync_gate.request(unattended=True)
    assert first["new"]
    with db.conn() as c:                                          # the request lapses unsigned
        c.execute("UPDATE approval_requests SET status = 'expired' WHERE id = ?", (first["id"],))
    again = sync_gate.request(unattended=True)
    assert again.get("quiet") and len(gate["pushes"]) == 1
    later = sync_gate.request(unattended=True, now=time.time() + 21 * 3600)
    assert later["new"] and len(gate["pushes"]) == 2
    assert sync_gate.request(manual=True)["new"]                  # the interactive signer is never throttled


def test_the_backup_uses_the_full_gate_and_says_local_only():
    sh = (ROOT / "scripts/backup/ctdi-backup.sh").read_text()
    assert '$SYNC_GATE_CMD gate' in sh and "LOCAL ONLY" in sh and '\\"local_only\\": true' in sh
    assert "request --unattended" in sh and 'held_code" != liveness' in sh
