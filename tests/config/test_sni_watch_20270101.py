"""config/sni-watch/sni_watch.py (operator 2027-01-01): conf checks, the capture filter, tshark rows, flags, the
Pi-hole join, ring selection, retention, the snapshot and a whole run with fake tshark and tailscale.
Runs unprivileged; addresses are documentation or the listed tailnet test peers, names are example.* or .test."""
from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import subprocess
import types
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]


def load_mod():
    spec = importlib.util.spec_from_file_location("sni_watch", REPO / "config/sni-watch/sni_watch.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


BASE = ("EXCLUDE_SRC=100.64.0.1\nFLAG_RANGES=198.51.100.0/24\nFLAG_SUFFIXES=example.com\nFLAG_BRAND=example\n"
        "FLAG_ORG=Example Organisation\nRING_DIR={d}/ring\nDB={d}/sni.db\nOUT_DIR={d}\nPIHOLE_DB={d}/ftl.db\n"
        "REPO_SRC={d}/nosrc\n")


def conf(m, tmp_path, extra=""):
    return m.parse_conf(BASE.format(d=tmp_path) + extra)


def test_example_conf_parses_and_unknown_keys_fail(tmp_path):
    m = load_mod()
    m.parse_conf((REPO / "config/sni-watch/sniwatch.conf.example").read_text())
    with pytest.raises(m.ConfError):
        m.parse_conf(BASE.format(d=tmp_path) + "NOPE=1\n")


@pytest.mark.parametrize("bad", ["CLIENT_NETS=192.0.2.0/24", "CLIENT_NETS=0.0.0.0/0", "FLAG_RANGES=10.x.x.x/24",
                                 "FLAG_RANGES=100.64.0.0/16", "FLAG_RANGES=0.0.0.0/0", "PORTS=0", "PORTS=70000",
                                 "RETENTION_DAYS=0", "CERT_SCOPE=some", "FLAG_SUFFIXES=not a domain",
                                 "EXCLUDE_SRC=nope", "DB=relative.db", "READ_GROUP=Bad Group"])
def test_conf_refusals(tmp_path, bad):
    m = load_mod()
    with pytest.raises(m.ConfError):
        conf(m, tmp_path, bad + "\n")


def test_bpf_keeps_upload_from_tailnet_to_443_only(tmp_path):
    m = load_mod()
    bpf = m.render_bpf(conf(m, tmp_path))
    assert bpf.startswith("(tcp or udp) and (dst port 443)")
    assert "src net 100.64.0.0/10" in bpf and "src net fd7a:115c:a1e0::/48" in bpf
    assert "not (dst net 100.64.0.0/10 or dst net fd7a:115c:a1e0::/48)" in bpf
    assert bpf.endswith("and not src host 100.64.0.1")
    argv = m.dumpcap_argv(conf(m, tmp_path))
    assert argv[argv.index("-b") + 1] == "duration:300" and "files:48" in argv
    assert argv[-1].endswith("ring/cap.pcapng")


def line(*f):
    return "\t".join(f)


def test_parse_tshark_tcp_quic_and_ech():
    m = load_mod()
    tcp = m.parse_tshark_line(line("1798800000.5", "100.64.0.5", "", "198.51.100.7", "", "50000", "", "443", "",
                                   "Cn-DC1.Example.com.", "h2,http/1.1", "0,10,16"))
    assert tcp == {"ts": 1798800000.5, "client": "100.64.0.5", "dst": "198.51.100.7", "dport": 443, "sport": 50000,
                   "proto": "tcp", "sni": "cn-dc1.example.com", "alpn": "h2", "ech": 0}
    quic = m.parse_tshark_line(line("1798800001", "", "fd7a:115c:a1e0::5", "", "2001:db8::7", "", "51000", "",
                                    "443", "edge.test", "h3", "0,65037"))
    assert quic["proto"] == "quic" and quic["ech"] == 1 and quic["client"] == "fd7a:115c:a1e0::5"
    assert m.parse_tshark_line("garbage") is None
    assert m.parse_tshark_line(line("x", "100.64.0.5")) is None
    bad_name = m.parse_tshark_line(line("1", "100.64.0.5", "", "198.51.100.7", "", "1", "", "443", "", "bad name!"))
    assert bad_name["sni"] is None


def test_dedupe_drops_retransmits_only():
    m = load_mod()
    r = {"ts": 1.0, "client": "100.64.0.5", "sport": 50000, "dst": "198.51.100.7", "proto": "tcp", "sni": "a.test"}
    rows = m.dedupe([dict(r), dict(r, ts=1.2), dict(r, sport=50001), dict(r, sport=None), dict(r, sport=None)])
    assert [x["sport"] for x in rows] == [50000, 50001, None, None]


def test_flags_and_unbranded(tmp_path):
    m = load_mod()
    c = conf(m, tmp_path)
    assert m.flag_row(c, {"dst": "198.51.100.9", "sni": "cdn.edge.test"}) == 1
    assert m.flag_row(c, {"dst": "203.0.113.9", "sni": "api.example.com"}) == 2
    assert m.flag_row(c, {"dst": "203.0.113.9", "sni": "notexample.com"}) == 0
    assert m.flag_row(c, {"dst": "203.0.113.9", "sni": "x.test"}, {"x.test": "Example Organisation"}) == 4
    assert m.unbranded(c, "cdn.edge.test", 1) and m.unbranded(c, "x.test", 4)
    assert not m.unbranded(c, "cn-dc1.example.com", 3) and not m.unbranded(c, "api.example.com", 2)
    assert not m.unbranded(c, None, 1)


def test_dns_join_takes_the_latest_question_in_the_window():
    m = load_mod()
    rows = [{"ts": 1000.0, "client": "100.64.0.5", "sni": "a.test"},
            {"ts": 1000.0, "client": "100.64.0.11", "sni": "a.test"},
            {"ts": 5000.0, "client": "100.64.0.5", "sni": "a.test"},
            {"ts": 1000.0, "client": "100.64.0.5", "sni": None}]
    q = [(900.0, "100.64.0.5", "a.test", 3), (990.5, "100.64.0.5", "A.test.", 2), (1500.0, "100.64.0.5", "a.test", 3)]
    m.dns_join(rows, q, 900)
    assert rows[0]["dns_prior_s"] == 9.5 and rows[0]["dns_status"] == 2
    assert rows[1]["dns_prior_s"] is None          # another client's question does not count
    assert rows[2]["dns_prior_s"] is None          # 3,500 s after the last question: outside the window
    assert rows[3]["dns_prior_s"] is None


def test_closed_ring_files_skip_the_newest_and_fresh_files(tmp_path):
    m = load_mod()
    d = tmp_path / "ring"
    d.mkdir()
    names = ["cap_00001_20270101000000.pcapng", "cap_00002_20270101000500.pcapng", "cap_00003_20270101001000.pcapng"]
    for i, n in enumerate(names):
        (d / n).write_bytes(b"x")
        os.utime(d / n, (1000 + i * 300, 1000 + i * 300))
    assert [p.name for p in m.closed_ring_files(d, now=2000)] == names[:2]
    assert [p.name for p in m.closed_ring_files(d, now=1310)] == names[:1]   # the second one is 10 s old
    assert m.closed_ring_files(tmp_path / "ring") and not m.closed_ring_files(tmp_path / "empty-none")


def test_tailnet_map_from_status_json(tmp_path):
    m = load_mod()
    status = {"Self": {"TailscaleIPs": ["100.64.0.1", "fd7a:115c:a1e0::1"]},
              "Peer": {"k": {"TailscaleIPs": ["100.64.0.5", "fd7a:115c:a1e0:0::5"]}}}
    runner = lambda *a, **k: types.SimpleNamespace(stdout=json.dumps(status), returncode=0)
    assert m.tailnet_map(conf(m, tmp_path), runner) == {"fd7a:115c:a1e0::1": "100.64.0.1",
                                                        "fd7a:115c:a1e0::5": "100.64.0.5"}

    def boom(*a, **k):
        raise OSError("no tailscale")
    assert m.tailnet_map(conf(m, tmp_path), boom) == {}


def test_parse_x509_text_gets_the_organisation_and_crl():
    m = load_mod()
    txt = ("subject=CN=*.edge.test,O=Example Organisation\\, Inc.,L=Town,C=US\n"
           "issuer=CN=Example CA,O=Example CA Org,C=US\nserial=0A1B\nnotBefore=Feb 15 00:00:00 2026 GMT\n"
           "notAfter=Feb 16 23:59:59 2027 GMT\nX509v3 CRL Distribution Points:\n    Full Name:\n"
           "      URI:http://crl.example.com/ca.crl\n")
    r = m.parse_x509_text(txt)
    assert r["subject_o"] == "Example Organisation, Inc." and r["serial"] == "0A1B"
    assert r["crl"] == "http://crl.example.com/ca.crl" and r["issuer"].startswith("CN=Example CA")
    assert m.parse_x509_text("subject=CN=only.test\n")["subject_o"] is None


def make_ftl(path: Path, rows):
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE queries (timestamp INTEGER, client TEXT, domain TEXT, status INTEGER)")
    con.executemany("INSERT INTO queries VALUES (?,?,?,?)", rows)
    con.commit()
    con.close()


def test_whole_run_with_fakes(tmp_path):
    m = load_mod()
    c = conf(m, tmp_path)
    ring = tmp_path / "ring"
    ring.mkdir()
    for n in ("cap_00001_a.pcapng", "cap_00002_b.pcapng", "cap_00003_c.pcapng"):
        (ring / n).write_bytes(b"pcap")
        os.utime(ring / n, (1000, 1000))
    now = 1798800600.0
    make_ftl(tmp_path / "ftl.db", [(int(now) - 200, "100.64.0.5", "cn-dc1.example.com", 5)])
    out1 = "\n".join([
        line(str(now - 190), "100.64.0.5", "", "198.51.100.7", "", "50000", "", "443", "", "cn-dc1.example.com", "h2", "0"),
        line(str(now - 189.9), "100.64.0.5", "", "198.51.100.7", "", "50000", "", "443", "", "cn-dc1.example.com", "h2", "0"),
        line(str(now - 180), "", "fd7a:115c:a1e0::5", "", "198.51.100.8", "", "51000", "", "443", "cdn.edge.test", "h3", "0"),
    ])
    calls = []

    def runner(argv, **k):
        calls.append(argv[0])
        if argv[0].endswith("tailscale"):
            return types.SimpleNamespace(returncode=0, stdout=json.dumps(
                {"Peer": {"p": {"TailscaleIPs": ["100.64.0.5", "fd7a:115c:a1e0::5"]}}}))
        if argv[0].endswith("tshark"):
            name = argv[argv.index("-r") + 1]
            if name.endswith("cap_00001_a.pcapng"):
                return types.SimpleNamespace(returncode=0, stdout=out1)
            return types.SimpleNamespace(returncode=2, stdout="")       # a broken file goes to bad/
        return types.SimpleNamespace(returncode=0, stdout="")

    fetched = []

    def fetch(sni, dst, timeout):
        fetched.append((sni, dst))
        return {"ok": 1, "verified": 0, "subject_o": "Example Organisation", "sha256": "ab"}

    stats = m.run(c, now=now, runner=runner, loadavg=lambda: (1.0, 1.0, 1.0), fetch=fetch)
    assert stats["files"] == 1 and stats["rows"] == 2 and stats["err"].startswith("tshark failed")
    assert not (ring / "cap_00001_a.pcapng").exists() and (ring / "bad" / "cap_00002_b.pcapng").exists()
    assert (ring / "cap_00003_c.pcapng").exists()                      # the newest one is never read
    con = sqlite3.connect(tmp_path / "sni.db")
    rows = con.execute("SELECT client, proto, sni, flagged, dns_prior_s, dns_status FROM hello ORDER BY ts").fetchall()
    assert rows[0] == ("100.64.0.5", "tcp", "cn-dc1.example.com", 7, 10.0, 5)   # 1 range + 2 name + 4 cert org
    assert rows[1][:3] == ("100.64.0.5", "quic", "cdn.edge.test") and rows[1][4] is None
    assert fetched == [("cn-dc1.example.com", "198.51.100.7")]         # certificates are fetched for TCP rows only
    rep = json.loads((tmp_path / "latest.json").read_text())
    assert rep["connections"] == 2 and [u["sni"] for u in rep["unbranded"]] == ["cdn.edge.test"]
    snap = tmp_path / "snapshot" / "sni.sqlite"
    assert snap.exists()
    s = sqlite3.connect(snap)
    assert s.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
    assert s.execute("SELECT count(*) FROM hello").fetchone()[0] == 2
    # a second run in the same hour keeps the snapshot and prunes nothing
    mt = snap.stat().st_mtime
    m.run(c, now=now + 60, runner=runner, loadavg=lambda: (1.0, 1.0, 1.0), fetch=fetch)
    assert snap.stat().st_mtime == mt
    # 91 days later the rows are gone
    st = m.run(c, now=now + 91 * 86400, runner=runner, loadavg=lambda: (1.0, 1.0, 1.0), fetch=fetch)
    assert st["deleted"] == 2


def test_run_skips_on_load_and_keeps_the_ring(tmp_path):
    m = load_mod()
    c = conf(m, tmp_path)
    ring = tmp_path / "ring"
    ring.mkdir()
    for n in ("cap_00001_a.pcapng", "cap_00002_b.pcapng"):
        (ring / n).write_bytes(b"pcap")
        os.utime(ring / n, (1000, 1000))
    st = m.run(c, now=1798800600.0, runner=lambda *a, **k: None, loadavg=lambda: (99.0, 1.0, 1.0),
               fetch=lambda *a: {})
    assert st["skipped"].startswith("load 99.0 >= ") and st["files"] == 0
    assert len(list(ring.glob("*.pcapng"))) == 2


def test_backup_stamps_the_snapshot_with_the_ladd_dump():
    s = (REPO / "scripts/backup/ctdi-backup.sh").read_text()
    assert 'SNI_SNAP="$(setting BACKUP_SNI_SNAPSHOT /var/lib/ctdc-sniwatch/snapshot/sni.sqlite)"' in s
    assert 'cui_meta=$(python3 "$LEDGER_PY" file "$cui_file" ${sni_file:+"$sni_file"})' in s
    assert '\\"sni_rows\\": ${sni_rows}' in s
    assert '[[ "$INCLUDE_CUI" == 1 ]] && cp "$sni_file" "$stage/sni.sqlite"' in s
    assert 'cui-local"/sni-*.sqlite' in s
    r = subprocess.run(["bash", "-n", str(REPO / "scripts/backup/ctdi-backup.sh")], capture_output=True)
    assert r.returncode == 0


def test_units_and_installer_agree():
    d = REPO / "config/sni-watch"
    for u in ("ctdc-sniwatch-capture.service", "ctdc-sniwatch.service", "ctdc-sniwatch.timer"):
        assert u in (d / "apply.sh").read_text()
    assert "sni_watch.py capture --conf /etc/ctdc-sniwatch/sniwatch.conf" in (d / "ctdc-sniwatch-capture.service").read_text()
    assert "ReadWritePaths=/var/lib/ctdc-sniwatch" in (d / "ctdc-sniwatch.service").read_text()
    assert subprocess.run(["bash", "-n", str(d / "apply.sh")]).returncode == 0
