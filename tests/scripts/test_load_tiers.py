"""Tiered load shedding with alerts (operator 2026-12-07): a soft tier below LOCKDOWN that only queues new heavy
jobs, LOCKDOWN pushed at priority 4, a once-per-episode priority-5 degraded alert at load 48, a daily baseline
history and the weekly review that reads it."""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
NOW = 1796600000.0          # 2026-12-06 23:33Z


def _load(rel, name):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


@pytest.fixture
def guard(monkeypatch, tmp_path):
    m = _load("scripts/thermal-ingest-guard.py", "tig_tiers")
    box = {"state": {"tier": 0}, "pushes": [], "shed": False, "clock": [NOW]}
    monkeypatch.setattr(m, "_cfg", lambda: {"THERMAL_GUARD_ENABLED": "true"})
    monkeypatch.setattr(m, "get_fan_rpm", lambda: 3000)
    monkeypatch.setattr(m, "get_temp_c", lambda: 60.0)
    monkeypatch.setattr(m, "count_recent_load_fallbacks", lambda w: 0)
    monkeypatch.setattr(m, "_reconcile_stale_tier", lambda tier, a, b: tier)
    monkeypatch.setattr(m, "load_state", lambda: dict(box["state"]))
    monkeypatch.setattr(m, "save_state", lambda s: box.__setitem__("state", dict(s)))
    monkeypatch.setattr(m, "ntfy_alert", lambda cfg, msg, title, priority=4: box["pushes"].append((priority, title, msg)))
    monkeypatch.setattr(m, "_lockdown_stop_stack", lambda: box.__setitem__("shed", True))
    monkeypatch.setattr(m, "_lockdown_start_stack", lambda cfg: None)
    monkeypatch.setattr(m, "_lockdown_stack_down_list", lambda: [])
    monkeypatch.setattr(m, "GUARD_EVENTS", str(tmp_path / "events.jsonl"))
    monkeypatch.setattr(m.time, "sleep", lambda s: None)
    monkeypatch.setattr(m.time, "time", lambda: box["clock"][0])
    return m, box


def cycle(m, box, load, advance=120):
    box["clock"][0] += advance
    m.get_load1 = lambda: load
    m.main()


def events(m):
    p = Path(m.GUARD_EVENTS)
    return [json.loads(l)["kind"] for l in p.read_text().splitlines()] if p.exists() else []


def baseline(tmp_path, monkeypatch, m, median):
    f = tmp_path / "lb.json"
    f.write_text(json.dumps({"median_24h": median, "count": 288, "updated_at": time.time() - 60}))
    monkeypatch.setenv("LOAD_BASELINE_STATE", str(f))
    monkeypatch.setattr(m, "LOAD_BASELINE_STATE", str(f))


# ------------------------------------------------------------------ soft tier
def test_soft_tier_needs_two_cycles_stops_nothing_and_pushes_4(guard):
    m, box = guard
    cycle(m, box, 33.0)
    assert not box["state"].get("soft_hold") and box["pushes"] == []          # one reading is not enough
    cycle(m, box, 25.0)
    cycle(m, box, 33.0)
    assert not box["state"].get("soft_hold")                                  # not consecutive
    cycle(m, box, 34.0)
    assert box["state"]["soft_hold"] is True and not box["shed"] and box["state"]["tier"] == 0
    prio, title, msg = box["pushes"][-1]
    assert prio == 4 and msg.startswith("Soft load tier: new heavy jobs are queued, nothing stopped. load 34.0, bar 30.0")
    assert events(m) == ["soft-trip"]


def test_soft_tier_clears_after_the_resume_dwell_and_pushes_3(guard):
    m, box = guard
    cycle(m, box, 33.0); cycle(m, box, 33.0)
    assert box["state"]["soft_hold"]
    cycle(m, box, 19.0)                          # resume bar 20 with no baseline (fraction 0.5 x 40)
    cycle(m, box, 19.0, advance=200)
    assert box["state"]["soft_hold"]             # 200 s < 300 s dwell
    cycle(m, box, 26.0)                          # back above: the dwell restarts
    cycle(m, box, 19.0); cycle(m, box, 19.0, advance=200)
    assert box["state"]["soft_hold"]
    cycle(m, box, 19.0, advance=120)
    assert not box["state"].get("soft_hold")
    assert [p[0] for p in box["pushes"]] == [4, 3] and "cleared" in box["pushes"][-1][1]
    assert events(m) == ["soft-trip", "soft-clear"]


def test_soft_bar_follows_the_baseline_and_stays_below_lockdown(guard, tmp_path, monkeypatch):
    m, box = guard
    assert m.soft_bar(30.0, 40.0) == 30.0
    baseline(tmp_path, monkeypatch, m, 23.3)
    assert m.soft_bar(30.0, 40.0) == 33.3
    baseline(tmp_path, monkeypatch, m, 31.0)
    assert m.soft_bar(30.0, 40.0) == 38.0         # capped at 38
    assert m.soft_bar(30.0, 39.0) == 37.0         # never closer than 2 to LOCKDOWN
    baseline(tmp_path, monkeypatch, m, 27.0)
    cycle(m, box, 36.0); cycle(m, box, 36.0)
    assert not box["state"].get("soft_hold")      # 36 < 37
    cycle(m, box, 37.5); cycle(m, box, 37.5)
    assert box["state"]["soft_hold"]
    cycle(m, box, 29.0); cycle(m, box, 29.0, advance=300)
    assert not box["state"].get("soft_hold")      # resume bar 27 + 3 = 30


