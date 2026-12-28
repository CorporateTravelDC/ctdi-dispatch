"""config/pihole/load-check (2026-12-28): the Pi-hole load alert follows the measured load baseline."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
D = REPO / "config/pihole/load-check"
spec = importlib.util.spec_from_file_location("plc", D / "pihole_load_check.py")
plc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(plc)
C = plc.read_conf(Path("/nonexistent"))


def _base(tmp_path, monkeypatch, med, age=60, count=288):
    p = tmp_path / "b.json"
    p.write_text(json.dumps({"median_24h": med, "updated_at": 1000000 - age, "count": count}))
    monkeypatch.setenv("LOAD_BASELINE_STATE", str(p))


def test_bar_follows_baseline_and_caps(tmp_path, monkeypatch):
    _base(tmp_path, monkeypatch, 21.8)
    assert plc.baseline_bar(32, 10, 38, now=1000000)[0] == 32.0
    _base(tmp_path, monkeypatch, 26.5)
    assert plc.baseline_bar(32, 10, 38, now=1000000)[0] == 36.5
    _base(tmp_path, monkeypatch, 35)
    assert plc.baseline_bar(32, 10, 38, now=1000000)[0] == 38.0


def test_bar_falls_back_when_stale_thin_or_missing(tmp_path, monkeypatch):
    _base(tmp_path, monkeypatch, 26.5, age=3 * 3600)
    assert plc.baseline_bar(32, 10, 38, now=1000000)[0] == 32
    _base(tmp_path, monkeypatch, 26.5, count=5)
    assert plc.baseline_bar(32, 10, 38, now=1000000)[0] == 32
    monkeypatch.setenv("LOAD_BASELINE_STATE", str(tmp_path / "none.json"))
    assert plc.baseline_bar(32, 10, 38, now=1000000)[0] == 32


def test_one_push_per_episode_with_hysteresis():
    st, evs = {}, []
    for load in (33, 33, 33, 34, 35, 31, 33, 29, 29, 29, 29):
        st, ev = plc.step(st, load, 32.0, C)
        evs.append(ev)
    assert evs.count("over") == 1 and evs.index("over") == 2
    assert evs.count("clear") == 1 and evs[-2] == "clear"   # 29 < 30 three times; 31 and 33 reset the count


def test_conf_refuses_a_cap_at_or_over_lockdown(tmp_path):
    p = tmp_path / "c.conf"
    p.write_text("CAP=40\n")
    with pytest.raises(plc.ConfError):
        plc.read_conf(p)
    p.write_text("NOPE=1\n")
    with pytest.raises(plc.ConfError):
        plc.read_conf(p)
    assert plc.read_conf(D / "load-check.conf.example")["DEFAULT_BAR"] == 32
