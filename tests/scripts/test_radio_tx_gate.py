"""2026-11-27 (operator): the radio-tx approval kind. A transmit session needs a human-signed approval naming the
call sign, unit, band/mode and length, and the call sign must be a currently valid amateur licence in the FCC ULS
data (common/radio_license.py), checked when requested, when signed and when the unit starts. Synthetic ULS files
only (Q-prefix call signs, which the US does not allocate); no network."""
from __future__ import annotations

import datetime as dt
import importlib.util
import io
import json
import subprocess
import time
import zipfile
from pathlib import Path

import pytest

from common import board_sign as bs
from common import db
from common import governance as gov
from common import radio_license as rl

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("radio_tx_gate", ROOT / "scripts/radio/radio_tx_gate.py")
gate_mod = importlib.util.module_from_spec(_spec); _spec.loader.exec_module(gate_mod)

FUTURE = (dt.date.today() + dt.timedelta(days=900)).strftime("%m/%d/%Y")
PAST = (dt.date.today() - dt.timedelta(days=30)).strftime("%m/%d/%Y")


def hd(call, status="A", service="HA", expired=FUTURE, cancelled=""):
    f = ["HD", "1", "0", "", call, status, service, "01/01/2020", expired, cancelled] + ["SECRETNAME"] * 49
    return "|".join(f)


def am(call, cls="E"):
    return "|".join(["AM", "1", "0", "", call, cls, "", "", "", "", "", "", "", "", "", "", "", ""])


def uls_zip(hd_rows, am_rows, extra_en=True):
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        z.writestr("HD.dat", "\r\n".join(hd_rows) + "\r\n")
        z.writestr("AM.dat", "\r\n".join(am_rows) + "\r\n")
        if extra_en:
            z.writestr("EN.dat", "EN|1|0||QX0TST|L|L00000000|PRIVATE PERSON|123 STREET\r\n")
    return b.getvalue()


def _key(tmp_path, name):
    k = tmp_path / name
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", f"{name}@x", "-f", str(k)], check=True)
    return str(k), (tmp_path / f"{name}.pub").read_text().strip()


@pytest.fixture
def env(tmp_path, monkeypatch):
    db.init_db()
    gov._ensure_approvals()
    with db.conn() as c:
        rl.ensure(c)
        c.execute("DELETE FROM approval_requests"); c.execute("DELETE FROM approval_signers")
        c.execute("DELETE FROM radio_licenses")
    priv, pub = _key(tmp_path, "appr")
    db.board_signer_upsert("op", _key(tmp_path, "op")[1], "op@x", role="admin", kind="human")
    gov.approval_signer_upsert("op", pub)
    monkeypatch.delenv("RADIO_CALLSIGN", raising=False)
    return {"priv": priv, "tmp": tmp_path}


def load(data, calls=("QX0TST",), fetched_at=None):
    recs = rl.parse_uls_zip(data, set(calls))
    rl.store(recs, source_url="test", file_last_modified="x", file_sha256="y", fetched_at=fetched_at)
    return recs


def _sign(env, rid, action="allow", signer="op"):
    with db.conn() as c:
        row = dict(c.execute("SELECT * FROM approval_requests WHERE id = ?", (rid,)).fetchone())
    sig = bs.sign_with_ssh_keygen(env["priv"], gov.approval_canonical(row, action), gov.NAMESPACE_APPROVAL)
    return gov.resolve_signed(rid, action, signer, sig)


# -- the licence data ---------------------------------------------------------------------------------------

def test_parser_keeps_only_the_licence_fields_for_the_asked_call_sign():
    recs = rl.parse_uls_zip(uls_zip([hd("QX0TST"), hd("QX9OTH")], [am("QX0TST", "G"), am("QX9OTH")]), {"qx0tst-10"})
    assert set(recs) == {"QX0TST"}
    r = recs["QX0TST"]
    assert r == {"call_sign": "QX0TST", "license_status": "A", "radio_service": "HA",
                 "expired_date": FUTURE, "cancellation_date": "", "operator_class": "G"}
    assert "SECRETNAME" not in json.dumps(recs) and "PRIVATE" not in json.dumps(recs)


def test_an_active_row_wins_over_older_history():
    recs = rl.parse_uls_zip(uls_zip([hd("QX0TST", "E", expired=PAST), hd("QX0TST")], [am("QX0TST")]), {"QX0TST"})
    assert recs["QX0TST"]["license_status"] == "A"


def test_active_licence_validates(env):
    load(uls_zip([hd("QX0TST")], [am("QX0TST")]))
    ok, why = rl.validate("QX0TST")
    assert ok and "active" in why


@pytest.mark.parametrize("row,expect", [
    (hd("QX0TST", status="E"), "not active"),
    (hd("QX0TST", status="C", cancelled=PAST), "not active"),
    (hd("QX0TST", expired=PAST), "expired"),
    (hd("QX0TST", cancelled=PAST), "cancelled"),
    (hd("QX0TST", service="ZA"), "not an amateur"),
])
def test_inactive_licences_fail_closed(env, row, expect):
    load(uls_zip([row], [am("QX0TST")]))
    ok, why = rl.validate("QX0TST")
    assert not ok and expect in why


def test_missing_operator_class_fails(env):
    load(uls_zip([hd("QX0TST")], []))
    assert not rl.validate("QX0TST")[0]


def test_unknown_call_sign_and_empty_store_fail(env):
    assert rl.validate("QX0TST") == (False, "QX0TST: not in the FCC ULS cache (run scripts/radio/uls-refresh.py)")
    load(uls_zip([hd("QX0TST")], [am("QX0TST")]))
    assert not rl.validate("QX1NOP")[0]
    assert not rl.validate("not a call")[0]


