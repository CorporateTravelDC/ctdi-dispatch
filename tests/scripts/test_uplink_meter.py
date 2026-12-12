"""tests/scripts/test_uplink_meter.py -- config/uplink-meter (operator 2026-12-12): watched-domain answers from the
Pi-hole log, incremental log reading with rotation, counter deltas, device tags and the upload-burst report.
Synthetic values only (docs/SYNTHETIC_FIXTURES.md): documentation IPs, listed tailnet test peers, made-up names."""
from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
D = REPO / "config/uplink-meter"
spec = importlib.util.spec_from_file_location("uplink_meter", D / "meter.py")
meter = importlib.util.module_from_spec(spec)
spec.loader.exec_module(meter)

SUF = ("example.com",)
LOG = """Dec 12 02:55:01 dnsmasq[1]: query[A] api.example.com from 100.64.0.1
Dec 12 02:55:01 dnsmasq[1]: reply api.example.com is 192.0.2.10
Dec 12 02:55:02 dnsmasq[1]: query[AAAA] cdn.example.com from 100.64.0.1
Dec 12 02:55:02 dnsmasq[1]: reply cdn.example.com is <CNAME>
Dec 12 02:55:02 dnsmasq[1]: reply edge.cdn-vendor.example.net is 2001:db8::5
Dec 12 02:55:03 dnsmasq[1]: query[A] other.example.org from 100.64.0.5
Dec 12 02:55:03 dnsmasq[1]: reply other.example.org is 198.51.100.7
Dec 12 02:55:04 dnsmasq[1]: query[A] blocked.example.com from 100.64.0.1
Dec 12 02:55:04 dnsmasq[1]: reply blocked.example.com is 0.0.0.0
Dec 12 02:55:05 dnsmasq[1]: cached api.example.com is 203.0.113.5
"""


def test_watched_answers_follow_cnames_and_skip_blocked_and_others():
    v4, v6 = meter.parse_answers(LOG.splitlines(), SUF)
    assert v4 == {"192.0.2.10", "203.0.113.5"}          # reply + cached; not the other domain, not 0.0.0.0
    assert v6 == {"2001:db8::5"}                         # the CNAME target's answer counts
    assert meter.watched("Example.COM.", SUF) and meter.watched("a.b.example.com", SUF)
    assert not meter.watched("notexample.com", SUF)


def test_log_reading_is_incremental_and_follows_rotation(tmp_path):
    log = tmp_path / "pihole.log"
    log.write_text("line1\n")
    st = {}
    assert meter.read_new_lines(st, log) == []           # first run starts at the end
    with open(log, "a") as f:
        f.write("line2\n")
    assert meter.read_new_lines(st, log) == ["line2"]
    with open(log, "a") as f:
        f.write("line3\n")
    os.rename(log, tmp_path / "pihole.log.1")            # rotation: the rest of the old file, then the new one
    log.write_text("line4\n")
    assert meter.read_new_lines(st, log) == ["line3", "line4"]
    assert meter.read_new_lines(st, log) == []


def test_deltas_and_reload_and_rows_carry_tags_not_addresses():
    prev = {"up4": {"100.64.0.1": (1000, 10)}}
    cur = {"up4": {"100.64.0.1": (5000, 14), "100.64.0.5": (300, 2)}, "down4": {"100.64.0.1": (800, 3)}}
    d = meter.deltas(prev, cur)
    assert d == {"up4": {"100.64.0.1": (4000, 4), "100.64.0.5": (300, 2)}, "down4": {"100.64.0.1": (800, 3)}}
    assert meter.deltas({"up4": {"100.64.0.1": (9000, 90)}}, {"up4": {"100.64.0.1": (50, 1)}}) == {"up4": {"100.64.0.1": (50, 1)}}
    rows = meter.rows_for_minute(d, {"100.64.0.1": "example-phone"}, "2026-12-12T02:55Z", key=b"k")
    blob = json.dumps(rows)
    assert "100.64.0.1" not in blob and "example-phone" not in blob and "100.64.0.5" not in blob
    phone = next(r for r in rows if r["dev"] == meter.tag_of("example-phone", b"k"))
    assert (phone["up_b"], phone["down_b"]) == (4000, 800) and re.fullmatch(r"dev-[0-9a-f]{10}", phone["dev"])


