"""tests/scripts/test_release_sshd.py -- the release gate's own sshd (2026-11-29): only gate lines enter the root key list,
the ForceCommand runs the gate only for the key that authenticated, and the listener refuses to start without a tailnet
address. Synthetic keys and documentation-range / synthetic tailnet addresses only."""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("release_sshd", ROOT / "config/device-release-sshd/release_sshd.py")
rs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rs)

GATE = "/opt/example/scripts/device-release-gate.sh"
K1 = "AAAAC3NzaC1lZDI1NTE5AAAAIAbcdefghijklmnopqrstuvwxyz0123456789ABCD"
K2 = "AAAAC3NzaC1lZDI1NTE5AAAAIZyxwvutsrqponmlkjihgfedcba9876543210WXYZ"
SK = "AAAAGnNrLXNzaC1lZDI1NTE5QG9wZW5zc2guY29tAAAAIQRSTUVWXYZabcdefghij"


def test_make_line_shapes():
    assert rs.make_line("phone-a", f"ssh-ed25519 {K1} ctdc-release-phone", GATE) == \
        f'restrict,command="{GATE} phone-a" ssh-ed25519 {K1} ctdc-release-phone'
    sk = rs.make_line("laptop-a", f"sk-ssh-ed25519@openssh.com {SK}", GATE)
    assert sk.startswith("restrict,verify-required,") and rs.parse_line(sk, GATE)["verify_required"]


@pytest.mark.parametrize("bad", ["ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAABAQ", "", "ssh-ed25519", "ssh-ed25519 short",
                                 f"ssh-ed25519 {K1}\nssh-ed25519 {K2}"])
def test_make_line_refuses_other_keys(bad):
    with pytest.raises(rs.KeyError_):
        rs.make_line("phone-a", bad if "\n" not in bad else bad.replace("\n", " ;"), GATE)


def test_bad_host_refused():
    with pytest.raises(rs.KeyError_):
        rs.make_line("bad host;rm", f"ssh-ed25519 {K1}", GATE)


def test_sync_copies_only_gate_lines(tmp_path):
    src = tmp_path / "authorized_keys"
    src.write_text("\n".join([
        f"ssh-ed25519 {K2} ordinary-login",                                   # an ordinary key: never copied
        f'command="{GATE} phone-a" ssh-ed25519 {K2}',                         # no restrict: never copied
        f'restrict,command="/tmp/other.sh phone-a" ssh-ed25519 {K2}',         # another command: never copied
        f'restrict,command="{GATE} phone-a" ssh-ed25519 {K1} ctdc-release-phone',
        f'restrict,command="{GATE} phone-a; id" ssh-ed25519 {K2}',            # injection: never copied
    ]) + "\n")
    dst = tmp_path / "keys"
    assert rs.sync(src, dst, GATE) == ["phone-a (file)"]
    body = dst.read_text()
    assert body.count("\n") == 1 and K1 in body and K2 not in body
    assert oct(dst.stat().st_mode & 0o777) == "0o644"


def test_add_replaces_the_same_kind_and_refuses_reuse(tmp_path):
    dst = tmp_path / "keys"
    rs.add("phone-a", f"ssh-ed25519 {K1}", dst, GATE)
    rs.add("phone-a", f"ssh-ed25519 {K2}", dst, GATE)
    assert [e["key"] for e in rs.read_lines(dst, GATE)] == [K2]
    with pytest.raises(rs.KeyError_):
        rs.add("tablet-a", f"ssh-ed25519 {K2}", dst, GATE)


def test_a_laptop_holds_one_file_key_and_one_fido_key(tmp_path):
    dst = tmp_path / "keys"
    rs.add("laptop-a", f"ssh-ed25519 {K1} ctdc-release-laptop", dst, GATE)
    rs.add("laptop-a", f"sk-ssh-ed25519@openssh.com {SK} ctdc-release-laptop-sk", dst, GATE)
    rs.add("phone-a", f"ssh-ed25519 {K2}", dst, GATE)
    got = {(e["host"], e["kind"], e["comment"]) for e in rs.read_lines(dst, GATE)}
    assert got == {("laptop-a", "file", "ctdc-release-laptop"), ("laptop-a", "fido", "ctdc-release-laptop-sk"),
                   ("phone-a", "file", "")}
    assert rs.remove("laptop-a", "file", dst, GATE) == 1
    assert {(e["host"], e["kind"]) for e in rs.read_lines(dst, GATE)} == {("laptop-a", "fido"), ("phone-a", "file")}
    assert rs.remove("laptop-a", None, dst, GATE) == 1
    assert rs.remove("phone-a", "no-such-comment", dst, GATE) == 0
    with pytest.raises(rs.KeyError_):
        rs.remove("phone-a", "bad;comment", dst, GATE)


