"""2026-12-10 (operator): heavy-job TIERS in config/heavy-job-policy.json.

A relay held for 80+ minutes because corporatetraveldc-personal-notes-import (OnUnitActiveSec=2min, timeout 300 s)
is almost always running and relays waited for every running heavy-job member. Members now carry a tier; a tier with
relay_hold false is never waited for. Covered here:
(a) the signed policy loads, every member has a valid tier, the seven operator-named members are "frequent"
    (relay hold only inside a maintenance window, no heavy slot), personal-notes-import is never waited for, and the
    loader refuses unknown tiers and bad hold rules;
(b) `validate`: a member whose timer repeats within the frequent bar but is not frequent fails (temp policy + temp
    timer dir); a slower frequent member does not; drop-in resets are honoured;
(c) `relay-hold` (stub systemctl on PATH): outside a maintenance window frequent members are never listed; inside one
    they are (by their own window mode), except personal-notes-import; standard running or dispatchable queued
    members are always listed, soft-tier-held queue entries are not;
(d) scripts/lib/relay-gate.sh: returns at once when only a frequent member runs, holds while a standard one runs
    (and while a frequent one runs inside its maintenance window);
(The admission side, frequent jobs beside the two heavy slots, is in test_heavy_job_policy.py.)
    guarded-land.sh uses it as gate() only when the relay did not define one;
(e) the status snapshot carries each heavy job's tier.
Everything runs in tmp_path with stubs; no live unit, state file or repo is touched.
"""
from __future__ import annotations

import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[2]
POLICY = REPO / "scripts/heavy-job-policy.py"
FREQ = "corporatetraveldc-personal-notes-import.service"
STD = "corporatetraveldc-entity-tracking-digest.service"    # standard, not a maintenance member
RSS = "corporatetraveldc-second-brain-rss.service"            # frequent (2 h): held only inside its window
FREQUENT = {FREQ, RSS, "corporatetraveldc-research-board-mirror.service",
            "corporatetraveldc-semantic-compile-daily.service", "corporatetraveldc-knowledge-graph-compile.service",
            "corporatetraveldc-second-brain-index-scan.service", "corporatetraveldc-second-brain-weekly.service"}


def load(name="heavy_tiers_fixture", path=POLICY):
    spec = importlib.util.spec_from_file_location(name, path)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


SYSTEMCTL = r"""#!/usr/bin/env bash
[[ "${1:-}" == --user ]] && shift
[[ "${1:-}" == is-active ]] || exit 1
shift
if [[ -n "${STUB_COUNTER:-}" ]]; then
  c=$(cat "$STUB_COUNTER" 2>/dev/null || echo 0); echo $((c + 1)) > "$STUB_COUNTER"
  (( c >= ${STUB_HOLD_CALLS:-0} )) && STUB_ACTIVE=""
fi
rc=0
for u; do
  if [[ " ${STUB_ACTIVE:-} " == *" $u "* ]]; then echo active; else echo inactive; rc=3; fi
done
exit $rc
"""


@pytest.fixture
def stub_path(tmp_path, monkeypatch):
    shims = tmp_path / "shims"
    shims.mkdir()
    (shims / "systemctl").write_text(SYSTEMCTL)
    (shims / "systemctl").chmod(0o755)
    monkeypatch.setenv("PATH", f"{shims}:{os.environ['PATH']}")
    return shims


# ------------------------------------------------------------------ (a) the signed policy
def test_policy_loads_and_every_member_has_a_valid_tier():
    m = load()
    p = m.policy()
    assert set(p["tiers"]) == {"frequent", "standard"}
    freq, std = p["tiers"]["frequent"], p["tiers"]["standard"]
    assert freq["relay_hold"] == "maintenance_window" and freq["counts_toward_parallel"] is False
    assert freq["max_interval_s"] == 600
    assert std["relay_hold"] is True and std["counts_toward_parallel"] is True
    for unit, entry in p["members"].items():
        assert entry.get("tier", "standard") in p["tiers"], unit
    assert {u for u in p["members"] if m.tier_of(p, u) == "frequent"} == FREQUENT
    assert m.hold_rule(p, FREQ) is False                       # the 2-min poller: never, even inside a window
    assert all(m.hold_rule(p, u) == "maintenance_window" for u in FREQUENT - {FREQ})
    assert all(m.hold_rule(p, u) is True and m.counts(p, u) for u in p["members"] if u not in FREQUENT)


