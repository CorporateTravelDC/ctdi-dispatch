"""config/dns-latency/dns_latency_guard.py (2026-11-28): the worst cached lookup through Pi-hole stays within BUDGET_MS
of the quiet baseline and under CAP_MS. The probe against a real local UDP server, the ladder, the baseline, the cgroup
writes and their restore, the notice."""
from __future__ import annotations

import importlib.util
import socket
import struct
import threading
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("dlg", REPO / "config/dns-latency/dns_latency_guard.py")
dlg = importlib.util.module_from_spec(spec); spec.loader.exec_module(dlg)


def conf(tmp_path, **kw):
    t = tmp_path / "cg"
    t.mkdir(exist_ok=True)
    (t / "cpu.weight").write_text("9000\n"); (t / "cpu.max").write_text("200000 100000\n")
    base = {"TARGETS": str(t).replace(str(tmp_path), "/sys/fs/cgroup/x") , "STATE": f"{tmp_path}/st.json",
            "REPORT": f"{tmp_path}/rep.json"}
    base.update(kw)
    c = dlg.parse_conf("\n".join(f"{k}={v}" for k, v in base.items()) + "\n")
    c["TARGETS"] = [str(t)]                        # the parser refuses paths outside /sys/fs/cgroup; tests use tmp
    return c


def test_parse_refuses_what_it_must():
    for bad in ("CAP_MS=0", "PROBE_SERVER=example.com#53", "TARGETS=/etc/passwd", "LADDER=abc", "LADDER=10,1 2",
                "QUIET_LOAD=x", "NOPE=1"):
        with pytest.raises(dlg.ConfError):
            dlg.parse_conf(bad + "\n")
    c = dlg.parse_conf("")
    assert c["BUDGET_MS"] == 10 and c["CAP_MS"] == 20 and c["PROBE_SERVER"] == ("127.0.0.1", 53)
    assert c["LADDER"][0] == {"weight": 100, "max": None} and c["LADDER"][-1]["max"] == "100000 100000"


def _server(delay=0.0):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("127.0.0.1", 0))
    stop = threading.Event()

    def loop():
        s.settimeout(0.2)
        while not stop.is_set():
            try:
                data, addr = s.recvfrom(512)
            except socket.timeout:
                continue
            import time
            time.sleep(delay)
            s.sendto(data[:2] + struct.pack(">H", 0x8180) + data[4:], addr)   # echo it as an answer, same id
    threading.Thread(target=loop, daemon=True).start()
    return s.getsockname(), stop


def test_a_timed_lookup_against_a_real_udp_server_and_a_timeout():
    addr, stop = _server()
    try:
        ms = dlg.timed_lookup(addr, "example.com", 500)
        assert 0 <= ms < 100
    finally:
        stop.set()
    dead = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); dead.bind(("127.0.0.1", 0))
    assert dlg.timed_lookup(dead.getsockname(), "example.com", 80) == 80.0      # no answer = the timeout
    dead.close()


def test_the_query_is_a_well_formed_a_question():
    q = dlg.dns_query("example.com", 0x1234)
    assert q[:2] == b"\x12\x34" and q[12:] == b"\x07example\x03com\x00\x00\x01\x00\x01"


def test_target_is_baseline_plus_budget_capped():
    c = dlg.parse_conf("")
    assert dlg.target_ms(c, 2) == 12 and dlg.target_ms(c, 15) == 20                # +10, never above 20


def test_baseline_is_learned_from_quiet_windows_only(tmp_path):
    c = conf(tmp_path)
    st = {}
    assert dlg.learn_baseline(st, {"max": 50}, 30.0, c) == 3.0                     # busy: not learned, default
    for v in (2, 3, 4):
        b = dlg.learn_baseline(st, {"max": v}, 1.0, c)
    assert b == 3 and st["quiet"] == [2, 3, 4]


def test_the_ladder_tightens_after_two_bad_windows_and_loosens_after_healthy_ones(tmp_path):
    c = conf(tmp_path, HEALTHY_N="3")
    st, t = {}, Path(c["TARGETS"][0])
    lk = lambda ms: (lambda n: ms)
    load = lambda: 30.0
    dlg.once(c, st, 1.0, lookup=lk(40), load=load)
    assert st.get("rung", 0) == 0                                                   # one bad window: nothing yet
    dlg.once(c, st, 2.0, lookup=lk(40), load=load)
    assert st["rung"] == 1 and (t / "cpu.weight").read_text().strip() == "100"
    assert (t / "cpu.max").read_text().strip() == "200000 100000"                   # rung 1 keeps its own quota
    for i in range(4):
        dlg.once(c, st, 3.0 + i, lookup=lk(40), load=load)
    assert st["rung"] == 3 and (t / "cpu.max").read_text().strip() == "100000 100000"   # tightest: one core
    for i in range(3):
        dlg.once(c, st, 10.0 + i, lookup=lk(1), load=load)
    assert st["rung"] == 2
    for i in range(6):
        dlg.once(c, st, 20.0 + i, lookup=lk(1), load=load)
    assert st["rung"] == 0
    assert (t / "cpu.weight").read_text().strip() == "9000" and (t / "cpu.max").read_text().strip() == "200000 100000"


