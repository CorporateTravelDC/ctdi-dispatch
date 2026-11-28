"""2026-11-28: the signed device-access approvals (kind device-access: thaw, unlock-<host>, pass-<host>) of
scripts/device-release-gate.py, end to end against the real governance code: anyone may request, only a human's SSH
signature counts, and the gate re-verifies that signature itself."""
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
_spec = importlib.util.spec_from_file_location("drg_signed", ROOT / "scripts/device-release-gate.py")
g = importlib.util.module_from_spec(_spec); _spec.loader.exec_module(g)


def _key(tmp_path, name):
    k = tmp_path / name
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", f"{name}@x", "-f", str(k)], check=True)
    return str(k), (tmp_path / f"{name}.pub").read_text().strip()


@pytest.fixture
def signer(tmp_path, monkeypatch):
    monkeypatch.setattr(g, "ACCESS_DIR", tmp_path / "access")
    db.init_db()
    gov._ensure_approvals()
    with db.conn() as c:
        c.execute("DELETE FROM approval_requests"); c.execute("DELETE FROM approval_signers")
    priv, pub = _key(tmp_path, "appr")
    db.board_signer_upsert("op", _key(tmp_path, "op")[1], "op@x", role="admin", kind="human")
    gov.approval_signer_upsert("op", pub)
    bot_priv, bot_pub = _key(tmp_path, "bot")
    db.board_signer_upsert("bot1", bot_pub, "bot1@x", role="member", kind="agent")
    return {"priv": priv, "bot_priv": bot_priv}


def _row(rid):
    with db.conn() as c:
        return dict(c.execute("SELECT * FROM approval_requests WHERE id = ?", (rid,)).fetchone())


def _sign(s, rid, action="allow", key="priv"):
    sig = bs.sign_with_ssh_keygen(s[key], gov.approval_canonical(_row(rid), action), gov.NAMESPACE_APPROVAL)
    return gov.resolve_signed(rid, action, "op", sig)


def test_the_kind_is_registered_and_short_lived():
    assert "device-access" in gov.APPROVAL_KINDS and gov.approval_ttl("device-access") == 600


def test_request_is_reused_and_a_human_signature_counts_for_that_host_only(signer):
    since = time.time() - 60
    a = g.access_request("unlock", "asus")
    assert g.access_request("unlock", "asus") == a and _row(a)["command_pattern"] == "device-access-unlock-asus"
    assert g.access_signed("unlock", "asus", since) == ""                          # pending is nothing
    _sign(signer, a)
    assert g.access_signed("unlock", "asus", since) == a
    assert g.access_signed("unlock", "phone", since) == ""                         # another host
    assert g.access_signed("pass", "asus", since) == ""                            # another action
    assert g.access_signed("unlock", "asus", time.time() + 5) == ""                # signed before the lock


def test_thaw_and_a_denied_request_never_count(signer):
    since = time.time() - 60
    t = g.access_request("thaw")
    _sign(signer, t, "deny")
    assert g.access_signed("thaw", "", since) == ""
    t2 = g.access_request("thaw")
    _sign(signer, t2)
    assert g.access_signed("thaw", "", since) == t2


def test_a_status_written_without_a_valid_human_signature_is_ignored(signer):
    since = time.time() - 60
    rid = g.access_request("pass", "phone")
    sig = bs.sign_with_ssh_keygen(signer["bot_priv"], gov.approval_canonical(_row(rid), "allow"), gov.NAMESPACE_APPROVAL)
    with db.conn() as c:
        c.execute("UPDATE approval_requests SET status = 'allowed', resolved_at = ?, resolved_by = 'bot1', "
                  "resolution_sig = ? WHERE id = ?", (time.time(), sig, rid))
    assert g.access_signed("pass", "phone", since) == ""