def test_two_keys_of_one_kind_for_one_device_are_refused(tmp_path):
    dst = tmp_path / "keys"
    dst.write_text(f'restrict,command="{GATE} laptop-a" ssh-ed25519 {K1}\n'
                   f'restrict,command="{GATE} laptop-a" ssh-ed25519 {K2}\n')
    with pytest.raises(rs.KeyError_):
        rs.write_lines(dst, rs.read_lines(dst, GATE))


SK2 = "AAAAGnNrLXNzaC1lZDI1NTE5QG9wZW5zc2guY29tAAAAIQZYXWVUTSRQPONMLKjihgf"
SK3 = "AAAAGnNrLXNzaC1lZDI1NTE5QG9wZW5zc2guY29tAAAAIQabcdeABCDEfghijKLMNOP"


def test_two_fido_keys_plus_a_file_key_per_device(tmp_path):
    dst = tmp_path / "keys"
    rs.add("laptop-a", f"ssh-ed25519 {K1} rel-laptop", dst, GATE)
    rs.add("laptop-a", f"sk-ssh-ed25519@openssh.com {SK} rel-laptop-sk", dst, GATE)
    rs.add("laptop-a", f"sk-ssh-ed25519@openssh.com {SK2} rel-laptop-sk2", dst, GATE)
    with pytest.raises(rs.KeyError_):                       # a third FIDO key: remove one first
        rs.add("laptop-a", f"sk-ssh-ed25519@openssh.com {SK3} rel-laptop-sk3", dst, GATE)
    rs.add("laptop-a", f"sk-ssh-ed25519@openssh.com {SK3} rel-laptop-sk2", dst, GATE)   # same comment: replaces
    fido = sorted((e["comment"], e["key"]) for e in rs.read_lines(dst, GATE) if e["kind"] == "fido")
    assert fido == [("rel-laptop-sk", SK), ("rel-laptop-sk2", SK3)]
    assert rs.remove("laptop-a", "rel-laptop-sk", dst, GATE) == 1
    assert len(rs.read_lines(dst, GATE)) == 2


def test_three_fido_lines_in_a_list_are_refused(tmp_path):
    dst = tmp_path / "keys"
    dst.write_text("".join(f'restrict,verify-required,command="{GATE} laptop-a" sk-ssh-ed25519@openssh.com {k}\n'
                           for k in (SK, SK2, SK3)))
    with pytest.raises(rs.KeyError_):
        rs.write_lines(dst, rs.read_lines(dst, GATE))


def test_force_maps_both_laptop_keys_to_the_laptop(tmp_path):
    keys = (f'restrict,command="{GATE} laptop-a" ssh-ed25519 {K1}\n'
            f'restrict,verify-required,command="{GATE} laptop-a" sk-ssh-ed25519@openssh.com {SK}\n')
    for line in (f"publickey ssh-ed25519 {K1}", f"publickey sk-ssh-ed25519@openssh.com {SK}"):
        rc, ran = _force(tmp_path, line, keys)
        assert ran == [[GATE, "laptop-a"]], line


def test_a_foreign_line_makes_the_whole_list_refused(tmp_path):
    dst = tmp_path / "keys"
    dst.write_text(f'restrict,command="{GATE} phone-a" ssh-ed25519 {K1}\nssh-ed25519 {K2} sneaked-in\n')
    with pytest.raises(rs.KeyError_):
        rs.read_lines(dst, GATE)


def _force(tmp_path, auth_line, keys_text, user="corporatetraveldc"):
    kd = tmp_path / "keysdir"
    kd.mkdir(exist_ok=True)
    (kd / user).write_text(keys_text)
    auth = tmp_path / "auth"
    auth.write_text(auth_line + "\n")
    ran = []
    rc = rs.force(env={"SSH_USER_AUTH": str(auth), "USER": user}, gate=GATE,
                  execv=lambda path, argv: ran.append(argv), keys_dir=kd)
    return rc, ran


def test_force_runs_the_gate_for_the_authenticated_key_only(tmp_path):
    keys = (f'restrict,command="{GATE} phone-a" ssh-ed25519 {K1}\n'
            f'restrict,command="{GATE} tablet-a" ssh-ed25519 {K2}\n')
    rc, ran = _force(tmp_path, f"publickey ssh-ed25519 {K2}", keys)
    assert ran == [[GATE, "tablet-a"]]


