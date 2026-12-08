"""One baseline, every gate (operator 2026-12-07): common/load_baseline.baseline_bar() is the single rule every
load-aware stopgap reads at execution time; llm.py's pre-flight load gate follows it; and a per-run model circuit
breaker stops paying the full timeout once the model server has timed out twice in a row."""
from __future__ import annotations

import importlib.util
import json
import logging
import os
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from common import llm
from common import load_baseline as lb

ROOT = Path(__file__).resolve().parents[2]
NOW = 1796600000


def _state(path: Path, median, count=288, age=60, **extra):
    path.write_text(json.dumps({"median_24h": median, "p90_24h": median + 3 if isinstance(median, float) else None,
                                "count": count, "updated_at": NOW - age, "samples": [], **extra}))
    return path


@pytest.fixture
def state(tmp_path, monkeypatch):
    p = tmp_path / "lb.json"
    monkeypatch.setenv("LOAD_BASELINE_STATE", str(p))
    monkeypatch.setenv("LOAD_BASELINE_NOW", str(NOW))
    return p


# ------------------------------------------------------------------ the helper
def test_follows_the_median_never_below_default_and_capped(state):
    _state(state, 27.0)
    assert lb.baseline_bar(24, 6, 34) == 33.0          # relay rule
    assert lb.baseline_bar(18, 4, 34) == 31.0          # bring-up rule
    assert lb.baseline_bar(7, 6, 34) == 33.0           # the model pre-flight gate
    assert lb.baseline_bar(6, 0, 34) == 27.0           # quiet = at or below normal
    _state(state, 31.0)
    assert lb.baseline_bar(24, 6, 34) == 34.0          # capped below the lockdown line
    _state(state, 12.0)
    assert lb.baseline_bar(24, 6, 34) == 24.0          # never below the call site's old constant
    _state(state, 27.0)
    assert lb.baseline_bar(35, 6, 34) == 35.0          # a default above the cap is never lowered


@pytest.mark.parametrize("make", [
    lambda p: None,                                                     # missing
    lambda p: _state(p, 27.0, age=3 * 3600),                            # stale
    lambda p: _state(p, 27.0, count=5),                                 # thin
    lambda p: p.write_text("not json"),                                 # corrupt
    lambda p: p.write_text("[1, 2]"),                                   # wrong shape
    lambda p: _state(p, None),                                          # no median yet
    lambda p: _state(p, "x"),                                           # junk median
    lambda p: p.write_text(json.dumps({"median_24h": 27.0, "count": 288})),  # no timestamp
    lambda p: p.mkdir(),                                                # unreadable (a directory)
])
def test_falls_back_to_default_and_never_raises(state, make):
    make(state)
    assert lb.baseline_bar(24, 6, 34) == 24
    assert lb.relay_bar(12) == 12 and lb.bringup_bar(30) == 30 and lb.quiet_bar(6) == 6


def test_disable_switch_and_explicit_path_and_now(state, tmp_path, monkeypatch):
    _state(state, 27.0)
    monkeypatch.setenv("LOAD_BASELINE_DISABLE", "1")
    assert lb.baseline_bar(24, 6, 34) == 24
    monkeypatch.delenv("LOAD_BASELINE_DISABLE")
    other = _state(tmp_path / "other.json", 20.0)
    assert lb.baseline_bar(24, 6, 34, state=other) == 26.0
    assert lb.baseline_bar(24, 6, 34, now=NOW + 3 * 3600) == 24        # explicit clock: stale


def test_a_new_baseline_takes_effect_at_the_next_call(state):
    _state(state, 20.0)
    assert lb.relay_bar(24) == 26.0
    _state(state, 26.0)                                 # the sampler rewrote the file: no restart, no cache
    assert lb.relay_bar(24) == 32.0


