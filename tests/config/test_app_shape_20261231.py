"""config/app-shape/app_shape.py (operator 2026-12-31): conf checks, the nft table, learned-address limits, deltas.
Runs unprivileged with a fake nft runner and reader; addresses are documentation or the shipped Uber ranges."""
from __future__ import annotations

import importlib.util
import ipaddress
import json
import subprocess
import types
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]


def load_mod(public=True):
    spec = importlib.util.spec_from_file_location("app_shape", REPO / "config/app-shape/app_shape.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    if public:   # documentation ranges stand in for public ones; private, tailnet and loopback stay refused
        doc = [ipaddress.ip_network(n) for n in ("192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24")]
        real_never = m._never
        m._public = lambda a: True
        m._never = lambda a: real_never(a) and not any(a in n for n in doc)
    return m


CONF = "CLIENTS=100.64.0.11\nRANGES=192.0.2.0/24\nCAP={cap}\nOUT_DIR={out}\nLEARNED_FILE={lf}\n"


def conf(m, tmp_path, cap="no"):
    return m.parse_conf(CONF.format(cap=cap, out=tmp_path / "out", lf=tmp_path / "learned.json"))


def test_conf_refuses_wide_private_or_ipv6_ranges_and_unknown_keys(tmp_path):
    m = load_mod()
    for bad in ("RANGES=10.x.x.x/8", "RANGES=0.0.0.0/0", "RANGES=2001:db8::/32", "NOPE=1"):
        with pytest.raises(m.ConfError):
            m.parse_conf("CLIENTS=100.64.0.11\nRANGES=192.0.2.0/24\n" + bad + "\n")
    with pytest.raises(m.ConfError):
        m.parse_conf("RANGES=192.0.2.0/24\n")
    assert m.parse_conf("CLIENTS=100.64.0.11\nRANGES=192.0.2.0/24\n")["CAP"] == "no"
    strict = load_mod(public=False)
    with pytest.raises(strict.ConfError):                  # the real check: a private range is refused
        strict.parse_conf("CLIENTS=100.64.0.11\nRANGES=10.x.x.x/16\n")


def test_the_cap_rule_exists_only_with_cap_yes_and_never_limits_downloads(tmp_path):
    m = load_mod()
    off, on = m.render_nft(conf(m, tmp_path, "no")), m.render_nft(conf(m, tmp_path, "yes"))
    assert "limit rate" not in off and "drop" not in off
    caps = [ln for ln in on.splitlines() if "limit rate" in ln]
    assert len(caps) == 2 and all("ip saddr @clients4" in ln and "drop" in ln for ln in caps)
    assert "64 kbytes/second" in caps[0] and "burst 512 kbytes" in caps[0]
    assert not [ln for ln in on.splitlines() if "ip daddr @clients4" in ln and "drop" in ln]
    assert "policy accept" in on and "hook forward" in on


def test_learned_addresses_are_global_ipv4_outside_the_ranges_and_bounded(tmp_path):
    m = load_mod()
    c = conf(m, tmp_path)
    (tmp_path / "learned.json").write_text(json.dumps({"schema": 1, "families": {"uber": {
        "addrs": ["203.0.113.5", "10.x.x.x", "100.64.0.12", "127.0.0.1", "203.0.113.5", "2001:db8::1", "junk"],
        "decoys": {"cn-x.example.org": {"addrs": ["198.51.100.7"]}}}}}))
    assert m.learned_addresses(c["LEARNED_FILE"], c) == ["198.51.100.7", "203.0.113.5"]
    (tmp_path / "learned.json").write_text(json.dumps({"schema": 2}))
    assert m.learned_addresses(c["LEARNED_FILE"], c) == []


class FakeNft:
    def __init__(self):
        self.present, self.loads = False, []

    def __call__(self, *args, stdin=None):
        if args[:2] == ("list", "table"):
            return types.SimpleNamespace(returncode=0 if self.present else 1, stderr="")
        self.loads.append(stdin)
        self.present = True
        return types.SimpleNamespace(returncode=0, stderr="")


def reader_for(up, down, c_up, c_down, capped):
    def reader(*args):
        if args[1] == "counters":
            return {"nftables": [{"counter": {"name": "c_up", "packets": 1, "bytes": c_up}},
                                 {"counter": {"name": "c_down", "packets": 1, "bytes": c_down}},
                                 {"counter": {"name": "c_capped", "packets": 2, "bytes": capped}}]}
        pairs = up if args[-1] == "up4" else down
        return {"nftables": [{"set": {"name": args[-1], "elem": [
            {"elem": {"val": {"concat": [a, b]}, "counter": {"packets": 1, "bytes": n}}} for (a, b), n in pairs.items()]}}]}
    return reader


def test_a_run_loads_the_table_once_then_reports_deltas_per_destination(tmp_path, monkeypatch):
    m = load_mod()
    c = conf(m, tmp_path, "yes")
    nft = FakeNft()
    pair = ("100.64.0.11", "192.0.2.10")
    out1 = m.run(c, 1000.0, runner=nft, reader=reader_for({pair: 500}, {}, 500, 100, 0))
    assert "baseline" in out1 and "table inet ctdc_appshape" in nft.loads[0]
    out2 = m.run(c, 1180.0, runner=nft, reader=reader_for({pair: 2_500_000}, {}, 2_500_000, 900, 1_000_000))
    assert sum(1 for x in nft.loads if x and "table inet" in x) == 1        # unchanged conf: the table is kept
    doc = json.loads((tmp_path / "out" / "latest.json").read_text())
    run = doc["runs"][-1]
    assert run["up_bytes"] == 2_499_500 and run["capped_bytes"] == 1_000_000 and run["secs"] == 180
    assert run["top_up"] == [["192.0.2.10", 2_499_500]] and doc["cap"]["on"] is True
    assert "held back" in out2


def test_counters_that_restart_are_counted_from_zero_not_negative(tmp_path):
    m = load_mod()
    assert m._delta(50, 400) == 50 and m._delta(450, 400) == 50 and m._delta(10, None) == 0


def test_the_example_conf_and_units_are_consistent():
    text = (REPO / "config/app-shape/appshape.conf.example").read_text()
    assert "CAP=no" in text                                                    # the tracked default is off
    svc = (REPO / "config/app-shape/ctdc-appshape.service").read_text()
    assert "/usr/local/libexec/ctdc-appshape/app_shape.py run --conf /etc/ctdc-appshape/appshape.conf" in svc
    assert "OnUnitActiveSec=3min" in (REPO / "config/app-shape/ctdc-appshape.timer").read_text()
    assert subprocess.run(["bash", "-n", str(REPO / "config/app-shape/apply.sh")]).returncode == 0
