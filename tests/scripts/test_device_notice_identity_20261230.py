"""2026-12-30 (operator, after a re-login hold at 20:57Z went to the board only): every device-access notice carries
its own event key, the push identity is host AND event, and every notice is also emailed.

Before: the gate's notice sent detail={"host": "device-access"}, a constant, so the push policy's status class
suppressed every notice after the first one ever as "unchanged". Synthetic peers and machine keys only."""
from __future__ import annotations

import importlib.util
import json
import sys
import types
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("da_n", REPO / "config/device-access/device_access.py")
da = importlib.util.module_from_spec(spec); spec.loader.exec_module(da)
spec2 = importlib.util.spec_from_file_location("drg_n", REPO / "scripts/device-release-gate.py")
g = importlib.util.module_from_spec(spec2); spec2.loader.exec_module(g)

sys.path.insert(0, str(REPO / "src"))
from common import push_policy as pp, push_policy_registry as reg   # noqa: E402

STATUS1 = json.dumps({"Peer": {"a": {"HostName": "asus", "TailscaleIPs": ["100.64.0.11"], "ID": "nAAAA1CNTRL"}}})


def conf(tmp_path):
    (tmp_path / "p").write_text("asus mkey:a1\n")
    (tmp_path / "tag.key").write_text(bytes(range(32)).hex())
    return da.parse_conf(f"STATE_DIR={tmp_path}/s\nLOCK_DIR={tmp_path}/l\nPINS={tmp_path}/p\nREPORT={tmp_path}/r.json\n"
                         f"LEDGER={tmp_path}/ledger.json\nSIGNERS={tmp_path}/signers\nBOOT_TABLE={tmp_path}/boot.nft\n"
                         f"TS_API_TOKEN_FILE={tmp_path}/token\nLOCK_PIN={tmp_path}/no-pin\nTAG_KEY_FILE={tmp_path}/tag.key\n")


def peers_run(nodekey):
    def run(cmd):
        if cmd[1] == "status":
            return STATUS1
        return json.dumps({"Node": {"Machine": "mkey:a1" if cmd[-1] == "100.64.0.11" else "mkey:zz", "Key": nodekey}})
    return run


def go(c, nodekey, sent):
    return da.run(c, identity="box-1", peers_run=peers_run(nodekey), nft=lambda t: True,
                  notify=lambda c_, t, *ev: sent.append((t, ev[0] if ev else "")))


def test_a_relogin_hold_notice_names_its_own_event(tmp_path):
    c = conf(tmp_path)
    sent = []
    go(c, "nodekey:a-old", sent)
    go(c, "nodekey:a-relogin", sent)
    holds = [(t, ev) for t, ev in sent if "re-logged in" in t]
    assert len(holds) == 1
    ev = holds[0][1]
    assert ev.startswith("rebind:dev-") and ev.rsplit(":", 1)[1].isdigit()
    assert "asus" not in ev and "mkey" not in ev                         # tag only, never the device name or key
    assert g.EVENT_RE.fullmatch(ev)                                      # the gate accepts it as an event key


def test_notice_passes_the_event_to_the_gate(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(da.subprocess, "run", lambda cmd, **kw: seen.append(cmd))
    da._notice({"OWNER": "op", "GATE": "/x/gate"}, "text one", "rebind:dev-0011223344:1767128230")
    da._notice({"OWNER": "op", "GATE": "/x/gate"}, "text two")
    assert seen[0][-3:] == ["notice", "text one", "rebind:dev-0011223344:1767128230"]
    assert seen[1][-2:] == ["notice", "text two"]                        # an old caller: no event argument


def _fake_common(monkeypatch):
    pushes, board = [], []
    fake = types.SimpleNamespace(send=lambda topic, body, **kw: pushes.append(kw) or True)
    fdb = types.SimpleNamespace(board_insert=lambda **kw: board.append(kw))
    monkeypatch.setitem(sys.modules, "common.ntfy_push", fake)
    monkeypatch.setitem(sys.modules, "common.db", fdb)
    import common
    monkeypatch.setattr(common, "ntfy_push", fake, raising=False)
    monkeypatch.setattr(common, "db", fdb, raising=False)
    return pushes, board


def test_gate_notice_emails_and_keys_on_the_event(monkeypatch):
    pushes, board = _fake_common(monkeypatch)
    monkeypatch.delenv("SSH_ORIGINAL_COMMAND", raising=False)
    assert g.main(["notice", "dev-0011223344: HELD", "rebind:dev-0011223344:1767128230"]) == 0
    assert g.main(["notice", "dev-0011223344: HELD", "not a key; rm -rf"]) == 0       # a bad key: the text's hash
    assert g.main(["notice", "older caller"]) == 0
    assert all(p["email"] is True for p in pushes) and len(board) == 3
    evs = [p["detail"]["event"] for p in pushes]
    assert evs[0] == "rebind:dev-0011223344:1767128230"
    assert evs[1].startswith("text:") and evs[2].startswith("text:") and evs[1] != evs[2]
    assert all(p["detail"]["host"] == "device-access" for p in pushes)


def test_gate_lock_push_emails_and_has_an_event(monkeypatch, tmp_path):
    pushes, _ = _fake_common(monkeypatch)
    monkeypatch.setattr(g, "dev_tag", lambda host: "dev-0011223344")
    g._notify("asus", "no answer within 10 min")
    assert pushes[0]["email"] is True and pushes[0]["detail"]["event"].startswith("lock:dev-0011223344:")


def test_two_holds_have_two_identities():
    rule = reg.resolve("platform_ops", "device_release_locked")
    assert rule.cls == "status" and set(rule.identity) == {"host", "event"}
    a = pp._identity(rule, {"host": "device-access", "event": "rebind:dev-0011223344:1767128230"})
    b = pp._identity(rule, {"host": "device-access", "event": "rebind:dev-0011223344:1769720230"})
    assert pp._hash(a) != pp._hash(b)                                    # a second hold is never "unchanged"
