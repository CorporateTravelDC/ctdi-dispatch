"""tests/scripts/test_uplink_meter.py -- config/uplink-meter (operator 2026-12-12; per SDK 2026-12-24): the SDK map
(parse, longest suffix, shared flag), DNS answers from the Pi-hole log, one category set per address, incremental log
reading with rotation, counter deltas, device tags, the attribution rule (one candidate SDK, else shared/ambiguous),
the report (bursts, sustained hours and runs, upload minutes, the day ratio, the share to shared clouds, no-hostname
upload, cover traffic notes) and the nft file (counting only, in-place reload over the 2026-12-12 table).
Synthetic values only (docs/SYNTHETIC_FIXTURES.md): documentation IPs, listed tailnet test peers, example domains."""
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

MAP = {"version": 1, "note": "test map", "entries": [
    {"id": "fp-example", "name": "Example app", "owner": "Example Owner", "category": "first-party", "shared": False,
     "domains": ["example.com"]},
    {"id": "fp-deep", "name": "Example SDK", "owner": "Other Owner", "category": "first-party", "shared": False,
     "domains": ["sdk.example.com"], "extra_key": "ignored"},
    {"id": "cloud-a", "name": "Example cloud", "owner": "Cloud Owner", "category": "shared-cloud", "shared": True,
     "domains": ["cloud.example.net"]},
    {"id": "cover-v", "name": "Example video", "owner": "Video Owner", "category": "cover", "shared": False,
     "domains": ["video.example.org"]},
    {"id": "ana", "name": "Example analytics", "owner": "Analytics Owner", "category": "analytics", "shared": False,
     "domains": ["metrics.example.org"]}]}
