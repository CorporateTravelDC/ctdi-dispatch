"""tests/scripts/test_dns_leak_watch.py -- 2026-11-27: DNS leak watch and its collector (config/dns-leak-watch/).
Synthetic fixtures only (documentation ranges 192.0.2.0/24, 198.51.100.0/24, 203.0.113.0/24, 2001:db8::/32)."""
from __future__ import annotations

import grp
import importlib.util
import json
import os
import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
D = REPO / "config/dns-leak-watch"
spec = importlib.util.spec_from_file_location("dns_leak_watch", D / "dns_leak_watch.py")
dl = importlib.util.module_from_spec(spec); spec.loader.exec_module(dl)
T = lambda name: dl.tag_of(name)            # every push and report names a device by its tag (2026-11-28)
GROUP = grp.getgrgid(os.getgid()).gr_name
NOW = 1_795_000_000.0
ME, OTHER = "192.0.2.10", "192.0.2.99"


def conf(tmp_path, **kw):
    base = {"CLIENTS": f"{ME},2001:db8::10", "IFACE": "tailscale0", "PIHOLE_LOG": str(tmp_path / "pihole.log"),
            "OUT_DIR": str(tmp_path / "out"), "READ_GROUP": GROUP, "RDNS": "no",
            "RESOLVER_LIST": str(tmp_path / "resolvers.txt"), "RESOLVER_MIN": "2", "DNSLOCK_COUNTER": "",
            "INFRA_LIST": str(tmp_path / "infra.txt"), "ECH_PROBE_MAX": "0", "ECH_NAMES": "",
            "TS_LOGIN_HOSTS": ""}                   # 2026-12-06: no live DNS from tests (refresh_login is off)
    base.update(kw)
    return dl.parse_conf("\n".join(f"{k}={v}" for k, v in base.items()))


# ---- config and rendering --------------------------------------------------------------------------------------
def test_example_config_parses_and_renders():
    c = dl.parse_conf((D / "dnsleak.conf.example").read_text())
    nft = dl.render_nft(c)
    assert "table inet ctdc_dnsleak\ndelete table inet ctdc_dnsleak\n" in nft
    assert 'iifname "tailscale0" ct state new meta l4proto { tcp, udp } jump record_new' in nft
    assert "elements = { 192.0.2.10/32 }" in nft and "update @seen4 { ip saddr . ip daddr . meta l4proto . th dport }" in nft
    assert "ip saddr @quar4 ip daddr != 100.64.0.0/10 counter drop" in nft and "ip6 saddr @quar6" in nft
    assert nft.index("jump record_new") < nft.index("ip saddr @quar4")      # attempts are recorded before the drop
    for ctr in ("c_new", "c_dns53", "c_dot", "c_quic", "c_tls"):
        assert f'counter name "{ctr}"' in nft
    assert c["DNSLOCK_COUNTER"] == "inet ctdc_dnslock dns_tailnet_redirect" and c["RESOLVER_MIN"] == 100


@pytest.mark.parametrize("bad", [
    {"CLIENTS": ""}, {"CLIENTS": "not-an-ip"}, {"CLIENTS": "10.x.x.x/8"}, {"IFACE": "eth0; flush ruleset"},
    {"PIHOLE_LOG": "relative"}, {"OUT_DIR": "/var/../etc"}, {"RESOLVER_LIST": "list.txt"}, {"READ_GROUP": "Bad Group"},
    {"SET_TIMEOUT": "forever"}, {"INDEX_HOURS": "0"}, {"RDNS": "maybe"}, {"RESOLVER_LIST_URL": "http://x/y"},
    {"RESOLVER_MIN": "0"}, {"METERED_IFACES": "enu1;reboot"}, {"DNSLOCK_COUNTER": "inet x"}, {"NTFY_URL": "ftp://x"},
    {"NTFY_TOPIC": "a b"}, {"NTFY_TOKEN_FILE": "token"},
])
def test_bad_values_are_refused(tmp_path, bad):
    with pytest.raises(dl.ConfError):
        conf(tmp_path, **bad)


def test_unknown_key_and_non_kv_lines_are_refused():
    with pytest.raises(dl.ConfError):
        dl.parse_conf("CLIENTS=192.0.2.1\nIFACE=lan0\nEXTRA=1")
    with pytest.raises(dl.ConfError):
        dl.parse_conf("CLIENTS=192.0.2.1\nIFACE=lan0\n$(reboot)")


# ---- classification tiers --------------------------------------------------------------------------------------
def idx_with(lines, t):
    idx = dl.Index(); idx.feed(lines, t); return idx




def mine_fn():
    import ipaddress
    return dl._mine_fn([ipaddress.ip_network(ME), ipaddress.ip_network("2001:db8::10")])


def test_tiers_hardcoded_other_client_cached_stale_lookup():
    idx = dl.Index()
    idx.feed([f"x query[A] mine.example.test from {ME}", "x reply mine.example.test is 198.51.100.1"], NOW)
    idx.feed([f"x query[A] theirs.example.test from {OTHER}", "x reply theirs.example.test is 198.51.100.2"], NOW)
    idx.feed([f"x query[A] old.example.test from {ME}", "x reply old.example.test is 198.51.100.3"], NOW - 72 * 3600)
    m = mine_fn()
    assert idx.classify("198.51.100.1", m, NOW, 48) == ("lookup", "mine.example.test")
    assert idx.classify("198.51.100.2", m, NOW, 48) == ("other-client", "theirs.example.test")
    assert idx.classify("198.51.100.3", m, NOW, 48) == ("cached-stale", "old.example.test")
    assert idx.classify("203.0.113.50", m, NOW, 48) == ("hardcoded", "")


def test_old_answer_only_to_others_is_hardcoded():
    idx = dl.Index()
    idx.feed([f"x query[A] x.example.test from {OTHER}", "x reply x.example.test is 198.51.100.4"], NOW - 72 * 3600)
    assert idx.classify("198.51.100.4", mine_fn(), NOW, 48) == ("hardcoded", "")


def test_bypass_kinds_win_over_tiers():
    import ipaddress
    res = [ipaddress.ip_network("203.0.113.53/32")]
    idx, m = dl.Index(), mine_fn()
    assert dl.classify_destination("203.0.113.9", "udp", 53, idx, m, res, NOW, 48)[0] == "dns53"
    assert dl.classify_destination("203.0.113.9", "tcp", 853, idx, m, res, NOW, 48)[0] == "dot"
    assert dl.classify_destination("203.0.113.9", "udp", 853, idx, m, res, NOW, 48)[0] == "doq"
    assert dl.classify_destination("203.0.113.53", "tcp", 443, idx, m, res, NOW, 48)[0] == "doh"
    assert dl.classify_destination("203.0.113.54", "tcp", 443, idx, m, res, NOW, 48)[0] == "hardcoded"
    assert dl.classify_destination("203.0.113.53", "tcp", 443, idx, m, None, NOW, 48)[0] == "hardcoded"   # no list loaded


# ---- the run: once-only, outputs, redirect delta, silent baseline ---------------------------------------------
PIHOLE = f"""x query[A] api.example.test from {ME}
x reply api.example.test is 198.51.100.7
x query[A] shared.example.test from {OTHER}
x reply shared.example.test is 198.51.100.8
"""


def test_run_outputs_and_once_only(tmp_path, monkeypatch):
    sent = []
    monkeypatch.setattr(dl, "push", lambda c, t, m, p=3, tp="": sent.append(t))
    (tmp_path / "pihole.log").write_text(PIHOLE)
    (tmp_path / "resolvers.txt").write_text("203.0.113.53\n203.0.113.54\n")
    c = conf(tmp_path, NTFY_URL="http://127.0.0.1:2586", NTFY_TOPIC="ops-health", DNSLOCK_COUNTER="inet ctdc_dnslock dns_tailnet_redirect")
    el1 = [("198.51.100.7", "tcp", 443, 2), ("203.0.113.9", "tcp", 443, 1)]
    r1 = dl.run(c, now=NOW, elements=el1, counters={"dnslock_redirect": 10})
    assert r1["first_run"] and r1["hardcoded"] == 1 and sent == []                     # silent baseline
    el2 = el1 + [("198.51.100.8", "tcp", 443, 1), ("203.0.113.20", "udp", 443, 3), ("203.0.113.53", "tcp", 443, 1),
                 ("203.0.113.60", "udp", 853, 1)]
    r2 = dl.run(c, now=NOW + 180, elements=el2, counters={"dnslock_redirect": 14})
    assert r2["new"] == 4 and r2["hardcoded"] == 1 and r2["bypass_evidence"] == 2
    assert sent == ["dns-leak-watch: 1 new hard-coded destination(s)"]                  # bypass is not pushed here
    r3 = dl.run(c, now=NOW + 360, elements=el2, counters={"dnslock_redirect": 15})
    assert r3["new"] == 0 and len(sent) == 1
    j = json.loads((tmp_path / "out/latest.json").read_text())
    assert j["schema"] == 1 and j["tool"] == "dns-leak-watch"
    assert {f["dest"] for f in j["hardcoded"]["findings"]} == {"203.0.113.9", "203.0.113.20"}
    assert {(f["dest"], f["class"]) for f in j["bypass_evidence"]["findings"]} == {("203.0.113.53", "doh"), ("203.0.113.60", "doq")}
    assert j["bypass_evidence"]["dnslock_redirect_total"] == 5 and j["bypass_evidence"]["dnslock_redirect_last_delta"] == 1
    assert j["classes"]["other-client"]["destinations"] == 1 and j["classes"]["lookup"]["destinations"] == 1
    s = (tmp_path / "out/summary.txt").read_text()
    assert s.index("== HARD-CODED IP") < s.index("-- context") < s.index("-- normal lookups")
    assert "bypass evidence: 2, reported by DNS anomaly watch" in s
    rows = (tmp_path / "out/2026-11-18.csv").read_text().splitlines()
    assert rows[0].startswith("first_seen_utc,class,") and len(rows) == 1 + 6
    for f in ("summary.txt", "latest.json", "2026-11-18.csv"):
        assert oct((tmp_path / "out" / f).stat().st_mode & 0o777) == "0o640"
    assert oct((tmp_path / "out" / "state.json").stat().st_mode & 0o777) == "0o600"     # device names: root only


def test_missing_dnslock_table_is_skipped(tmp_path):
    (tmp_path / "pihole.log").write_text("")
    c = conf(tmp_path)
    dl.run(c, now=NOW, elements=[], counters={"dnslock_redirect": None})
    j = json.loads((tmp_path / "out/latest.json").read_text())
    assert j["bypass_evidence"]["dnslock_redirect_total"] == 0 and j["resolver_list"]["loaded"] is False


def test_index_is_incremental_and_survives_rotation(tmp_path):
    log = tmp_path / "pihole.log"
    log.write_text("x reply a.example.test is 198.51.100.1\n")
    idx = dl.Index()
    dl.update_index(idx, log, 1.0, first=True)
    with open(log, "a") as fh:
        fh.write("x reply b.example.test is 198.51.100.2\n")
    dl.update_index(idx, log, 2.0, first=False)
    log.rename(tmp_path / "pihole.log.1")
    with open(tmp_path / "pihole.log.1", "a") as fh:
        fh.write("x reply c.example.test is 198.51.100.3\n")
    log.write_text("x reply d.example.test is 198.51.100.4\n")
    dl.update_index(idx, log, 3.0, first=False)
    assert set(idx.answers) == {"198.51.100.1", "198.51.100.2", "198.51.100.3", "198.51.100.4"}


