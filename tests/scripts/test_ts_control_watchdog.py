"""config/tailscale-watchdog (2026-12-04, casebook P63/G46): restart tailscaled only when the box has really lost its
control connection, never on a login problem or an internet outage, and never in a loop."""
from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
D = REPO / "config/tailscale-watchdog"
spec = importlib.util.spec_from_file_location("ts_control_watchdog", D / "ts_control_watchdog.py")
w = importlib.util.module_from_spec(spec); spec.loader.exec_module(w)

T0 = 1_796_400_000.0
ONLINE = {"ok": True, "backend": "Running", "online": True}
OFFLINE = {"ok": True, "backend": "Running", "online": False}
yes = lambda: True                                              # noqa: E731
no = lambda: False                                              # noqa: E731


def run(readings, reachable=yes, state=None, start=T0, step=120):
    """Feed readings 2 min apart; return the final state and every (action, kinds) pair."""
    st, out = dict(state or {}), []
    for i, r in enumerate(readings):
        st, action, msgs = w.decide(st, r, start + i * step, reachable)
        out.append((action, [m["kind"] for m in msgs]))
    return st, out


def test_online_does_nothing():
    _, out = run([ONLINE, ONLINE])
    assert out == [("none", []), ("none", [])]


def test_the_12_04_case_restarts_once_after_3_minutes_over_2_readings():
    st, out = run([OFFLINE, OFFLINE, OFFLINE])                  # 0, 120, 240 s
    assert out[0] == ("none", []) and out[1] == ("none", [])    # under 180 s
    assert out[2] == ("restart", ["restart"])
    assert st["restarts"] == 1 and st["restarted_episode"]


def test_a_short_blip_is_not_restarted():
    _, out = run([OFFLINE, ONLINE, OFFLINE, ONLINE])
    assert all(a == "none" for a, _ in out)


def test_one_reading_alone_is_never_enough_even_if_old():
    st = {"offline_since": T0 - 3600, "readings": 0}
    _, action, _ = w.decide(st, OFFLINE, T0, yes)
    assert action == "none"


def test_internet_down_is_not_our_job():
    st, out = run([OFFLINE] * 5, reachable=no)
    assert all(a == "none" for a, _ in out) and not st.get("restarts")


def test_login_problems_are_never_restarted_and_reported_once():
    r = {"ok": True, "backend": "NeedsLogin", "online": False}
    st, out = run([r, r, r])
    assert [a for a, _ in out] == ["none"] * 3
    assert out[0][1] == ["login"] and out[1][1] == [] and out[2][1] == []
    for b in ("NeedsMachineAuth", "Stopped"):
        assert w.decide({}, {"ok": True, "backend": b, "online": False}, T0, yes)[1] == "none"


def test_status_unavailable_does_nothing():
    _, action, msgs = w.decide({}, {"ok": False, "backend": "", "online": False}, T0, yes)
    assert action == "none" and msgs == []


def test_no_second_restart_inside_30_minutes_and_the_hold_is_reported_once():
    st, out = run([OFFLINE, OFFLINE, OFFLINE])                  # restart at T0+240
    st, out2 = run([OFFLINE] * 6, state=st, start=T0 + 360)     # offline again 6..16 min later
    actions = [a for a, _ in out2]
    assert "restart" not in actions and "hold" in actions
    assert sum(k.count("held") for _, k in out2) == 1


def test_a_restart_is_allowed_again_after_the_gap():
    st, _ = run([OFFLINE, OFFLINE, OFFLINE])
    st, out = run([ONLINE, OFFLINE, OFFLINE, OFFLINE], state=st, start=T0 + 240 + w.RESTART_GAP_S)
    assert out[-1][0] == "restart" and st["restarts"] == 2


def test_back_online_after_a_restart_says_so_once():
    st, _ = run([OFFLINE, OFFLINE, OFFLINE])
    st, out = run([ONLINE, ONLINE], state=st, start=T0 + 360)
    assert out[0][1] == ["recovered"] and out[1][1] == []


def test_messages_carry_no_address_key_or_peer():
    msgs = []
    st, _, m = w.decide({}, {"ok": True, "backend": "NeedsLogin", "online": False}, T0, yes); msgs += m
    st, _ = run([OFFLINE, OFFLINE]); st, _, m = w.decide(st, OFFLINE, T0 + 240, yes); msgs += m
    text = json.dumps(msgs)
    assert not re.search(r"\b\d{1,3}(\.\d{1,3}){3}\b", text)
    assert not re.search(r"\b[0-9a-f]{1,4}(:[0-9a-f]{0,4}){3,}", text)
    assert "nodekey:" not in text and ".ts.net" not in text


def test_units_and_trigger():
    svc = (D / "ctdc-ts-control-watchdog.service").read_text()
    assert "OnFailure=ctdc-ts-control-notify.service" in svc and "/usr/local/libexec/ctdc-ts-watchdog/" in svc
    assert "ProtectSystem=strict" in svc and "ReadWritePaths=/var/lib/ctdc-ts-watchdog" in svc
    tim = (D / "ctdc-ts-control-watchdog.timer").read_text()
    assert "OnBootSec=3min" in tim and "OnUnitActiveSec=2min" in tim
    assert not re.search(r"^(Requires|Wants)=ctdc-ts-control-watchdog\.service", tim, re.M)
    assert "User=corporatetraveldc" in (D / "ctdc-ts-control-notify.service").read_text()
    trig = (D / "97-ctdc-ts-control-check").read_text()
    assert "tailscale*" in trig and "--on-active=60" in trig


def test_root_runs_installed_copies_only():
    a = (D / "apply.sh").read_text()
    assert "install -m 0755 -o root -g root \"$HERE/ts_control_watchdog.py\"" in a
    assert "(( EUID == 0 ))" in a