def test_force_refuses_unknown_key(tmp_path, capsys):
    rc, ran = _force(tmp_path, f"publickey ssh-ed25519 {K2}", f'restrict,command="{GATE} phone-a" ssh-ed25519 {K1}\n')
    assert rc == 1 and ran == [] and "refused" in capsys.readouterr().out


def test_force_refuses_a_tampered_list(tmp_path):
    rc, ran = _force(tmp_path, f"publickey ssh-ed25519 {K2}",
                     f'restrict,command="{GATE} phone-a" ssh-ed25519 {K1}\nssh-ed25519 {K2} sneaked-in\n')
    assert rc == 1 and ran == []


def test_force_refuses_missing_or_odd_auth_info(tmp_path):
    keys = f'restrict,command="{GATE} phone-a" ssh-ed25519 {K1}\n'
    for line in ("", "password", f"keyboard-interactive ssh-ed25519 {K1}", f"publickey ssh-rsa {K1}"):
        rc, ran = _force(tmp_path, line, keys)
        assert rc == 1 and ran == [], line
    rc = rs.force(env={"USER": "corporatetraveldc"}, gate=GATE, execv=lambda *a: None, keys_dir=tmp_path)
    assert rc == 1


def test_force_refuses_odd_account_names(tmp_path):
    rc, ran = _force(tmp_path, f"publickey ssh-ed25519 {K1}", f'restrict,command="{GATE} phone-a" ssh-ed25519 {K1}\n',
                     user="../root")
    assert rc == 1 and ran == []


def test_known_accepts_only_real_tailnet_devices():
    import json
    st = json.dumps({"Self": {"HostName": "box-a", "DNSName": "box-a.example.ts.net."},
                     "Peer": {"k1": {"HostName": "Laptop-A", "DNSName": "laptop-a.example.ts.net."},
                              "k2": {"HostName": "localhost", "DNSName": "phone-a.example.ts.net."}}})
    run = lambda cmd: st
    assert rs.known("laptop-a", run) and rs.known("phone-a", run)
    assert not rs.known("laptop-a-sk", run)
    assert rs.tailnet_hosts("not json") == set()


def test_listen_tailnet_only_and_never_empty():
    fake = {("tailscale", "ip", "-4"): "100.64.0.11\n", ("tailscale", "ip", "-6"): "fd7a:115c:a1e0::11\n"}
    ips = rs.tailnet_ips(lambda cmd: fake[tuple(cmd)])
    assert rs.listen_conf(2242, ips) == "ListenAddress 100.64.0.11:2242\nListenAddress [fd7a:115c:a1e0::11]:2242\n"
    assert rs.tailnet_ips(lambda cmd: "192.0.2.10\n") == []          # never a non-tailnet address
    with pytest.raises(rs.KeyError_):
        rs.listen_conf(2242, [])


def test_sshd_config_and_unit_hold_the_locks():
    cfg = (ROOT / "config/device-release-sshd/sshd_config").read_text()
    assert "MaxAuthTries 6" in cfg
    for need in ("ForceCommand /usr/bin/python3 /usr/local/libexec/ctdc-release-sshd/release_sshd.py force",
                 "ExposeAuthInfo yes", "AuthorizedKeysFile /etc/ctdc-release-sshd/keys/%u", "PermitTTY no",
                 "DisableForwarding yes", "PasswordAuthentication no", "PermitRootLogin no", "AllowUsers corporatetraveldc",
                 "Include /etc/ctdc-release-sshd/listen.conf"):
        assert need in cfg, need
    assert "ListenAddress" not in cfg.replace("listen.conf", "")   # addresses only from listen.conf
    unit = (ROOT / "config/device-release-sshd/ctdc-release-sshd.service").read_text()
    assert unit.index("release_sshd.py listen") < unit.index("sshd -t") < unit.index("ExecStart=/usr/sbin/sshd -D")


def test_device_script_and_firewall_use_the_gate_port():
    dev = (ROOT / "config/dns-leak-watch/devices/ctdc-release").read_text()
    assert 'ssh -p "$PORT" "${KEYS[@]}"' in dev and "PORT=2242" in dev
    assert "tr -cd 'A-Za-z0-9._/:@~,-'" in dev      # KEY may list two keys, comma-separated
    import importlib.util as u
    s = u.spec_from_file_location("da", ROOT / "config/device-access/device_access.py")
    da = u.module_from_spec(s)
    s.loader.exec_module(da)
    assert da.parse_conf("")["SSH_PORT"] == 2242
