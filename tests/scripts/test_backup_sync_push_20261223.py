"""2026-12-23 (operator): the backup-sync request never expires, and its push repeats every 12 h while the sync is held
(p4, p5 after 24 h), is held through the quiet windows (21:00-22:00 and 05:00-06:00 America/New_York) and sent by
the first run after them, plus one daytime heads-up about 24 h before a signature lapses
(scripts/backup/sync_gate.py push_if_due / heads_up). Why: on 12-21 and 12-22 the 4 h request lapsed overnight twice
and the run re-asked once a day at most, so the sync stayed held for two days with nothing left to sign."""
from __future__ import annotations

import importlib.util
import subprocess
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from common import board_sign as bs
from common import db
from common import governance as gov
from common import push_policy, push_policy_registry as reg

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("sync_gate_push", ROOT / "scripts/backup/sync_gate.py")
sg = importlib.util.module_from_spec(_spec); _spec.loader.exec_module(sg)
ET = ZoneInfo("America/New_York")


def et(y, mo, d, h, mi=0) -> float:
    """Epoch seconds of a wall-clock America/New_York time (zoneinfo, never a hand offset)."""
    return datetime(y, mo, d, h, mi, tzinfo=ET).timestamp()


def utc(y, mo, d, h, mi=0) -> float:
    return datetime(y, mo, d, h, mi, tzinfo=ZoneInfo("UTC")).timestamp()


def _key(tmp_path, name):
    k = tmp_path / name
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", f"{name}@x", "-f", str(k)], check=True)
    return str(k), (tmp_path / f"{name}.pub").read_text().strip()


@pytest.fixture
def g(tmp_path, monkeypatch):
    db.init_db()
    gov._ensure_approvals()
    with db.conn() as c:
        c.execute("DELETE FROM approval_requests"); c.execute("DELETE FROM approval_signers")
    priv, pub = _key(tmp_path, "appr")
    db.board_signer_upsert("op", _key(tmp_path, "op")[1], "op@x", role="admin", kind="human")
    gov.approval_signer_upsert("op", pub)
    pushes = []
    import common.ntfy_push as np
    monkeypatch.setattr(np, "send", lambda *a, **k: pushes.append(k) or True)
    monkeypatch.setattr(sg, "STATE_FILE", str(tmp_path / "state" / "backup-sync-push.json"))
    return {"priv": priv, "pushes": pushes}


def _resolve(g, rid, action="allow", at=None):
    with db.conn() as c:
        row = dict(c.execute("SELECT * FROM approval_requests WHERE id = ?", (rid,)).fetchone())
    sig = bs.sign_with_ssh_keygen(g["priv"], gov.approval_canonical(row, action), gov.NAMESPACE_APPROVAL)
    r = gov.resolve_signed(rid, action, "op", sig)
    if at is not None:
        with db.conn() as c:
            c.execute("UPDATE approval_requests SET resolved_at = ? WHERE id = ?", (at, rid))
    return r


# ── the request ──────────────────────────────────────────────────────────────────────────────────────────────

def test_the_request_never_expires_and_can_be_signed_weeks_later(g):
    rid = sg.request("proton:ctdi-backup", unattended=True, now=et(2026, 12, 23, 12))["id"]
    with db.conn() as c:
        row = dict(c.execute("SELECT created_at, expires_at FROM approval_requests WHERE id = ?", (rid,)).fetchone())
    assert row["expires_at"] - row["created_at"] >= 10 * 365 * 86400 - 1
    assert gov.approval_view(rid)["status"] == "pending"
    later = row["created_at"] + 60 * 86400                          # two months on, still signable
    with db.conn() as c:
        full = dict(c.execute("SELECT * FROM approval_requests WHERE id = ?", (rid,)).fetchone())
    sig = bs.sign_with_ssh_keygen(g["priv"], gov.approval_canonical(full, "allow"), gov.NAMESPACE_APPROVAL)
    assert gov.resolve_signed(rid, "allow", "op", sig, now=later)["status"] == "allowed"


def test_one_pending_request_is_reused_by_every_run(g):
    t = et(2026, 12, 23, 12)
    ids = {sg.request("proton:ctdi-backup", unattended=True, now=t + h * 3600)["id"] for h in (0, 1, 13, 30)}
    assert len(ids) == 1
    with db.conn() as c:
        n = c.execute("SELECT COUNT(*) FROM approval_requests WHERE kind = 'backup-sync' AND status = 'pending'"
                      ).fetchone()[0]
    assert n == 1


# ── the push cadence ─────────────────────────────────────────────────────────────────────────────────────────

def test_the_push_repeats_every_12_hours_while_held(g):
    t0 = et(2026, 12, 23, 10)
    assert sg.request(unattended=True, now=t0)["push"]["sent"]
    assert not sg.request(unattended=True, now=t0 + 6 * 3600)["push"]["sent"]     # 16:00 ET, not due
    assert sg.request(unattended=True, now=t0 + 12 * 3600)["push"]["sent"]        # 22:00 ET, due and outside
    assert len(g["pushes"]) == 2
    p = g["pushes"][0]
    assert p["kind"] == "backup_sync_held" and p["vertical"] == "platform_ops" and p["topic"] == "ops-health"
    assert "bash /srv/ctdc-ea/rss" in p["message"] and "approve.sh" not in p["message"]
    assert len(p["message"]) <= 200