M = meter.parse_map(MAP)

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
Dec 12 02:55:06 dnsmasq[1]: query[A] up.sdk.example.com from 100.64.0.5
Dec 12 02:55:06 dnsmasq[1]: reply up.sdk.example.com is <CNAME>
Dec 12 02:55:06 dnsmasq[1]: reply e1.cloud.example.net is 192.0.2.20
Dec 12 02:55:07 dnsmasq[1]: query[A] r1.video.example.org from 100.64.0.5
Dec 12 02:55:07 dnsmasq[1]: reply r1.video.example.org is 192.0.2.30
Dec 12 02:55:08 dnsmasq[1]: query[A] x.metrics.example.org from 100.64.0.11
Dec 12 02:55:08 dnsmasq[1]: reply x.metrics.example.org is 2001:db8::7
"""


def _by_addr(answers):
    return {a.addr: (a.client, a.sdk, a.slot) for a in answers}


def test_answers_follow_cnames_skip_blocked_and_keep_unmapped_names_as_seen():
    got = _by_addr(meter.parse_answers(LOG.splitlines(), M))
    assert got["192.0.2.10"] == ("100.64.0.1", "fp-example", "fp")
    assert got["203.0.113.5"] == ("100.64.0.1", "fp-example", "fp")     # cached answer, same query's client
    assert got["2001:db8::5"] == ("100.64.0.1", "fp-example", "fp")     # the CNAME target's answer counts
    assert got["198.51.100.7"] == ("100.64.0.5", None, None)            # not in the map: "seen" only
    assert got["192.0.2.20"] == ("100.64.0.5", "fp-deep", "cloud")      # chain through a shared entry
    assert got["192.0.2.30"] == ("100.64.0.5", "cover-v", "cover")
    assert got["2001:db8::7"] == ("100.64.0.11", "ana", "other")        # any other category word
    assert "0.0.0.0" not in got and len(got) == 7


def test_map_parsing_shape_and_errors():
    assert set(M.entries) == {"fp-example", "fp-deep", "cloud-a", "cover-v", "ana"}
    assert meter.parse_map(MAP["entries"]).entries.keys() == M.entries.keys()      # a bare list loads too
    bad = [({"entries": []}, "no entries"),
           ({"entries": [dict(MAP["entries"][0], id="Bad Id")]}, "id must be"),
           ({"entries": [MAP["entries"][0], dict(MAP["entries"][1], id="fp-example")]}, "two times"),
           ({"entries": [MAP["entries"][0], dict(MAP["entries"][1], domains=["Example.COM."])]}, "also in entry"),
           ({"entries": [dict(MAP["entries"][0], shared="no")]}, "shared must be"),
           ({"entries": [dict(MAP["entries"][0], domains=[])]}, "domains must be"),
           ({"entries": [dict(MAP["entries"][0], domains=["com"])]}, "with a dot"),
           ({"entries": [{k: v for k, v in MAP["entries"][0].items() if k != "owner"}]}, "owner must be")]
    for data, msg in bad:
        with pytest.raises(meter.MapError, match=msg):
            meter.parse_map(data)


def test_bad_json_map_is_a_map_error(tmp_path):
    f = tmp_path / "m.json"
    f.write_text("{not json")
    with pytest.raises(meter.MapError, match="not valid JSON"):
        meter.load_map(f)
    r = subprocess.run(["python3", str(D / "meter.py"), "--check-map", str(f)], capture_output=True, text=True)
    assert r.returncode == 1 and "map not usable" in r.stderr


def test_shipped_map_is_a_small_starter_with_the_uber_entry_as_data():
    m = meter.load_map(D / "sdk-map.json")
    assert len(m.entries) <= 15                                         # a starter; the operator extends it
    uber = m.entries["uber"]
    assert (uber.category, uber.shared, uber.slot) == ("first-party", False, "fp")
    assert set(uber.domains) == {"uber.com", "ubercdn.net", "uberinternal.com", "uber.net", "ubr.to"}
    for d in ("amazonaws.com", "cloudfront.net", "googleapis.com", "gstatic.com", "googleusercontent.com",
              "akamaiedge.net", "akamaized.net", "cloudflare.com", "fastly.net", "azureedge.net",
              "blob.core.windows.net"):
        e = m.match("a." + d)
        assert e and e.shared and e.slot == "cloud", d
    for d in ("googlevideo.com", "youtube.com", "nflxvideo.net", "netflix.com"):
        assert m.match("a." + d).slot == "cover", d
    assert m.match("www.example.com") is None
    r = subprocess.run(["python3", str(D / "meter.py"), "--check-map", str(D / "sdk-map.json")],
                       capture_output=True, text=True)
    assert r.returncode == 0 and "map ok, 10 entries" in r.stdout


def test_longest_suffix_wins_and_matches_only_on_label_bounds():
    assert M.match("sdk.example.com").id == "fp-deep"
    assert M.match("a.b.SDK.Example.com.").id == "fp-deep"
    assert M.match("api.example.com").id == "fp-example"
    assert M.match("example.com").id == "fp-example"
    assert M.match("notexample.com") is None and M.match("xsdk.example.com").id == "fp-example"


def test_shared_flag_and_category_give_the_slot():
    E = meter.Entry
    assert E("a", "n", "o", "first-party", ("a.example.com",), False).slot == "fp"
    assert E("a", "n", "o", "first-party", ("a.example.com",), True).slot == "cloud"    # shared wins over fp
    assert E("a", "n", "o", "shared-cloud", ("a.example.com",), False).slot == "cloud"
    assert E("a", "n", "o", "cover", ("a.example.com",), True).slot == "cover"          # cover stays cover
    assert E("a", "n", "o", "ads", ("a.example.com",), False).slot == "other"
    lines = ["query[A] v.video.example.org from 100.64.0.5", "reply v.video.example.org is <CNAME>",
             "reply e2.cloud.example.net is 198.51.100.7"]
    assert _by_addr(meter.parse_answers(lines, M))["198.51.100.7"][2] == "cover"
    lines = ["query[A] e3.cloud.example.net from 100.64.0.5", "reply e3.cloud.example.net is 198.51.100.7"]
    assert _by_addr(meter.parse_answers(lines, M))["198.51.100.7"][1:] == ("cloud-a", "cloud")


def test_plan_ops_puts_each_address_in_one_set_and_refreshes_the_timeout():
    addrs = {}
    A = meter.Answer
    batch, counts = meter.plan_ops([A("100.64.0.1", "fp-example", "fp", "192.0.2.10"),
                                    A("100.64.0.1", None, None, "198.51.100.7"),
                                    A("100.64.0.5", "cloud-a", "cloud", "2001:db8::9")], addrs, 1000.0)
    lines = batch.splitlines()
    first_add = next(i for i, l in enumerate(lines) if l.startswith("add "))
    assert all(l.startswith("destroy ") for l in lines[:first_add])          # destroy first, then add
    for s in ("fp4", "cloud4", "cover4", "other4"):
        assert f"destroy element inet ctdc_uplink_meter {s} {{ 192.0.2.10 }}" in lines
    assert "add element inet ctdc_uplink_meter fp4 { 192.0.2.10 timeout 2h }" in lines
    assert "add element inet ctdc_uplink_meter seen4 { 192.0.2.10 timeout 2h, 198.51.100.7 timeout 2h }" in lines
    assert "add element inet ctdc_uplink_meter cloud6 { 2001:db8::9 timeout 2h }" in lines
    assert not any("198.51.100.7" in l and ("fp4" in l or "cloud4" in l) for l in lines)  # unmapped: seen only
    assert counts == {"fp": 1, "cloud": 1, "cover": 0, "other": 0, "seen": 3}
    assert addrs["192.0.2.10"] == ["fp", 1000.0 + 7200]
    # a later answer for a wider category moves the address; a narrower one does not move it back
    meter.plan_ops([A("100.64.0.1", "cover-v", "cover", "192.0.2.10")], addrs, 1060.0)
    assert addrs["192.0.2.10"][0] == "cover"
    batch, _ = meter.plan_ops([A("100.64.0.1", "fp-example", "fp", "192.0.2.10")], addrs, 1120.0)
    assert "add element inet ctdc_uplink_meter cover4 { 192.0.2.10 timeout 2h }" in batch
    # after the 2 h timeout the state forgets the slot
    meter.plan_ops([], addrs, 1120.0 + 7201)
    assert addrs == {}
    assert meter.plan_ops([], {}, 0.0)[0] == ""


@pytest.mark.skipif(subprocess.run(["unshare", "-rn", "true"], capture_output=True).returncode != 0,
                    reason="no unprivileged network namespace here")
def test_plan_ops_batch_loads_as_one_nft_transaction(tmp_path):
    addrs = {}
    A = meter.Answer
    b1, _ = meter.plan_ops([A("100.64.0.1", "fp-example", "fp", "192.0.2.10")], addrs, 1000.0)
    b2, _ = meter.plan_ops([A("100.64.0.1", "cloud-a", "cloud", "192.0.2.10"),
                            A("100.64.0.1", None, None, "2001:db8::5")], addrs, 1060.0)
    (tmp_path / "b1.nft").write_text(b1)
    (tmp_path / "b2.nft").write_text(b2)
    nft = "/usr/sbin/nft"
    script = (f"set -e; {nft} -f {D / 'uplink-meter.nft'}; {nft} -f {tmp_path / 'b1.nft'}; {nft} -f {tmp_path / 'b2.nft'}; "
              f"for s in fp4 cloud4 seen4 seen6; do printf '%s ' $s; {nft} list set inet ctdc_uplink_meter $s "
              f"| grep -c -e 192.0.2.10 -e 2001:db8::5 || true; done")
    r = subprocess.run(["unshare", "-rn", "sh", "-c", script], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert r.stdout.split() == ["fp4", "0", "cloud4", "1", "seen4", "1", "seen6", "1"]


def test_candidates_per_device_with_star_for_unknown_clients_and_expiry():
    cands = {}
    A = meter.Answer
    dev_of = {"100.64.0.5": "dev-0000000005"}.get
    dns = meter.update_cands(cands, [A("100.64.0.5", "cloud-a", "cloud", "192.0.2.20"),
                                     A("100.64.0.5", "cloud-a", "cloud", "192.0.2.21"),
                                     A("100.64.0.12", "fp-deep", "cloud", "192.0.2.22")],
                             lambda c: dev_of(c) or "*", 1000.0, {"192.0.2.21": ["cloud", 0]})
    assert dns == {"dev-0000000005": {"cloud-a": 2}}                     # "*" answers give no per-device count
    assert meter.cands_for(cands, "dev-0000000005") == {"cloud": ["cloud-a", "fp-deep"]}
    assert meter.cands_for(cands, "dev-0000000099") == {"cloud": ["fp-deep"]}
    meter.update_cands(cands, [], lambda c: "*", 1000.0 + 7201)
    assert cands == {}
    # the slot comes from the address's set after plan_ops, not from the answer alone
    meter.update_cands(cands, [A("100.64.0.5", "fp-example", "fp", "192.0.2.10")], lambda c: "dev-0000000005",
                       2000.0, {"192.0.2.10": ["cover", 9999.0]})
    assert meter.cands_for(cands, "dev-0000000005") == {"cover": ["fp-example"]}


def test_rows_carry_dns_counts_and_candidates_only_for_active_categories():
    d = {"cloudup4": {"100.64.0.5": (5000, 5)}, "seenup4": {"100.64.0.5": (5000, 5)},
         "allup4": {"100.64.0.5": (9000, 9)}}
    cands = {"dev-x": {}}
    names = {"100.64.0.5": "example-phone"}
    tag = meter.tag_of("example-phone", b"k")
    cands = {tag: {"cloud": {"cloud-a": 9e9}, "fp": {"fp-example": 9e9}}}
    rows = meter.rows_for_minute(d, names, "2026-12-24T06:00Z", key=b"k",
                                 dns={tag: {"cloud-a": 3}, "dev-0000000001": {"ana": 1}}, cands=cands)
    phone = next(r for r in rows if r["dev"] == tag)
    assert phone["cand"] == {"cloud": ["cloud-a"]}                       # fp had no bytes: not listed
    assert phone["dns"] == {"cloud-a": 3} and phone["all_up_b"] == 9000 and phone["seen_up_b"] == 5000
    other = next(r for r in rows if r["dev"] == "dev-0000000001")
    assert other["dns"] == {"ana": 1} and "cand" not in other            # a DNS-only minute is kept
    assert "100.64.0.5" not in json.dumps(rows) and "example-phone" not in json.dumps(rows)
    assert len(meter.COUNTER_SETS) == 24


def test_ambiguous_attribution_rule():
    r = {"v": 2, "t": "2026-12-24T06:00Z", "dev": "dev-0123456789",
         "fp_up_b": 100, "fp_down_b": 10, "cloud_up_b": 400, "cloud_down_b": 40, "cover_down_b": 900,
         "other_up_b": 7, "cand": {"fp": ["fp-example"], "cloud": ["cloud-a", "fp-deep"], "cover": ["cover-v"],
                                   "other": []}}
    sp = meter.split_minute(r)
    assert sp["sdk:fp-example"] == (100, 10)                             # one candidate: attributed
    assert sp["sdk:ambiguous:cloud"] == (400, 40)                        # two candidates: shared/ambiguous
    assert sp["sdk:cover-v"] == (0, 900)
    assert sp["sdk:ambiguous:other"] == (7, 0)                           # no candidate: shared/ambiguous
    assert sp["cat:cloud"] == (400, 40) and "sdk:cloud-a" not in sp and "sdk:fp-deep" not in sp


def test_no_hostname_and_unmapped_bytes_come_from_the_seen_and_all_counters():
    r = {"v": 2, "t": "2026-12-24T06:00Z", "dev": "dev-0123456789", "fp_up_b": 100, "cloud_up_b": 300,
         "seen_up_b": 1000, "seen_down_b": 50, "all_up_b": 5000, "all_down_b": 40, "cand": {}}
    sp = meter.split_minute(r)
    assert sp["cat:unmapped"] == (600, 50)                               # seen minus the categories
    assert sp["cat:nohost"] == (4000, 0)                                 # all minus seen, never below 0
    legacy = meter.split_minute(meter.normalise({"t": "2026-12-12T02:55Z", "dev": "dev-0123456789", "up_b": 9}))
    assert legacy == {"cat:fp": (9, 0), "sdk:legacy-watch-list": (9, 0)}  # an old row gives no no-hostname bytes


def test_report_flags_upload_bursts_only_on_a_legacy_row_day(tmp_path):
    rows = [{"t": "2026-12-12T02:55Z", "dev": "dev-0123456789", "up_b": 600_000, "down_b": 40_000, "up_p": 450, "down_p": 90},
            {"t": "2026-12-12T02:56Z", "dev": "dev-0123456789", "up_b": 20_000, "down_b": 900_000, "up_p": 40, "down_p": 700}]
    (tmp_path / "2026-12-12.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    out = meter.report("2026-12-12", state_dir=tmp_path, map_path=D / "sdk-map.json")
    assert "UPLOAD BURST 2026-12-12T02:55Z (21:55 EST)" in out and "UPLOAD BURST 2026-12-12T02:56Z" not in out
    assert "category first-party: sent 0.62 MB, received 0.94 MB over 2 active minutes" in out
    assert "SDK legacy-watch-list (the watch list before 2026-12-24" in out
    assert "all destinations: no data" in out
    assert "no data" in meter.report("2026-12-13", state_dir=tmp_path)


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
    prev = {"fpup4": {"100.64.0.1": (1000, 10)}}
    cur = {"fpup4": {"100.64.0.1": (5000, 14), "100.64.0.5": (300, 2)}, "fpdown4": {"100.64.0.1": (800, 3)}}
    d = meter.deltas(prev, cur)
    assert d == {"fpup4": {"100.64.0.1": (4000, 4), "100.64.0.5": (300, 2)}, "fpdown4": {"100.64.0.1": (800, 3)}}
    assert meter.deltas({"fpup4": {"100.64.0.1": (9000, 90)}}, {"fpup4": {"100.64.0.1": (50, 1)}}) == {"fpup4": {"100.64.0.1": (50, 1)}}
    rows = meter.rows_for_minute(d, {"100.64.0.1": "example-phone"}, "2026-12-12T02:55Z", key=b"k")
    blob = json.dumps(rows)
    assert "100.64.0.1" not in blob and "example-phone" not in blob and "100.64.0.5" not in blob
    phone = next(r for r in rows if r["dev"] == meter.tag_of("example-phone", b"k"))
    assert (phone["fp_up_b"], phone["fp_down_b"]) == (4000, 800) and phone["v"] == 2 and re.fullmatch(r"dev-[0-9a-f]{10}", phone["dev"])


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
    rows = meter.rows_for_minute({"fpup4": {"100.64.0.5": (10, 1)}}, ids, "2026-12-12T06:00Z", key=key)
    assert rows[0]["dev"] == dlw.tag_of(MK_A, key) and MK_A not in json.dumps(rows)


def test_device_without_whois_falls_back_to_its_node_id():
    run, _ = _runner({})
    ids = meter.device_idents({}, 0.0, runner=run)
    assert ids["100.64.0.5"] == "nEXAMPLEA1CNTRL"


def test_nft_file_counts_only_and_runs_after_the_other_forward_filters():
    t = (D / "uplink-meter.nft").read_text()
    body = "\n".join(line for line in t.splitlines() if not line.strip().startswith("#"))
    assert "hook forward priority filter + 50; policy accept;" in body
    for verdict in ("drop", "reject", "masquerade", "dnat", "snat"):
        assert verdict not in body
    assert not re.search(r"\b(fwd|meter)\s*\{", body)    # nft keywords cannot name a chain


def test_units_run_the_root_copy_with_the_sdk_map():
    svc = (D / "corporatetraveldc-uplink-meter.service").read_text()
    assert "/usr/local/libexec/ctdc-uplink-meter/meter.py --tick" in svc and "/opt/" not in svc.split("ExecStart=")[1].split("\n")[0]
    assert "UPLINK_METER_SDK_MAP=/usr/local/libexec/ctdc-uplink-meter/sdk-map.json" in svc
    assert "watch-domains" not in svc
    assert not (D / "watch-domains.txt").exists() and not (D / "watch-domains-extra.txt").exists()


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


def test_apply_sh_status_survives_an_empty_set(tmp_path):
    # run the status counting line with a stub nft that lists an empty set
    stub = tmp_path / "nft"
    stub.write_text('#!/bin/sh\necho \'{"nftables": [{"set": {"name": "fp4"}}]}\'\n')
    stub.chmod(0o755)
    line = next(l for l in (D / "apply.sh").read_text().splitlines() if l.strip().startswith('a4="$('))
    r = subprocess.run(["bash", "-c", f'set -euo pipefail; NFT={stub}; TABLE=t; s=fp; {line.strip()}; echo "a4=$a4"'],
                       capture_output=True, text=True)
    assert r.returncode == 0 and r.stdout.strip() == "a4=0", (r.returncode, r.stdout, r.stderr)


# ---- low and slow (operator 2026-12-24): sustained hours, runs, upload minutes, day ratio, per SDK, cover traffic.
DEV = "dev-0123456789"
DEV2 = "dev-0000000001"
MIB = 1024 * 1024


def _row(t, up=0, down=0, dev=DEV, slot="fp", sdk="fp-example", **extra):
    """A 2026-12-24 row: UP/DOWN in category SLOT, with SDK as its one candidate."""
    r = {"v": 2, "t": t, "dev": dev}
    if up or down:
        r.update({f"{slot}_up_b": up, f"{slot}_down_b": down, "cand": {slot: [sdk] if sdk else []}})
    r.update(extra)
    return r


def _write(tmp_path, day, rows):
    (tmp_path / f"{day}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))


def _report(tmp_path, day, **kw):
    mp = tmp_path / "map.json"
    mp.write_text(json.dumps(MAP))
    return meter.report(day, state_dir=tmp_path, map_path=mp, **kw)


def test_sustained_flag_needs_the_hour_bar_and_more_sent_than_received():
    rows = [{"t": "2026-12-12T01:10Z", "up_b": 2 * MIB - 1, "down_b": 1000},     # just under the bar
            {"t": "2026-12-12T02:10Z", "up_b": 2 * MIB, "down_b": 1000},         # at the bar: flagged
            {"t": "2026-12-12T03:10Z", "up_b": 3 * MIB, "down_b": 1000},         # over: flagged
            {"t": "2026-12-12T04:10Z", "up_b": 3 * MIB, "down_b": 4 * MIB}]      # received exceeds sent: not flagged
    hours = meter.hour_stats(rows)
    assert meter.sustained_hours(hours, 2 * MIB) == ["02", "03"]
    assert meter.sustained_hours(hours, 3 * MIB) == ["03"]


def test_sustained_lines_per_sdk_and_per_category_with_et_beside_utc(tmp_path):
    rows = [_row("2026-12-12T03:%02dZ" % m, up=40_000, down=500) for m in range(60)]   # 2.4 MB, 60 small minutes
    _write(tmp_path, "2026-12-12", rows)
    out = _report(tmp_path, "2026-12-12", sustained_bytes=2 * MIB)
    line = "SUSTAINED UPLOAD 03:00Z-03:59Z (22:00 EST-22:59 EST): sent 2.40 MB, received 0.03 MB, 60 upload minutes"
    assert out.count(line) == 2                                            # category first-party and SDK fp-example
    cat, sdk = out.split("    category first-party")[1].split("    SDK fp-example")
    assert line in cat and line in sdk and "(Example app; owner Example Owner; first-party)" in sdk
    assert "no upload bursts" in out and "SUSTAINED RUN" not in out          # one hour is not a run
    summer = [_row("2026-07-01T12:%02dZ" % m, up=40_000) for m in range(60)]
    _write(tmp_path, "2026-07-01", summer)
    assert "12:00Z-12:59Z (08:00 EDT-08:59 EDT)" in _report(tmp_path, "2026-07-01")  # zone data, not a fixed offset
    quiet = [_row("2026-12-13T03:00Z", up=1000, down=500)]
    _write(tmp_path, "2026-12-13", quiet)
    assert "no sustained upload hours (>= 2.0 MiB sent in a UTC hour" in _report(tmp_path, "2026-12-13")


def test_runs_of_consecutive_flagged_hours():
    assert meter.hour_runs(["01", "02", "03", "05", "07", "08"]) == [["01", "02", "03"], ["07", "08"]]
    assert meter.hour_runs(["05"]) == [] and meter.hour_runs([]) == []
    assert meter.hour_runs(["09", "10", "08"]) == [["08", "09", "10"]]       # order does not matter


def test_report_lists_a_run_once_per_scope_with_its_span(tmp_path):
    rows = [_row(f"2026-12-12T{h:02d}:30Z", up=3 * MIB) for h in (1, 2, 3, 5)]
    _write(tmp_path, "2026-12-12", rows)
    out = _report(tmp_path, "2026-12-12")
    assert out.count("SUSTAINED RUN") == 2                                 # the category and the SDK
    assert "SUSTAINED RUN 01:00Z-03:59Z (20:00 EST-22:59 EST), 3 hours in a row: sent 9.44 MB, received 0.00 MB" in out
    assert out.count("SUSTAINED UPLOAD") == 8


def test_trickle_shows_as_many_upload_minutes_and_no_burst(tmp_path):
    # 24 kbit/s audio = 180 KiB a minute: under the burst bar each minute, over the hour bar in total
    rows = [_row("2026-12-12T04:%02dZ" % m, up=180 * 1024, down=2_000) for m in range(0, 60)]
    rows += [_row("2026-12-12T05:%02dZ" % m, up=0, down=5_000) for m in range(0, 10)]       # download only
    rows += [_row("2026-12-12T05:%02dZ" % m, up=300, down=100) for m in range(10, 13)]
    _write(tmp_path, "2026-12-12", rows)
    out = _report(tmp_path, "2026-12-12")
    assert "upload minutes per hour (UTC, minutes with any upload > 0): 04:00 60, 05:00 3" in out
    assert "UPLOAD BURST " not in out and "SUSTAINED UPLOAD 04:00Z" in out


def test_day_ratio_line():
    assert meter.ratio_line(3_000_000, 1_000_000) == "day ratio sent/received: 3.00 (sent 3.00 MB, received 1.00 MB)"
    assert meter.ratio_line(500_000, 0) == "day ratio sent/received: no bytes received (sent 0.50 MB)"
    assert meter.ratio_line(0, 0) == "day ratio sent/received: no traffic"


def test_report_gives_the_shared_cloud_share_no_hostname_and_ambiguous_lines(tmp_path):
    rows = [_row("2026-12-24T06:00Z", up=1_000_000, down=500_000, slot="cloud", sdk=None,
                 seen_up_b=1_500_000, seen_down_b=600_000, all_up_b=4_000_000, all_down_b=10_000_000,
                 dns={"cloud-a": 2, "ana": 1}),
            {"v": 2, "t": "2026-12-24T06:01Z", "dev": DEV, "cloud_up_b": 1_000_000, "cloud_down_b": 0,
             "cand": {"cloud": ["cloud-a", "fp-deep"]}, "seen_up_b": 1_000_000, "all_up_b": 1_000_000},
            {"v": 2, "t": "2026-12-24T06:02Z", "dev": DEV2, "all_up_b": 7_000, "all_down_b": 9_000}]
    _write(tmp_path, "2026-12-24", rows)
    out = _report(tmp_path, "2026-12-24")
    other, mine = out.split(f"  {DEV}:")                                   # devices sort by tag: DEV2 comes first
    assert "all destinations: sent 5.00 MB, received 10.00 MB" in mine
    assert "share of upload to shared clouds: 40.0% (sent 2.00 MB of 5.00 MB)" in mine
    assert "no-hostname upload (addresses never seen in a DNS answer): sent 2.50 MB (50.0% of all upload)" in mine
    assert "category names not in the map: sent 0.50 MB, received 0.10 MB over 1 active minutes" in mine
    assert "SDK shared/ambiguous in shared-cloud" in mine and "SDK cloud-a" not in mine
    assert "category shared-cloud: sent 2.00 MB, received 0.50 MB over 2 active minutes" in mine
    assert "DNS answers with no bytes given to the SDK: ana 1, cloud-a 2" in mine
    assert "share of upload to shared clouds: 0.0%" in other and "no-hostname upload" in other
    assert "map: 5 SDK entries, 1 shared" in out


def test_cover_traffic_note_when_upload_rises_with_heavy_cover_downloads(tmp_path):
    def hour(h, cover_down, cloud_up, nohost_up):
        return [{"v": 2, "t": f"2026-12-24T{h}:{m:02d}Z", "dev": DEV, "cover_down_b": cover_down // 10,
                 "cloud_up_b": cloud_up // 10, "seen_up_b": cloud_up // 10, "seen_down_b": cover_down // 10,
                 "all_up_b": (cloud_up + nohost_up) // 10, "all_down_b": cover_down // 10,
                 "cand": {"cover": ["cover-v"], "cloud": ["cloud-a"]}} for m in range(10)]
    rows = hour("01", 0, 100_000, 0) + hour("02", 0, 120_000, 0) + hour("03", 0, 80_000, 0)
    rows += hour("04", 60 * MIB, 3 * MIB, 1 * MIB)          # heavy video, and the upload rises: a note
    rows += hour("05", 60 * MIB, 100_000, 0)                # heavy video, no rise: no note
    _write(tmp_path, "2026-12-24", rows)
    out = _report(tmp_path, "2026-12-24")
    notes = [l for l in out.splitlines() if "COVER TRAFFIC" in l]
    assert len(notes) == 1 and "COVER TRAFFIC 04:00Z-04:59Z (23:00 EST-23:59 EST)" in notes[0]
    assert "sent 3.15 MB to shared clouds and 1.05 MB to unattributed destinations" in notes[0]
    assert "no hostname 1.05 MB" in notes[0] and "A lead to check, not proof." in notes[0]
    calm = hour("04", 5 * MIB, 3 * MIB, 0)                  # little video: no note
    _write(tmp_path, "2026-12-25", [dict(r, t=r["t"].replace("2026-12-24", "2026-12-25")) for r in calm])
    assert "no cover traffic notes" in _report(tmp_path, "2026-12-25")


def test_sustained_bar_env_override(monkeypatch):
    monkeypatch.setenv("UPLINK_METER_SUSTAINED_HOUR_BYTES", "1048576")
    assert meter._env_bytes("UPLINK_METER_SUSTAINED_HOUR_BYTES", 2 * MIB) == MIB
    for bad in ("", "abc", "0", "-5"):
        monkeypatch.setenv("UPLINK_METER_SUSTAINED_HOUR_BYTES", bad)
        assert meter._env_bytes("UPLINK_METER_SUSTAINED_HOUR_BYTES", 2 * MIB) == 2 * MIB
    assert meter.SUSTAINED_HOUR_BYTES == 2 * MIB or "UPLINK_METER_SUSTAINED_HOUR_BYTES" in os.environ


def _nft_body():
    t = (D / "uplink-meter.nft").read_text()
    return "\n".join(line for line in t.splitlines() if not line.strip().startswith("#"))


def test_nft_file_has_one_set_per_category_and_counts_by_client_address():
    body = _nft_body()
    for s in ("fp", "cloud", "cover", "other", "seen"):
        assert f"set {s}4 {{ type ipv4_addr; flags timeout; timeout 2h; }}" in body, s
        assert f"set {s}6 {{ type ipv6_addr; flags timeout; timeout 2h; }}" in body, s
        for rule in (f"ip daddr @{s}4 update @{s}up4 {{ ip saddr }}", f"ip saddr @{s}4 update @{s}down4 {{ ip daddr }}",
                     f"ip6 daddr @{s}6 update @{s}up6 {{ ip6 saddr }}", f"ip6 saddr @{s}6 update @{s}down6 {{ ip6 daddr }}"):
            assert rule in body, rule
    for rule in ("ip saddr 100.64.0.0/10 ip daddr != 100.64.0.0/10 update @allup4 { ip saddr }",
                 "ip6 daddr fd7a:115c:a1e0::/48 ip6 saddr != fd7a:115c:a1e0::/48 update @alldown6 { ip6 daddr }"):
        assert rule in body, rule
    assert body.count(" update @") == 24
    assert body.count("priority filter + 50") == 1 and "flush chain inet ctdc_uplink_meter count_flows" in body
    for s in meter.COUNTER_SETS:
        assert re.search(rf"set {s} {{ type ipv[46]_addr; flags dynamic; counter; size 1024; }}", body), s
    for old in ("watch4", "watch6", "up4", "down4", "up6", "down6"):
        assert f"destroy set inet ctdc_uplink_meter {old}\n" in body + "\n", old
    assert "watch-domains" not in body


OLD_TABLE = """table inet ctdc_uplink_meter {
  set watch4 { type ipv4_addr; flags timeout; timeout 2h; }
  set watch6 { type ipv6_addr; flags timeout; timeout 2h; }
  set up4 { type ipv4_addr; flags dynamic; counter; size 1024; }
  set down4 { type ipv4_addr; flags dynamic; counter; size 1024; }
  set up6 { type ipv6_addr; flags dynamic; counter; size 1024; }
  set down6 { type ipv6_addr; flags dynamic; counter; size 1024; }
  chain count_flows {
    type filter hook forward priority filter + 50; policy accept;
    ip daddr @watch4 update @up4 { ip saddr }
    ip saddr @watch4 update @down4 { ip daddr }
    ip6 daddr @watch6 update @up6 { ip6 saddr }
    ip6 saddr @watch6 update @down6 { ip6 daddr }
  }
}
"""


@pytest.mark.skipif(subprocess.run(["unshare", "-rn", "true"], capture_output=True).returncode != 0,
                    reason="no unprivileged network namespace here")
def test_nft_file_reloads_in_place_over_the_old_table(tmp_path):
    # --install reloads a loaded table: the rules must not double, the 2026-12-12 sets go, kept sets keep elements
    old = tmp_path / "old.nft"
    old.write_text(OLD_TABLE)
    new = D / "uplink-meter.nft"
    script = (f"set -e; nft=/usr/sbin/nft; $nft -f {old}; $nft add element inet ctdc_uplink_meter watch4 '{{ 192.0.2.10 }}'; "
              f"$nft -f {new}; $nft add element inet ctdc_uplink_meter fp4 '{{ 192.0.2.10 }}'; $nft -f {new}; "
              f"$nft list chain inet ctdc_uplink_meter count_flows | grep -c ' update @'; "
              f"$nft list set inet ctdc_uplink_meter fp4 | grep -c 192.0.2.10; "
              f"$nft list sets inet ctdc_uplink_meter | grep -c -E 'set (watch[46]|up[46]|down[46]) ' || true")
    r = subprocess.run(["unshare", "-rn", "sh", "-c", script], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert r.stdout.split() == ["24", "1", "0"]


def test_install_checks_and_copies_the_sdk_map_and_drops_the_old_lists():
    body = (D / "apply.sh").read_text()
    assert '"$HERE/meter.py" --check-map "$HERE/sdk-map.json" || die' in body
    assert '"$HERE/sdk-map.json" "$LIB/sdk-map.json"' in body
    assert 'rm -f "$LIB/watch-domains.txt" "$LIB/watch-domains-extra.txt"' in body
    assert body.index("--check-map") < body.index('install -d -m 0755')   # a bad map installs nothing