# ---- resolver refresh ------------------------------------------------------------------------------------------
def test_refresh_updates_refuses_small_keeps_last_good_and_skips_metered(tmp_path):
    c = conf(tmp_path, RESOLVER_MIN="3", METERED_IFACES="enu1")
    dest = tmp_path / "resolvers.txt"
    assert dl.refresh_resolvers(c, fetch=lambda u: b"# list\n203.0.113.1\n203.0.113.2\n2001:db8::53\njunk\n", iface="end0") == 0
    good = dest.read_text()
    assert good.splitlines() == ["203.0.113.1/32", "203.0.113.2/32", "2001:db8::53/128"]
    assert oct(dest.stat().st_mode & 0o777) == "0o644"
    assert dl.refresh_resolvers(c, fetch=lambda u: b"203.0.113.1\n", iface="end0") == 1 and dest.read_text() == good
    def boom(u): raise OSError("offline")
    assert dl.refresh_resolvers(c, fetch=boom, iface="end0") == 1 and dest.read_text() == good
    called = []
    assert dl.refresh_resolvers(c, fetch=lambda u: called.append(u) or b"", iface="enu1") == 0 and called == []


# ---- public-mirror safety and install rules --------------------------------------------------------------------
REAL = re.compile(r"\b100\.(?!64\.0\.0\b)(6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d+\.\d+\b|\btail[0-9a-f]{6}\.ts\.net\b|corporatetraveldc-dispatch")


def test_no_real_tailnet_addresses_or_names_in_tracked_files():
    for p in [f for f in D.iterdir() if f.is_file()] + [REPO / "docs/DNS_LEAK_WATCH.md"]:
        assert not REAL.search(p.read_text()), p.name


def test_root_runs_only_the_installed_copy():
    apply = (D / "apply.sh").read_text()
    assert 'python3 "$HERE/' not in apply and apply.count('python3 "$LIB/dns_leak_watch.py"') >= 3
    assert apply.index('nft -c -f "$tmp"') < apply.index('install -m 0644 -o root -g root "$tmp" "$NFT_FILE"')
    for u in ("ctdc-dnsleak-watch.service", "ctdc-dnsleak-resolvers.service"):
        s = (D / u).read_text()
        assert "/usr/local/libexec/ctdc-dnsleak/dns_leak_watch.py" in s and "Nice=19" in s and "IOSchedulingClass=idle" in s


def test_only_the_resolver_unit_fetches_and_timers_have_no_self_requires():
    assert "refresh-resolvers" in (D / "ctdc-dnsleak-resolvers.service").read_text()
    assert "refresh-resolvers" not in (D / "ctdc-dnsleak-watch.service").read_text()
    src = (D / "dns_leak_watch.py").read_text()
    run_body = src[src.index("def run("):src.index("def default_iface(")]
    assert "urlopen" not in run_body and "refresh_resolvers" not in run_body
    r = (D / "ctdc-dnsleak-resolvers.timer").read_text()
    assert "OnCalendar=daily" in r and "RandomizedDelaySec=" in r
    for t in ("ctdc-dnsleak-watch.timer", "ctdc-dnsleak-resolvers.timer"):
        assert not re.search(r"^(Requires|Wants)=", (D / t).read_text(), re.M)


# ---- 2026-11-27 refinements: proxy clients, shared-address, diagnose ------------------------------------------
def test_proxy_clients_count_as_the_device(tmp_path):
    import ipaddress
    idx = dl.Index()
    idx.feed(["x query[A] api.example.test from 127.0.0.1", "x reply api.example.test is 198.51.100.7"], NOW)
    plain = dl._mine_fn([ipaddress.ip_network(ME)])
    proxied = dl._mine_fn([ipaddress.ip_network(ME)], [ipaddress.ip_network("127.0.0.1")])
    assert idx.classify("198.51.100.7", plain, NOW, 48)[0] == "other-client"
    assert idx.classify("198.51.100.7", proxied, NOW, 48)[0] == "lookup"
    assert conf(tmp_path, PROXY_CLIENTS="127.0.0.1,::1")["PROXY_CLIENTS"][1].version == 6
    with pytest.raises(dl.ConfError):
        conf(tmp_path, PROXY_CLIENTS="box")


def test_shared_address_marks_cdn_other_client_and_never_alerts(tmp_path, monkeypatch):
    sent = []
    monkeypatch.setattr(dl, "push", lambda c, t, m, p=3, tp="": sent.append(t))
    (tmp_path / "pihole.log").write_text(f"x query[A] img.example.test from {OTHER}\nx reply d111.cloudfront.net is 198.51.100.9\n"
                                         f"x query[A] own.example.test from {OTHER}\nx reply own.example.test is 198.51.100.10\n")
    c = conf(tmp_path, NTFY_URL="http://127.0.0.1:2586", NTFY_TOPIC="ops-health")
    dl.run(c, now=NOW, elements=[], counters={})
    dl.run(c, now=NOW + 180, elements=[("198.51.100.9", "tcp", 443, 1), ("198.51.100.10", "tcp", 443, 1)], counters={})
    st = json.loads((tmp_path / "out/state.json").read_text())
    assert st["seen"]["198.51.100.9|tcp|443"]["shared"] is True and st["seen"]["198.51.100.10|tcp|443"]["shared"] is False
    assert sent == []                                                   # other-client never alerts
    assert "shared-address" in (tmp_path / "out/summary.txt").read_text()
    assert json.loads((tmp_path / "out/latest.json").read_text())["shared_address"] == 1
    assert dl.is_shared("", "server-1-2-3-4.iad89.r.cloudfront.net") and not dl.is_shared("notcloudfront.net")


def test_diagnose_counts_kinds_without_addresses(tmp_path):
    c = conf(tmp_path, PROXY_CLIENTS="198.51.100.200")
    lines = [f"x query[A] a.example.test from {ME}", "x query[A] b.example.test from 127.0.0.1",
             "x query[A] c.example.test from 198.51.100.200", "x query[A] d.example.test from 192.0.2.250",
             "x query[A] e.example.test from 192.0.2.1"]
    got = dl.diagnose_counts(lines, c, {"192.0.2.1"})
    assert got == {"watched device (CLIENTS)": 1, "proxy (PROXY_CLIENTS)": 1, "this host (loopback / own address)": 2, "other": 1}


# ---- per-device CONNECTION CHECK (synthetic tailscale status; documentation addresses inside the tailnet ranges) ----
PH, PH6 = "100.64.0.11", "fd7a:115c:a1e0::11"          # synthetic peers (RFC 6598 range start; not a real tailnet)
LAP, TAB = "100.64.0.12", "100.64.0.13"
BOX = "100.64.0.1"


def ts_raw(online=("phone", "laptop", "tablet")):
    mk = lambda h, os_, ips: {"HostName": h, "OS": os_, "Online": h in online, "TailscaleIPs": ips,
                              "DNSName": f"{h}-tailnet-name.example.ts.net."}
    return {"Self": {"HostName": "box", "TailscaleIPs": [BOX]},
            "Peer": {"a": mk("phone", "android", [PH, PH6]), "b": mk("laptop", "linux", [LAP]), "c": mk("tablet", "android", [TAB])}}


def tconf(tmp_path, **kw):
    base = {"CLIENTS": "", "TAILNET": "yes", "PROXY_CLIENTS": "127.0.0.1", "CHECK_WINDOW_MIN": "10"}
    base.update(kw)
    return conf(tmp_path, **base)


class Nft:
    def __init__(self): self.ops = []
    def __call__(self, op, addrs): self.ops.append((op, tuple(addrs))); return True


def drive(tmp_path, c, passes, nft, online=("phone", "laptop", "tablet"), log_lines=None):
    """passes: list of (minutes, elements, pihole lines appended before the pass)."""
    log = tmp_path / "pihole.log"; log.write_text("")
    sent = []
    import types
    for m, el, lines in passes:
        with open(log, "a") as fh:
            fh.write("".join(l + "\n" for l in lines))
        dl.push = lambda c_, t_, m_, p_=3, tp_="": sent.append(t_)
        dl.run(c, now=NOW + m * 60, elements=el, counters={}, ts_raw=ts_raw(online), nft=nft, local={BOX, "127.0.0.1"})
    return sent, json.loads((tmp_path / "out/state.json").read_text())


def test_tailnet_ranges_are_the_only_wide_clients_allowed(tmp_path):
    c = tconf(tmp_path)
    assert [str(n) for n in c["CLIENTS"]] == ["100.64.0.0/10", "fd7a:115c:a1e0::/48"]
    with pytest.raises(dl.ConfError):
        conf(tmp_path, CLIENTS="100.0.0.0/8")
    with pytest.raises(dl.ConfError):
        conf(tmp_path, QUARANTINE="always")
    with pytest.raises(dl.ConfError):
        conf(tmp_path, DEVICE_SSH_CHECK="yes", DEVICE_SSH_USER="root")
    assert tconf(tmp_path, QUARANTINE_EXEMPT="laptop,work-pc")["QUARANTINE_EXEMPT"] == ["laptop", "work-pc"]


def test_verdicts_pass_fail_nolookup_fail_bypass_and_not_routed(tmp_path, monkeypatch):
    c = tconf(tmp_path)
    nft = Nft()
    base = [(PH, "198.51.100.7", "tcp", 443, 1), (LAP, "203.0.113.70", "tcp", 443, 1), (LAP, "203.0.113.9", "udp", 853, 1)]
    passes = [(0, base, []),                                                         # baseline
              (3, [(PH, "198.51.100.7", "tcp", 443, 3), (LAP, "203.0.113.70", "tcp", 443, 3), (LAP, "203.0.113.9", "udp", 853, 2)],
               [f"x query[A] a.example.test from {PH}", "x reply a.example.test is 198.51.100.7"]),
              (14, [(PH, "198.51.100.7", "tcp", 443, 5), (LAP, "203.0.113.70", "tcp", 443, 5), (LAP, "203.0.113.9", "udp", 853, 3)],
               [f"x query[A] a.example.test from {PH}"])]
    sent, st = drive(tmp_path, c, passes, nft)
    d = st["devices"]
    assert d["phone"]["verdict"] == "PASS"
    assert d["laptop"]["verdict"] == "FAIL" and "bypass" in d["laptop"]["reason"]
    assert d["tablet"]["verdict"] == "NOT-ROUTED"
    assert f"dns-leak-watch: {T('laptop')} FAIL" in sent and f"dns-leak-watch: {T('tablet')} NOT-ROUTED" in sent
    assert not any("phone PASS" in s for s in sent)                                   # a first PASS is not pushed
    assert not any("QUARANTINED" in s for s in sent)                                 # QUARANTINE=no by default
    j = json.loads((tmp_path / "out/latest.json").read_text())
    assert j["devices"][T("laptop")]["verdict"] == "FAIL" and PH not in json.dumps(j["devices"])
    assert "laptop" not in json.dumps(j) and "laptop" not in (tmp_path / "out/summary.txt").read_text()   # tags only
    assert PH not in (tmp_path / "out/state.json").read_text()                       # addresses only in root-state
    assert PH in (tmp_path / "out/root-state.json").read_text()
    assert oct((tmp_path / "out/root-state.json").stat().st_mode & 0o777) == "0o600"
    assert "== CONNECTION CHECK" in (tmp_path / "out/summary.txt").read_text()


