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


# 2026-12-11 root cause: after a reload the check read ". SOA" from Unbound's message cache (old serial, TTL from
# 86400), so 31 of 35 good loads since 12-01 were "rejected" and rolled back. The fix flushes that cached answer
# and reads the serial Unbound actually holds (list_auth_zones) before trusting the validated answer.
class FakeUnbound:
    def __init__(self, holds, validates=True):
        self.calls, self.holds, self.validates, self.flushed = [], holds, validates, False
        self.cached = SERIAL           # what a cached ". SOA" answer says until it is flushed

    def run(self, cmd, **kw):
        self.calls.append(cmd)
        out = ""
        if cmd[0] == "unbound-control":
            verb = cmd[3:]
            if verb[:1] == ["flush_type"]:
                self.flushed = True
            if verb[:1] == ["list_auth_zones"]:
                out = f".\tserial {self.holds}\n"
        elif cmd[0] == "dig":
            serial = self.holds if self.flushed else self.cached
            ad = " ad" if self.validates else ""
            out = (f";; flags: qr rd ra{ad}; QUERY: 1, ANSWER: 1\n"
                   f".\t86400\tIN\tSOA\ta.root-servers.net. nstld.verisign-grs.com. {serial} 1800 900 604800 86400\n")
        return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")


def _install(monkeypatch, tmp_path, fake, new):
    zf = tmp_path / "root.zone"; zf.write_text(zone(SERIAL))
    monkeypatch.setattr(rz, "ZONE", zf)
    monkeypatch.setattr(rz, "_receipt", lambda **kw: fake.calls.append(("receipt", kw["result"])))
    monkeypatch.setattr(rz.subprocess, "run", fake.run)
    monkeypatch.setattr(rz.time, "sleep", lambda s: None)
    clock = iter(range(0, 10_000, 5))
    monkeypatch.setattr(rz.time, "time", lambda: next(clock))
    return rz.install(zone(new), new, "test", reload=True), zf


def test_a_good_new_zone_loads_despite_the_cached_old_soa(monkeypatch, tmp_path):
    fake = FakeUnbound(holds=SERIAL + 1)
    rc, zf = _install(monkeypatch, tmp_path, fake, SERIAL + 1)
    assert rc == 0 and ("receipt", "loaded") in fake.calls
    assert any(c[3:] == ["flush_type", ".", "SOA"] for c in fake.calls if c[0] == "unbound-control")
    assert str(SERIAL + 1) in zf.read_text()


def test_a_zone_unbound_refused_is_rolled_back(monkeypatch, tmp_path):
    fake = FakeUnbound(holds=SERIAL)          # ZONEMD or load refused: Unbound kept the old zone
    rc, zf = _install(monkeypatch, tmp_path, fake, SERIAL + 1)
    assert rc == 1 and ("receipt", "rejected after load (previous restored)") in fake.calls
    assert str(SERIAL + 1) not in zf.read_text().splitlines()[0]


def test_a_loaded_zone_that_does_not_validate_is_rolled_back(monkeypatch, tmp_path):
    fake = FakeUnbound(holds=SERIAL + 1, validates=False)
    rc, _ = _install(monkeypatch, tmp_path, fake, SERIAL + 1)
    assert rc == 1


def test_list_auth_zones_parsing(monkeypatch):
    out = "example.test.\tserial 7\n.\tserial 2026121101\n"
    monkeypatch.setattr(rz.subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout=out, stderr=""))
    assert rz.auth_zone_serial() == 2026121101