def test_cli_gate_runs_the_same_function(state):
    _state(state, 27.0)
    env = dict(os.environ)
    out = subprocess.run([sys.executable, str(ROOT / "scripts/load-baseline.py"), "gate", "15", "4", "34"],
                         env=env, capture_output=True, text=True, timeout=30)
    assert out.returncode == 0 and out.stdout.strip() == "31"
    _state(state, 27.0)
    assert lb.baseline_bar(15, 4, 34) == 31.0


def test_shell_load_gate_and_tripwire_follow_the_baseline(state):
    _state(state, 27.0)
    env = dict(os.environ)
    for k in ("LOAD_GATE", "LOAD_CEIL"):
        env.pop(k, None)
    out = subprocess.run(["bash", "-c", f'source "{ROOT}/scripts/lib/load_gate.sh"; echo "$LOAD_GATE $LOAD_CEIL"'],
                         env=env, capture_output=True, text=True, timeout=60)
    assert out.stdout.split() == ["31", "33"]
    state.unlink()
    out = subprocess.run(["bash", "-c", f'source "{ROOT}/scripts/lib/load_gate.sh"; echo "$LOAD_GATE $LOAD_CEIL"'],
                         env=env, capture_output=True, text=True, timeout=60)
    assert out.stdout.split() == ["15", "30"]          # no baseline: the old numbers
    refresh = (ROOT / "scripts/stack-refresh.sh").read_text()
    assert 'load-baseline.py" gate 15 4 34' in refresh and ">= ${TRIP_BAR})" in refresh


# ------------------------------------------------------------------ llm.py's pre-flight load gate
@pytest.fixture
def gate(monkeypatch):
    waits = []
    monkeypatch.setattr(llm, "LLAMA_BASE_URL", "http://dispatch.example.com:8093")
    monkeypatch.setattr(llm, "OLLAMA_PREFLIGHT_LOAD_ENABLED", True)
    monkeypatch.setattr(llm, "OLLAMA_PREFLIGHT_LOAD_TARGET", 7.0)
    monkeypatch.setattr(llm, "wait_for_low_load", lambda t, w, p: waits.append(t) or (True, 5.0))
    return waits


def test_llm_gate_uses_the_baseline(state, gate, monkeypatch, caplog):
    monkeypatch.setattr(llm, "_read_loadavg1", lambda: 28.0)
    _state(state, 27.0)
    assert llm.preflight_load_target() == 33.0
    llm.preflight_load_gate_if_needed("report")
    assert gate == []                                   # 28 < 27 + 6: fires at once, no 180 s wait
    monkeypatch.setattr(llm, "_read_loadavg1", lambda: 35.0)
    with caplog.at_level(logging.INFO, logger="common.llm"):
        llm.preflight_load_gate_if_needed("report")
    assert gate == [33.0] and "above target 33.00" in caplog.text


def test_llm_gate_falls_back_to_its_target_without_a_baseline(state, gate, monkeypatch):
    monkeypatch.setattr(llm, "_read_loadavg1", lambda: 28.0)
    assert llm.preflight_load_target() == 7.0
    llm.preflight_load_gate_if_needed("report")
    assert gate == [7.0]
    llm.preflight_load_gate_if_needed("hot")            # hot never waits
    assert gate == [7.0]


