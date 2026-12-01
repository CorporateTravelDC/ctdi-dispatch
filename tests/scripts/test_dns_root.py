"""config/dns-root (2026-12-01): the root-zone checks refuse damaged files, the drop-in carries the operator's cache
settings, and the timer runs every 6 hours. Synthetic zone content only (no real signatures)."""
from __future__ import annotations

import importlib.util
import re
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
D = REPO / "config/dns-root"
spec = importlib.util.spec_from_file_location("ctdc_root_zone", D / "ctdc-root-zone.py")
rz = importlib.util.module_from_spec(spec); spec.loader.exec_module(rz)
SERIAL = 2026120100


def zone(serial=SERIAL, zonemd_serial=None, signed=True, servers=13, pad=1_100_000, first_soa=True):
    soa = f".\t86400\tIN\tSOA\ta.root-servers.net. nstld.verisign-grs.com. {serial} 1800 900 604800 86400\n"
    body = []
    if signed:
        body.append(".\t86400\tIN\tRRSIG\tSOA 8 0 86400 20261214050000 20261201040000 1 . c3ludGhldGlj\n")
    body += [f".\t518400\tIN\tNS\t{chr(97 + i)}.root-servers.net.\n" for i in range(servers)]
    body.append(f".\t86400\tIN\tZONEMD\t{zonemd_serial or serial} 1 1 {'0' * 96}\n")
    body.append("example.\t172800\tIN\tTXT\t\"" + "x" * 200 + "\"\n")
    text = (soa + "".join(body)) if first_soa else ("".join(body) + soa)
    while len(text) < pad:
        text += "test.\t172800\tIN\tNS\tns.example.test.\n"
    return text


def test_a_good_zone_passes():
    assert rz.check_zone(zone()) == SERIAL


@pytest.mark.parametrize("bad, why", [
    (zone(zonemd_serial=1999010100), "ZONEMD serial"),
    (zone(signed=False), "not signed"),
    (zone(servers=12), "root name servers"),
    (zone(pad=0)[:5000], "size"),
    (zone(first_soa=False), "root SOA"),
], ids=["zonemd-serial", "unsigned", "twelve-servers", "too-small", "rrsig-first"])
def test_damaged_zones_are_refused(bad, why):
    with pytest.raises(rz.ZoneError, match=why):
        rz.check_zone(bad)


def test_a_zone_without_zonemd_is_refused():
    text = re.sub(r"^\.\s+\d+\s+IN\s+ZONEMD\s.*\n", "", zone(), flags=re.M)
    with pytest.raises(rz.ZoneError, match="ZONEMD"):
        rz.check_zone(text)


def test_dropin_carries_the_operator_settings():
    c = (D / "55-ctdc-resolver.conf").read_text()
    want = {"cache-max-ttl": "3600", "serve-expired-ttl": "3600", "cache-min-ttl": "60", "aggressive-nsec": "yes",
            "zonemd-check": "yes", "zonemd-reject-absence": "yes", "fallback-enabled": "yes", "for-downstream": "no",
            "control-use-cert": "no"}
    for k, v in want.items():
        assert re.search(rf"^\s+{re.escape(k)}:\s*{v}\s*$", c, re.M), k
    assert 'control-interface: "/run/unbound/control.sock"' in c


def test_timer_is_every_six_hours_and_the_service_runs_as_unbound():
    t = (D / "ctdc-root-zone.timer").read_text()
    assert "OnCalendar=*-*-* 00/6:20:00 UTC" in t and "Persistent=true" in t
    s = (D / "ctdc-root-zone.service").read_text()
    assert "User=unbound" in s and "/usr/local/libexec/ctdc-dnsroot/ctdc-root-zone.py pull" in s


def test_canary_target_is_a_documentation_address():
    assert rz.CANARY == "192.0.2.1"


def test_apply_parses():
    assert subprocess.run(["bash", "-n", str(D / "apply.sh")]).returncode == 0
