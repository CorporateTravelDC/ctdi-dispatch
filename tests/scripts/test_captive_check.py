"""config/captive (2026-12-01): captive-portal detection with neverssl.com as the trigger, and the device release
script's narrowed portal step. Synthetic hosts only (RFC 2606 .test)."""
from __future__ import annotations

import importlib.util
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
