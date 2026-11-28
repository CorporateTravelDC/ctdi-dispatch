"""scripts/device-release-gate.py (2026-11-28): a device's release key can only sign its own captive-portal release;
no answer within the time limit, or a refused signature, locks that device until the operator unlocks it."""
from __future__ import annotations

import importlib.util
import io
import os
import stat
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("drg", REPO / "scripts/device-release-gate.py")
g = importlib.util.module_from_spec(spec); spec.loader.exec_module(g)


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(g, "LOCK_DIR", tmp_path / "locks")
    (tmp_path / "tag.key").write_text(bytes(range(32)).hex() + "\n")
    monkeypatch.setattr(g, "TAG_KEY", tmp_path / "tag.key")
    pins = tmp_path / "pins.conf"
    pins.write_text("asus mkey:aaa111\nphone mkey:bbb222\ntablet mkey:ccc333\n")
    monkeypatch.setattr(g, "PINS", pins)
    machine = {"asus": "mkey:aaa111", "phone": "mkey:bbb222", "tablet": "mkey:ccc333"}
    real_release = g.release
    # every release in these tests comes from the device's own (synthetic) tailnet address and pinned machine
    monkeypatch.setattr(g, "release", lambda host, **kw: real_release(host, **{"client_ip": "100.64.0.11",
        "whois_runner": lambda cmd: '{"Node": {"Machine": "%s"}}' % machine[host], **kw}))
    sent = []
    return {"notify": lambda host, why: sent.append((host, why)), "sent": sent,
            "runner": lambda cmd: "already pending appr_1; sign with: x\n"}


class Stream(io.StringIO):
    def fileno(self):                       # select() on a pipe that has the data
        r, w = os.pipe(); os.write(w, self.getvalue().encode()); os.close(w); return r


def test_a_good_passphrase_signs_only_this_devices_request(env, monkeypatch, capsys):
    seen = []
    monkeypatch.setattr(g, "read_line", lambda t, stream=None: "the passphrase")
    rc = g.release("asus", runner=env["runner"], spawn=lambda rid, pw: seen.append((rid, pw)) or True, notify=env["notify"])
    assert rc == 0 and seen == [("appr_1", "the passphrase")] and env["sent"] == []
    assert capsys.readouterr().out.split() == ["ready", "signed"]
    assert "the passphrase" not in capsys.readouterr().out


def test_no_answer_locks_and_a_locked_device_is_refused(env, monkeypatch):
    monkeypatch.setattr(g, "read_line", lambda t, stream=None: None)
    assert g.release("phone", runner=env["runner"], spawn=lambda *a: True, notify=env["notify"]) == 4
    assert g.locked("phone") and env["sent"][0][0] == "phone" and "no response" in env["sent"][0][1]
    monkeypatch.setattr(g, "read_line", lambda t, stream=None: "anything")
    assert g.release("phone", runner=env["runner"], spawn=lambda *a: True, notify=env["notify"]) == 3


def test_a_refused_signature_locks(env, monkeypatch):
    monkeypatch.setattr(g, "read_line", lambda t, stream=None: "wrong")
    assert g.release("tablet", runner=env["runner"], spawn=lambda *a: False, notify=env["notify"]) == 5
    assert "refused" in g.locked("tablet")


def test_unlock_only_outside_a_device_key(env, monkeypatch, capsys):
    g.lock("asus", "test", env["notify"])
    monkeypatch.setenv("SSH_ORIGINAL_COMMAND", "release")
    assert g.main(["unlock", "asus"]) == 1 and g.locked("asus")
    monkeypatch.delenv("SSH_ORIGINAL_COMMAND")
    assert g.main(["unlock", "asus"]) == 0 and not g.locked("asus")


def test_the_forced_command_accepts_only_release_and_status(env, monkeypatch, capsys):
    monkeypatch.setenv("SSH_ORIGINAL_COMMAND", "bash -i")
    assert g.main(["asus"]) == 1
    capsys.readouterr()
    monkeypatch.setenv("SSH_ORIGINAL_COMMAND", "status")
    assert g.main(["asus"]) == 0 and capsys.readouterr().out.strip() == "open"
    monkeypatch.delenv("SSH_ORIGINAL_COMMAND")
    assert g.main(["asus"]) == 1                                          # not through ssh: refused


def _fake_approve(tmp_path, want):
    d = tmp_path / "repo" / "scripts"; d.mkdir(parents=True)
    f = d / "approve.sh"
    f.write_text(f"""#!/usr/bin/env bash
[[ -t 0 ]] || exit 9
read -r -p "Type ALLOW to sign this exact request as op: " a
[[ "$a" == ALLOW ]] || exit 1
read -r -s -p "Enter passphrase: " p </dev/tty
echo
[[ "$p" == "{want}" ]] && {{ echo ok; exit 0; }}
echo "incorrect passphrase supplied"; exit 2
""")
    f.chmod(f.stat().st_mode | stat.S_IXUSR)
    return tmp_path / "repo"