def test_traffic_without_any_lookup_fails(tmp_path):
    c = tconf(tmp_path)
    passes = [(0, [(PH, "198.51.100.7", "tcp", 443, 1)], []),
              (3, [(PH, "198.51.100.7", "tcp", 443, 4)], []),
              (14, [(PH, "198.51.100.7", "tcp", 443, 9)], [])]
    _, st = drive(tmp_path, c, passes, Nft())
    assert st["devices"]["phone"]["verdict"] == "FAIL" and "no Pi-hole lookups" in st["devices"]["phone"]["reason"]


def test_proxy_lookups_count_while_the_device_is_active(tmp_path):
    c = tconf(tmp_path)
    passes = [(0, [(PH, "198.51.100.7", "tcp", 443, 1)], []),
              (3, [(PH, "198.51.100.7", "tcp", 443, 4)], ["x query[A] a.example.test from 127.0.0.1"]),
              (14, [(PH, "198.51.100.7", "tcp", 443, 9)], [])]
    _, st = drive(tmp_path, c, passes, Nft())
    assert st["devices"]["phone"]["verdict"] == "PASS"


def _fail_passes(n_windows, src=TAB):
    passes, cnt = [(0, [(src, "198.51.100.7", "tcp", 443, 1)], [])], 1
    for i in range(n_windows * 2):
        cnt += 2
        passes.append((3 + i * 6, [(src, "198.51.100.7", "tcp", 443, cnt)], []))
    return passes


def test_quarantine_after_grace_then_release_on_pass(tmp_path):
    c = tconf(tmp_path, QUARANTINE="alert-then-quarantine", QUARANTINE_GRACE_MIN="5")
    nft = Nft()
    sent, st = drive(tmp_path, c, _fail_passes(2), nft)
    assert st["devices"]["tablet"]["quarantined"] is True
    assert ("add", (TAB,)) in nft.ops and f"dns-leak-watch: QUARANTINED {T('tablet')}" in sent
    # it recovers: traffic with lookups for a full window
    log = tmp_path / "pihole.log"
    dl.push = lambda *a, **k: sent.append(a[1])
    for m, cnt in ((40, 30), (52, 40)):
        with open(log, "a") as fh:
            fh.write(f"x query[A] a.example.test from {TAB}\n")
        dl.run(c, now=NOW + m * 60, elements=[(TAB, "198.51.100.7", "tcp", 443, cnt)], counters={}, ts_raw=ts_raw(),
               nft=nft, local={BOX})
    st = json.loads((tmp_path / "out/state.json").read_text())
    assert st["devices"]["tablet"]["quarantined"] is False and ("delete", (TAB,)) in nft.ops
    assert f"dns-leak-watch: released {T('tablet')} (auto)" in sent


def test_never_quarantines_this_host_proxies_or_exempt(tmp_path):
    for kw, src, host in (({"QUARANTINE_EXEMPT": "tablet"}, TAB, "tablet"), ({"PROXY_CLIENTS": f"127.0.0.1,{TAB}"}, TAB, "tablet")):
        sub = tmp_path / host / str(len(kw)) / list(kw)[0]
        sub.mkdir(parents=True)
        c = tconf(sub, QUARANTINE="alert-then-quarantine", QUARANTINE_GRACE_MIN="0", **kw) if "PROXY_CLIENTS" not in kw else \
            conf(sub, CLIENTS="", TAILNET="yes", CHECK_WINDOW_MIN="10", QUARANTINE="alert-then-quarantine", QUARANTINE_GRACE_MIN="0", **kw)
        nft = Nft()
        _, st = drive(sub, c, _fail_passes(3, src), nft)
        assert st["devices"][host]["exempt"] is True and not st["devices"][host].get("quarantined")
        assert not any(op == "add" for op, _ in nft.ops)
    assert dl.protected("box2", [BOX], tconf(tmp_path), {BOX}, local=set())        # this host's own tailnet address


def test_manual_release_one_and_all(tmp_path, monkeypatch):
    c = tconf(tmp_path, QUARANTINE="alert-then-quarantine", QUARANTINE_GRACE_MIN="5")
    nft = Nft()
    drive(tmp_path, c, _fail_passes(2), nft)
    assert dl.release(c, "phone", nft=nft) == 1                                       # not quarantined: refused
    assert dl.release(c, "tablet", nft=nft) == 0 and ("delete", (TAB,)) in nft.ops
    st = json.loads((tmp_path / "out/state.json").read_text())
    assert st["devices"]["tablet"]["quarantined"] is False and "fail_since" not in st["devices"]["tablet"]
    assert dl.release(c, "--all", nft=nft) == 0


def test_device_check_keeps_only_pass_fail_lines(tmp_path):
    c = tconf(tmp_path, DEVICE_SSH_CHECK="yes", DEVICE_SSH_USER="tester")
    seen = []
    def runner(cmd, script):
        seen.append(cmd)
        assert script.startswith("#!/usr/bin/env bash")
        return "header\n  PASS  exit node active      ok\n  FAIL  tracker blocked   no\nsecret-ish other line\n"
    lines = dl.device_check(c, "laptop", D / "dns-lockdown-check.sh", runner)
    assert lines == ["PASS  exit node active      ok", "FAIL  tracker blocked   no"]
    assert seen[0][:3] == ["timeout", "60", "tailscale"] and seen[0][4] == "tester@laptop"
    calls = []
    passes = [(0, [], []), (3, [(LAP, "198.51.100.7", "tcp", 443, 2)], [])]
    log = tmp_path / "pihole.log"; log.write_text("")
    for m, el, _ in passes:
        dl.run(c, now=NOW + m * 60, elements=el, counters={}, ts_raw=ts_raw(), nft=Nft(), local={BOX},
               checker=lambda h: calls.append(h) or ["PASS  x"])
    assert calls == ["laptop"]                                                        # Linux peers only, once


def test_vendored_device_script_is_unchanged():
    import hashlib
    assert hashlib.sha256((D / "dns-lockdown-check.sh").read_bytes()).hexdigest() == \
        "c76506949681f4dfb5651a06a7f60b27f8d478a171b5d98fb71f7bb382f380de"


# ---- OFF-TUNNEL episodes, the captive-portal hold and its releases ------------------------------------------------
def captive_run(tmp_path, c, script, approver=None, whois=None, between=None):
    """script: list of (minute, phone_online, phone_cnt or None, lookups). Returns (pushes, final state)."""
    log = tmp_path / "pihole.log"; log.write_text("")
    pushes, nft = [], Nft()
    dl.push = lambda c_, t_, m_, p_=3, tp_="": pushes.append((t_, p_, tp_))
    for m, online, cnt, lookups in script:
        if between and m in between:
            between[m]()
        if lookups:
            with open(log, "a") as fh:
                fh.write(f"x query[A] a.example.test from {PH}\n")
        el = [(PH, "198.51.100.7", "tcp", 443, cnt)] if cnt is not None else []
        dl.run(c, now=NOW + m * 60, elements=el, counters={}, ts_raw=ts_raw(("phone",) if online else ()),
               nft=nft, local={BOX}, approver=approver, whois=whois)
    return pushes, json.loads((tmp_path / "out/state.json").read_text()), nft


OFFLINE_5 = [(0, True, 1, False), (3, True, 3, True), (6, False, None, False), (9, False, None, False),
             (12, False, None, False), (15, False, None, False), (18, True, 6, True)]


def cconf(tmp_path, **kw):
    base = {"ALWAYS_ON_HOSTS": "phone", "NTFY_P5_TOPICS": "hot-alerts"}
    base.update(kw)
    return tconf(tmp_path, **base)


def test_offline_episode_alerts_p5_once_then_holds_on_return(tmp_path):
    pushes, st, nft = captive_run(tmp_path, cconf(tmp_path), OFFLINE_5)
    p5 = [p for p in pushes if "off the tunnel" in p[0]]
    assert len(p5) == 1 and p5[0][1] == 5 and p5[0][2] == "hot-alerts" and "captive portal?" in p5[0][0]
    held = [p for p in pushes if p[0].startswith(f"dns-leak-watch: HELD {T('phone')}")]
    assert len(held) == 1 and held[0][1] == 5
    assert st["devices"]["phone"]["captive_quarantine"] is True and ("add", (PH, PH6)) in nft.ops
    assert PH not in (tmp_path / "out/state.json").read_text()


def test_online_but_not_routed_starts_an_episode_too(tmp_path):
    script = [(0, True, 1, False), (3, True, 3, True), (6, True, 3, False), (9, True, 3, False), (12, True, 3, False)]
    pushes, st, _ = captive_run(tmp_path, cconf(tmp_path), script)
    assert any("off the tunnel" in p[0] for p in pushes)
    assert st["devices"]["phone"]["off_tunnel"]["kind"] == "not-routed"


def test_short_blip_no_alert_no_hold(tmp_path):
    script = [(0, True, 1, False), (3, True, 3, True), (6, False, None, False), (8, True, 5, True)]
    pushes, st, nft = captive_run(tmp_path, cconf(tmp_path), script)
    assert not any("off the tunnel" in p[0] or "HELD" in p[0] for p in pushes)
    assert not st["devices"]["phone"].get("captive_quarantine") and not nft.ops


def test_signed_release_lifts_the_hold_at_once(tmp_path):
    calls = []
    def approver(cmd):
        calls.append(cmd)
        return "ok capt0001\n" if any(m >= 0 for m in [0]) and len(calls) > 1 else "none\n"
    pushes, st, nft = captive_run(tmp_path, cconf(tmp_path, RELEASE_APPROVAL_CMD="/usr/local/bin/gate", RELEASE_APPROVAL_USER="op"),
                                  OFFLINE_5 + [(21, True, 8, True)], approver)
    assert st["devices"]["phone"]["captive_quarantine"] is False
    assert st["devices"]["phone"]["last_release"]["how"] == "signed" and ("delete", (PH, PH6)) in nft.ops
    assert any(p[0] == f"dns-leak-watch: released {T('phone')} (signed)" for p in pushes)
    assert calls[0][:5] == ["runuser", "-u", "op", "--", "/usr/local/bin/gate"] and calls[0][5:8] == ["check", "--host", "phone"]


def test_only_an_exact_ok_line_counts_as_signed(tmp_path):
    c = cconf(tmp_path, RELEASE_APPROVAL_CMD="/usr/local/bin/gate", RELEASE_APPROVAL_USER="op")
    for out in ("ok\n", "OK capt1\n", "ok capt1; rm -rf /\n", "allowed\n", ""):
        assert dl.signed_release(c, "phone", NOW, lambda cmd, o=out: o) == ""
    assert dl.signed_release(c, "phone", NOW, lambda cmd: "ok capt-0001\n") == "capt-0001"
    assert dl.signed_release(cconf(tmp_path), "phone", NOW, lambda cmd: "ok x1234\n") == ""      # not configured


def test_auto_release_after_pass_and_minimum_hold(tmp_path):
    script = OFFLINE_5 + [(21, True, 8, True), (24, True, 10, True), (27, True, 12, True), (30, True, 14, True)]
    pushes, st, nft = captive_run(tmp_path, cconf(tmp_path, CAPTIVE_MIN_HOLD_MIN="10"), script)
    d = st["devices"]["phone"]
    assert d["captive_quarantine"] is False and d["last_release"]["how"] == "auto"
    assert any(p[0] == f"dns-leak-watch: released {T('phone')} (auto)" for p in pushes)


def test_still_held_before_the_minimum_hold(tmp_path):
    script = OFFLINE_5 + [(21, True, 8, True), (24, True, 10, True)]
    _, st, _ = captive_run(tmp_path, cconf(tmp_path, CAPTIVE_MIN_HOLD_MIN="10"), script)
    assert st["devices"]["phone"]["captive_quarantine"] is True


