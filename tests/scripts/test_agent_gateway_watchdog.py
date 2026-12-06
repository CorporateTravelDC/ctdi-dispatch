"""scripts/agent-gateway-watchdog.py (2026-12-04): restart the failed layer of the connector path, never in a
security lockdown or a gateway freeze, never during a load shed, never in a loop."""
import importlib.util
import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("gw", REPO / "scripts/agent-gateway-watchdog.py")
gw = importlib.util.module_from_spec(spec); spec.loader.exec_module(gw)

T0 = 1_796_400_000.0
UP = {"gateway": True, "nginx": True, "tunnel": True, "frozen": False}
CLEAR = {"lockdown": [], "load_tier": 0}


def r(**kw):
    d = dict(UP); d.update(kw); return d


def run(seq, g=CLEAR, state=None, start=T0, step=120):
    st, out = dict(state or {}), []
    for i, rd in enumerate(seq):
        st, layer, msgs = gw.decide(st, rd, g, start + i * step)
        out.append((layer, [m["kind"] for m in msgs]))
    return st, out


def test_all_up_does_nothing():
    assert run([UP, UP])[1] == [(None, []), (None, [])]


def test_gateway_down_3_min_over_2_readings_restarts_web():
    st, out = run([r(gateway=False, nginx=False, tunnel=False)] * 3)
    assert [x[0] for x in out] == [None, None, "gateway"]
    assert out[2][1] == ["restart"]


def test_tunnel_only_down_restarts_cloudflared_not_web():
    _, out = run([r(tunnel=False)] * 3)
    assert out[-1][0] == "tunnel"


def test_nginx_down_is_alert_only_once():
    _, out = run([r(nginx=False, tunnel=False)] * 5)
    assert all(x[0] is None for x in out)
    assert sum(k.count("needs-root") for _, k in out) == 1


def test_a_blip_is_not_restarted():
    assert all(x[0] is None for x in run([r(gateway=False), UP, r(gateway=False), UP])[1])


def test_lockdown_marker_stands_down_once_and_never_restarts():
    g = {"lockdown": ["/run/corporatetraveldc-lockdown-active"], "load_tier": 0}
    st, out = run([r(gateway=False, nginx=False, tunnel=False)] * 6, g=g)
    assert all(x[0] is None for x in out)
    assert sum(k.count("stand-down") for _, k in out) == 1
    st, out2 = run([UP], state=st, start=T0 + 1000)
    assert out2[0][1] == ["resumed"]


def test_frozen_gateway_is_a_security_state_not_a_fault():
    _, out = run([r(gateway=False, nginx=False, tunnel=False, frozen=True)] * 6)
    assert all(x[0] is None for x in out) and out[0][1] == ["stand-down"]


def test_load_shed_defers_the_web_restart():
    _, out = run([r(gateway=False, nginx=False, tunnel=False)] * 5, g={"lockdown": [], "load_tier": 2})
    assert all(x[0] is None for x in out)
    assert sum(k.count("deferred") for _, k in out) == 1


def test_no_second_restart_within_30_minutes_and_hold_reported_once():
    st, _ = run([r(tunnel=False)] * 3)                                   # restart at T0+240
    st, out = run([r(tunnel=False)] * 8, state=st, start=T0 + 360)
    assert all(x[0] is None for x in out)
    assert sum(k.count("held") for _, k in out) == 1


def test_recovery_after_restart_is_reported():
    st, _ = run([r(tunnel=False)] * 3)
    st, out = run([r(tunnel=False), UP], state=st, start=T0 + 360)
    assert out[-1][1] == ["recovered"]


def test_lockdown_markers_match_the_backup_gate():
    gate = (REPO / "scripts/backup/sync_gate.py").read_text()
    for m in gw.LOCKDOWN_MARKERS:
        assert m in gate


def test_timer_has_no_self_requires():
    t = (REPO / ".config/systemd/user/corporatetraveldc-agent-gateway-watchdog.timer").read_text()
    assert not re.search(r"^(Requires|Wants)=", t, re.M) and "OnBootSec=3min" in t


def test_probes_name_themselves():
    assert "ctdc-agent-gateway-watchdog/1" in (REPO / "scripts/agent-gateway-watchdog.py").read_text()