def test_sign_drives_the_real_prompts_in_a_pty(tmp_path, monkeypatch):
    monkeypatch.setattr(g, "REPO", _fake_approve(tmp_path, "s3cret"))
    assert g.sign("appr_1", "s3cret") is True
    assert g.sign("appr_1", "nope") is False


def test_the_silent_tailnet_pass_locks_on_a_wrong_machine_or_outside_the_tailnet(env, monkeypatch, capsys):
    monkeypatch.setattr(g, "read_line", lambda t, stream=None: "pw")
    other = lambda cmd: '{"Node": {"Machine": "mkey:zzz999"}}'
    assert g.release("asus", runner=env["runner"], spawn=lambda *a: True, notify=env["notify"], whois_runner=other) == 7
    assert "does not match" in g.locked("asus") and capsys.readouterr().out.split() == ["locked"]   # silent
    g.main(["unlock", "asus"])
    assert g.release("asus", runner=env["runner"], spawn=lambda *a: True, notify=env["notify"], client_ip="198.51.100.7") == 7
    assert "not from the tailnet" in g.locked("asus")


def test_an_unpinned_device_is_refused_without_a_lock(env, monkeypatch):
    assert g.release("laptop2", runner=env["runner"], spawn=lambda *a: True, notify=env["notify"]) == 6
    assert not g.locked("laptop2")


def test_pin_records_the_machine_key_without_printing_it(env, monkeypatch, capsys):
    st = '{"Peer": {"x": {"HostName": "newpad", "TailscaleIPs": ["100.64.0.13"]}}}'
    who = '{"Node": {"Machine": "mkey:0123456789abcdef"}}'
    run = lambda cmd: st if cmd[1] == "status" else who
    assert g.pin("newpad", runner=run) == 0
    out = capsys.readouterr().out
    assert "0123456789" not in out and "...abcdef" in out
    assert g.pinned("newpad") == "mkey:0123456789abcdef" and oct(g.PINS.stat().st_mode & 0o777) == "0o600"
    monkeypatch.setenv("SSH_ORIGINAL_COMMAND", "release")
    assert g.main(["pin", "newpad"]) == 1                                  # never through a device key


# -- 2026-11-28: the device is named only by its tag in pushes, board posts and listings ---------------------------
def test_the_lock_notice_and_the_listing_name_the_tag_never_the_device(env, monkeypatch, capsys):
    sent = []
    import types
    fake = types.SimpleNamespace(send=lambda topic, body, **kw: sent.append((kw["title"], body, kw["entity"])))
    board = []
    monkeypatch.setitem(sys.modules, "common.ntfy_push", fake)
    monkeypatch.setitem(sys.modules, "common.db", types.SimpleNamespace(
        board_insert=lambda **kw: board.append((kw["subject"], kw["body"]))))
    import common
    monkeypatch.setattr(common, "ntfy_push", fake, raising=False)
    monkeypatch.setattr(common, "db", sys.modules["common.db"], raising=False)
    g.lock("asus", "no answer within 10 min")                            # the real notice path
    t = g.tag_of("asus")
    assert sent and sent[0][0] == f"{t}: closed" and f"unlock {t}" in sent[0][1] and sent[0][2] == t
    assert "asus" not in repr(sent) and "asus" not in repr(board) and t in board[0][0]
    capsys.readouterr()
    assert g.main(["locks"]) == 0
    out = capsys.readouterr().out
    assert t in out and "asus" not in out


def test_unlock_takes_the_tag_or_the_name_and_a_miss_lists_tags(env, capsys):
    g.lock("asus", "test", env["notify"])
    g.lock("phone", "test", env["notify"])
    assert g.main(["unlock", g.tag_of("asus")]) == 0 and not g.locked("asus")
    assert g.main(["unlock", "PHONE"]) == 0 and not g.locked("phone")
    g.lock("tablet", "test", env["notify"])
    capsys.readouterr()
    g.main(["unlock", "laptop9"])
    out = capsys.readouterr().out
    assert "no locked device" in out and g.tag_of("tablet") in out and "tablet" not in out.replace(g.tag_of("tablet"), "")
    assert g.locked("tablet")


def test_the_gate_and_the_leak_watch_compute_the_same_tag():
    spec2 = importlib.util.spec_from_file_location("dlw_tag2", Path(__file__).resolve().parents[2] / "config/dns-leak-watch/dns_leak_watch.py")
    dl = importlib.util.module_from_spec(spec2); spec2.loader.exec_module(dl)
    k = bytes(range(32))
    for n in ("asus", "Phone", "office-pc"):
        assert g.tag_of(n, k) == dl.tag_of(n, k) and g.tag_of(n, b"") == dl.tag_of(n, b"")