def test_not_always_on_gets_no_p5_and_no_hold(tmp_path):
    pushes, st, nft = captive_run(tmp_path, tconf(tmp_path, NTFY_P5_TOPICS="hot-alerts"), OFFLINE_5)
    assert not any("off the tunnel" in p[0] or "HELD" in p[0] for p in pushes) and not nft.ops


def test_exempt_always_on_host_gets_the_p5_but_is_never_held(tmp_path):
    pushes, st, nft = captive_run(tmp_path, cconf(tmp_path, QUARANTINE_EXEMPT="phone"), OFFLINE_5)
    assert any("off the tunnel" in p[0] for p in pushes) and not any("HELD" in p[0] for p in pushes)
    assert not st["devices"]["phone"].get("captive_quarantine") and not nft.ops


def test_manual_release_clears_a_captive_hold(tmp_path):
    c = cconf(tmp_path)
    captive_run(tmp_path, c, OFFLINE_5)
    assert dl.release(c, "phone", nft=Nft()) == 0
    d = json.loads((tmp_path / "out/state.json").read_text())["devices"]["phone"]
    assert d["captive_quarantine"] is False and d["last_release"]["how"] == "manual"


def test_release_approval_config_is_validated(tmp_path):
    for bad in ({"RELEASE_APPROVAL_CMD": "gate"}, {"RELEASE_APPROVAL_CMD": "/bin/gate --x"},
                {"RELEASE_APPROVAL_CMD": "/bin/gate"}, {"RELEASE_APPROVAL_CMD": "/bin/gate", "RELEASE_APPROVAL_USER": "root"},
                {"ALWAYS_ON_HOSTS": "a;c"}, {"NTFY_P5_TOPICS": "a;b"}, {"OFF_TUNNEL_ALERT_MIN": "0"}):
        with pytest.raises(dl.ConfError):
            cconf(tmp_path, **bad)


def test_star_watches_every_peer_and_p5_goes_to_every_topic(tmp_path):
    c = cconf(tmp_path, ALWAYS_ON_HOSTS="*", NTFY_P5_TOPICS="ops-health,hot-alerts")
    pushes, st, _ = captive_run(tmp_path, c, OFFLINE_5)
    p5 = [p for p in pushes if "off the tunnel" in p[0]]
    assert sorted(p[2] for p in p5) == ["hot-alerts", "ops-health"]               # once per topic, one episode
    assert st["devices"]["phone"]["captive_quarantine"] is True


def test_star_never_watches_this_host_or_proxies(tmp_path):
    c = cconf(tmp_path, ALWAYS_ON_HOSTS="*", PROXY_CLIENTS=f"127.0.0.1,{PH}")
    pushes, st, nft = captive_run(tmp_path, c, OFFLINE_5)
    assert not any("off the tunnel" in p[0] or "HELD" in p[0] for p in pushes) and not nft.ops


def test_star_still_needs_recent_routing(tmp_path):
    script = [(0, True, None, False), (3, True, None, False), (6, False, None, False), (12, False, None, False),
              (40, True, 1, True)]
    pushes, st, nft = captive_run(tmp_path, cconf(tmp_path, ALWAYS_ON_HOSTS="*"), script)
    assert not any("off the tunnel" in p[0] or "HELD" in p[0] for p in pushes)   # never used the exit node: no page


# 2026-11-27: the first install failed because a chain was named "fwd", an nft keyword (the fwd statement).
NFT_KEYWORDS = {"fwd", "dup", "log", "counter", "limit", "reject", "drop", "accept", "queue", "notrack", "flow",
                "meta", "ct", "ip", "ip6", "inet", "tcp", "udp", "set", "map", "table", "chain", "jump", "goto",
                "return", "masquerade", "redirect", "snat", "dnat", "tproxy", "synproxy", "last", "quota", "secmark"}


def test_chain_and_set_names_are_not_nft_keywords():
    c = dl.parse_conf((REPO / "config/dns-leak-watch/dnsleak.conf.example").read_text())
    nft = dl.render_nft(c)
    names = re.findall(r"^\s*(?:chain|set|counter)\s+([A-Za-z0-9_]+)\s*\{", nft, re.M)
    assert names, "no chains/sets found"
    assert not (set(names) & NFT_KEYWORDS), set(names) & NFT_KEYWORDS


# ---- 2026-11-27 (2): Tailscale relays, learned resolvers, forward defense, the daily refresh ---------------------
RELAY = "198.51.100.200"                                # synthetic stand-in for a Tailscale DERP address


def test_block_renders_and_never_names_a_keyword(tmp_path):
    c = conf(tmp_path, BLOCK="yes")
    nft = dl.render_nft(c)
    assert "chain pre_dns" in nft and "priority dstnat - 10" in nft and "fib daddr type != local" in nft
    assert nft.count('counter name "c_blocked" reject') == 6 and "@resolvers4 tcp dport 443" in nft
    assert nft.index("jump record_new") < nft.index('counter name "c_blocked"') < nft.index("@quar4")
    assert 'c_blocked" reject' not in dl.render_nft(conf(tmp_path))                  # BLOCK=no: detection only
    names = re.findall(r"^\s*(?:chain|set|counter)\s+([A-Za-z0-9_]+)\s*\{", nft, re.M)
    assert not (set(names) & NFT_KEYWORDS)
    with pytest.raises(dl.ConfError):
        conf(tmp_path, BLOCK="maybe")


def test_relay_is_infra_not_hardcoded_and_old_findings_are_reclassified(tmp_path, monkeypatch):
    sent = []
    monkeypatch.setattr(dl, "push", lambda c, t, m, p=3, tp="": sent.append(t))
    (tmp_path / "pihole.log").write_text("")
    c = conf(tmp_path, NTFY_URL="http://127.0.0.1:2586", NTFY_TOPIC="t")
    dl.run(c, now=NOW, elements=[("203.0.113.1", "tcp", 443, 1)], counters={})
    dl.run(c, now=NOW + 180, elements=[(RELAY, "tcp", 80, 1)], counters={})          # before the list knew it
    assert sent == ["dns-leak-watch: 1 new hard-coded destination(s)"]
    (tmp_path / "infra.txt").write_text(f"# test\n{RELAY}\n")
    dl.run(c, now=NOW + 360, elements=[(RELAY, "tcp", 80, 2), ("198.51.100.201", "udp", 3478, 1)], counters={})
    j = json.loads((tmp_path / "out/latest.json").read_text())
    assert RELAY not in {f["dest"] for f in j["hardcoded"]["findings"]} and j["infra"]["destinations"] == 1
    assert "-- known infrastructure" in (tmp_path / "out/summary.txt").read_text()
    (tmp_path / "infra.txt").write_text(f"{RELAY}\n198.51.100.202\n")
    assert dl.classify_destination("198.51.100.202", "udp", 853, dl.Index(), mine_fn(), [], NOW, 48,
                                   dl.load_resolvers(str(tmp_path / "infra.txt")))[0] == "doq"   # bypass still wins


def test_direct_dns_is_attributed_learned_and_blocked_unless_local_or_shared(tmp_path, monkeypatch):
    sent, added = [], []
    monkeypatch.setattr(dl, "push", lambda c, t, m, p=3, tp="": sent.append((t, m)))
    log = tmp_path / "pihole.log"
    log.write_text(f"x query[A] www.shop.example from {OTHER}\nx reply www.shop.example is 203.0.113.99\n")
    c = tconf(tmp_path, BLOCK="yes", NTFY_URL="http://127.0.0.1:2586", NTFY_TOPIC="t")
    run = lambda m, dd: dl.run(c, now=NOW + m * 60, elements=[], counters={}, ts_raw=ts_raw(), nft=Nft(),
                               local={BOX}, dnsdst=dd, adder=lambda a: added.extend(a) or True)
    run(0, [])
    run(3, [(PH, "203.0.113.53", "udp", 53, 40), (LAP, "192.168.x.x", "udp", 53, 3), (PH, "203.0.113.99", "udp", 53, 1)])
    lr = json.loads((tmp_path / "out/learned-resolvers.json").read_text())
    assert added == ["203.0.113.53"]                                                  # LAN and shared: never blocked
    assert lr["203.0.113.53"]["block"] and lr["203.0.113.53"]["hosts"] == ["phone"] and lr["203.0.113.53"]["via"] == ["udp/53"]
    assert not lr["192.168.x.x"]["block"] and lr["203.0.113.99"]["shared"] == ["www.shop.example"]
    assert len(sent) == 1 and "3 hard-coded resolver(s) learned" in sent[0][0] and f"203.0.113.53 via udp/53 from {T('phone')} BLOCKED" in sent[0][1]
    s = (tmp_path / "out/summary.txt").read_text()
    assert "== DNS SENT STRAIGHT TO AN OUTSIDE RESOLVER" in s and f"from {T('phone')} 40" in s
    j = json.loads((tmp_path / "out/latest.json").read_text())
    assert j["dns_destinations"][0]["dest"] == "203.0.113.53" and j["learned_resolvers"] == 3 and j["enforce"]["block"]
    run(6, [(PH, "203.0.113.53", "udp", 53, 55)])
    assert len(sent) == 1 and added == ["203.0.113.53"]                               # once only
    assert json.loads((tmp_path / "out/state.json").read_text())["dnsdst"]["203.0.113.53|udp|53"]["conns"] == 55


def test_a_blocked_attempt_is_counted_not_failed(tmp_path):
    c = tconf(tmp_path, BLOCK="yes")
    look = [f"x query[A] a.example.test from {LAP}", "x reply a.example.test is 198.51.100.7"]
    passes = [(0, [(LAP, "198.51.100.7", "tcp", 443, 1), (LAP, "203.0.113.9", "tcp", 853, 1)], []),
              (3, [(LAP, "198.51.100.7", "tcp", 443, 3), (LAP, "203.0.113.9", "tcp", 853, 2)], look),
              (14, [(LAP, "198.51.100.7", "tcp", 443, 5), (LAP, "203.0.113.9", "tcp", 853, 4)], look[:1])]
    sent, st = drive(tmp_path, c, passes, Nft())
    assert st["devices"]["laptop"]["verdict"] == "PASS" and "BLOCKED" in st["devices"]["laptop"]["reason"]
    j = json.loads((tmp_path / "out/latest.json").read_text())
    assert [f["blocked"] for f in j["bypass_evidence"]["findings"]] == [True]


DERP = json.dumps({"Regions": {"1": {"Nodes": [{"IPv4": RELAY, "IPv6": "2001:db8::200"}, {"IPv4": "198.51.100.201"}]}}})


def fetcher(table):
    def f(u):
        for k, v in table.items():
            if k in u:
                if isinstance(v, Exception):
                    raise v
                return v.encode()
        raise OSError("no route")
    return f


def rconf(tmp_path, **kw):
    base = {"RESOLVER_LIST_URL": "https://lists.example/doh.txt", "RESOLVER_EXTRA_URLS": "https://lists.example/extra.txt",
            "RESOLVER_DOMAINS_URL": "https://lists.example/domains.txt", "INFRA_URL": "https://lists.example/ts.txt",
            "INFRA_CHECK_URL": "https://control.example/derpmap", "RESOLVER_MIN": "2"}
    base.update(kw)
    return conf(tmp_path, **base)


