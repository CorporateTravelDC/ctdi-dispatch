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
    # 2026-12-11: auto-merge turns neighbours into a range; every address must come back (ranges were dropped)
    js = '{"nftables": [{"set": {"elem": [{"range": ["2606:4700:4700::1111", "2606:4700:4700::1113"]}, {"range": ["x", "y"]}]}}]}'
    assert dl.from_nft_json(js, 6) == ["2606:4700:4700::1111", "2606:4700:4700::1112/127"]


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


# --- 2026-12-11: IPv6 (HaGeZi's list has none) and the weekly refresh ------------------------------------------------
KNOWN = (D / "doh_ip6_known.txt").read_text()


def test_curated_ipv6_list_is_valid_sourced_and_has_no_nat64():
    import ipaddress
    entries, blocks = [], 0
    for line in KNOWN.splitlines():
        if line.startswith("# ") and " -- https://" in line:
            blocks += 1
        body = line.split("#", 1)[0].strip()
        if body:
            net = ipaddress.ip_network(body, strict=False)
            assert net.version == 6 and net.is_global, body
            assert not net.overlaps(ipaddress.ip_network("64:ff9b::/96")), body
            assert "#" in line, f"{body}: every entry names its variant"
            entries.append(body)
    assert blocks >= 6 and len(entries) == len(set(entries)) >= 40
    assert dl.known(6) == dl.from_text(KNOWN, 6)
    for must in ("2606:4700:4700::1111", "2001:4860:4860::8888", "2620:fe::fe"):
        assert must in dl.known(6)


def test_the_loaded_ipv6_set_reads_back_whole():
    # The curated list, loaded into an interval set (auto-merge), then read back: the same addresses, no fewer.
    import ipaddress
    js = ('{"nftables": [{"set": {"elem": [{"range": ["2606:1a40::", "2606:1a40::5"]}, '
          '{"prefix": {"addr": "2606:1a40::32", "len": 127}}, "2620:fe::fe"]}}]}')
    got = {a for x in dl.from_nft_json(js, 6) for a in ipaddress.ip_network(x).hosts()} | \
          {ipaddress.ip_network(x).network_address for x in dl.from_nft_json(js, 6)}
    want = {ipaddress.ip_address(f"2606:1a40::{i}") for i in ("0", "1", "2", "3", "4", "5", "32", "33")}
    assert want | {ipaddress.ip_address("2620:fe::fe")} <= got


def test_every_ipv6_list_carries_the_curated_entries(tmp_path):
    run = lambda *a, stdin="": subprocess.run([sys.executable, "-B", str(D / "doh_list.py"), *a], input=stdin,
                                              capture_output=True, text=True, env={**__import__("os").environ, **env})
    env = {}
    six = run("from-nft-json", "6", stdin="{}").stdout
    assert "2606:4700:4700::1111" in six and six.count(",") == len(dl.known(6)) - 1
    assert run("from-nft-json", "4", stdin="{}").stdout.strip() == ""            # IPv4 untouched
    assert run("from-text", "4", stdin="1.1.1.1\n").stdout.strip() == "1.1.1.1"
    assert run("known", "6").stdout.split() == dl.known(6)
    env = {"CTDC_DOH_IP6_KNOWN": str(tmp_path / "absent.txt")}                     # missing list: no crash, no entries
    assert run("from-nft-json", "6", stdin="{}").stdout.strip() == ""
    assert run("bogus").returncode == 2