# ------------------------------------------------------------------ the model circuit breaker
@pytest.fixture
def model(monkeypatch):
    calls = {"post": 0, "anthropic": 0, "gates": 0}
    outcomes = []
    llm.reset_model_circuit()
    monkeypatch.setattr(llm, "LLAMA_BASE_URL", "http://dispatch.example.com:8093")
    monkeypatch.setattr(llm, "MODEL_CIRCUIT_TIMEOUTS", 2)
    monkeypatch.setattr(llm, "_record_load_fallback", lambda reason: None)
    monkeypatch.setattr(llm, "preflight_cool_launch_if_needed", lambda p: calls.__setitem__("gates", calls["gates"] + 1))
    monkeypatch.setattr(llm, "preflight_load_gate_if_needed", lambda p: calls.__setitem__("gates", calls["gates"] + 1))
    monkeypatch.setattr(llm, "ANTHROPIC_FALLBACK_ENABLED", False)
    monkeypatch.setattr(llm, "ANTHROPIC_API_KEY", "")

    def anthropic(*a, **k):
        calls["anthropic"] += 1
        return "cloud text"
    monkeypatch.setattr(llm, "_anthropic", anthropic)

    def post(payload, timeout, priority="report"):
        calls["post"] += 1
        what = outcomes.pop(0)
        req = httpx.Request("POST", "http://dispatch.example.com:8093/v1/chat/completions")
        if what == "timeout":
            raise httpx.ReadTimeout("timed out", request=req)
        if what == "connect":
            raise httpx.ConnectError("refused", request=req)
        return httpx.Response(200, json={"response": "A clear model answer.", "done_reason": "stop"}, request=req)
    monkeypatch.setattr(llm, "ollama_post_with_retry", post)
    monkeypatch.setattr(llm, "sanitize_llm_response", lambda text, source, truncated: text)
    yield calls, outcomes
    llm.reset_model_circuit()


def _gen(**kw):
    return llm.generate(None, "prompt", "corporatetraveldc-pi5-test", **kw)


def test_two_timeouts_open_the_circuit_and_log_once(model, caplog):
    calls, outcomes = model
    outcomes.extend(["timeout", "timeout"])
    with caplog.at_level(logging.INFO, logger="common.llm"):
        assert _gen() is None and _gen() is None
        assert llm.model_circuit_open()
        gates_before = calls["gates"]
        assert _gen() is None and _gen() is None        # no request, no pre-flight waits
    assert calls["post"] == 2 and calls["gates"] == gates_before
    msg = "model circuit open after 2 timeouts; remaining calls in this run use the fallback"
    assert caplog.text.count(msg) == 1


def test_a_success_resets_the_count(model):
    calls, outcomes = model
    outcomes.extend(["timeout", "ok", "timeout", "ok"])
    assert _gen() is None
    assert _gen() == "A clear model answer."
    assert _gen() is None
    assert not llm.model_circuit_open()
    assert _gen() == "A clear model answer."
    assert calls["post"] == 4


def test_only_timeouts_count(model):
    calls, outcomes = model
    outcomes.extend(["timeout", "connect", "connect", "ok"])
    for _ in range(3):
        assert _gen() is None
    assert not llm.model_circuit_open()                 # one timeout; connect failures are not timeouts
    assert _gen() == "A clear model answer."


def test_open_circuit_keeps_allow_anthropic_semantics(model, monkeypatch):
    calls, outcomes = model
    outcomes.extend(["timeout", "timeout"])
    _gen(), _gen()
    assert llm.model_circuit_open()
    assert _gen() is None and calls["anthropic"] == 0  # deployment gate closed
    monkeypatch.setattr(llm, "ANTHROPIC_FALLBACK_ENABLED", True)
    monkeypatch.setattr(llm, "ANTHROPIC_API_KEY", "CHANGE_ME")
    assert _gen(allow_anthropic=False) is None and calls["anthropic"] == 0
    assert _gen() == "cloud text" and calls["anthropic"] == 1
    assert calls["post"] == 2


def test_breaker_can_be_disabled(model, monkeypatch):
    calls, outcomes = model
    monkeypatch.setattr(llm, "MODEL_CIRCUIT_TIMEOUTS", 0)
    outcomes.extend(["timeout", "timeout", "timeout"])
    for _ in range(3):
        assert _gen() is None
    assert calls["post"] == 3 and not llm.model_circuit_open()