def _policy_copy(m, tmp_path, monkeypatch, edit):
    data = json.loads(m.CONFIG.read_text())
    edit(data)
    path = tmp_path / "heavy-job-policy.json"
    path.write_text(json.dumps(data))
    monkeypatch.setattr(m, "CONFIG", path)
    return path


@pytest.mark.parametrize("edit", [
    lambda d: d["members"][STD].__setitem__("tier", "bulk"),
    lambda d: d["tiers"]["standard"].__setitem__("counts_toward_parallel", False),
    lambda d: d["tiers"]["standard"].__setitem__("relay_hold", False),
    lambda d: d["tiers"]["frequent"].__setitem__("relay_hold", "no"),
    lambda d: d["tiers"]["frequent"].__setitem__("counts_toward_parallel", 0),
    lambda d: d["members"][STD].__setitem__("relay_hold", "sometimes"),
    lambda d: d["tiers"]["frequent"].pop("max_interval_s"),
    lambda d: d.pop("tiers"),
    lambda d: d["tiers"]["standard"].__setitem__("weight", 3),
])
def test_loader_refuses_bad_tiers(tmp_path, monkeypatch, edit):
    m = load()
    _policy_copy(m, tmp_path, monkeypatch, edit)
    with pytest.raises(RuntimeError):
        m.policy()


def test_absent_member_tier_defaults_to_standard(tmp_path, monkeypatch):
    m = load()
    _policy_copy(m, tmp_path, monkeypatch, lambda d: d["members"][STD].pop("tier"))
    assert m.tier_of(m.policy(), STD) == "standard"


# ------------------------------------------------------------------ (b) validate
def test_timespans():
    m = load()
    assert m.timespan_s("2min") == 120 and m.timespan_s("15min") == 900 and m.timespan_s("300") == 300
    assert m.timespan_s("1h 30min") == 5400 and m.timespan_s("5m") == 300
    assert m.timespan_s("soon") is None and m.timespan_s("2 fortnights") is None


def _timer(d: Path, unit: str, body: str) -> Path:
    path = d / (unit.removesuffix(".service") + ".timer")
    path.write_text(f"[Unit]\nDescription=fixture\n\n[Timer]\n{body}\n\n[Install]\nWantedBy=timers.target\n")
    return path


def test_repo_policy_agrees_with_its_timers():
    m = load()
    assert m.tier_findings(m.policy()) == []


def test_fast_timer_that_is_not_frequent_fails_validation(tmp_path, monkeypatch, capsys):
    m = load()
    timers = tmp_path / "timers"
    timers.mkdir()
    _timer(timers, STD, "OnBootSec=1min\nOnUnitActiveSec=5min")
    _timer(timers, FREQ, "OnBootSec=2min\nOnUnitActiveSec=2min")
    p = m.policy()
    found = m.tier_findings(p, timers)
    assert len(found) == 1 and found[0].startswith(STD) and "tier it frequent" in found[0]
    # the CLI subcommand on the same temp tree: exit 1, the finding in its JSON
    monkeypatch.setattr(sys, "argv", ["heavy-job-policy.py", "validate", "--timer-dir", str(timers)])
    assert m.main() == 1
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is False and out["findings"] == found
    # tiering it frequent clears it
    _policy_copy(m, tmp_path, monkeypatch, lambda d: d["members"][STD].__setitem__("tier", "frequent"))
    assert m.tier_findings(m.policy(), timers) == []


def test_frequent_tier_may_hold_slower_members(tmp_path):
    m = load()
    timers = tmp_path / "timers"
    timers.mkdir()
    p = m.policy()
    assert m.tier_findings(p, timers) == []                     # no timers at all: nothing is fast
    _timer(timers, FREQ, "OnUnitActiveSec=15min")
    _timer(timers, RSS, "OnCalendar=*-*-* 0/2:10:00")
    assert m.tier_findings(p, timers) == []


def test_dropin_reset_is_honoured(tmp_path):
    m = load()
    path = _timer(tmp_path, FREQ, "OnUnitActiveSec=2min")
    dropin = Path(str(path) + ".d")
    dropin.mkdir()
    (dropin / "10-slow.conf").write_text("[Timer]\nOnUnitActiveSec=\nOnUnitActiveSec=1h\n")
    assert m.timer_interval_s(path) == 3600
    assert m.timer_interval_s(tmp_path / "missing.timer") is None


