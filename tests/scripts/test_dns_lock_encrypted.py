"""tests/scripts/test_dns_lock_encrypted.py -- 2026-11-29 (operator: "disable encrypted DNS outbound unless it's coming
through Pi-hole or Unbound"): the dns-lock table also catches this box's own DoT (853), DoQ (8853) and DoH (443 to a
known resolver address); only the uplink health probes' group may reach the probe addresses, only on tcp/443."""
from __future__ import annotations

import importlib.util
import re
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
D = REPO / "config/dns-lock"
NFT = (D / "ctdc-dnslock.nft").read_text()
APPLY = (D / "apply.sh").read_text()
sys.dont_write_bytecode = True   # test_dns_lock.py reads every file in config/dns-lock (no __pycache__ there)
spec = importlib.util.spec_from_file_location("doh_list", D / "doh_list.py")
dl = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dl)


def rules():
    return [l.strip() for l in NFT.splitlines() if l.strip() and not l.strip().startswith("#")]


def test_list_parsing_keeps_only_public_addresses_of_the_family():
    text = "1.1.1.1\n# c\n8.8.8.8 # inline\n10.0.0.1\n100.64.0.1\n2606:4700:4700::1111\n104.16.0.0/24\nbad\n"
    assert dl.from_text(text, 4) == ["1.1.1.1", "104.16.0.0/24", "8.8.8.8"]
    assert dl.from_text(text, 6) == ["2606:4700:4700::1111"]


def test_list_from_the_live_exit_node_set_json():
    js = ('{"nftables": [{"metainfo": {}}, {"set": {"name": "doh_ip4", "elem": ["9.9.9.9", '
          '{"prefix": {"addr": "94.140.14.0", "len": 24}}, "192.0.2.1"]}}]}')
    assert dl.from_nft_json(js, 4) == ["9.9.9.9", "94.140.14.0/24"]
    assert dl.from_nft_json("not json", 4) == []


def test_probe_list_is_validated():
    assert dl.probes("1.1.1.1 8.8.8.8 9.9.9.9") == ["1.1.1.1", "8.8.8.8", "9.9.9.9"]
    for bad in ("10.x.x.x", "1.1.1.1; drop", "2606:4700::1111", ""):
        try:
            dl.probes(bad)
        except SystemExit:
            continue
        raise AssertionError(bad)


def test_encrypted_dns_is_caught_after_unbound_and_after_the_probe_exception():
    r = rules()
    ub = next(i for i, l in enumerate(r) if 'meta skuid "unbound"' in l)
    probe = r.index("@PROBE_RULES@")
    doq = next(i for i, l in enumerate(r) if 'udp dport 8853 counter name "doh_out" @DOH_VERDICT@' in l)
    v4 = next(i for i, l in enumerate(r) if 'ip daddr @doh_ip4' in l and '@DOH_VERDICT@' in l)
    v6 = next(i for i, l in enumerate(r) if 'ip6 daddr @doh_ip6' in l and '@DOH_VERDICT@' in l)
    assert ub < doq < probe < v4 < v6
    assert re.search(r'ip daddr @doh_ip4 .*th dport 443 limit rate \d+/minute log prefix "ctdc-doh-out " flags skuid', NFT)


def test_the_probe_exception_is_narrow():
    assert 'meta skgid \\"${PROBE_GROUP}\\" ip daddr { ${probes} } tcp dport 443 accept' in APPLY
    assert 'PROBE_IPS="${CTDC_PROBE_IPS:-1.1.1.1 8.8.8.8 9.9.9.9}"' in APPLY


def _render(tmp_path, d4="1.1.1.1", d6=""):
    body = APPLY.split('python3 - "$HERE/ctdc-dnslock.nft" "$tmp" "$verdict" "$rules" "$d4" "$d6" "$doh_verdict" <<\'PY\'\n', 1)[1]
    body = body.split("\nPY\n", 1)[0]
    script = tmp_path / "render.py"
    script.write_text(body)
    out = tmp_path / "t.nft"
    rules_line = '        meta skgid "ctdc-probe" ip daddr { 1.1.1.1, 8.8.8.8, 9.9.9.9 } tcp dport 443 accept'
    subprocess.run([sys.executable, str(script), str(D / "ctdc-dnslock.nft"), str(out), "reject", rules_line,
                    f"            {d4}" if d4 else "", f"            {d6}" if d6 else "", "accept"], check=True)
    return out.read_text()


def test_render_fills_every_placeholder(tmp_path):
    t = _render(tmp_path)
    assert not re.search(r"@[A-Z0-9_]+@", t)
    assert "elements = {\n            1.1.1.1\n        }" in t
    assert 'meta skgid "ctdc-probe" ip daddr { 1.1.1.1, 8.8.8.8, 9.9.9.9 } tcp dport 443 accept' in t
    assert 'counter name "doh_out" accept' in t and 'counter name "dns_bypass" reject' in t
    t2 = _render(tmp_path, d4="")                         # no list yet: the set is empty, not malformed
    assert "set doh_ip4 {\n        type ipv4_addr\n        flags interval\n        auto-merge\n\n    }" in t2


def test_apply_checks_the_render_before_install_and_never_downloads_on_the_hotspot():
    i_check, i_install = APPLY.index('"$NFT" -c -f "$tmp"'), APPLY.index('install -m 0644 -o root -g root "$tmp" "$NFT_FILE"')
    assert i_check < i_install
    assert "== enu1 ]]" in APPLY and "no download" in APPLY


def test_both_health_probes_use_the_probe_group():
    wd = (REPO / "scripts/net-failover-watchdog.sh").read_text()
    assert "sg ctdc-probe -c" in wd and "probe_tls" in wd
    assert re.search(r'\[\[ "\$\{ifc\}" =~ .* && "\$\{ip\}" =~ .* \]\] \|\| return 1', wd)
    wf = (REPO / "scripts/wifi-sdio-recover.py").read_text()
    assert "grp.getgrnam('ctdc-probe')" in wf and "os.setegid(probe_gid)" in wf and "os.setegid(old)" in wf


def test_the_two_switches_never_loosen_each_other():
    assert "--doh-audit)   d=\"$(installed_verdict dns_bypass)\"; install_table \"${d:-accept}\" accept" in APPLY
    assert 'install the plain-DNS lock first' in APPLY