def test_infra_is_the_official_map_and_the_community_list_is_only_compared(tmp_path):
    c = rconf(tmp_path)
    table = {"doh.txt": "203.0.113.53\n", "extra.txt": "203.0.113.54\n", "domains.txt": "",
             "ts.txt": f"{RELAY}\n2001:db8::200\n203.0.113.66\n", "derpmap": DERP}
    assert dl.refresh_resolvers(c, fetch=fetcher(table), iface="end0", loader=lambda: False) == 0
    infra = [l for l in (tmp_path / "infra.txt").read_text().splitlines() if not l.startswith("#")]
    official = sorted(dl.derp_addresses(DERP))
    assert infra == official and "198.51.100.201" in infra   # 2026-11-28: a relay not on the community list is kept
    assert "203.0.113.66" not in infra                                                 # not Tailscale's: never kept
    assert "jmaddington/tailscale-ips" in (tmp_path / "infra.txt").read_text()
    table["derpmap"] = OSError("down")
    dl.refresh_resolvers(c, fetch=fetcher(table), iface="end0", loader=lambda: False)  # last good copy of the map
    assert [l for l in (tmp_path / "infra.txt").read_text().splitlines() if not l.startswith("#")] == infra


def test_first_run_without_the_official_map_uses_the_pinned_seed(tmp_path):
    seed = tmp_path / "tailscale.all.txt"; seed.write_text(f"{RELAY}\n")
    c = rconf(tmp_path, INFRA_SEED=str(seed))
    table = {"doh.txt": "203.0.113.53\n203.0.113.54\n", "domains.txt": ""}
    dl.refresh_resolvers(c, fetch=fetcher(table), iface="end0", loader=lambda: False)
    assert "pinned seed" in (tmp_path / "infra.txt").read_text() and RELAY in (tmp_path / "infra.txt").read_text()
    (tmp_path / "infra.txt").unlink()
    c2 = rconf(tmp_path, INFRA_SEED=str(seed), METERED_IFACES="enu1")
    assert dl.refresh_resolvers(c2, fetch=lambda u: (_ for _ in ()).throw(AssertionError("no fetch")), iface="enu1") == 0
    assert RELAY in (tmp_path / "infra.txt").read_text()                             # seeded even on a metered route


def test_refresh_merges_known_and_learned_and_keeps_the_blocklist_safe(tmp_path):
    c = rconf(tmp_path, BLOCK="yes", ECH_PROBE_MAX="10", ECH_NAMES="cloudflare-ech.com")
    out = tmp_path / "out"; out.mkdir()
    (out / "root-state.json").write_text(json.dumps({"index": {"queries": {"chat.example": {ME: NOW}, "dns.resolver.example": {ME: NOW}},
        "answers": {"203.0.113.80": {"dns.resolver.example": NOW}, "203.0.113.54": {"cdn.site.example": NOW}}}}))
    (out / "learned-resolvers.json").write_text(json.dumps({"203.0.113.90": {"first": NOW, "last": NOW, "via": ["udp/53"],
        "hosts": ["phone"], "kind": "hard-coded"}, "203.0.113.91": {"first": 1, "last": 1, "via": ["udp/53"], "hosts": [], "kind": "hard-coded"}}))
    table = {"doh.txt": f"203.0.113.53\n203.0.113.54\n{RELAY}\n10.0.0.0\n", "extra.txt": "203.0.113.53\n2001:db8::53\n",
             "domains.txt": "*.resolver.example\n", "ts.txt": f"{RELAY}\n", "derpmap": DERP}
    loads = []
    real_time = dl.time.time                    # 2026-11-28: was restored from the patched attribute, so the clock stayed
    dl.time.time = lambda: NOW                  # frozen for every later test
    try:
        rc = dl.refresh_resolvers(c, fetch=fetcher(table), iface="end0", prober=lambda n: 'ech="AEn+DQ"' if n == "chat.example" else "",
                                  loader=lambda: loads.append(1) or False)
    finally:
        dl.time.time = real_time
    assert rc == 0
    lst = (tmp_path / "resolvers.txt").read_text().splitlines()
    assert {"203.0.113.53/32", "2001:db8::53/128", "203.0.113.80/32", "203.0.113.90/32"} <= set(lst)
    assert "203.0.113.91/32" not in lst                                               # unseen > LEARNED_DAYS: dropped
    blk = [l for l in (tmp_path / "blocked-resolvers.txt").read_text().splitlines() if not l.startswith("#")]
    assert "203.0.113.53/32" in blk and "2001:db8::53/128" in blk
    assert not {f"{RELAY}/32", "10.x.x.x/32", "203.0.113.54/32"} & set(blk)        # relay, LAN, shared: never
    assert not dl.blockable("fe80::1", []) and not dl.blockable("127.0.0.1", []) and not dl.blockable("fd7a:115c:a1e0::5", [])
    lr = json.loads((out / "learned-resolvers.json").read_text())
    assert lr["203.0.113.80"]["kind"] == "public-learned" and lr["203.0.113.80"]["via"] == ["pihole:dns.resolver.example"]
    assert (out / "ech-names.txt").read_text().split() == ["chat.example", "cloudflare-ech.com"]
    assert loads == [1]                                                               # BLOCK=yes tries to reload the sets


def test_load_sets_is_one_transaction_and_empty_without_block(tmp_path):
    c = conf(tmp_path, BLOCK="yes")
    (tmp_path / "blocked-resolvers.txt").write_text("# x\n203.0.113.53/32\n2001:db8::53/128\n")
    (tmp_path / "out").mkdir()
    (tmp_path / "out/learned-resolvers.json").write_text(json.dumps({"203.0.113.90": {"block": True}, "192.168.x.x": {"block": False}}))
    got = []
    class R: returncode, stderr = 0, ""
    assert dl.load_sets(c, runner=lambda sc: got.append(sc) or R()) == 0
    sc = got[0]
    assert sc.startswith("flush set inet ctdc_dnsleak resolvers4\nflush set inet ctdc_dnsleak resolvers6\n")
    assert "203.0.113.53/32, 203.0.113.90/32" in sc and "2001:db8::53/128" in sc and "192.168.x.x" not in sc
    got.clear()
    dl.load_sets(conf(tmp_path), runner=lambda sc: got.append(sc) or R())
    assert "add element" not in got[0]


def test_lockdown_check_tries_the_bypasses():
    s = (D / "dns-lockdown-check.sh").read_text()
    for probe in ("/dev/tcp/1.1.1.1/853", "https://1.1.1.1/dns-query", "https://8.8.8.8/resolve", "kdig +quic"):
        assert probe in s
    assert "Nine checks" in s and "SKIP" in s


# -- 2026-11-28: the Pixel stayed held after a valid signed release filed under its tailnet name -------------------
GATE = {"RELEASE_APPROVAL_CMD": "/usr/local/bin/gate", "RELEASE_APPROVAL_USER": "op"}
MKEY = "mkey:" + "c3" * 32


def test_a_signed_release_is_matched_by_the_machine_key(tmp_path):
    calls = []
    def approver(cmd):
        calls.append(cmd)
        return "ok capt0002\n" if cmd[-2:] == ["--machine", MKEY] and len(calls) > 1 else "none\n"
    pushes, st, nft = captive_run(tmp_path, cconf(tmp_path, **GATE), OFFLINE_5 + [(21, True, 8, True)], approver,
                                  whois=lambda addr: MKEY if addr == PH else "")
    assert st["devices"][MKEY]["last_release"]["how"] == "signed" and ("delete", (PH, PH6)) in nft.ops
    assert st["devices"][MKEY]["host"] == "phone"                                  # keyed by machine key, named
    assert MKEY not in (tmp_path / "out/latest.json").read_text()                  # the key stays in root state


def test_a_release_filed_under_the_tailnet_name_counts(tmp_path):
    def approver(cmd):
        return "ok capt0003\n" if cmd[7] == "phone-tailnet-name" else "none\n"
    pushes, st, nft = captive_run(tmp_path, cconf(tmp_path, **GATE), OFFLINE_5 + [(21, True, 8, True)], approver)
    assert st["devices"]["phone"]["captive_quarantine"] is False and ("delete", (PH, PH6)) in nft.ops


def test_a_signed_release_lifts_a_quarantine_too_and_starts_the_grace(tmp_path):
    sp = tmp_path / "out/state.json"
    def quarantine():
        st = json.loads(sp.read_text())
        st["devices"]["phone"].update(quarantined=True, fail_since=NOW)
        sp.write_text(json.dumps(st))
    ok = {"n": 0}
    def approver(cmd):
        ok["n"] += 1
        return "ok capt0004\n" if ok["n"] > 2 else "none\n"
    pushes, st, nft = captive_run(tmp_path, cconf(tmp_path, **GATE), OFFLINE_5 + [(21, True, 8, True), (24, True, 9, True)],
                                  approver, between={21: quarantine})
    d = st["devices"]["phone"]
    assert not d["captive_quarantine"] and not d["quarantined"] and "fail_since" not in d
    assert d["grace_until"] >= NOW + 21 * 60 + 30 * 60 - 1 and ("delete", (PH, PH6)) in nft.ops


def test_released_while_off_the_tunnel_it_is_not_held_again_on_return(tmp_path):
    c = cconf(tmp_path)
    script = OFFLINE_5 + [(21, False, None, False), (24, False, None, False), (27, False, None, False),
                          (30, False, None, False), (33, True, 9, True)]
    rel = lambda: dl.release(c, "phone", nft=Nft())
    pushes, st, _ = captive_run(tmp_path, c, script, between={24: rel})
    held = [p for p in pushes if "HELD" in p[0]]
    assert len(held) == 1                                                          # the first hold only
    assert any("not held again" in p[0] or "back on the tunnel" in p[0] for p in pushes)
    assert not st["devices"]["phone"].get("captive_quarantine")


def test_manual_release_by_tag_or_either_name_and_a_miss_lists_tags_only(tmp_path, capsys):
    c = cconf(tmp_path)
    for name in ("phone", "phone-tailnet-name", T("phone"), "PHONE"):
        captive_run(tmp_path, c, OFFLINE_5 if name == "phone" else [(30 + len(name), False, None, False)])
        st = json.loads((tmp_path / "out/state.json").read_text())
        st["devices"]["phone"]["captive_quarantine"] = True
        (tmp_path / "out/state.json").write_text(json.dumps(st))
        assert dl.release(c, name, nft=Nft()) == 0, name
    capsys.readouterr()
    st = json.loads((tmp_path / "out/state.json").read_text())
    st["devices"]["phone"]["captive_quarantine"] = True
    (tmp_path / "out/state.json").write_text(json.dumps(st))
    assert dl.release(c, "phone-renamed-in-console", nft=Nft()) == 1
    out = capsys.readouterr().out
    assert "no held device by that name" in out and T("phone") in out and "phone" not in out.replace(T("phone"), "")


def test_exempt_by_the_tailnet_name(tmp_path):
    pushes, st, nft = captive_run(tmp_path, cconf(tmp_path, QUARANTINE_EXEMPT="phone-tailnet-name"), OFFLINE_5)
    assert st["devices"]["phone"]["exempt"] and not st["devices"]["phone"].get("captive_quarantine") and not nft.ops


def test_tags_are_keyed_and_stable(tmp_path):
    k1, k2 = bytes(range(32)), bytes(range(1, 33))
    assert dl.tag_of("Phone", k1) == dl.tag_of("phone", k1) != dl.tag_of("phone", k2)
    assert re.fullmatch(r"dev-[0-9a-f]{10}", dl.tag_of("phone", k1))
    c = cconf(tmp_path, TAG_KEY_FILE=str(tmp_path / "k"))
    assert dl.load_tag_key(c) == b"" if os.geteuid() != 0 else True                # only root makes the key
    (tmp_path / "k").write_text(k1.hex())
    assert dl.load_tag_key(c) == k1