# ------------------------------------------------------------------ (c) relay-hold
@pytest.fixture
def operator(monkeypatch, tmp_path, stub_path):
    m = load()
    monkeypatch.setattr(m, "STATE", tmp_path / "pool-state")
    monkeypatch.setattr(m, "GUARD_STATE", tmp_path / "guard-state.json")
    monkeypatch.setattr(m, "verify", lambda: None)
    window = {"open": False, "calls": []}
    def maintenance_open(mode="fixed"):
        window["calls"].append(mode)
        return window["open"]
    monkeypatch.setattr(m, "maintenance_open", maintenance_open)
    m.window = window
    monkeypatch.setattr(m.os, "getuid", lambda: 1000)
    monkeypatch.setattr(m.pwd, "getpwuid", lambda uid: SimpleNamespace(pw_name="corporatetraveldc"))
    monkeypatch.setattr(sys, "argv", ["heavy-job-policy.py", "relay-hold"])
    return m


def _hold(m, capsys, monkeypatch, active):
    monkeypatch.setenv("STUB_ACTIVE", " ".join(active))
    assert m.main() == 0
    return capsys.readouterr().out.split()


def test_relay_hold_outside_a_window_never_lists_a_frequent_member(operator, capsys, monkeypatch):
    m = operator
    assert _hold(m, capsys, monkeypatch, [FREQ, RSS]) == []
    assert _hold(m, capsys, monkeypatch, [FREQ, RSS, STD]) == [STD]
    every = sorted(m.policy()["members"])
    assert _hold(m, capsys, monkeypatch, every) == [u for u in every if u not in FREQUENT]


def test_relay_hold_inside_a_window_lists_frequent_members_but_never_the_poller(operator, capsys, monkeypatch):
    m = operator
    m.window["open"] = True
    every = sorted(m.policy()["members"])
    assert _hold(m, capsys, monkeypatch, every) == [u for u in every if u != FREQ]
    assert set(m.window["calls"]) == {"fixed"}                 # the frequent members are fixed/none mode
    m.window["calls"].clear()
    p = m.policy()
    p["members"][RSS]["maintenance_mode"] = "rolling"
    m.window["open"] = False
    monkeypatch.setenv("STUB_ACTIVE", RSS)
    assert m.relay_hold(p) == [] and set(m.window["calls"]) == {"fixed", "rolling"}


def test_relay_hold_lists_dispatchable_queued_members_only(operator, capsys, monkeypatch):
    m = operator
    p = m.policy()
    closed = next(u for u, e in p["members"].items() if e["maintenance"])
    m.STATE.mkdir()
    (m.STATE / "state.json").write_text(json.dumps({"queue": {
        STD: {"ticket": 1}, FREQ: {"ticket": 2}, closed: {"ticket": 3}, RSS: {"ticket": 4}}, "leases": {}}))
    assert _hold(m, capsys, monkeypatch, []) == [STD]          # frequent and window-closed entries are not waited for
    import time
    m.GUARD_STATE.write_text(json.dumps({"soft_hold": True, "written_at": time.time()}))
    assert _hold(m, capsys, monkeypatch, []) == []             # the soft tier holds the queue; nothing will start


def test_relay_hold_stays_operator_only(monkeypatch):
    m = load()
    monkeypatch.setattr(m.os, "getuid", lambda: 1003)
    monkeypatch.setattr(m.pwd, "getpwuid", lambda uid: SimpleNamespace(pw_name="ctdc-agent-openai-codex"))
    monkeypatch.setattr(sys, "argv", ["heavy-job-policy.py", "relay-hold"])
    monkeypatch.setattr(m, "verify", lambda: pytest.fail("agent reached the live check"))
    assert m.main() == 77


# ------------------------------------------------------------------ (d) the gate
WRAPPER = """import importlib.util, os, sys
from pathlib import Path
from types import SimpleNamespace
spec = importlib.util.spec_from_file_location("heavy_tiers_gate", {policy!r})
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
m.pwd = SimpleNamespace(getpwuid=lambda uid: SimpleNamespace(pw_name="corporatetraveldc"))
m.os.getuid = lambda: 1000
m.verify = lambda: None
m.maintenance_open = lambda mode="fixed": os.environ.get("STUB_WINDOW") == "open"
m.STATE = Path({state!r}); m.GUARD_STATE = Path({guard!r})
sys.argv = ["heavy-job-policy.py", "relay-hold"]
sys.exit(m.main())
"""


@pytest.fixture
def gate_root(tmp_path, stub_path):
    root = tmp_path / "root"
    (root / "scripts/lib").mkdir(parents=True)
    shutil.copy(REPO / "scripts/lib/relay-gate.sh", root / "scripts/lib/relay-gate.sh")
    (root / "scripts/heavy-job-policy.py").write_text(WRAPPER.format(
        policy=str(POLICY), state=str(tmp_path / "pool-state"), guard=str(tmp_path / "guard-state.json")))
    (tmp_path / "thermal.json").write_text(json.dumps({"tier": 0}))
    return root