def test_a_quiet_notice_only_when_the_tightest_rung_does_not_hold(tmp_path):
    c = conf(tmp_path)
    st, sent = {}, []
    for i in range(14):
        dlg.once(c, st, 100.0 + i, lookup=lambda n: 60, load=lambda: 30.0, notify=lambda c_, t, m: sent.append(t))
    assert st["rung"] == 3 and len(sent) == 1                                       # once an hour, at the bottom
    for i in range(5):
        dlg.once(c, st, 200.0 + i, lookup=lambda n: 60, load=lambda: 30.0, notify=lambda c_, t, m: sent.append(t))
    assert len(sent) == 1                                                           # not again within the hour
    dlg.once(c, st, 100.0 + 3700, lookup=lambda n: 60, load=lambda: 30.0, notify=lambda c_, t, m: sent.append(t))
    assert len(sent) == 2


def test_a_vanished_target_is_reported_not_fatal(tmp_path):
    c = conf(tmp_path)
    c["TARGETS"] = [str(tmp_path / "gone")]
    st = {}
    for i in range(2):
        rep = dlg.once(c, st, float(i), lookup=lambda n: 40, load=lambda: 30.0)
    assert rep["unwritable"] == [str(tmp_path / "gone")]


def test_units_and_installer():
    D = REPO / "config/dns-latency"
    s = (D / "dns.slice").read_text()
    assert "CPUWeight=1000" in s and "IOWeight=1000" in s
    assert "Slice=dns.slice" in (D / "60-dns-slice.conf").read_text()
    u = (D / "ctdc-dnslat-guard.service").read_text()
    assert "Restart=always" in u and "dns_latency_guard.py run" in u
    a = (D / "apply.sh").read_text()
    assert 'python3 "$HERE/' not in a                                               # root runs installed copies only
    assert a.index("--move-dns") < a.index("systemctl restart \"$u\"")              # DNS restarts only when asked
    ex = dlg.parse_conf((D / "dnslat.conf.example").read_text())
    assert ex["BUDGET_MS"] == 10 and ex["CAP_MS"] == 20


def test_a_rung_is_re_asserted_if_the_targets_own_unit_resets_it(tmp_path):
    c = conf(tmp_path)
    st, t = {}, Path(c["TARGETS"][0])
    for i in range(2):
        dlg.once(c, st, float(i), lookup=lambda n: 40, load=lambda: 30.0)
    assert (t / "cpu.weight").read_text().strip() == "100"
    (t / "cpu.weight").write_text("9000\n")                    # e.g. a daemon-reload of the operator's user manager
    dlg.once(c, st, 5.0, lookup=lambda n: 1, load=lambda: 30.0)
    assert (t / "cpu.weight").read_text().strip() == "100"


def test_the_originals_are_captured_fresh_after_returning_to_rung_0(tmp_path):
    c = conf(tmp_path, HEALTHY_N="1")
    st, t = {}, Path(c["TARGETS"][0])
    for i in range(2):
        dlg.once(c, st, float(i), lookup=lambda n: 40, load=lambda: 30.0)
    dlg.once(c, st, 3.0, lookup=lambda n: 1, load=lambda: 30.0)
    assert st["rung"] == 0 and "orig" not in st
    (t / "cpu.weight").write_text("8000\n")                    # the operator changed the unit in between
    for i in range(2):
        dlg.once(c, st, 10.0 + i, lookup=lambda n: 40, load=lambda: 30.0)
    assert st["orig"][str(t)]["weight"] == "8000"


def test_set_takes_several_keys_and_restarts_once():
    a = (REPO / "config/dns-latency/apply.sh").read_text()
    body = a.split("set_key() {")[1].split("\n}\n")[0]
    assert body.count("systemctl restart") == 1 and "reset-failed" in body and 'for kv in "$@"' in body
    assert 'set) shift; set_key "$@"' in a