def test_status_lists_held_devices_by_tag_only(tmp_path, capsys):
    c = cconf(tmp_path)
    captive_run(tmp_path, c, OFFLINE_5)
    (tmp_path / "dnsleak.conf").write_text("\n".join(f"{k}={v}" for k, v in {"CLIENTS": "", "TAILNET": "yes",
        "OUT_DIR": str(tmp_path / "out"), "PIHOLE_LOG": str(tmp_path / "pihole.log"), "IFACE": "tailscale0",
        "ALWAYS_ON_HOSTS": "phone"}.items()) + "\n")
    capsys.readouterr()
    assert dl.main(["status", "--conf", str(tmp_path / "dnsleak.conf")]) == 0
    out = capsys.readouterr().out
    assert f"held: {T('phone')} (captive)" in out and "phone" not in out.replace(T("phone"), "")

# ---- 2026-11-27 (3): the quiet hold notice ------------------------------------------------------------------------
def test_a_hold_files_the_release_request_and_announces_it_quietly(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(dl, "request_release", lambda c, h, reason, runner=None: calls.append((h, reason)) or "appr_x1")
    c = cconf(tmp_path, HOLD_NOTICE_TOPIC="quiet-topic")
    pushes, st, nft = captive_run(tmp_path, c, OFFLINE_5)
    assert st["devices"]["phone"]["captive_quarantine"] and calls and calls[0][0] == "phone"
    quiet = [p for p in pushes if p[2] == "quiet-topic"]
    assert quiet == [(f"{T('phone')}: pending", 1, "quiet-topic")]                      # priority 1, neutral title
    assert not any("HELD" in t for t, _, _ in pushes)                           # no loud HELD push
    assert any(p_ == 5 and "off the tunnel" in t for t, p_, _ in pushes)          # the off-tunnel alert stays


def test_request_release_parses_both_answers_and_refuses_anything_else():
    c = dl.parse_conf("CLIENTS=192.0.2.10\nIFACE=tailscale0\nRELEASE_APPROVAL_CMD=/opt/x/gate.sh\nRELEASE_APPROVAL_USER=op\n")
    assert dl.request_release(c, "phone", "r", runner=lambda cmd: "requested ab12cd; sign with: x\n") == "ab12cd"
    assert dl.request_release(c, "phone", "r", runner=lambda cmd: "already pending ab12cd; sign with: x\n") == "ab12cd"
    assert dl.request_release(c, "phone", "r", runner=lambda cmd: "refused: nope\n") == ""
    seen = []
    dl.request_release(c, "phone", "r", runner=lambda cmd: seen.append(cmd) or "")
    assert seen[0][:4] == ["runuser", "-u", "op", "--"] and seen[0][5] == "request"
    assert seen[0][-1] == "--filed-by-watch"                  # the watch is holding it this pass; latest.json lags
    tagged = "(the leak watch's held list could not be read here: x)\nrequested ab12cd for dev-0123456789; sign with: x\n"
    assert dl.request_release(c, "phone", "r", runner=lambda cmd: tagged) == "ab12cd"     # the gate's 2026-11-28 reply
    with pytest.raises(dl.ConfError):
        dl.parse_conf("CLIENTS=192.0.2.10\nIFACE=tailscale0\nHOLD_NOTICE_PRIORITY=9\n")


def test_the_device_release_script_signs_only_through_approve_and_relocks():
    s = (D / "devices" / "ctdc-release").read_text()
    assert not REAL.search(s)
    assert '"$OP@$BOX" release' in s and "approve.sh" not in s.split("set -uo pipefail")[1]   # only the box's gate
    assert "--on-active=5min" in s and "--relock" in s                   # the portal opening always closes itself
    assert "--title=\" \" --text=\"\"" in s and "termux-dialog text -p -t \" \"" in s    # the blank box, every device
    assert "source " not in s and ". \"$CONF\"" not in s                  # settings are read, never sourced


def test_a_hold_is_verified_only_while_the_device_is_online_and_routed_here(tmp_path, monkeypatch):
    monkeypatch.setattr(dl, "request_release", lambda c, h, reason, runner=None: "appr_x1")
    c = cconf(tmp_path, HOLD_NOTICE_TOPIC="quiet-topic")
    script = OFFLINE_5 + [(21, True, 9, False)]                           # held, still sending traffic through here
    pushes, st, nft = captive_run(tmp_path, c, script)
    assert st["devices"]["phone"]["captive_quarantine"] and st["devices"]["phone"]["hold_verified"] is True
    pushes, st, nft = captive_run(tmp_path, c, [(45, True, None, False)])   # online, nothing routed for 20+ min
    assert st["devices"]["phone"]["hold_verified"] is False
    held = {"devices": {"phone": {"verdict": "FAIL", "online": True, "captive_quarantine": True, "hold_verified": True},
                        "tablet": {"verdict": "FAIL", "online": True, "quarantined": True, "hold_verified": False}}}
    s = "\n".join(dl.device_summary(held, NOW))
    assert "HELD(captive portal) (verified: online, routed, dropped)" in s and "(not verified: not routed here now)" in s


# -- 2026-11-28: records keyed by the machine key: a rename keeps a hold, a reinstall inherits it ------------------
MK_A = "mkey:" + "a1" * 32
MK_B = "mkey:" + "b2" * 32


def held_run(tmp_path, c, steps):
    """steps: (minute, host, machine, online, cnt, lookups). One peer at PH/PH6. Returns (pushes, state, nft)."""
    log = tmp_path / "pihole.log"; log.write_text("")
    pushes, nft = [], Nft()
    dl.push = lambda c_, t_, m_, p_=3, tp_="": pushes.append((t_, p_, tp_))
    for m, host, mk, online, cnt, lookups in steps:
        if lookups:
            with open(log, "a") as fh:
                fh.write(f"x query[A] a.example.test from {PH}\n")
        raw = {"Self": {"HostName": "box", "TailscaleIPs": [BOX]},
               "Peer": {"a": {"HostName": host, "OS": "android", "Online": online, "TailscaleIPs": [PH, PH6],
                              "DNSName": "phone-tailnet-name.example.ts.net.", "PublicKey": f"nodekey:{mk[-6:]}"}}}
        el = [(PH, "198.51.100.7", "tcp", 443, cnt)] if cnt is not None else []
        dl.run(c, now=NOW + m * 60, elements=el, counters={}, ts_raw=raw, nft=nft, local={BOX},
               whois=lambda addr, k=mk: k)
    return pushes, json.loads((tmp_path / "out/state.json").read_text()), nft


HOLD = [(0, "phone", MK_A, True, 1, False), (3, "phone", MK_A, True, 3, True), (6, "phone", MK_A, False, None, False),
        (9, "phone", MK_A, False, None, False), (12, "phone", MK_A, False, None, False),
        (15, "phone", MK_A, False, None, False), (18, "phone", MK_A, True, 6, True)]


def test_a_rename_keeps_the_hold(tmp_path):
    pushes, st, _ = held_run(tmp_path, cconf(tmp_path), HOLD + [(21, "phone-renamed", MK_A, True, 8, True)])
    assert list(st["devices"]) == [MK_A]                                         # one record, by machine key
    d = st["devices"][MK_A]
    assert d["captive_quarantine"] is True and d["host"] == "phone-renamed"      # still held under the new name


def test_a_reinstall_under_the_held_name_inherits_the_hold_and_says_so(tmp_path):
    pushes, st, nft = held_run(tmp_path, cconf(tmp_path), HOLD + [(21, "phone", MK_B, True, 8, True)])
    new, old = st["devices"][MK_B], st["devices"][MK_A]
    assert new["captive_quarantine"] is True and new["rekeyed_from"] == dl.tag_of(MK_A)
    assert not old["captive_quarantine"]
    rk = [p for p in pushes if "RE-KEYED while held" in p[0]]
    assert len(rk) == 1 and rk[0][1] == 5 and dl.tag_of(MK_B) in rk[0][0]
    assert ("add", (PH, PH6)) in nft.ops


def test_a_new_key_under_the_name_does_not_inherit_while_the_old_key_is_still_on_the_tailnet(tmp_path):
    c = cconf(tmp_path)
    held_run(tmp_path, c, HOLD)
    st = json.loads((tmp_path / "out/state.json").read_text())
    assert st["devices"][MK_A]["captive_quarantine"]
    # the same name, a new key, while the old key is present too (two peers): no inheritance
    log = tmp_path / "pihole.log"
    raw = {"Self": {"HostName": "box", "TailscaleIPs": [BOX]},
           "Peer": {"a": {"HostName": "phone", "OS": "android", "Online": True, "TailscaleIPs": [PH, PH6]},
                    "b": {"HostName": "phone", "OS": "android", "Online": True, "TailscaleIPs": [LAP]}}}
    keys = {PH: MK_A, LAP: MK_B}
    dl.run(c, now=NOW + 21 * 60, elements=[], counters={}, ts_raw=raw, nft=Nft(), local={BOX}, whois=lambda a: keys[a])
    st = json.loads((tmp_path / "out/state.json").read_text())
    assert not st["devices"][MK_B].get("captive_quarantine") and st["devices"][MK_A]["captive_quarantine"]


def test_a_record_kept_under_the_name_moves_to_the_machine_key(tmp_path):
    c = cconf(tmp_path)
    held_run(tmp_path, c, [(m, h, "", o, n, q) for m, h, _, o, n, q in HOLD])   # no machine key yet: by name
    st = json.loads((tmp_path / "out/state.json").read_text())
    assert "phone" in st["devices"] and st["devices"]["phone"]["captive_quarantine"]
    _, st, _ = held_run(tmp_path, c, [(21, "phone", MK_A, True, 8, True)])
    assert "phone" not in st["devices"] and st["devices"][MK_A]["captive_quarantine"] is True


def test_exempt_by_tag_survives_a_rename(tmp_path):
    tag = dl.tag_of(MK_A)
    pushes, st, nft = held_run(tmp_path, cconf(tmp_path, QUARANTINE_EXEMPT=tag),
                               HOLD[:-1] + [(18, "phone-renamed", MK_A, True, 6, True)])
    assert st["devices"][MK_A]["exempt"] and not st["devices"][MK_A].get("captive_quarantine") and not nft.ops


def test_latest_json_never_names_a_device(tmp_path):
    held_run(tmp_path, cconf(tmp_path), HOLD)
    j = (tmp_path / "out/latest.json").read_text()
    assert '"phone' not in j and "phone-tailnet-name" not in j and MK_A not in j


def test_tag_lookup_by_either_name_prints_only_the_tag(tmp_path, capsys):
    held_run(tmp_path, cconf(tmp_path), HOLD[:2])
    (tmp_path / "dnsleak.conf").write_text("\n".join(f"{k}={v}" for k, v in {"CLIENTS": "", "TAILNET": "yes",
        "OUT_DIR": str(tmp_path / "out"), "PIHOLE_LOG": str(tmp_path / "pihole.log"), "IFACE": "tailscale0"}.items()) + "\n")
    for name in ("phone", "PHONE", "phone-tailnet-name"):
        capsys.readouterr()
        assert dl.main(["tag", "--conf", str(tmp_path / "dnsleak.conf"), "--host", name]) == 0
        assert capsys.readouterr().out.strip() == dl.tag_of(MK_A)
    assert dl.main(["tag", "--conf", str(tmp_path / "dnsleak.conf"), "--host", "laptop9"]) == 1


def test_the_record_is_keyed_by_the_stable_node_id_when_whois_has_no_machine_key(tmp_path):
    sid = "nAbCdEf123CNTRL"
    real = lambda cmd: json.dumps({"Node": {"StableID": sid, "Key": "nodekey:ffff"}})
    assert dl.machine_key("100.64.0.11", runner=real) == sid
    _, st, _ = held_run(tmp_path, cconf(tmp_path), [(m, h, sid, o, n, q) for m, h, _, o, n, q in HOLD]
                        + [(21, "phone-renamed", sid, True, 8, True)])
    assert list(st["devices"]) == [sid] and st["devices"][sid]["captive_quarantine"] is True   # rename kept the hold


def test_a_relay_first_seen_as_hard_coded_is_reclassified_once_it_is_on_the_infra_list(tmp_path):
    c = conf(tmp_path)
    st = {"seen": {"198.51.100.201|udp|3478": {"first": NOW, "class": "hardcoded", "name": "", "conns": 4, "last_cnt": {}},
                   "203.0.113.66|tcp|443": {"first": NOW, "class": "hardcoded", "name": "", "conns": 1, "last_cnt": {}}}}
    infra = [__import__("ipaddress").ip_network("198.51.100.201/32")]
    dl.process([], dl.Index(), st, c, [], NOW, infra=infra)
    assert st["seen"]["198.51.100.201|udp|3478"]["class"] == "infra"                   # now known: no longer hard-coded
    assert st["seen"]["203.0.113.66|tcp|443"]["class"] == "hardcoded"                  # not a relay: untouched
    assert st["reclassified_infra"] == 1


# -- 2026-11-28 follow-up: media bucket, re-check by every rule, forget a stale record ----------------------------
def test_udp_to_a_high_port_with_no_dns_is_media_never_pushed():
    idx = dl.Index()
    cls, _ = dl.classify_destination("198.51.100.77", "udp", 50003, idx, lambda a: True, [], NOW, 48)
    assert cls == "media" and "media" in dl.CONTEXT
    assert dl.classify_destination("198.51.100.77", "tcp", 50003, idx, lambda a: True, [], NOW, 48)[0] == "hardcoded"
    assert dl.classify_destination("198.51.100.77", "udp", 853, idx, lambda a: True, [], NOW, 48)[0] == "doq"


def test_old_hard_coded_entries_are_re_checked_against_the_resolver_list_and_the_media_rule(tmp_path):
    import ipaddress
    c = conf(tmp_path)
    st = {"seen": {"2001:db8::1111|tcp|443": {"first": NOW, "class": "hardcoded", "conns": 24, "last_cnt": {}},
                   "198.51.100.77|udp|50003": {"first": NOW, "class": "hardcoded", "conns": 5, "last_cnt": {}},
                   "203.0.113.66|tcp|443": {"first": NOW, "class": "hardcoded", "conns": 1, "last_cnt": {}}}}
    dl.process([], dl.Index(), st, c, [ipaddress.ip_network("2001:db8::1111/128")], NOW, infra=[])
    assert st["seen"]["2001:db8::1111|tcp|443"]["class"] == "doh"        # a known resolver over HTTPS: bypass evidence
    assert st["seen"]["198.51.100.77|udp|50003"]["class"] == "media"
    assert st["seen"]["203.0.113.66|tcp|443"]["class"] == "hardcoded"     # nothing better known: untouched
    assert st["reclassified"] == {"doh": 1, "media": 1}


def test_forget_drops_a_stale_record_and_refuses_a_live_device(tmp_path, capsys):
    c = cconf(tmp_path)
    held_run(tmp_path, c, HOLD[:2])                                       # a live record, keyed by node identity MK_A
    st = json.loads((tmp_path / "out/state.json").read_text())
    st["devices"]["phone-old-name"] = {"verdict": "PASS", "online": False, "host": "phone-old-name", "captive_quarantine": True}
    (tmp_path / "out/state.json").write_text(json.dumps(st))
    live = [{"host": "phone", "aliases": ["phone-tailnet-name"], "id": MK_A, "addrs": [PH], "os": "android", "online": True}]
    nft = Nft()
    assert dl.forget(c, "phone-old-name", peers=live, nft=nft) == 0
    st = json.loads((tmp_path / "out/state.json").read_text())
    assert "phone-old-name" not in st["devices"] and MK_A in st["devices"]
    capsys.readouterr()
    assert dl.forget(c, "phone", peers=live, nft=nft) == 1                # the live device: refused
    assert "LIVE device" in capsys.readouterr().out and MK_A in json.loads((tmp_path / "out/state.json").read_text())["devices"]
    assert dl.forget(c, "phone", peers=None or live, nft=nft) == 1
    assert dl.forget(c, "nothing-like-it", peers=live, nft=nft) == 1


def test_forget_drops_a_name_keyed_duplicate_that_shares_a_live_devices_tailnet_name(tmp_path, capsys):
    c = cconf(tmp_path)
    held_run(tmp_path, c, HOLD[:2])                                      # the live device's own record, by node identity
    st = json.loads((tmp_path / "out/state.json").read_text())
    st["devices"]["phone-pre-rename"] = {"verdict": "PASS", "online": False, "host": "phone-pre-rename",
                                         "names": ["phone-tailnet-name"]}  # the old record still carries the live alias
    (tmp_path / "out/state.json").write_text(json.dumps(st))
    live = [{"host": "phone", "aliases": ["phone-tailnet-name"], "id": MK_A, "addrs": [PH], "os": "android", "online": True}]
    assert dl.forget(c, "phone-pre-rename", peers=live, nft=Nft()) == 0
    st = json.loads((tmp_path / "out/state.json").read_text())
    assert "phone-pre-rename" not in st["devices"] and MK_A in st["devices"]
    # but a name-keyed record for a live device that has NO node-ID record yet is still refused
    st["devices"] = {"phone": {"host": "phone", "names": []}}
    (tmp_path / "out/state.json").write_text(json.dumps(st))
    live2 = [{"host": "phone", "aliases": [], "id": "nZzZzZz999CNTRL", "addrs": [PH], "os": "android", "online": True}]
    assert dl.forget(c, "phone", peers=live2, nft=Nft()) == 1


# ---- 2026-12-03 (operator): back from being off, the check is a Tailscale re-authentication (REAUTH_ON_RETURN) ----
def _iso(epoch):
    import datetime as dt
    return dt.datetime.fromtimestamp(epoch, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def reauth_run(tmp_path, c, script, key_at, user_ok=True):
    """As captive_run, with the phone's Tailscale KeyExpiry per minute (key_at(minute) -> epoch or None)."""
    log = tmp_path / "pihole.log"; log.write_text("")
    pushes, nft = [], Nft()
    dl.push = lambda c_, t_, m_, p_=3, tp_="": pushes.append((t_, p_, tp_, m_))
    for m, online, cnt, lookups in script:
        if lookups:
            with open(log, "a") as fh:
                fh.write(f"x query[A] a.example.test from {PH}\n")
        raw = ts_raw(("phone",) if online else ())
        ke = key_at(m)
        for pe in raw["Peer"].values():
            pe["UserID"] = 7
            if pe["HostName"] == "phone" and ke:
                pe["KeyExpiry"] = _iso(ke)
        raw["User"] = {"7": {"LoginName": "op@example.test"}} if user_ok else {}
        el = [(PH, "198.51.100.7", "tcp", 443, cnt)] if cnt is not None else []
        dl.run(c, now=NOW + m * 60, elements=el, counters={}, ts_raw=raw, nft=nft, local={BOX})
    return pushes, json.loads((tmp_path / "out/state.json").read_text()), nft


OLD_KEY = NOW + 20 * 86400
NEW_KEY = NOW + 30 * 86400


def test_reauthenticated_on_return_is_not_held_and_the_push_says_nothing_of_how(tmp_path):
    c = cconf(tmp_path, REAUTH_ON_RETURN="yes")
    pushes, st, nft = reauth_run(tmp_path, c, OFFLINE_5, lambda m: OLD_KEY if m < 15 else NEW_KEY)
    assert not st["devices"]["phone"].get("captive_quarantine") and ("add", (PH, PH6)) not in nft.ops
    assert all("auth" not in p[3].lower() and "auth" not in p[0].lower() for p in pushes)


def test_not_reauthenticated_is_held_then_released_by_a_later_reauth_without_saying_so(tmp_path):
    c = cconf(tmp_path, REAUTH_ON_RETURN="yes", NTFY_P5_TOPICS="hot-alerts")
    script = OFFLINE_5 + [(21, True, 8, True), (24, True, 10, True)]
    pushes, st, nft = reauth_run(tmp_path, c, script, lambda m: OLD_KEY if m < 21 else NEW_KEY)
    d = st["devices"]["phone"]
    assert d["captive_quarantine"] is False and d["last_release"]["how"] == "reauth"
    assert ("add", (PH, PH6)) in nft.ops and ("delete", (PH, PH6)) in nft.ops
    held = [p for p in pushes if p[0].startswith("dns-leak-watch: HELD")]
    assert held and all("auth" not in p[3].lower() and "tailscale" not in p[3].lower() for p in held)
    assert any(p[0].endswith("(verified)") for p in pushes)
    assert all("auth" not in p[3].lower() for p in pushes)                      # no push ever names the check


def test_no_reauth_stays_held_and_an_exempt_device_is_held_too(tmp_path):
    c = cconf(tmp_path, REAUTH_ON_RETURN="yes", QUARANTINE_EXEMPT="phone")
    script = OFFLINE_5 + [(21, True, 8, True), (24, True, 10, True), (40, True, 12, True)]
    _, st, _ = reauth_run(tmp_path, c, script, lambda m: OLD_KEY)
    d = st["devices"]["phone"]
    assert d["captive_quarantine"] is True and "reauth_wait" in d                 # exempt, but no re-auth: held


def test_a_removed_user_or_expired_key_never_counts_as_reauthenticated(tmp_path):
    for kw in ({"user_ok": False},):
        c = cconf(tmp_path, REAUTH_ON_RETURN="yes")
        _, st, _ = reauth_run(tmp_path, c, OFFLINE_5, lambda m: OLD_KEY if m < 15 else NEW_KEY, **kw)
        assert st["devices"]["phone"]["captive_quarantine"] is True
    ok, _ = dl.reauthed_since({"key_expiry": NEW_KEY, "key_expired": True, "user_ok": True}, OLD_KEY)
    assert not ok
    ok, _ = dl.reauthed_since({"key_expiry": None, "user_ok": True}, OLD_KEY)    # expiry disabled: cannot be seen
    assert not ok


def test_reauth_off_keeps_the_old_behaviour(tmp_path):
    _, st, _ = reauth_run(tmp_path, cconf(tmp_path), OFFLINE_5, lambda m: OLD_KEY if m < 15 else NEW_KEY)
    assert st["devices"]["phone"]["captive_quarantine"] is True                 # REAUTH_ON_RETURN=no: timed hold


def test_exemption_needs_a_live_short_lived_key_when_exempt_reauth_days_is_set():
    assert dl.reauth_ok({"key_expiry": NOW + 10 * 86400}, 30, NOW) == (True, "")
    assert not dl.reauth_ok({"key_expiry": NOW + 90 * 86400}, 30, NOW)[0]        # expiry longer than the rule
    assert not dl.reauth_ok({"key_expiry": None}, 30, NOW)[0]                    # expiry disabled
    assert not dl.reauth_ok({"key_expiry": NOW + 5, "key_expired": True}, 30, NOW)[0]
    assert dl.reauth_ok({"key_expiry": None}, 0, NOW)[0]                         # 0 = rule off


def test_reauth_settings_are_validated(tmp_path):
    for bad in ({"REAUTH_ON_RETURN": "maybe"}, {"EXEMPT_REAUTH_DAYS": "400"}, {"EXEMPT_REAUTH_DAYS": "x"}):
        with pytest.raises(dl.ConfError):
            cconf(tmp_path, **bad)


def test_manual_release_also_clears_a_reauth_wait(tmp_path):
    c = cconf(tmp_path, REAUTH_ON_RETURN="yes")
    reauth_run(tmp_path, c, OFFLINE_5, lambda m: OLD_KEY)
    assert dl.release(c, "phone", nft=Nft()) == 0
    d = json.loads((tmp_path / "out/state.json").read_text())["devices"]["phone"]
    assert d["captive_quarantine"] is False and "reauth_wait" not in d and d["last_release"]["how"] == "manual"


# ---- 2026-12-06 (operator): release --all through argparse, the per-device audit, the Tailscale login allow set ----
def test_release_all_is_its_own_flag_through_argparse(tmp_path, monkeypatch):
    cf = tmp_path / "dnsleak.conf"
    cf.write_text(f"CLIENTS=\nTAILNET=yes\nIFACE=tailscale0\nOUT_DIR={tmp_path / 'out'}\nREAD_GROUP={GROUP}\n"
                  f"RESOLVER_LIST={tmp_path / 'resolvers.txt'}\nINFRA_LIST={tmp_path / 'infra.txt'}\nTS_LOGIN_HOSTS=\n")
    got = []
    monkeypatch.setattr(dl, "release", lambda c, host, **k: got.append(host) or 0)
    assert dl.main(["release", "--conf", str(cf), "--all"]) == 0 and got == ["--all"]
    assert dl.main(["release", "--conf", str(cf), "--host=--all"]) == 0 and got[-1] == "--all"
    assert dl.main(["release", "--conf", str(cf), "--host", "dev-00000000aa"]) == 0 and got[-1] == "dev-00000000aa"
    assert dl.main(["release", "--conf", str(cf), "--host", "tablet", "--all"]) == 2       # one or the other
    with pytest.raises(SystemExit):
        dl.main(["release", "--conf", str(cf), "--host", "--all"])                       # the old call: a usage error
    apply = (D / "apply.sh").read_text()
    assert 'release --conf "$CONF" --all' in apply and 'release --conf "$CONF" --host="$2"' in apply
    assert 'release --conf "$CONF" --host "$2"' not in apply


def _audit_state(tmp_path):
    c = tconf(tmp_path)
    base = [(PH, "198.51.100.7", "tcp", 443, 1), (LAP, "203.0.113.70", "tcp", 443, 1), (LAP, "203.0.113.9", "udp", 853, 1)]
    passes = [(0, base, []),
              (3, [(PH, "198.51.100.7", "tcp", 443, 3), (LAP, "203.0.113.70", "tcp", 443, 3), (LAP, "203.0.113.9", "udp", 853, 2)],
               [f"x query[A] a.example.test from {PH}", "x reply a.example.test is 198.51.100.7"]),
              (14, [(PH, "198.51.100.7", "tcp", 443, 5), (LAP, "203.0.113.70", "tcp", 443, 5), (LAP, "203.0.113.9", "udp", 853, 3)],
               [f"x query[A] a.example.test from {PH}"])]
    drive(tmp_path, c, passes, Nft())
    st = json.loads((tmp_path / "out/state.json").read_text())
    st["devices"]["tablet"]["quarantined"] = True                                     # a held device
    (tmp_path / "out/state.json").write_text(json.dumps(st))
    return c


def test_audit_one_row_per_device_tags_only(tmp_path):
    c = _audit_state(tmp_path)
    now = NOW + 15 * 60
    ftl = [("ip-100.64.0.11", PH, now - 60, 5),                       # the phone, as Pi-hole's network table sees it
           ("ip-198.51.100.7", "198.51.100.7", now - 120, 3),         # a LAN client
           ("ip-127.0.0.1", "127.0.0.1", now, 9), ("ip-100.64.0.1", BOX, now, 9)]   # this box: never a row
    report = {"peers": [{"tag": T("phone"), "pinned_as": "dev-00000000aa", "state": "allowed"},
                        {"tag": T("tablet"), "pinned_as": "dev-00000000ab", "state": "HELD: re-logged in, gate-only until a signed pass"},
                        {"tag": "dev-00000000ac", "pinned_as": "", "state": "unpinned"}]}
    rows, summary = dl.audit(c, now=now, ftl=ftl, dnsdst=[(LAP, "203.0.113.5", "udp", 53, 4)], devaccess=report,
                             local={BOX, "127.0.0.1"})
    by = {r[0]: dict(zip(dl.AUDIT_COLS, r)) for r in rows}
    assert by[T("phone")]["via_box"] == "yes" and by[T("phone")]["pinned"] == "y" and by[T("phone")]["hold"] == "none"
    assert by[T("phone")]["last_lookup_utc"].endswith("Z") and by[T("phone")]["source"] == "tailnet"
    lap = by[T("laptop")]
    assert lap["via_box"] == "no" and "doq:1" in lap["bypass"] and "dnsdst:1" in lap["bypass"] and lap["pinned"] == "n"
    assert by[T("tablet")]["hold"] == "quarantine+devaccess-relogin" and by[T("tablet")]["via_box"] == "unknown"
    assert by["dev-00000000ac"]["bypass"] == "unwatched"                              # on device-access only
    lan = [r for r in rows if r[1] == "lan"]
    assert len(lan) == 1 and lan[0][0].startswith("dev-") and lan[0][3] == "yes"
    assert len(rows) == 5 and all(re.fullmatch(r"dev-[0-9a-f]{10}", r[0]) for r in rows)
    p = dl.write_audit(c, rows, summary, now)
    text = p.read_text()
    for secret in ("phone", "laptop", "tablet", PH, PH6, LAP, TAB, BOX, "198.51.100.7", "203.0.113", "ip-"):
        assert secret not in text and secret not in summary, secret
    assert oct(p.stat().st_mode & 0o777) == "0o640" and p.parent == tmp_path / "out"
    assert text.splitlines()[2].split("\t") == list(dl.AUDIT_COLS)
    assert "via box yes 2, no 1, unknown 2" in summary and T("laptop") in summary and T("tablet") in summary


def test_audit_says_when_a_source_is_unreadable(tmp_path):
    c = _audit_state(tmp_path)
    rows, summary = dl.audit(c, now=NOW + 15 * 60, ftl=None, dnsdst=None, devaccess=None, local=set())
    assert "Pi-hole FTL unreadable" in summary and "device-access report unreadable" in summary
    assert {r[2] for r in rows} == {"?"} and not [r for r in rows if r[1] == "lan"]


def test_audit_reads_ftl_read_only(tmp_path):
    import sqlite3
    db = tmp_path / "ftl.db"
    con = sqlite3.connect(db)
    con.executescript("CREATE TABLE network (id INTEGER PRIMARY KEY, hwaddr TEXT, lastQuery INTEGER, numQueries INTEGER);"
                      "CREATE TABLE network_addresses (network_id INTEGER, ip TEXT, lastSeen INTEGER);"
                      "INSERT INTO network VALUES (1, 'ip-198.51.100.7', 1795000000, 3);"
                      "INSERT INTO network_addresses VALUES (1, '198.51.100.7', 1795000000);")
    con.commit(); con.close()
    assert dl.read_ftl(str(db)) == [("ip-198.51.100.7", "198.51.100.7", 1795000000.0, 3)]
    assert dl.read_ftl(str(tmp_path / "missing.db")) is None
    src = (D / "dns_leak_watch.py").read_text()
    body = src[src.index("def read_ftl("):src.index("def devaccess_report_path(")]
    assert "mode=ro" in body and not re.search(r"\b(INSERT|UPDATE|DELETE|CREATE)\b", body)
    assert "audit)" in (D / "apply.sh").read_text()


def test_the_login_allow_set_precedes_the_quarantine_drops(tmp_path):
    nft = dl.render_nft(conf(tmp_path))
    assert "set tslogin4 { type ipv4_addr;" in nft and "set tslogin6 { type ipv6_addr;" in nft
    a4 = nft.index('ip daddr @tslogin4 tcp dport { 80, 443 } accept')
    a6 = nft.index('ip6 daddr @tslogin6 tcp dport { 80, 443 } accept')
    assert a4 < nft.index("ip saddr @quar4") and a6 < nft.index("ip6 saddr @quar6")
    assert nft.index("jump record_new") < a4                                         # still recorded first
    c = dl.parse_conf((D / "dnsleak.conf.example").read_text())
    # 2026-12-06: Tailscale's two hosts first, then Google sign-in (the operator's identity provider)
    assert c["TS_LOGIN_HOSTS"][:2] == ["controlplane.tailscale.com", "login.tailscale.com"]
    assert "accounts.google.com" in c["TS_LOGIN_HOSTS"] and len(c["TS_LOGIN_HOSTS"]) <= 16
    assert c["REAUTH_ON_RETURN"] == "no" and dl.DEFAULTS["REAUTH_ON_RETURN"] == "no"   # not switched on here
    with pytest.raises(dl.ConfError):
        conf(tmp_path, TS_LOGIN_HOSTS="login.example.test; flush ruleset")


def test_refresh_login_writes_both_families_and_keeps_the_last_good(tmp_path):
    c = conf(tmp_path, TS_LOGIN_HOSTS="login.example.test control.example.test")
    ans = {"login.example.test": ["203.0.113.5", "2001:db8::5", "192.168.x.x", "100.64.0.5"],
           "control.example.test": ["198.51.100.7"]}
    msg = dl.refresh_login(c, lambda h: ans[h])
    assert "2 IPv4, 1 IPv6" in msg
    f = tmp_path / "tailscale-login.txt"
    assert dl.login_addrs(c) == (["198.51.100.7", "203.0.113.5"], ["2001:db8::5"])     # never LAN or tailnet
    assert "192.168.x.x" not in f.read_text() and "100.64.0.5" not in f.read_text()
    before = f.read_text()
    assert "last good list kept" in dl.refresh_login(c, lambda h: []) and f.read_text() == before
    dl.refresh_login(c, lambda h: ["203.0.113.5"] if h == "login.example.test" else [])   # one host failed
    assert "198.51.100.7" in f.read_text()                                            # its last good addresses stay
    assert "off" in dl.refresh_login(conf(tmp_path), lambda h: 1 / 0)
    got = []
    class R: returncode, stderr = 0, ""
    assert dl.load_sets(c, runner=lambda sc: got.append(sc) or R()) == 0              # BLOCK=no: the login set anyway
    assert "flush set inet ctdc_dnsleak tslogin4\n" in got[0]
    assert "add element inet ctdc_dnsleak tslogin4 { 198.51.100.7, 203.0.113.5 }" in got[0]
    assert "add element inet ctdc_dnsleak tslogin6 { 2001:db8::5 }" in got[0]


def test_the_resolver_timer_refreshes_the_login_set_even_when_metered(tmp_path, monkeypatch):
    c = conf(tmp_path, TS_LOGIN_HOSTS="login.example.test", METERED_IFACES="enu1")
    loads = []
    monkeypatch.setattr(dl, "load_sets", lambda c_, runner=None: loads.append(1) or 0)
    assert dl.refresh_resolvers(c, fetch=lambda u: (_ for _ in ()).throw(AssertionError("no fetch")), iface="enu1",
                                loader=lambda: True, resolve=lambda h: ["203.0.113.5"]) == 0
    assert (tmp_path / "tailscale-login.txt").read_text().splitlines()[-1] == "203.0.113.5" and loads == [1]
