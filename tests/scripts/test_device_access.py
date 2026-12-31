"""config/device-access/device_access.py (2026-11-28): the Tailscale-side firewall decisions and the rendered table.
Synthetic peers in the RFC 6598 range start (100.64.0.11-13) and machine keys that are not real."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("da", REPO / "config/device-access/device_access.py")
da = importlib.util.module_from_spec(spec); spec.loader.exec_module(da)
PINS = {"asus": {"machine": "mkey:a1", "role": "device"}, "phone": {"machine": "mkey:p1", "role": "device"},
        "desk": {"machine": "mkey:d1", "role": "admin"}}


def peer(host, ip, machine, nodekey="nodekey:x"):
    return {"host": host, "ips": [ip], "machine": machine, "nodekey": nodekey}


PEERS = [peer("asus", "100.64.0.11", "mkey:a1", "nodekey:a-old"), peer("phone", "100.64.0.12", "mkey:p1", "nodekey:p-old"),
         peer("desk", "100.64.0.13", "mkey:d1"), peer("stranger", "100.64.0.5", "mkey:zz")]


def conf(tmp_path, extra=""):
    """Every path under tmp_path (the defaults are root's /etc and /var/lib)."""
    return da.parse_conf(f"STATE_DIR={tmp_path}/s\nLOCK_DIR={tmp_path}/l\nPINS={tmp_path}/p\nREPORT={tmp_path}/r.json\n"
                         f"LEDGER={tmp_path}/ledger.json\nSIGNERS={tmp_path}/signers\nBOOT_TABLE={tmp_path}/boot.nft\n"
                         f"TS_API_TOKEN_FILE={tmp_path}/token\nLOCK_PIN={tmp_path}/no-pin\n"
                         f"TS_LOGIN_LIST={tmp_path}/no-login-list\n" + extra)


def st(**kw):
    s = {"pins": PINS, "locked": [], "passes": [], "lockdown": None}
    s.update(kw)
    return s


def test_normal_allows_pinned_and_the_allowlist_drops_strangers():
    d = da.decide(st(), PEERS, allowlist=True)
    assert d["allow"] == ["100.64.0.11", "100.64.0.12", "100.64.0.13"] and d["cut"] == [] and d["gate"] == []
    assert d["allowlist"] and any(p["host"] == "stranger" and "dropped (allowlist)" in p["state"] for p in d["peers"])
    assert not da.decide(st(), PEERS, allowlist=False)["allowlist"]


def test_a_locked_device_is_cut_off_and_only_it():
    d = da.decide(st(locked=["phone"]), PEERS, allowlist=False)
    assert d["cut"] == ["100.64.0.12"] and "100.64.0.11" in d["allow"]


def test_lockdown_gate_only_until_a_signed_pass_or_a_reauth():
    ld = {"start": 1, "nodekeys": {"asus": "nodekey:a-old", "phone": "nodekey:p-old", "desk": "nodekey:x"}}
    d = da.decide(st(lockdown=ld), PEERS, allowlist=False)
    assert d["gate"] == ["100.64.0.11", "100.64.0.12", "100.64.0.13"] and d["allow"] == []
    assert d["cut"] == ["100.64.0.5"] and d["allowlist"]                       # strangers dropped in a lockdown
    peers = [dict(p) for p in PEERS]; peers[0]["nodekey"] = "nodekey:a-new"   # asus re-authenticated
    d = da.decide(st(lockdown=ld, passes=["phone"]), peers, allowlist=False)
    assert d["allow"] == ["100.64.0.11", "100.64.0.12"] and d["gate"] == ["100.64.0.13"]
    assert da.decide(st(lockdown=ld), peers, allowlist=False, reauth_passes=False)["allow"] == []   # re-auth off


def test_a_pinned_name_on_another_machine_is_a_stranger():
    rogue = [peer("asus", "100.64.0.11", "mkey:not-the-pin")]
    d = da.decide(st(), rogue, allowlist=True)
    assert d["allow"] == [] and "a pinned NAME on another machine" in d["peers"][0]["state"]


def test_the_allowlist_never_resolves_to_nothing():
    d = da.decide(st(pins={}), [peer("x", "100.64.0.11", "mkey:q")], allowlist=True)
    assert not d["allowlist"] and "NOT applied" in d["notes"][0]


def test_rendered_table_order_and_sets():
    c = da.parse_conf("ALLOWLIST=yes\n")
    d = {"allow": ["100.64.0.11", "fd7a:115c:a1e0::11"], "cut": ["100.64.0.12"], "gate": ["100.64.0.13"], "allowlist": True}
    t = da.render(c, d)
    i = t.index("chain input_main")
    body = t[i:t.index("chain forward_main")]
    assert body.index("@cut4") < body.index("tcp dport 2242 accept") < body.index("@gate4 counter drop") \
        < body.index("established,related accept") < body.index("!= @allow4")
    assert "elements = { 100.64.0.12 }" in t and "!= @allow6" in t
    assert "!= @allow4" not in da.render(c, {**d, "allowlist": False})


def test_run_keeps_the_table_when_tailscale_cannot_be_read(tmp_path):
    c = conf(tmp_path)
    applied = []
    r = da.run(c, identity="box-1", peers_run=lambda cmd: (_ for _ in ()).throw(OSError("down")), nft=lambda t: applied.append(t) or True)
    assert r["ok"] is False and applied == [] and "previous table stays" in r["why"]


def test_run_applies_once_and_reports(tmp_path):
    (tmp_path / "p").write_text("asus mkey:a1\n")
    c = conf(tmp_path, "ALLOWLIST=yes\n")
    status = json.dumps({"Peer": {"a": {"HostName": "asus", "TailscaleIPs": ["100.64.0.11"]}}})
    who = json.dumps({"Node": {"Machine": "mkey:a1", "Key": "nodekey:a"}})
    run = lambda cmd: status if cmd[1] == "status" else who
    applied = []
    da.run(c, identity="box-1", peers_run=run, nft=lambda t: applied.append(t) or True)
    da.run(c, identity="box-1", peers_run=run, nft=lambda t: applied.append(t) or True)
    assert len(applied) == 1                                                     # unchanged: not reloaded
    rep = json.loads((tmp_path / "r.json").read_text())
    assert rep["ok"] and rep["allow"] == 1 and rep["allowlist"]


def test_units_and_installer():
    D = REPO / "config/device-access"
    assert "device_access.py run" in (D / "ctdc-devaccess.service").read_text()
    assert "OnUnitActiveSec=1min" in (D / "ctdc-devaccess.timer").read_text()
    p = (D / "ctdc-devaccess.path").read_text()
    assert "device-release-locks" in p and "passes" in p and "Unit=ctdc-devaccess.service" in p
    a = (D / "apply.sh").read_text()
    assert 'python3 "$HERE/' not in a and a.index('nft -c -f "$tmp"') < a.index("systemctl enable")


K = lambda c: "tlpub:" + c * 64
LOCK_OK = f"""Tailnet Lock is ENABLED.
This node is accessible under Tailnet Lock. Node signature:
SigKind: direct
This node's tailnet-lock key: {K('a')}
Trusted signing keys:
\t{K('a')}\t1\t(self)
\t{K('b')}\t1
"""


def test_lock_status_parses_and_matches_the_pin():
    st = da.lock_status(lambda cmd: LOCK_OK)
    assert st == {"enabled": True, "trusted": {K("a"), K("b")}, "self": K("a")}
    assert da.lock_problems({"pi5": K("a"), "asus": K("b")}, st) == []
    probs = da.lock_problems({"pi5": K("a"), "asus": K("c")}, st)
    assert probs == ["1 trusted signing key(s) not in the pin", "1 pinned signing key(s) no longer trusted"]
    assert all("tlpub" not in p for p in probs)                                  # counts, never key values
    off = da.lock_status(lambda cmd: "Tailnet Lock is NOT enabled.\n")
    assert "Tailnet Lock is not enabled" in da.lock_problems({"pi5": K("a")}, off)


def test_a_rogue_signer_starts_a_lockdown_once(tmp_path):
    (tmp_path / "p").write_text("asus mkey:a1\n")
    (tmp_path / "pin").write_text(f"# pin\npi5 {K('a')}\nasus {K('b')}\n")
    c = conf(tmp_path, f"LOCK_PIN={tmp_path}/pin\n")
    da.save_ledger(c, da.new_ledger(c, "box-1"))
    status = json.dumps({"Peer": {"a": {"HostName": "asus", "TailscaleIPs": ["100.64.0.11"]}}})
    who = json.dumps({"Node": {"Machine": "mkey:a1", "Key": "nodekey:a"}})
    peers_run = lambda cmd: status if cmd[1] == "status" else who
    notes = []
    rogue = LOCK_OK + f"\t{K('e')}\t1\n"
    r = da.run(c, identity="box-1", peers_run=peers_run, nft=lambda t: True, lock_run=lambda cmd: rogue, notify=lambda c_, t, *_: notes.append(t))
    ld = json.loads((tmp_path / "s/lockdown.json").read_text())
    assert ld["nodekeys"] == {"asus": "nodekey:a"} and "not in the pin" in ld["reason"]
    assert r["lockdown"] and r["gate"] == 1 and r["tailnet_lock"]["matches"] is False and len(notes) == 1
    da.run(c, identity="box-1", peers_run=peers_run, nft=lambda t: True, lock_run=lambda cmd: rogue, notify=lambda c_, t, *_: notes.append(t))
    assert len(notes) == 1                                                       # already in lockdown: once


def test_a_matching_signer_set_changes_nothing(tmp_path):
    (tmp_path / "pin").write_text(f"pi5 {K('a')}\nasus {K('b')}\n")
    c = conf(tmp_path, f"LOCK_PIN={tmp_path}/pin\n")
    da.save_ledger(c, da.new_ledger(c, "box-1"))
    r = da.run(c, identity="box-1", peers_run=lambda cmd: json.dumps({"Peer": {}}), nft=lambda t: True, lock_run=lambda cmd: LOCK_OK,
               notify=lambda *a: (_ for _ in ()).throw(AssertionError("no notice")))
    assert r["tailnet_lock"]["matches"] and not (tmp_path / "s/lockdown.json").exists()


# -- the firewall ledger, the box binding, the boot table and the edge (2026-11-28) --------------------------------
STATUS1 = json.dumps({"Peer": {"a": {"HostName": "asus", "TailscaleIPs": ["100.64.0.11"], "ID": "nAAAA1CNTRL"},
                               "z": {"HostName": "stranger", "TailscaleIPs": ["100.64.0.5"], "ID": "nZZZZ9CNTRL"}}})


def _peers_run(nodekey="nodekey:a"):
    def run(cmd):
        if cmd[1] == "status":
            return STATUS1
        return json.dumps({"Node": {"Machine": "mkey:a1" if cmd[-1] == "100.64.0.11" else "mkey:zz", "Key": nodekey}})
    return run


def _go(c, **kw):
    kw.setdefault("peers_run", _peers_run())
    kw.setdefault("nft", lambda t: True)
    kw.setdefault("notify", lambda *a: None)
    return da.run(c, identity=kw.pop("identity", "box-1"), **kw)


def test_a_lock_holds_at_the_firewall_until_a_verified_unlock(tmp_path):
    (tmp_path / "p").write_text("asus mkey:a1\n")
    (tmp_path / "l").mkdir(); (tmp_path / "l/asus").write_text("locked\n")
    c = conf(tmp_path)
    assert _go(c)["cut"] == 1
    (tmp_path / "l/asus").unlink()                                              # the gate's lock edited away
    r = _go(c, verify=lambda *a: False)
    assert r["cut"] == 1 and any("HELD at the firewall" in n for n in r["notes"])
    (tmp_path / "signers").write_text("op x\n")
    (tmp_path / "s/receipts").mkdir(parents=True)
    rec = {"id": "appr_1", "kind": "device-access", "requester": "operator:a", "expires_at": 9e9, "resolved_by": "op",
           "command": json.dumps({"host": "asus", "type": "device-access", "what": "unlock"}, sort_keys=True,
                                 separators=(",", ":")), "command_pattern": "device-access-unlock-asus",
           "reasoning": "", "resolution_sig": "QQ=="}
    (tmp_path / "s/receipts/unlock-asus").write_text(json.dumps(rec))
    assert _go(c, verify=lambda *a: False)["cut"] == 1                           # a bad signature counts for nothing
    r = _go(c, verify=lambda *a: True)
    assert r["cut"] == 0 and any("signed unlock verified" in n for n in r["notes"])
    (tmp_path / "l/asus").write_text("locked again\n"); _go(c); (tmp_path / "l/asus").unlink()
    assert _go(c, verify=lambda *a: True)["cut"] == 1                            # that receipt is used: no replay
    assert oct((tmp_path / "ledger.json").stat().st_mode & 0o777) == "0o600"


def test_a_lockdown_holds_passes_need_receipts_and_pins_freeze(tmp_path):
    (tmp_path / "p").write_text("asus mkey:a1\n")
    (tmp_path / "s/passes").mkdir(parents=True)
    (tmp_path / "s/lockdown.json").write_text(json.dumps({"start": 100, "nodekeys": {"asus": "nodekey:a"}}))
    c = conf(tmp_path)
    assert _go(c)["gate"] == 1
    (tmp_path / "s/passes/asus").write_text("pass\n")                           # a pass file without a receipt
    r = _go(c, verify=lambda *a: True)
    assert r["gate"] == 1 and any("without a verified receipt" in n for n in r["notes"])
    (tmp_path / "p").write_text("asus mkey:a1\nstranger mkey:zz admin\n")       # a new pin mid-lockdown
    r = _go(c)
    assert r["cut"] == 1 and any("pin change(s) ignored" in n for n in r["notes"])
    (tmp_path / "s/lockdown.json").unlink()                                     # the gate's record edited away
    r = _go(c, verify=lambda *a: False)
    assert r["lockdown"] and any("lockdown HELD" in n for n in r["notes"])


def test_a_migrated_or_cloned_install_starts_a_lockdown(tmp_path):
    (tmp_path / "p").write_text("asus mkey:a1\n")
    c = conf(tmp_path)
    da.save_ledger(c, da.new_ledger(c, "box-1"))
    sent = []
    assert not _go(c)["lockdown"]
    r = _go(c, identity="another-box", notify=lambda c_, t, *_: sent.append(t))
    assert r["lockdown"] and r["gate"] == 1 and "not on the box" in sent[0]
    assert "box-1" not in json.dumps(r) and "another-box" not in json.dumps(r)   # the identity is never reported


def test_a_missing_ledger_beside_a_lock_pin_starts_a_lockdown(tmp_path):
    (tmp_path / "p").write_text("asus mkey:a1\n")
    (tmp_path / "pin").write_text(f"pi5 {K('a')}\nasus {K('b')}\n")
    c = conf(tmp_path, f"LOCK_PIN={tmp_path}/pin\n")
    sent = []
    r = _go(c, lock_run=lambda cmd: LOCK_OK, notify=lambda c_, t, *_: sent.append(t))
    assert r["lockdown"] and "ledger is missing" in sent[0]


def test_box_identity_is_a_hash_of_the_sources(tmp_path):
    (tmp_path / "serial").write_bytes(b"10000000abcdef\0"); (tmp_path / "mid").write_text("0123\n")
    a = da.box_identity((str(tmp_path / "serial"), str(tmp_path / "mid")))
    assert len(a) == 64 and "abcdef" not in a
    assert da.box_identity((str(tmp_path / "none"),)) == ""


def test_the_boot_table_is_the_last_applied_one(tmp_path):
    (tmp_path / "p").write_text("asus mkey:a1\n")
    c = conf(tmp_path)
    _go(c, nft=lambda t: False)
    assert not (tmp_path / "boot.nft").exists()                                 # never a table that did not load
    applied = []
    _go(c, nft=lambda t: applied.append(t) or True)
    assert (tmp_path / "boot.nft").read_text() == applied[-1]
    assert oct((tmp_path / "boot.nft").stat().st_mode & 0o777) == "0o600"
    u = (REPO / "config/device-access/ctdc-devaccess-boot.service").read_text()
    assert "Before=tailscaled.service" in u and "nft -f /etc/ctdc-devaccess/boot.nft" in u


def test_the_edge_expires_a_locked_device_once_per_node_key(tmp_path, monkeypatch):
    (tmp_path / "p").write_text("asus mkey:a1\n")
    (tmp_path / "l").mkdir(); (tmp_path / "l/asus").write_text("locked\n")
    c = conf(tmp_path, "EDGE_EXPIRE=locked\n")
    calls = []
    post = lambda dev, tok: calls.append((dev, tok)) or 200
    assert _go(c, post=post)["edge"]["ok"] is False and calls == []              # no token file: nothing sent
    (tmp_path / "token").write_text("tskey-api-test\n"); (tmp_path / "token").chmod(0o644)
    monkeypatch.setattr(da.os, "geteuid", lambda: 0)
    st = (tmp_path / "token").lstat()
    monkeypatch.setattr(da.Path, "lstat", lambda self: type("S", (), {"st_mode": st.st_mode, "st_uid": 0})())
    assert da.read_token(tmp_path / "token") == ""                               # group/other readable: refused
    monkeypatch.undo()
    assert da.read_token(tmp_path / "token") == ""                               # not root-owned: refused
    monkeypatch.setattr(da, "read_token", lambda p: "tskey-api-test")
    r = _go(c, post=post)
    assert calls == [("nAAAA1CNTRL", "tskey-api-test")] and r["edge"]["expired_now"] == 1
    assert "tskey" not in json.dumps(r) and "tskey" not in (tmp_path / "ledger.json").read_text()
    _go(c, post=post)
    assert len(calls) == 1                                                       # once per node key
    _go(c, post=post, peers_run=_peers_run("nodekey:a-reauth"))
    assert len(calls) == 2                                                       # re-authenticated while locked: again


def test_edge_all_expires_strangers_only_in_a_lockdown(tmp_path, monkeypatch):
    (tmp_path / "p").write_text("asus mkey:a1\n")
    c = conf(tmp_path, "EDGE_EXPIRE=all\n")
    monkeypatch.setattr(da, "read_token", lambda p: "tskey-api-test")
    calls = []
    post = lambda dev, tok: calls.append(dev) or 200
    _go(c, post=post)
    assert calls == []                                                           # no lockdown, no lock: nothing
    (tmp_path / "s").mkdir(exist_ok=True)
    (tmp_path / "s/lockdown.json").write_text(json.dumps({"start": 1, "nodekeys": {}}))
    _go(c, post=post)
    assert calls == ["nZZZZ9CNTRL"]                                              # the unpinned peer, not asus


def test_the_installer_binds_and_enables_the_boot_table():
    a = (REPO / "config/device-access/apply.sh").read_text()
    assert a.index("bind --conf") < a.index('render --conf "$CONF"') < a.index("systemctl enable")
    assert "ctdc-devaccess-boot.service" in a and 'rm -f "$(get BOOT_TABLE)"' in a
    assert "read -r -s" in a and "tskey" not in a.split("edge_token()")[0]
    ex = (REPO / "config/device-access/devaccess.conf.example").read_text()
    c = da.parse_conf(ex)
    assert set(da.KEYS) <= {l.split("=", 1)[0] for l in ex.splitlines() if "=" in l and not l.startswith("#")}
    assert c["EDGE_EXPIRE"] == "no" and c["BIND"] == "yes"


def test_the_report_names_devices_by_tag_only(tmp_path):
    (tmp_path / "p").write_text("asus mkey:a1\n")
    (tmp_path / "tag.key").write_text(bytes(range(32)).hex())
    c = conf(tmp_path, f"TAG_KEY_FILE={tmp_path}/tag.key\n")
    _go(c)
    rep = (tmp_path / "r.json").read_text()
    t = da.tag_of("mkey:a1", bytes(range(32)))                                  # the machine-key tag, as the leak watch
    assert t in rep and "asus" not in rep and "stranger" not in rep


def test_root_release_takes_a_tag(tmp_path, capsys):
    (tmp_path / "tag.key").write_text(bytes(range(32)).hex())
    c = conf(tmp_path, f"TAG_KEY_FILE={tmp_path}/tag.key\n")
    led = da.new_ledger(c, "box-1"); led["locks"] = {"asus": {"since": 1}}
    da.save_ledger(c, led)
    (tmp_path / "devaccess.conf").write_text("\n".join(f"{k}={v}" for k, v in c.items() if k in da.KEYS) + "\n")
    capsys.readouterr()
    assert da.main(["release", "laptop9", "--conf", str(tmp_path / "devaccess.conf")]) == 1
    out = capsys.readouterr().out
    assert da.tag_of("asus", bytes(range(32))) in out and "asus" not in out
    assert da.main(["release", da.tag_of("asus", bytes(range(32))), "--conf", str(tmp_path / "devaccess.conf")]) == 0
    assert da.load_ledger(c)["locks"] == {}


def test_the_firewall_and_the_leak_watch_compute_the_same_tag():
    spec2 = importlib.util.spec_from_file_location("dlw_tag3", REPO / "config/dns-leak-watch/dns_leak_watch.py")
    dl = importlib.util.module_from_spec(spec2); spec2.loader.exec_module(dl)
    k = bytes(range(32))
    for n in ("asus", "Phone", "office-pc"):
        assert da.tag_of(n, k) == dl.tag_of(n, k) and da.tag_of(n, b"") == dl.tag_of(n, b"")


def test_peers_take_the_stable_node_id_when_whois_has_no_machine_key():
    status = json.dumps({"Peer": {"a": {"HostName": "asus", "ID": "nAbCdEf123CNTRL", "TailscaleIPs": ["100.64.0.11"]}}})
    who = json.dumps({"Node": {"StableID": "nAbCdEf123CNTRL", "Key": "nodekey:a"}})
    peers = da.tailnet_peers(lambda cmd: status if cmd[1] == "status" else who)
    assert peers[0]["machine"] == "nAbCdEf123CNTRL" and peers[0]["nodekey"] == "nodekey:a"


# -- 2026-11-28: the binding tripwire (keyed hash of node ID + node key per pinned device) ---------------------------
def _bind_setup(tmp_path):
    (tmp_path / "p").write_text("asus mkey:a1\n")
    (tmp_path / "tag.key").write_text(bytes(range(32)).hex())
    return conf(tmp_path, f"TAG_KEY_FILE={tmp_path}/tag.key\n")


def test_a_relogin_holds_only_that_device_until_a_signed_pass(tmp_path):
    c = _bind_setup(tmp_path)
    sent = []
    r = _go(c, notify=lambda c_, t, *_: sent.append(t))
    assert r["gate"] == 0 and not sent                                        # first sight: the binding is recorded
    led = json.loads((tmp_path / "ledger.json").read_text())
    assert "a1" not in json.dumps(led["bindings"]) and "nodekey" not in json.dumps(led["bindings"])   # hashes only
    r = _go(c, peers_run=_peers_run("nodekey:a-relogin"), notify=lambda c_, t, *_: sent.append(t))
    assert r["gate"] == 1 and not r["lockdown"] and any("re-logged in" in t for t in sent)
    assert (tmp_path / "s/rebind/asus").exists() and "asus" not in sent[0]   # the notice names the tag only
    _go(c, peers_run=_peers_run("nodekey:a-relogin"), notify=lambda c_, t, *_: sent.append(t))
    assert len([t for t in sent if "re-logged in" in t]) == 1                 # once
    r = _go(c, peers_run=_peers_run("nodekey:a-relogin"), verify=lambda *a: False)
    assert r["gate"] == 1                                                     # no verified pass: still held
    (tmp_path / "signers").write_text("op x\n")
    (tmp_path / "s/receipts").mkdir(parents=True, exist_ok=True)
    rec = {"id": "appr_p1", "kind": "device-access", "requester": "operator:a", "expires_at": 9e9, "resolved_by": "op",
           "command": json.dumps({"host": "asus", "type": "device-access", "what": "pass"}, sort_keys=True,
                                 separators=(",", ":")), "command_pattern": "device-access-pass-asus",
           "reasoning": "", "resolution_sig": "QQ=="}
    (tmp_path / "s/receipts/pass-asus").write_text(json.dumps(rec))
    r = _go(c, peers_run=_peers_run("nodekey:a-relogin"), verify=lambda *a: True)
    assert r["gate"] == 0 and not (tmp_path / "s/rebind/asus").exists()      # the new binding accepted
    r = _go(c, peers_run=_peers_run("nodekey:a-relogin"))
    assert r["gate"] == 0                                                     # and it stays accepted


def test_a_pinned_name_on_a_different_node_starts_a_lockdown(tmp_path):
    c = _bind_setup(tmp_path)
    _go(c)
    status = json.dumps({"Peer": {"x": {"HostName": "asus", "TailscaleIPs": ["100.64.0.12"], "ID": "nNEWNODE01CNTRL"}}})
    who = json.dumps({"Node": {"StableID": "nNEWNODE01CNTRL", "Key": "nodekey:new"}})
    sent = []
    r = _go(c, peers_run=lambda cmd: status if cmd[1] == "status" else who, notify=lambda c_, t, *_: sent.append(t))
    assert r["lockdown"] and r["cut"] == 1 and any("different Tailscale node" in t for t in sent)


def test_a_device_that_is_off_or_signed_out_for_days_is_never_held(tmp_path):
    # 2026-12-31 (operator): "the tablet is almost never on ... the laptop also can go a day or two without being
    # on. Those should not inherently lock it." The offline hold is retired.
    c = _bind_setup(tmp_path)
    _go(c, now=1000.0)
    status = json.dumps({"Peer": {"x": {"HostName": "asus", "TailscaleIPs": ["100.64.0.11"], "ID": "nA1", "Online": False}}})
    who = json.dumps({"Node": {"Machine": "mkey:a1", "Key": "nodekey:a"}})
    offline = lambda cmd: status if cmd[1] == "status" else who
    empty = lambda cmd: json.dumps({"Peer": {}})
    sent = []
    for k, run in enumerate((offline, empty, offline)):
        r = _go(c, peers_run=run, now=1000.0 + (k + 1) * 2 * 86400, notify=lambda c_, t, *_: sent.append(t))
        assert r["gate"] == 0 and not r["lockdown"]
    assert not sent and not (tmp_path / "s/rebind/asus").exists()
    assert "asus" not in (da.load_ledger(c).get("rebind") or {})
    r = _go(c, now=1000.0 + 7 * 86400)                                        # back after a week, same node key
    assert r["gate"] == 0 and not sent


def test_a_device_back_with_a_new_node_key_after_days_off_is_still_held(tmp_path):
    c = _bind_setup(tmp_path)
    _go(c, now=1000.0)
    empty = lambda cmd: json.dumps({"Peer": {}})
    _go(c, peers_run=empty, now=1000.0 + 3 * 86400)
    sent = []
    r = _go(c, peers_run=_peers_run("nodekey:a-relogin"), now=1000.0 + 4 * 86400,
            notify=lambda c_, t, *_: sent.append(t))
    assert r["gate"] == 1 and any("re-logged in" in t for t in sent)


def test_holds_from_the_retired_offline_rule_are_released_on_the_next_pass(tmp_path):
    c = _bind_setup(tmp_path)
    _go(c, now=1000.0)
    led = da.load_ledger(c)
    led["rebind"] = {"asus": {"since": 1000.0, "b": "", "why": "offline"}}
    led["offline"] = {"asus": {"since": 100.0, "why": "offline"}}
    da.save_ledger(c, led)
    (tmp_path / "s/rebind").mkdir(parents=True, exist_ok=True); (tmp_path / "s/rebind/asus").write_text("1\n")
    r = _go(c, now=2000.0)
    assert r["gate"] == 0 and any("offline hold released" in n for n in r["notes"])
    led = da.load_ledger(c)
    assert "asus" not in led["rebind"] and "offline" not in led and not (tmp_path / "s/rebind/asus").exists()


def test_offline_hold_minutes_is_still_parsed_so_an_old_config_loads():
    with pytest.raises(da.ConfError):
        da.parse_conf("OFFLINE_HOLD_MIN=abc\n")
    assert da.parse_conf("OFFLINE_HOLD_MIN=0\n")["OFFLINE_HOLD_MIN"] == "0"


def test_root_release_ends_a_relogin_hold(tmp_path):
    c = _bind_setup(tmp_path)
    _go(c)
    _go(c, peers_run=_peers_run("nodekey:a-relogin"))
    led = da.load_ledger(c); led["locks"]["asus"] = {"since": 1}; da.save_ledger(c, led)
    (tmp_path / "devaccess.conf").write_text("\n".join(f"{k}={v}" for k, v in c.items() if k in da.KEYS) + "\n")
    assert da.main(["release", "asus", "--conf", str(tmp_path / "devaccess.conf")]) == 0
    assert not da.load_ledger(c)["rebind"] and not (tmp_path / "s/rebind/asus").exists()
    assert _go(c, peers_run=_peers_run("nodekey:a-relogin"))["gate"] == 0


def test_root_release_ends_a_relogin_hold_with_no_lock(tmp_path, capsys):
    # 2026-12-06 (operator): the 12-03 outage case -- a re-login hold and NO lock; release used to search locks only
    c = _bind_setup(tmp_path)
    _go(c)
    sent = []
    _go(c, peers_run=_peers_run("nodekey:a-relogin"), notify=lambda c_, t, *_: sent.append(t))
    led = da.load_ledger(c)
    assert "asus" in led["rebind"] and not led.get("locks")
    tag = da.tag_of("mkey:a1", path=c["TAG_KEY_FILE"])
    assert any(f"apply.sh release {tag}" in t for t in sent)                 # the push names the tag ...
    (tmp_path / "devaccess.conf").write_text("\n".join(f"{k}={v}" for k, v in c.items() if k in da.KEYS) + "\n")
    assert da.main(["release", tag, "--conf", str(tmp_path / "devaccess.conf")]) == 0   # ... and that command works
    out = capsys.readouterr().out
    assert "re-login hold" in out and "asus" not in out and "mkey" not in out
    assert not da.load_ledger(c)["rebind"] and not (tmp_path / "s/rebind/asus").exists()
    assert _go(c, peers_run=_peers_run("nodekey:a-relogin"))["gate"] == 0
    assert da.main(["release", tag, "--conf", str(tmp_path / "devaccess.conf")]) == 1   # nothing left to release


def test_reauth_is_no_longer_a_pass_by_default():
    assert da.DEFAULTS["REAUTH_PASSES"] == "no"
    assert "REAUTH_PASSES=no" in (REPO / "config/device-access/devaccess.conf.example").read_text()


def test_a_stale_offline_node_with_a_pinned_name_does_not_start_a_lockdown(tmp_path):
    c = _bind_setup(tmp_path)
    _go(c)
    status = json.dumps({"Peer": {"a": {"HostName": "asus", "TailscaleIPs": ["100.64.0.11"]},
                                  "old": {"HostName": "asus", "TailscaleIPs": ["100.64.0.12"], "ID": "nOLDNODE01CNTRL",
                                          "Online": False}}})
    keys = {"100.64.0.11": {"Machine": "mkey:a1", "Key": "nodekey:a"}, "100.64.0.12": {"StableID": "nOLDNODE01CNTRL"}}
    r = _go(c, peers_run=lambda cmd: status if cmd[1] == "status" else json.dumps({"Node": keys[cmd[-1]]}))
    assert not r["lockdown"]


def test_a_lock_under_any_name_of_a_node_cuts_the_node():
    pins = {"phone-a": {"machine": "mkey:p1", "role": "device"}, "phone-b": {"machine": "mkey:p1", "role": "device"}}
    peers = [peer("phone-b", "100.64.0.12", "mkey:p1")]
    for locked_name in ("phone-a", "phone-b"):
        d = da.decide({"pins": pins, "locked": [locked_name], "passes": [], "lockdown": None}, peers, allowlist=False)
        assert d["cut"] == ["100.64.0.12"], locked_name


def test_gate_only_devices_reach_the_tailscale_login_hosts_and_nothing_else(tmp_path):
    # 2026-12-06 (operator): E-prep for REAUTH_ON_RETURN -- the login allow set is accepted after the cut drops and
    # ahead of the gate-only forward drop, both families; never in the input chain (that stays SSH-to-the-gate only)
    c = conf(tmp_path)
    ld = {"start": 1, "nodekeys": {"asus": "nodekey:a-old", "phone": "nodekey:p-old", "desk": "nodekey:x"}}
    d = da.decide(st(lockdown=ld, locked=["phone"]), PEERS, allowlist=False)
    t = da.render(c, d, login=(["203.0.113.5"], ["2001:db8::5"]))
    assert "set tslogin4 { type ipv4_addr; elements = { 203.0.113.5 }; }" in t
    assert "set tslogin6 { type ipv6_addr; elements = { 2001:db8::5 }; }" in t
    fwd = t[t.index("chain forward_main"):]
    a4 = fwd.index('ip saddr @gate4 ip daddr @tslogin4 tcp dport { 80, 443 } accept')
    a6 = fwd.index('ip6 saddr @gate6 ip6 daddr @tslogin6 tcp dport { 80, 443 } accept')
    assert fwd.index("ip saddr @cut4 counter drop") < a4 < fwd.index("ip saddr @gate4 counter drop")
    assert fwd.index("ip6 saddr @cut6 counter drop") < a6 < fwd.index("ip6 saddr @gate6 counter drop")
    assert "tslogin" not in t[t.index("chain input_main"):t.index("chain forward_main")]
    assert "set tslogin4 { type ipv4_addr; }" in da.render(c, d, login=([], []))        # empty: still valid


def test_login_list_is_read_from_the_leak_watch_file_never_local_entries(tmp_path):
    f = tmp_path / "tailscale-login.txt"
    f.write_text("# written by dns_leak_watch.py refresh-resolvers\n203.0.113.5\n2001:db8::5\n192.168.1.1\n100.64.0.5\n"
                 "10.x.x.x/8\nfe80::1\nnot-an-address\n")
    assert da.login_addrs(str(f)) == (["203.0.113.5"], ["2001:db8::5"])
    assert da.login_addrs(str(tmp_path / "missing")) == ([], [])
    c = conf(tmp_path, f"TS_LOGIN_LIST={f}\n")
    assert "elements = { 203.0.113.5 }" in da.render(c, da.decide(st(), PEERS, allowlist=False))
    assert da.DEFAULTS["TS_LOGIN_LIST"] == "/etc/ctdc-dnsleak/tailscale-login.txt"
    assert "TS_LOGIN_LIST=/etc/ctdc-dnsleak/tailscale-login.txt" in (REPO / "config/device-access/devaccess.conf.example").read_text()
    with pytest.raises(da.ConfError):
        conf(tmp_path, "TS_LOGIN_LIST=relative.txt\n")
