"""Tracker firms in the SNI watch (operator 2027-01-02: LexisNexis ThreatMetrix, Sift and every similar tracking
firm in the SNI traps and the CNAME deep-inspect block). Checks the shipped list and flags 8 and 16.
Runs unprivileged; addresses are documentation or the listed tailnet test peers, names are example.* or .test."""
from __future__ import annotations

import importlib.util
import json
import re
import sqlite3
import types
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
LIST = REPO / "config/trackers/tracker-firms.json"
HOST = re.compile(r"^(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")
PIHOLE_COMMENT = re.compile(r"^[A-Za-z0-9_#:/., -]+$")   # characters the Pi-hole CLI accepts in --comment


def load_mod():
    spec = importlib.util.spec_from_file_location("sni_watch", REPO / "config/sni-watch/sni_watch.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def fake_list(tmp_path):
    p = tmp_path / "trackers.json"
    p.write_text(json.dumps({"schema": 1, "exact_blocks": [], "firms": [
        {"name": "exrisk", "owner": "Example Risk Holdings", "kind": "device fingerprint", "block": True,
         "suffixes": ["risk.test", "metrix.example.net"], "comment": "Threat: test"},
        {"name": "exwatch", "owner": "Example Watch", "kind": "bot check", "block": False,
         "suffixes": ["watch.test"]}]}))
    return p


def conf(m, tmp_path, tracker_list):
    base = ("FLAG_RANGES=198.51.100.0/24\nFLAG_SUFFIXES=example.com\nFLAG_BRAND=example\n"
            f"RING_DIR={tmp_path}/ring\nDB={tmp_path}/sni.db\nOUT_DIR={tmp_path}\nPIHOLE_DB={tmp_path}/ftl.db\n"
            f"REPO_SRC={tmp_path}/nosrc\nTRACKER_LIST={tracker_list}\n")
    return m.parse_conf(base)


# --- the shipped list -------------------------------------------------------------------------------------------

def test_the_list_parses_and_every_suffix_is_a_host():
    d = json.loads(LIST.read_text())
    seen = set()
    for f in d["firms"]:
        assert f["name"] and f["owner"] and f["kind"] and isinstance(f["block"], bool)
        for s in f["suffixes"]:
            assert HOST.match(s), s
            assert s not in seen, f"{s} is listed twice"
            seen.add(s)
    for e in d["exact_blocks"]:
        assert HOST.match(e["name"]) and e["firm"] in {f["name"] for f in d["firms"]}


def test_every_block_comment_uses_only_pihole_characters():
    d = json.loads(LIST.read_text())
    for f in d["firms"]:
        if f["block"]:
            assert PIHOLE_COMMENT.match(f["comment"]), f["name"]
            assert len(f["comment"]) <= 120
    for e in d["exact_blocks"]:
        assert PIHOLE_COMMENT.match(e["comment"])


def test_the_operator_named_firms_are_blocked():
    d = json.loads(LIST.read_text())
    firms = {f["name"]: f for f in d["firms"]}
    for name in ("threatmetrix", "lexisnexis", "sagestream", "sift"):
        assert firms[name]["block"] is True
    sfx = [s for f in d["firms"] if f["block"] for s in f["suffixes"]]

    def covered(host):
        return any(host == s or host.endswith("." + s) for s in sfx)
    for host in ("h64.online-metrix.net", "consumer.risk.lexisnexis.com", "img.consumer.risk.lexisnexis.com",
                 "www.sagestreamllc.com", "b-0.hexagon-cdn.com", "hexagon-analytics.com"):
        assert covered(host), host
    assert "s-cdn.anthropic.com" in {e["name"] for e in d["exact_blocks"]}
    for host in ("claude.ai", "api.anthropic.com", "anthropic.com"):       # the alias block is exact, nothing wider
        assert not covered(host), host


def test_installer_copies_the_list_beside_the_script():
    s = (REPO / "config/sni-watch/apply.sh").read_text()
    assert 'install -m 0644 -o root -g root "$HERE/../trackers/tracker-firms.json" "$LIB/tracker-firms.json"' in s
    m = load_mod()
    assert m.DEFAULTS["TRACKER_LIST"] == "/usr/local/libexec/ctdc-sniwatch/tracker-firms.json"


# --- flags 8 and 16 ---------------------------------------------------------------------------------------------

def test_missing_list_is_empty_not_fatal(tmp_path):
    m = load_mod()
    c = conf(m, tmp_path, tmp_path / "absent.json")
    assert c["trackers"] == [] and c["tracker_error"] == "no tracker list"
    assert m.flag_row(c, {"dst": "192.0.2.1", "sni": "a.risk.test"}) == 0
    (tmp_path / "bad.json").write_text("{nope")
    c = conf(m, tmp_path, tmp_path / "bad.json")
    assert c["trackers"] == [] and c["tracker_error"].startswith("tracker list: ")


def test_flag_8_on_suffix_only(tmp_path):
    m = load_mod()
    c = conf(m, tmp_path, fake_list(tmp_path))
    assert m.flag_row(c, {"dst": "192.0.2.1", "sni": "h.risk.test"}) == 8
    assert m.flag_row(c, {"dst": "192.0.2.1", "sni": "risk.test"}) == 8
    assert m.flag_row(c, {"dst": "192.0.2.1", "sni": "notrisk.test"}) == 0      # a label match, not a substring
    assert m.flag_row(c, {"dst": "192.0.2.1", "sni": "x.watch.test"}) == 8     # watch-only firms are flagged too
    assert m.tracker_of(c, "a.b.metrix.example.net") == ("exrisk", "Example Risk Holdings")


def test_flag_16_when_no_answered_question(tmp_path):
    m = load_mod()
    rows = [{"flagged": 8, "dns_status": 2}, {"flagged": 8, "dns_status": None},
            {"flagged": 8, "dns_status": 5}, {"flagged": 1, "dns_status": None}]
    m.mark_past_dns(rows)
    assert [r["flagged"] for r in rows] == [8, 24, 24, 1]


def test_run_reports_trackers_and_past_dns(tmp_path):
    m = load_mod()
    c = conf(m, tmp_path, fake_list(tmp_path))
    ring = tmp_path / "ring"
    ring.mkdir()
    import os
    for n in ("cap_00001_a.pcapng", "cap_00002_b.pcapng"):
        (ring / n).write_bytes(b"pcap")
        os.utime(ring / n, (1000, 1000))
    now = 1798800600.0
    con = sqlite3.connect(tmp_path / "ftl.db")
    con.execute("CREATE TABLE queries (timestamp INTEGER, client TEXT, domain TEXT, status INTEGER)")
    con.executemany("INSERT INTO queries VALUES (?,?,?,?)",
                    [(int(now) - 200, "100.64.0.5", "h64.risk.test", 2),        # answered: flag 8 only
                     (int(now) - 200, "100.64.0.5", "aa.metrix.example.net", 5)])  # blocked: flag 8 + 16
    con.commit()
    con.close()

    def ln(t, sni):
        return "\t".join([str(t), "100.64.0.5", "", "192.0.2.9", "", "50000", "", "443", "", sni, "h2", "0"])
    out = "\n".join([ln(now - 190, "h64.risk.test"), ln(now - 185, "aa.metrix.example.net"),
                     ln(now - 180, "cdn.risk.test"), ln(now - 170, "plain.test")])

    def runner(argv, **k):
        if argv[0].endswith("tshark"):
            return types.SimpleNamespace(returncode=0, stdout=out)
        return types.SimpleNamespace(returncode=0, stdout="{}")

    m.run(c, now=now, runner=runner, loadavg=lambda: (1.0, 1.0, 1.0), fetch=lambda *a: {"ok": 0})
    flags = dict(sqlite3.connect(tmp_path / "sni.db").execute("SELECT sni, flagged FROM hello").fetchall())
    assert flags == {"h64.risk.test": 8, "aa.metrix.example.net": 24, "cdn.risk.test": 24, "plain.test": 0}
    rep = json.loads((tmp_path / "latest.json").read_text())
    (t,) = rep["trackers"]
    assert t["firm"] == "exrisk" and t["owner"] == "Example Risk Holdings"
    assert t["connections"] == 3 and t["past_dns"] == 2
    assert rep["tracker_list"] == "3 suffixes"
    assert "trackers: 3 connections, 2 past DNS (3 suffixes)" in m.status(c)