def test_report_flags_upload_bursts_only(tmp_path):
    rows = [{"t": "2026-12-12T02:55Z", "dev": "dev-0123456789", "up_b": 600_000, "down_b": 40_000, "up_p": 450, "down_p": 90},
            {"t": "2026-12-12T02:56Z", "dev": "dev-0123456789", "up_b": 20_000, "down_b": 900_000, "up_p": 40, "down_p": 700}]
    (tmp_path / "2026-12-12.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    out = meter.report("2026-12-12", state_dir=tmp_path)
    assert "UPLOAD BURST 2026-12-12T02:55Z (21:55 EST)" in out and "02:56Z" not in out.split("per hour")[1].split("\n", 1)[1]
    assert "sent 0.62 MB, received 0.94 MB over 2 active minutes" in out
    assert "no data" in meter.report("2026-12-13", state_dir=tmp_path)


def test_nft_file_counts_only_and_runs_after_the_other_forward_filters():
    t = (D / "uplink-meter.nft").read_text()
    body = "\n".join(line for line in t.splitlines() if not line.strip().startswith("#"))
    assert "hook forward priority filter + 50; policy accept;" in body
    for verdict in ("drop", "reject", "masquerade", "dnat", "snat"):
        assert verdict not in body
    assert not re.search(r"\b(fwd|meter)\s*\{", body)    # nft keywords cannot name a chain


def test_units_run_the_root_copy_and_domains_file_parses():
    svc = (D / "corporatetraveldc-uplink-meter.service").read_text()
    assert "/usr/local/libexec/ctdc-uplink-meter/meter.py --tick" in svc and "/opt/" not in svc.split("ExecStart=")[1].split("\n")[0]
    assert meter.load_domains(D / "watch-domains.txt") and all("." in s for s in meter.load_domains(D / "watch-domains.txt"))


@pytest.mark.skipif(subprocess.run(["unshare", "-rn", "true"], capture_output=True).returncode != 0,
                    reason="no unprivileged network namespace here")
def test_nft_file_loads_in_a_private_namespace():
    r = subprocess.run(["unshare", "-rn", "/usr/sbin/nft", "-c", "-f", str(D / "uplink-meter.nft")], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def test_apply_sh_greps_cannot_end_the_script_under_pipefail():
    # 2026-12-12: the first install stopped in --status: grep found nothing in an empty watch set, its pipeline
    # failed under pipefail and set -e ended apply.sh. Every grep in a command substitution must tolerate no match.
    body = (D / "apply.sh").read_text()
    for m in re.finditer(r"\$\((?:[^()]|\([^()]*\))*\|\s*grep\b(?:[^()]|\([^()]*\))*\)", body):
        assert "|| true" in m.group(0), m.group(0)


def test_apply_sh_status_survives_an_empty_watch_set(tmp_path):
    # run the status counting lines with a stub nft that lists an empty set
    stub = tmp_path / "nft"
    stub.write_text('#!/bin/sh\necho \'{"nftables": [{"set": {"name": "watch4"}}]}\'\n')
    stub.chmod(0o755)
    line = next(l for l in (D / "apply.sh").read_text().splitlines() if l.strip().startswith('w4="$('))
    r = subprocess.run(["bash", "-c", f'set -euo pipefail; NFT={stub}; TABLE=t; {line.strip()}; echo "w4=$w4"'],
                       capture_output=True, text=True)
    assert r.returncode == 0 and r.stdout.strip() == "w4=0", (r.returncode, r.stdout, r.stderr)


MK_A = "mkey:" + "a1" * 32           # synthetic, as tests/scripts/test_dns_leak_watch.py
SID_B = "nEXAMPLEB1CNTRL"


def _runner(whois: dict):
    status = {"Self": {"HostName": "example-box", "ID": "nEXAMPLES1CNTRL", "TailscaleIPs": ["100.64.0.1"]},
              "Peer": {"k1": {"HostName": "example-phone", "ID": "nEXAMPLEA1CNTRL", "TailscaleIPs": ["100.64.0.5"]},
                       "k2": {"HostName": "example-tablet", "ID": SID_B, "TailscaleIPs": ["100.64.0.11"]}}}
    calls = []

    def run(cmd):
        calls.append(cmd)
        if cmd[:2] == ["tailscale", "status"]:
            return json.dumps(status)
        return json.dumps({"Node": whois.get(cmd[-1], {})})
    return run, calls


def test_device_tags_match_the_leak_watch_identity_and_are_cached():
    run, calls = _runner({"100.64.0.5": {"Machine": MK_A}, "100.64.0.11": {"StableID": SID_B}})
    st = {}
    ids = meter.device_idents(st, 1000.0, runner=run)
    assert ids["100.64.0.5"] == MK_A                    # machine key first
    assert ids["100.64.0.11"] == SID_B                  # else the stable node ID
    n_whois = sum(1 for c in calls if c[1] == "whois")
    meter.device_idents(st, 1000.0 + 3600, runner=run)  # within a day: no new whois
    assert sum(1 for c in calls if c[1] == "whois") == n_whois
    meter.device_idents(st, 1000.0 + 90000, runner=run) # after a day: refreshed
    assert sum(1 for c in calls if c[1] == "whois") == 2 * n_whois
    spec_l = importlib.util.spec_from_file_location("dlw", REPO / "config/dns-leak-watch/dns_leak_watch.py")
    dlw = importlib.util.module_from_spec(spec_l)
    spec_l.loader.exec_module(dlw)
    key = b"k" * 32
    for ip, ident in ids.items():
        assert meter.tag_of(ident, key) == dlw.tag_of(ident, key)
    assert dlw.device_id("example-phone", MK_A) == MK_A    # the leak watch keys this device by the same identity
    rows = meter.rows_for_minute({"up4": {"100.64.0.5": (10, 1)}}, ids, "2026-12-12T06:00Z", key=key)
    assert rows[0]["dev"] == dlw.tag_of(MK_A, key) and MK_A not in json.dumps(rows)


def test_device_without_whois_falls_back_to_its_node_id():
    run, _ = _runner({})
    ids = meter.device_idents({}, 0.0, runner=run)
    assert ids["100.64.0.5"] == "nEXAMPLEA1CNTRL"