def test_lockdown_supersedes_soft_and_pushes_4(guard):
    m, box = guard
    cycle(m, box, 33.0); cycle(m, box, 33.0)
    assert box["state"]["soft_hold"]
    cycle(m, box, 41.0); cycle(m, box, 41.0)
    assert box["shed"] and box["state"]["tier"] == 2 and not box["state"].get("soft_hold")
    prio, title, msg = box["pushes"][-1]
    assert prio == 4 and "LOCKDOWN shed" in title and "shedding has started" in msg
    assert events(m)[-1] == "lockdown"


# ------------------------------------------------------------------ degraded
def test_degraded_pushes_5_once_per_episode_and_rearms(guard):
    m, box = guard
    cycle(m, box, 52.0)                                       # immediate LOCKDOWN and degraded on one reading
    assert [p[0] for p in box["pushes"]] == [4, 5]
    prio, title, msg = box["pushes"][-1]
    assert msg.startswith("The system is entering a load-induced degraded state: load 52.0")
    assert "tier 2" in msg and "Shed: itws, notam, ingest-core and the runner" in msg
    cycle(m, box, 50.0); cycle(m, box, 49.0)
    assert [p[0] for p in box["pushes"]].count(5) == 1        # one per episode
    cycle(m, box, 43.0); cycle(m, box, 45.0)                  # 45 >= 44: the clear dwell restarts
    cycle(m, box, 43.0); cycle(m, box, 43.0, advance=200)
    assert box["state"]["degraded_active"]
    cycle(m, box, 43.0, advance=120)
    assert not box["state"]["degraded_active"] and box["state"]["tier"] == 2   # the episode is not the tier
    cycle(m, box, 48.0)
    assert [p[0] for p in box["pushes"]].count(5) == 2        # re-armed
    assert events(m).count("degraded-start") == 2 and "degraded-end" in events(m)


def test_degraded_at_tier_0_names_queued_work(guard):
    m, box = guard
    cycle(m, box, 33.0); cycle(m, box, 33.0)                  # soft hold set
    box["state"]["load_over_since"] = None
    m.degraded_step({}, 48.5, 300.0, now=box["clock"][0])
    msg = box["pushes"][-1][2]
    assert box["pushes"][-1][0] == 5 and "tier 0" in msg and "Shed: nothing yet" in msg
    assert "Queued: new heavy jobs (soft tier)" in msg


def test_degraded_state_survives_a_restore(guard):
    m, box = guard
    box["state"] = {"tier": 2, "shed_at": NOW - 900, "guard_label": "Load Guard", "below_resume_since": NOW - 400,
                    "degraded_active": True, "degraded_at": NOW - 900, "degraded_below_since": None}
    cycle(m, box, 10.0)
    assert box["state"]["tier"] == 0 and box["state"]["degraded_active"] is True


def test_save_state_stamps_written_at(tmp_path, monkeypatch):
    m = _load("scripts/thermal-ingest-guard.py", "tig_written")
    monkeypatch.setattr(m, "STATE_FILE", str(tmp_path / "s.json"))
    m.save_state({"tier": 0, "soft_hold": True})
    st = json.loads((tmp_path / "s.json").read_text())
    assert st["soft_hold"] is True and abs(st["written_at"] - time.time()) < 60


