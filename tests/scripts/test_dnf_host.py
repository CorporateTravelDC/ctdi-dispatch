"""Host package maintenance (operator 2026-12-06, docs/DNF_HOST.md): download every 6 h, apply daily unless a relay,
rollout, lockdown or high load holds it, a 6-day watchdog that applies anyway (only a relay or rollout holds it), the
rescue kernel kept to one, a reboot notice that never reboots."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
D = ROOT / "config/dnf-host"
H = D / "ctdc-dnf-host.py"
NOW = 1796600000


def _env(tmp_path, **kw):
    la = tmp_path / "loadavg"
    la.write_text(kw.pop("load", "20.0 20 20 1/1 1") + "\n")
    env = dict(os.environ, DNF_HOST_STATE=str(tmp_path / "st.json"), DNF_HOST_NOW=str(NOW), DNF_HOST_DRYRUN="1",
               DNF_HOST_NTFY_LOG=str(tmp_path / "ntfy.log"), DNF_HOST_LOADAVG=str(la),
               DNF_HOST_GUARD_STATE=str(tmp_path / "guard.json"), DNF_HOST_BASELINE=str(tmp_path / "lb.json"),
               DNF_HOST_PROCS=kw.pop("procs", "bash\npython3 web\n"), DNF_HOST_RPM_GENERIC=kw.pop("generic", ""),
               DNF_HOST_RUNNING=kw.pop("running", "6.18.62-1.rpi5.fc45.aarch64"))
    env.update(kw)
    return env


def _run(tmp_path, *args, **kw):
    return subprocess.run([sys.executable, str(H), *args], env=_env(tmp_path, **kw), capture_output=True, text=True, timeout=60)


def _alerts(tmp_path):
    p = tmp_path / "ntfy.log"
    return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []


def test_hold_goes_when_quiet_and_skips_for_each_reason(tmp_path):
    assert _run(tmp_path, "hold").returncode == 0
    r = _run(tmp_path, "hold", procs="bash /srv/ctdc-ea/warm rsnap rpq\n")
    assert r.returncode == 1 and "relay" in r.stdout
    r = _run(tmp_path, "hold", procs="bash scripts/serialized-rollout.sh\n")
    assert r.returncode == 1
    (tmp_path / "guard.json").write_text(json.dumps({"tier": 2}))
    r = _run(tmp_path, "hold")
    assert r.returncode == 1 and "lockdown" in r.stdout
    (tmp_path / "guard.json").write_text(json.dumps({"tier": 0}))
    assert _run(tmp_path, "hold", load="25.0 1 1 1/1 1").returncode == 1                # no baseline: gate 24
    (tmp_path / "lb.json").write_text(json.dumps({"median_24h": 27.0, "count": 288, "updated_at": NOW - 60}))
    assert _run(tmp_path, "hold", load="30.0 1 1 1/1 1").returncode == 0                # baseline gate 33


def test_apply_records_success_and_check_counts(tmp_path):
    r = _run(tmp_path, "apply")
    assert r.returncode == 0 and "DRYRUN: dnf5 automatic --downloadupdates --installupdates" in r.stdout
    st = json.loads((tmp_path / "st.json").read_text())
    assert st["last_apply_ok"] == NOW
    r = _run(tmp_path, "check")
    assert "--no-installupdates" in r.stdout and "check-upgrade -q --security" in r.stdout


def test_watchdog_forces_apply_after_six_days_except_during_a_relay(tmp_path):
    (tmp_path / "st.json").write_text(json.dumps({"last_apply_ok": NOW - 7 * 86400}))
    r = _run(tmp_path, "maintain", procs="bash /srv/ctdc-ea/warm rload\n")
    assert "--installupdates" not in r.stdout and "apply overdue" in r.stdout
    r = _run(tmp_path, "maintain", load="39.0 1 1 1/1 1")                               # load does not hold it
    assert "--installupdates" in r.stdout
    assert any(a["title"].startswith("Host: no package update in 6 days") and a["priority"] == 4 for a in _alerts(tmp_path))
    (tmp_path / "st.json").write_text(json.dumps({"last_apply_ok": NOW - 2 * 86400}))
    assert "--installupdates" not in _run(tmp_path, "maintain").stdout


def test_rescue_kernel_kept_to_the_newest_never_the_running_one(tmp_path):
    r = _run(tmp_path, "maintain", generic="6.18.57-1.rpi.fc44 6.18.62-1.rpi.fc44 6.18.62-1.rpi.fc45")
    assert "kernel-core-6.18.57-1.rpi.fc44" in r.stdout and "kernel-core-6.18.62-1.rpi.fc44" in r.stdout
    assert "kernel-core-6.18.62-1.rpi.fc45" not in r.stdout
    r = _run(tmp_path, "maintain", generic="6.18.57-1.rpi.fc44 6.18.62-1.rpi.fc45",
             running="6.18.57-1.rpi.fc44.aarch64")
    assert "dnf remove" not in r.stdout                                                 # the running one stays
    r = _run(tmp_path, "maintain", generic="6.18.62-1.rpi.fc45")
    assert "dnf remove" not in r.stdout


def test_units_and_installer():
    a = (D / "apply.sh").read_text()
    assert "(( EUID == 0 ))" in a and "installonly_limit=2" in a and "kernel-rpi.excludepkgs=kernel-rpi4*" in a
    assert "disable --now dnf5-automatic.timer" in a and "/usr/local/libexec/ctdc/ctdc-dnf-host.py" not in a.split("install_all")[0]
    apply_svc = (D / "systemd/ctdc-dnf-apply.service").read_text()
    assert "ExecCondition=/usr/bin/python3 /usr/local/libexec/ctdc/ctdc-dnf-host.py hold" in apply_svc
    for u in ("check", "apply", "maintain"):
        svc = (D / f"systemd/ctdc-dnf-{u}.service").read_text()
        assert "/opt/corporatetraveldc" not in svc                                       # root never runs the checkout
        assert "Persistent=true" in (D / f"systemd/ctdc-dnf-{u}.timer").read_text()
    conf = (D / "automatic.conf").read_text()
    assert "reboot = never" in conf and "apply_updates = yes" in conf