def _doh_elements(tmp_path, curl_lines, exitnode_json="", own_json="", fresh="fresh", route_if="wld0", minimum=3):
    """Run apply.sh's own download_list + doh_elements with stubbed nft/curl (no root, nothing installed)."""
    import os
    bindir = tmp_path / "bin"; bindir.mkdir(exist_ok=True)
    (tmp_path / "curl.out").write_text("".join(f"{l}\n" for l in curl_lines))
    (tmp_path / "exit.json").write_text(exitnode_json); (tmp_path / "own.json").write_text(own_json)
    (bindir / "curl").write_text(f'#!/bin/bash\necho curl >> "{tmp_path}/calls"; cat "{tmp_path}/curl.out"\n')
    (bindir / "nft").write_text(f'#!/bin/bash\ncase "$*" in *ctdc_exitnode*) cat "{tmp_path}/exit.json";; '
                                f'*ctdc_dnslock*) cat "{tmp_path}/own.json";; esac\n')
    for b in ("curl", "nft"):
        (bindir / b).chmod(0o755)
    route = tmp_path / "route"
    route.write_text("Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\n"
                     f"{route_if}\t00000000\t0100A8C0\t0003\t0\t0\t100\t00000000\n")
    funcs = "\n".join(re.search(rf"^{n}\(\) \{{.*?^\}}", APPLY, re.S | re.M).group(0)
                      for n in ("download_list", "doh_elements"))
    script = tmp_path / "t.sh"
    script.write_text(f'set -uo pipefail\nNFT="{bindir}/nft"; HERE="{D}"; DOH_URL=x; DOH_MIN={minimum}; DOH_FRESH="{fresh}"\n'
                      f'{funcs}\nprintf "%s\\n" "$(doh_elements 4)"\n')
    r = subprocess.run(["bash", str(script)], capture_output=True, text=True,
                       env={**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}", "CTDC_DNSLOCK_PROC_ROUTE": str(route),
                            "PYTHONDONTWRITEBYTECODE": "1"})
    calls = (tmp_path / "calls").read_text().split() if (tmp_path / "calls").exists() else []
    return [x.strip().rstrip(",") for x in r.stdout.split("\n") if x.strip()], r.stderr, calls


# Only the scrub-allowlisted public resolvers (scripts/scrub-public-tree.py ALLOWED_IPV4); DOH_MIN is 3 here.
FRESH = ["1.1.1.1", "8.8.4.4", "75.75.75.75"]


EXIT = '{"nftables": [{"set": {"name": "doh_ip4", "elem": ["9.9.9.9"]}}]}'
OWN = '{"nftables": [{"set": {"name": "doh_ip4", "elem": ["8.8.8.8"]}}]}'


def test_refresh_prefers_a_fresh_download(tmp_path):
    out, err, calls = _doh_elements(tmp_path, FRESH, EXIT, OWN)
    assert out == sorted(FRESH) and calls == ["curl"]


def test_refresh_keeps_the_older_list_when_the_download_is_short(tmp_path):
    out, err, _ = _doh_elements(tmp_path, ["1.1.1.1"], EXIT, OWN)
    assert out == ["9.9.9.9"] and "fewer than 3" in err


def test_refresh_never_shrinks_to_nothing(tmp_path):
    out, err, _ = _doh_elements(tmp_path, [], "", OWN)
    assert out == ["8.8.8.8"]                                       # the set already loaded


def test_refresh_never_downloads_on_the_metered_hotspot(tmp_path):
    out, err, calls = _doh_elements(tmp_path, FRESH, EXIT, OWN, route_if="enu1")
    assert calls == [] and out == ["9.9.9.9"] and "metered hotspot: no download" in err


def test_first_install_still_downloads_when_the_exit_node_list_is_absent(tmp_path):
    out, err, calls = _doh_elements(tmp_path, ["1.1.1.1"], "", "", fresh="")
    assert out == ["1.1.1.1"] and calls == ["curl"]


def test_refresh_keeps_both_modes_and_the_timer_runs_the_root_copy():
    assert 'd="$(installed_verdict dns_bypass)"; e="$(installed_verdict doh_out)"' in APPLY
    assert 'DOH_FRESH=fresh; install_table "$d" "$e"' in APPLY
    eng = re.search(r"ENGINE=\((.*?)\)", APPLY, re.S).group(1).split()
    for needed in ("apply.sh", "doh_list.py", "doh_ip6_known.txt", "ctdc-dnslock.nft", "corporatetraveldc-dnslock.service"):
        assert needed in eng and (D / needed).is_file()
    svc = (D / "corporatetraveldc-dnslock-refresh.service").read_text()
    assert "ExecStart=/bin/bash /usr/local/libexec/ctdc-dnslock/apply.sh --refresh" in svc
    assert "/opt/corporatetraveldc" not in svc.split("[Service]")[1]   # root never runs the checkout
    tmr = (D / "corporatetraveldc-dnslock-refresh.timer").read_text()
    assert "OnCalendar=Sun *-*-* 06:40:00 UTC" in tmr and "Persistent=true" in tmr
    assert "corporatetraveldc-dnslock-refresh.timer 2>/dev/null || true" in APPLY      # --remove takes it out too