def _gate(root: Path, tmp_path: Path, **env) -> subprocess.CompletedProcess:
    script = f'source "{root}/scripts/lib/relay-gate.sh"\nrelay_gate fixture-relay\necho GATE-OPEN\n'
    e = {**os.environ, "RELAY_GATE_POLL_S": "1", "RELAY_GATE_GUARD_STATE": str(tmp_path / "thermal.json"), **env}
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=e, timeout=120)


def test_gate_returns_at_once_when_only_a_frequent_member_runs(gate_root, tmp_path):
    out = _gate(gate_root, tmp_path, STUB_ACTIVE=FREQ)
    assert out.returncode == 0, out.stderr
    assert "GATE-OPEN" in out.stdout and "holding" not in out.stdout


def test_gate_holds_while_a_standard_member_runs(gate_root, tmp_path):
    counter = tmp_path / "calls"
    out = _gate(gate_root, tmp_path, STUB_ACTIVE=f"{FREQ} {STD}", STUB_COUNTER=str(counter), STUB_HOLD_CALLS="2")
    assert out.returncode == 0, out.stderr
    assert "holding before fixture-relay: entity-tracking-digest running or due" in out.stdout
    assert "personal-notes-import" not in out.stdout
    assert int(counter.read_text()) >= 3 and out.stdout.rstrip().endswith("GATE-OPEN")


def test_gate_holds_for_a_frequent_member_only_inside_its_window(gate_root, tmp_path):
    out = _gate(gate_root, tmp_path, STUB_ACTIVE=f"{FREQ} {RSS}")
    assert "GATE-OPEN" in out.stdout and "holding" not in out.stdout
    counter = tmp_path / "calls"
    out = _gate(gate_root, tmp_path, STUB_ACTIVE=f"{FREQ} {RSS}", STUB_WINDOW="open",
                STUB_COUNTER=str(counter), STUB_HOLD_CALLS="1")
    assert "holding before fixture-relay: second-brain-rss running or due" in out.stdout
    assert "personal-notes-import" not in out.stdout and out.stdout.rstrip().endswith("GATE-OPEN")


def test_gate_holds_on_the_load_guard_tier(gate_root, tmp_path):
    (tmp_path / "thermal.json").write_text(json.dumps({"tier": 2}))
    out = subprocess.run(["timeout", "5", "bash", "-c",
                          f'source "{gate_root}/scripts/lib/relay-gate.sh"; relay_gate fixture-relay; echo GATE-OPEN'],
                         capture_output=True, text=True, timeout=60,
                         env={**os.environ, "RELAY_GATE_POLL_S": "1",
                              "RELAY_GATE_GUARD_STATE": str(tmp_path / "thermal.json")})
    assert "the load guard is at tier 2" in out.stdout and "GATE-OPEN" not in out.stdout


def test_guarded_land_uses_relay_gate_only_without_a_relay_gate():
    lib = REPO / "scripts/lib/guarded-land.sh"
    plain = subprocess.run(["bash", "-c", f'source "{lib}"; declare -f gate'], capture_output=True, text=True, timeout=30)
    assert "relay_gate" in plain.stdout
    own = subprocess.run(["bash", "-c", f'gate() {{ echo mine; }}; source "{lib}"; gate x'],
                         capture_output=True, text=True, timeout=30)
    assert own.stdout.strip() == "mine"


# ------------------------------------------------------------------ (e) status snapshot
def test_status_snapshot_carries_each_heavy_jobs_tier(monkeypatch):
    spec = importlib.util.spec_from_file_location("snapshot_tiers", REPO / "scripts/agent-status-snapshot.py")
    s = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(s)
    tiers = s.heavy_tiers()
    assert tiers[FREQ] == "frequent" and tiers[RSS] == "frequent" and tiers[STD] == "standard"
    raw = json.dumps({"leases": {FREQ: {"budget": 0, "reserve": 1024**3, "fault": False}},
                      "queue": {STD: {}}})
    monkeypatch.setattr(s, "heavy_tiers", lambda: tiers)
    monkeypatch.setattr("builtins.open", lambda *a, **kw: io.StringIO(raw))
    out = s.heavy_jobs()
    assert out["active"][0]["tier"] == "frequent"
    assert out["queued"] == [STD] and out["queued_tiers"] == {STD: "standard"}