def test_stale_data_fails_after_fourteen_days(env):
    load(uls_zip([hd("QX0TST")], [am("QX0TST")]), fetched_at=time.time() - 13 * 86400)
    assert rl.validate("QX0TST")[0]
    load(uls_zip([hd("QX0TST")], [am("QX0TST")]), fetched_at=time.time() - 15 * 86400)
    ok, why = rl.validate("QX0TST")
    assert not ok and "days old" in why


def test_a_call_sign_dropped_from_the_file_is_forgotten(env):
    load(uls_zip([hd("QX0TST")], [am("QX0TST")]))
    rl.forget("QX0TST")
    assert not rl.validate("QX0TST")[0]


# -- the approval kind ----------------------------------------------------------------------------------------

def test_radio_tx_is_a_registered_kind_with_a_short_request_window():
    assert "radio-tx" in gov.APPROVAL_KINDS
    assert gov.approval_ttl("radio-tx") == 600 and gov.MAX_TTL_S["radio-tx"] == 1800


def test_no_request_without_a_valid_licence(env):
    with pytest.raises(gate_mod.GateError, match="not requested"):
        gate_mod.request("QX0TST", "direwolf", "2m", "packet", 60)


def test_request_rejects_bad_fields(env):
    load(uls_zip([hd("QX0TST")], [am("QX0TST")]))
    for args in (("QX0TST", "vara", "2m", "packet", 60), ("QX0TST", "direwolf", "two", "packet", 60),
                 ("QX0TST", "direwolf", "2m", "packet", 241)):
        with pytest.raises(Exception):
            gate_mod.request(*args)


def test_signed_allow_opens_one_unit_for_the_session_length_only(env):
    load(uls_zip([hd("QX0TST")], [am("QX0TST")]))
    rid = gate_mod.request("QX0TST", "direwolf", "2m", "packet", 30)["id"]
    assert not gate_mod.check("direwolf")[0]                         # pending is not a session
    _sign(env, rid, "allow")
    ok, why = gate_mod.check("direwolf")
    assert ok and why.startswith(f"ok {rid}")
    assert not gate_mod.check("pat")[0]                              # one unit only
    assert not gate_mod.check("direwolf", now=time.time() + 31 * 60)[0]   # the session ended
    assert gate_mod.check("direwolf", callsign="QX0TST-1")[0]
    assert not gate_mod.check("direwolf", callsign="QX9OTH")[0]      # the unit's call sign must match


def test_unit_start_rechecks_the_licence(env):
    load(uls_zip([hd("QX0TST")], [am("QX0TST")]))
    rid = gate_mod.request("QX0TST", "pat", "40m", "ardop", 60)["id"]
    _sign(env, rid, "allow")
    load(uls_zip([hd("QX0TST", status="C", cancelled=PAST)], [am("QX0TST")]))   # cancelled after signing
    ok, why = gate_mod.check("pat")
    assert not ok and "not active" in why


def test_allow_is_refused_when_the_licence_lapses_before_signing(env):
    load(uls_zip([hd("QX0TST")], [am("QX0TST")]))
    rid = gate_mod.request("QX0TST", "direwolf", "2m", "packet", 30)["id"]
    load(uls_zip([hd("QX0TST", status="E")], [am("QX0TST")]))
    with pytest.raises(gov.GovernanceError, match="not validated against FCC ULS"):
        _sign(env, rid, "allow")
    assert gov.approval_view(rid)["status"] == "pending"            # nothing changed
    _sign(env, rid, "deny")                                         # a deny always goes through
    assert gov.approval_view(rid)["status"] == "denied"


def test_allow_needs_the_call_sign_in_the_request(env):
    r = gov.create_approval("radio-tx-direwolf", json.dumps({"unit": "direwolf"}), kind="radio-tx",
                            requester="agent", ttl_seconds=300)
    with pytest.raises(gov.GovernanceError, match="names no call sign"):
        _sign(env, r["id"], "allow")


def test_an_agent_cannot_sign_a_radio_tx_request(env, tmp_path):
    load(uls_zip([hd("QX0TST")], [am("QX0TST")]))
    rid = gate_mod.request("QX0TST", "direwolf", "2m", "packet", 30, requester="ctdc-agent-x")["id"]
    apriv, apub = _key(tmp_path, "agentappr")
    db.board_signer_upsert("ctdc-agent-x", _key(tmp_path, "agentboard")[1], "agent@x", role="member", kind="agent")
    with pytest.raises(Exception):
        gov.approval_signer_upsert("ctdc-agent-x", apub)            # a non-human cannot even register an approval key
    with db.conn() as c:
        row = dict(c.execute("SELECT * FROM approval_requests WHERE id = ?", (rid,)).fetchone())
    sig = bs.sign_with_ssh_keygen(apriv, gov.approval_canonical(row, "allow"), gov.NAMESPACE_APPROVAL)
    with pytest.raises(gov.GovernanceError) as e:
        gov.resolve_signed(rid, "allow", "ctdc-agent-x", sig)
    assert e.value.status == 403
    assert not gate_mod.check("direwolf")[0]


def test_an_expired_request_cannot_be_signed(env):
    load(uls_zip([hd("QX0TST")], [am("QX0TST")]))
    rid = gate_mod.request("QX0TST", "direwolf", "2m", "packet", 30)["id"]
    with db.conn() as c:
        c.execute("UPDATE approval_requests SET expires_at = ? WHERE id = ?", (time.time() - 1, rid))
    with pytest.raises(gov.GovernanceError):
        _sign(env, rid, "allow")
    assert not gate_mod.check("direwolf")[0]


def test_the_gate_script_exits_nonzero_without_a_session(env):
    assert gate_mod.main(["check", "--unit", "fldigi"]) == 1