def test_priority_rises_to_5_once_held_for_more_than_24_hours(g):
    t0 = et(2026, 12, 23, 10)
    first = sg.request(unattended=True, now=t0)["push"]
    later = sg.request(unattended=True, now=t0 + 25 * 3600)["push"]             # 11:00 ET next day
    assert first["priority"] == 4 and later["priority"] == 5 and later["held_h"] >= 25


def test_a_lapsed_signature_dates_the_hold_from_its_lapse(g):
    rid = sg.request(now=et(2026, 12, 1, 12))["id"]                               # interactive: no push
    _resolve(g, sg.request(manual=True)["id"], at=et(2026, 12, 10, 12))          # manual ALLOW, valid 30 days
    _resolve(g, rid, at=et(2026, 12, 10, 12))                                     # week lapses 12-17 12:00 ET
    t = et(2026, 12, 18, 14)                                                      # held about 26 h
    assert g["pushes"] == []
    push = sg.request(unattended=True, now=t)["push"]
    assert push["sent"] and push["priority"] == 5 and 25 <= push["held_h"] <= 27


# ── the quiet windows (America/New_York local time, across the DST change) ───────────────────────────────────

@pytest.mark.parametrize("y,mo,d", [(2026, 7, 15), (2026, 1, 15)], ids=["EDT", "EST"])
def test_quiet_windows_are_local_hours(y, mo, d):
    assert sg.in_quiet_window(et(y, mo, d, 21, 30)) and sg.in_quiet_window(et(y, mo, d, 5, 30))
    assert not sg.in_quiet_window(et(y, mo, d, 22, 0)) and not sg.in_quiet_window(et(y, mo, d, 6, 0))
    assert not sg.in_quiet_window(et(y, mo, d, 20, 59)) and not sg.in_quiet_window(et(y, mo, d, 4, 59))


def test_the_windows_follow_dst_in_utc():
    assert sg.in_quiet_window(utc(2026, 7, 16, 1, 30)) and not sg.in_quiet_window(utc(2026, 7, 16, 2, 30))   # EDT
    assert not sg.in_quiet_window(utc(2026, 1, 16, 1, 30)) and sg.in_quiet_window(utc(2026, 1, 16, 2, 30))   # EST
    assert sg.in_quiet_window(utc(2026, 7, 16, 9, 30)) and sg.in_quiet_window(utc(2026, 1, 16, 10, 30))


@pytest.mark.parametrize("y,mo,d", [(2026, 7, 15), (2026, 1, 15)], ids=["EDT", "EST"])
def test_a_push_due_in_a_window_is_held_and_sent_by_the_first_run_after_it(g, y, mo, d):
    r1 = sg.request(unattended=True, now=et(y, mo, d, 21, 5))["push"]
    r2 = sg.request(unattended=True, now=et(y, mo, d, 21, 50))["push"]
    assert r1["held_by_window"] and r2["held_by_window"] and g["pushes"] == []
    r3 = sg.request(unattended=True, now=et(y, mo, d, 22, 5))["push"]
    assert r3["sent"] and len(g["pushes"]) == 1                                   # never dropped
    morning = sg.request(unattended=True, now=et(y, mo, d + 1, 10, 5))["push"]   # 12 h on: due again
    early = sg.request(unattended=True, now=et(y, mo, d + 1, 5, 10))["push"]     # an earlier run (out of order)
    assert morning["sent"] and not early["sent"]


def test_a_morning_window_holds_too(g):
    assert sg.request(unattended=True, now=et(2026, 12, 23, 5, 15))["push"]["held_by_window"]
    assert sg.request(unattended=True, now=et(2026, 12, 23, 6, 1))["push"]["sent"]


# ── the heads-up ─────────────────────────────────────────────────────────────────────────────────────────────

def test_one_daytime_heads_up_about_24_hours_before_the_week_lapses(g):
    signed = et(2026, 12, 16, 11)
    _resolve(g, sg.request(manual=True)["id"], at=et(2026, 12, 10, 11))
    _resolve(g, sg.request()["id"], at=signed)                                    # the week lapses 12-23 11:00 ET
    assert not sg.heads_up(now=signed + 5 * 86400)["sent"]                       # 2 days left: too early
    assert not sg.heads_up(now=et(2026, 12, 22, 21, 30))["sent"]                 # in the window: waits
    assert not sg.heads_up(now=et(2026, 12, 23, 2))["sent"]                      # night: waits
    r = sg.heads_up(now=et(2026, 12, 23, 8, 5))                                   # first daytime run
    assert r["sent"] and r["part"] == "week"
    assert not sg.heads_up(now=et(2026, 12, 23, 9))["sent"]                      # once per signature
    p = g["pushes"][-1]
    assert p["kind"] == "backup_sync_lapsing" and "bash /srv/ctdc-ea/rss" in p["message"] and len(p["message"]) <= 200


def test_heads_up_for_the_manual_allow_too(g):
    _resolve(g, sg.request(manual=True)["id"], at=et(2026, 11, 24, 15))         # lapses 12-24 15:00 ET
    _resolve(g, sg.request()["id"], at=et(2026, 12, 22, 15))                     # the week is fine
    r = sg.heads_up(now=et(2026, 12, 23, 16))
    assert r["sent"] and r["part"] == "manual"


# ── the push kinds are registered ────────────────────────────────────────────────────────────────────────────

def test_both_push_kinds_are_registered_and_p5_passes():
    for kind in ("backup_sync_held", "backup_sync_lapsing"):
        assert reg.resolve("platform_ops", kind) is not None, kind
    d = push_policy.decide("platform_ops", "backup_sync_held", "backup-sync", {"state": "held"}, 5)
    assert d.priority == 5