# ------------------------------------------------------------------ daily history
def _sample(tmp_path, now, load="27.0 26 25 1/1 1"):
    la = tmp_path / "loadavg"
    la.write_text(load + "\n")
    env = dict(os.environ, LOAD_BASELINE_STATE=str(tmp_path / "lb.json"), LOAD_BASELINE_LOADAVG=str(la),
               LOAD_BASELINE_NOW=str(now), LOAD_BASELINE_HISTORY=str(tmp_path / "hist.jsonl"))
    r = subprocess.run([sys.executable, str(ROOT / "scripts/load-baseline.py"), "sample"], env=env,
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr


def test_history_appends_the_finished_day_and_keeps_180(tmp_path):
    hist = tmp_path / "hist.jsonl"
    old = [{"day": f"2026-{(i // 28) + 5:02d}-{(i % 28) + 1:02d}", "median": 20.0, "p90": 25.0, "p99": 30.0,
            "max": 35.0, "count": 288} for i in range(185)]
    hist.write_text("".join(json.dumps(r) + "\n" for r in old))
    day0 = 1796515200.0                     # 2026-12-06 00:00Z
    for i, v in enumerate([20.0, 24.0, 30.0, 48.0]):
        _sample(tmp_path, day0 + 3600 + 300 * i, f"{v} 1 1 1/1 1")
    assert hist.read_text().count("\n") == 185          # no day change yet
    _sample(tmp_path, day0 + 86400 + 60)                # first sample of 2026-12-07
    rows = [json.loads(l) for l in hist.read_text().splitlines()]
    assert len(rows) == 180 and rows[-1]["day"] == "2026-12-06"
    assert rows[-1] == {"day": "2026-12-06", "median": 27.0, "p90": 48.0, "p99": 48.0, "max": 48.0, "count": 4}
    assert rows[0]["day"] == old[6]["day"]              # 186 days -> the oldest six dropped
    _sample(tmp_path, day0 + 86400 + 360)               # same day: nothing more
    assert len(hist.read_text().splitlines()) == 180


# ------------------------------------------------------------------ weekly review
@pytest.fixture
def rv():
    return _load("scripts/load-baseline-review.py", "lb_review")


def _days(start_day, n, median, p99=38.0):
    return [{"day": f"2026-11-{start_day + i:02d}", "median": median, "p90": median + 6, "p99": p99,
             "max": p99 + 2, "count": 288} for i in range(n)]


BARS = {"relay": 29.3, "bringup": 27.3, "resume": 26.3, "soft": 33.3}
REVIEW_NOW = 1796046000.0       # 2026-11-30 (Monday) 13:40Z


def test_review_quiet_week_is_priority_3_and_lists_the_bars(rv):
    hist = _days(16, 7, 23.0, p99=30.0) + _days(23, 7, 24.0, p99=31.0)
    prio, text, trig = rv.review(REVIEW_NOW, hist, [], {"updated_at": REVIEW_NOW - 100}, 40.0, BARS)
    assert prio == 3 and trig == []
    assert "Bars now: relay 29.3, bring-up 27.3, guard resume 26.3, soft tier 33.3; LOCKDOWN 40 (absolute)" in text
    assert "This week: median 24.0" in text and "Triggers: none" in text


def test_review_triggers_raise_priority_4(rv):
    week = 7 * 86400
    ev = [{"ts": REVIEW_NOW - 3600, "kind": "lockdown"}, {"ts": REVIEW_NOW - 7200, "kind": "lockdown"},
          {"ts": REVIEW_NOW - week - 3600, "kind": "lockdown"}, {"ts": REVIEW_NOW - 600, "kind": "degraded-start"},
          {"ts": REVIEW_NOW - 900, "kind": "soft-trip"}]
    hist = _days(16, 7, 20.0, p99=30.0) + _days(23, 7, 23.5, p99=36.0)
    prio, text, trig = rv.review(REVIEW_NOW, hist, ev, {"updated_at": REVIEW_NOW - 3 * 3600}, 40.0, BARS)
    joined = "; ".join(trig)
    assert prio == 4
    for want in ("sampler is stale", "median moved 20.0 -> 23.5", "p99 36.0 is within 5", "LOCKDOWNs up: 1 -> 2",
                 "1 degraded episode"):
        assert want in joined
    assert "soft tier 1 (0), LOCKDOWN 2 (1), degraded 1 (0)" in text


def test_review_short_history_triggers(rv):
    prio, text, trig = rv.review(REVIEW_NOW, _days(26, 3, 23.0, p99=30.0), [], {"updated_at": REVIEW_NOW}, 40.0, BARS)
    assert prio == 4 and any("3 finished days" in t for t in trig)
    prio, _, trig = rv.review(REVIEW_NOW, [], [], {}, 40.0, BARS)
    assert prio == 4 and len(trig) == 2


def test_review_reads_history_and_events_safely(rv, tmp_path):
    h = tmp_path / "h.jsonl"
    h.write_text('{"day": "2026-11-29", "median": 23.0}\nnot json\n{"x": 1}\n')
    assert [r["day"] for r in rv.read_history(h)] == ["2026-11-29"]
    e = tmp_path / "e.jsonl"
    e.write_text('{"ts": 1, "kind": "lockdown"}\nbroken\n')
    assert rv.read_events(e) == [{"ts": 1.0, "kind": "lockdown"}] and rv.read_events(tmp_path / "none") == []


# ------------------------------------------------------------------ units
def test_review_units_weekly_monday_1340_utc():
    svc = (ROOT / ".config/systemd/user/corporatetraveldc-load-baseline-review.service").read_text()
    timer = (ROOT / ".config/systemd/user/corporatetraveldc-load-baseline-review.timer").read_text()
    assert "Type=oneshot" in svc and "Nice=10" in svc and "CPUWeight=10" in svc
    assert "ExecStart=/usr/bin/python3 /opt/corporatetraveldc/private/ctdi-dispatch-internal/scripts/load-baseline-review.py" in svc
    assert "OnCalendar=Mon *-*-* 13:40:00 UTC" in timer and "Persistent=true" in timer
    assert "\nRequires=" not in timer and "\nWants=" not in timer
    assert os.access(ROOT / "scripts/load-baseline-review.py", os.X_OK)
