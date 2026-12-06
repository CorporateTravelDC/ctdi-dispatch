"""config/captive (2026-12-01): captive-portal detection with neverssl.com as the trigger, and the device release
script's narrowed portal step. Synthetic hosts only (RFC 2606 .test)."""
from __future__ import annotations

import importlib.util
import os
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
D = REPO / "config/captive"
spec = importlib.util.spec_from_file_location("captive_check", D / "captive_check.py")
cc = importlib.util.module_from_spec(spec); spec.loader.exec_module(cc)


def test_the_neverssl_page_is_open():
    assert cc.classify(200, "", "<title>NeverSSL - Connecting ...</title>")[0] == "open"
    assert cc.classify(301, "http://www.neverssl.com/online", "")[0] == "open"


def test_a_redirect_elsewhere_is_a_portal_and_names_its_host():
    assert cc.classify(302, "http://portal.example.test/login?x=1", "") == (
        "captive", "portal.example.test", "http://portal.example.test/login?x=1")
    assert cc.classify(302, "http://neverssl.com.evil.test/", "")[0] == "captive"


def test_a_page_in_place_is_a_portal():
    st, host, _ = cc.classify(200, "", "<meta http-equiv='refresh' content='0;url=https://wifi.example.test/start'>")
    assert st == "captive" and host == "wifi.example.test"
    assert cc.classify(200, "", "<html>Welcome</html>")[0] == "captive"


def test_no_answer():
    assert cc.classify(None, "", "")[0] == "no-answer"


def test_tunnels_and_bridges_are_not_uplinks():
    for i in ("lo", "tailscale0", "podman0", "veth1a2b"):
        assert cc.SKIP.match(i)
    assert not cc.SKIP.match("end0") and not cc.SKIP.match("wld0")


def test_units_check_as_unbound_and_notify_as_the_operator():
    s = (D / "ctdc-captive-check.service").read_text()
    assert "User=unbound" in s and "OnFailure=ctdc-captive-notify.service" in s
    assert "User=corporatetraveldc" in (D / "ctdc-captive-notify.service").read_text()
    assert "OnUnitActiveSec=5min" in (D / "ctdc-captive-check.timer").read_text()


def test_the_trigger_and_installer_parse():
    for f in ("98-ctdc-captive-check", "apply.sh"):
        assert subprocess.run(["bash", "-n", str(D / f)]).returncode == 0


def test_the_device_portal_step_opens_only_neverssl_and_the_portal():
    s = (REPO / "config/dns-leak-watch/devices/ctdc-release").read_text()
    assert "resolvectl domain \"$WIFI\" '~neverssl.com'" in s
    assert s.count("resolvectl domain \"$WIFI\" '~.'") == 1          # only behind the typed "all"
    assert 'if [[ "$(box)" == all ]]' in s
    assert subprocess.run(["bash", "-n", str(REPO / "config/dns-leak-watch/devices/ctdc-release")]).returncode == 0


# ---- 2026-12-06 (operator): ctdc-release after the 12-03 re-auth outage -------------------------------------------
REL = REPO / "config/dns-leak-watch/devices/ctdc-release"


def test_release_copies_the_coproc_fds_and_never_reads_gate_after():
    s = REL.read_text()
    start = s.index("coproc GATE")
    after = s[start:]
    assert 'exec {gin}<&"${GATE[0]}" {gout}>&"${GATE[1]}"' in after
    tail = after[after.index("exec {gin}"):].split("\n", 1)[1]
    assert "GATE[" not in tail                                       # only the copies are used once ssh may be gone
    assert 'read -r -t 630 line <&"$gin"' in tail and '>&"$gout"' in tail and "exec {gout}>&-" in tail


def test_release_has_a_gate_only_path_before_the_portal_steps():
    s = REL.read_text()
    assert "gate_up() {" in s and "PreferredAuthentications=none" in s and "BatchMode=yes" in s
    assert s.index("if gate_up; then") < s.index("elif ! reach; then") < s.index('pw="$(box)"')
    assert "| grep -q" not in s[s.index("gate_up() {"):s.index("if gate_up; then")]   # pipefail would hide a match


def test_release_finds_the_uplink_in_both_families_and_refuses_without_one():
    s = REL.read_text()
    assert "ip -4 route show default table main" in s and "ip -6 route show default table main" in s
    assert s.index('if [[ -z "$WIFI" ]]; then') < s.index('nmcli -g DHCP4.OPTION device show "$WIFI"')
    assert "no uplink interface" in s and "DHCP6.OPTION" in s


def _stubbed_release(tmp_path, gate_answers: bool):
    """Run the device script with stub commands only (no network, no sudo, no real key): synthetic box name."""
    b = tmp_path / "bin"; b.mkdir()
    calls = tmp_path / "calls"
    def stub(name, body):
        (b / name).write_text(f"#!/usr/bin/env bash\necho {name} \"$*\" >> {calls}\n{body}\n")
        (b / name).chmod(0o755)
    gate = 'echo "Permission denied (publickey)." >&2' if gate_answers else 'echo "Connection timed out" >&2'
    stub("ssh", f'case "$*" in *PreferredAuthentications=none*) {gate}; exit 255 ;; esac\nexit 255')   # the gate: gone at once
    for name in ("tailscale", "sudo", "nmcli", "curl", "xdg-open"):
        stub(name, "exit 1")
    stub("ip", "exit 0")                                             # no default route in either family
    assert all(os.access(b / n, os.X_OK) for n in ("ssh", "tailscale", "sudo", "nmcli", "curl", "xdg-open", "ip"))
    (tmp_path / "k").write_text("not a key\n")
    (tmp_path / "conf").write_text(f"BOX=box.example.test\nKEY={tmp_path / 'k'}\nCHECK={tmp_path / 'no-check'}\n")
    env = {"PATH": f"{b}:/usr/bin:/bin", "HOME": str(tmp_path), "CTDC_RELEASE_CONF": str(tmp_path / "conf"),
           "XDG_CACHE_HOME": str(tmp_path / "cache")}
    r = subprocess.run(["bash", str(REL)], env=env, capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
    log = (tmp_path / "cache/ctdc-release.log").read_text() if (tmp_path / "cache/ctdc-release.log").exists() else ""
    return r, log, calls.read_text() if calls.exists() else ""


def test_release_gate_only_run_survives_an_early_ssh_exit(tmp_path):
    r, log, calls = _stubbed_release(tmp_path, gate_answers=True)
    assert "unbound variable" not in r.stderr and r.returncode == 1
    assert log.rstrip().endswith("no answer")
    lines = calls.splitlines()
    assert not [l for l in lines if l.startswith(("sudo ", "curl ", "xdg-open ", "tailscale "))]   # no portal steps
    assert not [l for l in lines if l.startswith("nmcli") and "device show" in l]
    assert any("PreferredAuthentications=none" in l for l in lines) and lines[-1].endswith(" release")


def test_release_without_an_uplink_refuses_cleanly(tmp_path):
    r, log, calls = _stubbed_release(tmp_path, gate_answers=False)
    assert r.returncode == 1 and "no uplink interface" in r.stderr and "unbound variable" not in r.stderr
    assert log.rstrip().endswith("no uplink") and "device show" not in calls
    assert not [l for l in calls.splitlines() if l.startswith("sudo ") or l.endswith(" release")]
