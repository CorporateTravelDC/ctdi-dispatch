"""Load budget (operator 2026-12-06): gates follow the measured 24 h baseline (scripts/load-baseline.py) instead of
October's fixed numbers; llama is capped at 2 cores (1.5 until 2026-12-07); batch work yields; a shed runner stops cleanly; drift does not
read a lockdown shed as a crash loop."""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LB = ROOT / "scripts/load-baseline.py"
NOW = 1796600000


def _run(tmp_path, *args, load="27.0 26.0 25.0 3/900 1", now=NOW, env_extra=None):
    la = tmp_path / "loadavg"
    la.write_text(load + "\n")
    env = dict(os.environ, LOAD_BASELINE_STATE=str(tmp_path / "lb.json"), LOAD_BASELINE_LOADAVG=str(la),
               LOAD_BASELINE_NOW=str(now), **(env_extra or {}))
    return subprocess.run([sys.executable, str(LB), *args], env=env, capture_output=True, text=True, timeout=30)


def _state(tmp_path, median, count=288, age=60):
    (tmp_path / "lb.json").write_text(json.dumps({"median_24h": median, "p90_24h": median + 3, "count": count,
                                                  "updated_at": NOW - age, "samples": []}))


def test_sampler_keeps_24h_and_summarizes(tmp_path):
    st = {"samples": [[NOW - 90000, 99.0]] + [[NOW - 60 * i, 20.0 + (i % 10)] for i in range(1, 30)]}
    (tmp_path / "lb.json").write_text(json.dumps(st))
    r = _run(tmp_path, "sample", load="31.5 30 29 1/1 1")
    assert r.returncode == 0, r.stderr
    s = json.loads((tmp_path / "lb.json").read_text())
    assert s["count"] == 30 and [NOW - 90000, 99.0] not in s["samples"]       # older than 24 h dropped
    assert s["samples"][-1] == [NOW, 31.5]
    assert 20 <= s["median_24h"] <= 30 and s["p90_24h"] >= s["median_24h"]


def test_gate_follows_the_baseline_within_the_cap(tmp_path):
    _state(tmp_path, 27.0)
    assert _run(tmp_path, "gate", "24", "6", "34").stdout.strip() == "33"     # relay: 27 + 6
    assert _run(tmp_path, "gate", "18", "4", "34").stdout.strip() == "31"     # serial bring-up: 27 + 4
    _state(tmp_path, 31.0)
    assert _run(tmp_path, "gate", "24", "6", "34").stdout.strip() == "34"     # capped below lockdown
    _state(tmp_path, 12.0)
    assert _run(tmp_path, "gate", "24", "6", "34").stdout.strip() == "24"     # never below the old default


def test_gate_falls_back_when_missing_stale_or_thin(tmp_path):
    assert _run(tmp_path, "gate", "24", "6", "34").stdout.strip() == "24"     # no file
    _state(tmp_path, 27.0, age=3 * 3600)
    assert _run(tmp_path, "gate", "24", "6", "34").stdout.strip() == "24"     # stale
    _state(tmp_path, 27.0, count=5)
    assert _run(tmp_path, "gate", "24", "6", "34").stdout.strip() == "24"     # thin
    (tmp_path / "lb.json").write_text("not json")
    assert _run(tmp_path, "gate", "24", "6", "34").stdout.strip() == "24"     # broken: still a gate


def test_relay_wait_load_uses_the_baseline_gate(tmp_path):
    la = tmp_path / "loadavg"
    la.write_text("30.0 29 28 1/1 1\n")
    env = dict(os.environ, LOADAVG_FILE=str(la), LOAD_BASELINE_STATE=str(tmp_path / "lb.json"),
               LOAD_BASELINE_NOW=str(NOW), RELAY_LOAD_WAIT_MAX_S="0", RELAY_LOAD_POLL_S="1")
    env.pop("RELAY_MAX_LOAD", None)
    rw = ROOT / "scripts/relay-wait-load.sh"
    assert subprocess.run(["bash", str(rw)], env=env, capture_output=True, text=True).returncode == 1   # 30 >= 24
    _state(tmp_path, 27.0)
    assert subprocess.run(["bash", str(rw)], env=env, capture_output=True, text=True).returncode == 0   # 30 < 33
    env["RELAY_MAX_LOAD"] = "24"
    assert subprocess.run(["bash", str(rw)], env=env, capture_output=True, text=True).returncode == 1   # override


def test_serial_bringup_default_follows_the_baseline(tmp_path):
    _state(tmp_path, 27.0)
    env = dict(os.environ, LOAD_BASELINE_STATE=str(tmp_path / "lb.json"), LOAD_BASELINE_NOW=str(NOW))
    env.pop("SERIAL_BRINGUP_LOAD_MAX", None)
    script = f'source "{ROOT}/scripts/lib/serial-bringup.sh"; echo "$SERIAL_BRINGUP_LOAD_MAX"'
    out = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True).stdout.strip().splitlines()
    assert out[-1] == "31"


def test_guard_resume_bar_follows_the_baseline(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("tig", ROOT / "scripts/thermal-ingest-guard.py")
    g = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(g)
    f = tmp_path / "lb.json"
    monkeypatch.setattr(g, "LOAD_BASELINE_STATE", str(f))
    assert g._baseline_resume(20.0, 40.0, 3.0, now=NOW) == 20.0                # no baseline: the old bar
    f.write_text(json.dumps({"median_24h": 27.0, "count": 288, "updated_at": NOW - 60}))
    assert g._baseline_resume(20.0, 40.0, 3.0, now=NOW) == 30.0                # 27 + 3
    f.write_text(json.dumps({"median_24h": 35.0, "count": 288, "updated_at": NOW - 60}))
    assert g._baseline_resume(20.0, 40.0, 3.0, now=NOW) == 36.0                # never within hysteresis of 40
    f.write_text(json.dumps({"median_24h": 27.0, "count": 288, "updated_at": NOW - 9000}))
    assert g._baseline_resume(20.0, 40.0, 3.0, now=NOW) == 20.0                # stale


def test_units_carry_the_budget():
    llama = (ROOT / ".config/systemd/user/corporatetraveldc-llama.service").read_text()
    # 2026-12-07: 200% again (-t 2 -tb 2; at 150% the cgroup was throttled in 63% of periods).
    assert "\nCPUQuota=200%\n" in llama and "\nCPUQuota=150%\n" not in llama and "-t 2 -tb 2" in llama
    demo = (ROOT / ".config/systemd/user/corporatetraveldc-demo-source-refresh.service").read_text()
    assert "\nCPUWeight=10\n" in demo
    runner = (ROOT / ".config/containers/systemd/corporatetraveldc-runner.container").read_text()
    c, svc = runner.split("[Service]", 1)
    assert "StopTimeout=20" in c and "SuccessExitStatus=137 143" in svc
    timer = (ROOT / ".config/systemd/user/corporatetraveldc-load-baseline.timer").read_text()
    assert "OnCalendar=*:00/5" in timer and "\nRequires=" not in timer


def test_drift_skips_only_guard_shed_units_inside_the_window():
    s = (ROOT / "scripts/check-platform-drift.sh").read_text()
    assert '_SHED_UNITS="corporatetraveldc-runner corporatetraveldc-ingest-core corporatetraveldc-ingest-itws ' \
           'corporatetraveldc-ingest-notam"' in s
    assert "tier >= 2 or time.time() - restored <= 1800" in s
    i = s.index('" ${_SHED_UNITS} " == *" ${u} "*')
    assert s.index("_shed_window} -eq 1", i - 80) < i and s.index('drift "unit ${u} is failed', i) > i