# ------------------------------------------------------------------ converted consumers read the same rule
def _load_script(rel: str, name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_sentinels_skip_bar_follows_the_baseline(state, monkeypatch):
    from common import platform_sentinels as ps
    monkeypatch.setattr(ps, "load1", lambda: 30.0)
    assert ps.load_ok("x") is False                     # no baseline: 30 >= 24
    _state(state, 27.0)
    assert ps.load_ok("x") is True                      # 30 < 27 + 6
    assert ps.load_ok("x", limit=24) is False           # an explicit limit is used as is


def test_swim_replay_bar_is_read_per_connection(state):
    from ingest import swim_client as sc
    assert sc._ReplayGate().max_load == sc.REPLAY_MAX_LOAD
    _state(state, 29.0)
    assert sc._ReplayGate().max_load == 33.0            # bring-up rule: 29 + 4
    assert sc._ReplayGate(max_load=0.0).max_load == 0.0  # authority feeds: never paused


def test_scripts_follow_the_baseline(state):
    _state(state, 27.0)
    council = _load_script("scripts/llama-council-responder.py", "lb_council")
    office = _load_script("scripts/office-skeleton-ctl.py", "lb_office")
    brain = _load_script("scripts/brain-priority-window.py", "lb_brain")
    assert office._enable_bar() == 31.0 and brain.load_bar() == 31.0
    slept = []
    t = iter(range(0, 10_000, 60))
    loads = iter([30.0, 30.0])                          # 30 < 31: starts at once (was: waited at 24)
    office_units = []
    office._run = lambda args: office_units.append(args) or type("R", (), {"returncode": 0})()
    assert office.start_enabled(sleep=slept.append, load=lambda: next(loads), clock=lambda: float(next(t))) == 0
    assert slept == [] and office_units
    from common.load_baseline import relay_bar
    assert relay_bar(council.LOAD_MAX) == 33.0


def test_standalone_engines_inline_the_same_rule(state):
    bm = _load_script("config/pihole/profiles/merged-blocklists/blocklist_merge.py", "lb_blmerge")
    dg = _load_script("config/dns-latency/dns_latency_guard.py", "lb_dnslat")
    assert bm.baseline_bar(20, 6, 34, now=NOW) == 20 and dg.baseline_bar(6, 0, 34, now=NOW) == 6
    for median in (12.0, 23.24, 27.0, 31.0):
        _state(state, median)
        for d, h, c in ((20, 6, 34), (12, 4, 34), (6, 0, 34)):
            want = lb.baseline_bar(d, h, c)
            assert bm.baseline_bar(d, h, c, now=NOW) == want == dg.baseline_bar(d, h, c, now=NOW)
    _state(state, 27.0, age=3 * 3600)
    assert bm.baseline_bar(20, 6, 34, now=NOW) == 20 and dg.baseline_bar(6, 0, 34, now=NOW) == 6
    state.write_text("not json")
    assert bm.baseline_bar(20, 6, 34, now=NOW) == 20 and dg.baseline_bar(6, 0, 34, now=NOW) == 6


def test_dns_quiet_windows_follow_the_baseline(state, monkeypatch):
    dg = _load_script("config/dns-latency/dns_latency_guard.py", "lb_dnslat2")
    c = {"QUIET_LOAD": 6.0, "BASELINE_MS": 3.0}
    st = {}
    assert dg.learn_baseline(st, {"max": 4.0}, 25.0, c, quiet_load=6.0) == 3.0   # not quiet at a fixed 6
    assert dg.learn_baseline(st, {"max": 4.0}, 25.0, c, quiet_load=27.0) == 4.0  # quiet relative to normal


def test_backfill_page_wait_follows_the_baseline(state):
    bf = _load_script("scripts/gate-backfill-tdes.py", "lb_backfill")
    slept = []
    loads = iter([30.0, 23.0])
    assert bf.wait_for_headroom(sleep=slept.append, loadavg=lambda: (next(loads),)) > 0   # 30 >= 24: waits
    _state(state, 27.0)
    slept.clear()
    assert bf.wait_for_headroom(sleep=slept.append, loadavg=lambda: (30.0,)) == 0         # 30 < 31: goes
