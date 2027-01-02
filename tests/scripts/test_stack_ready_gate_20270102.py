"""
tests/scripts/test_stack_ready_gate_20270102.py -- scripts/stack-ready.py, the quadlet gate drop-in and the quadlet
check in scripts/check-timer-requires.sh (operator 2027-01-02: "all the databases have to be loaded before any
quadlet ever starts moving, and the bootstrap trigger safeties have to be green before something launches (unless a
human in the loop has already set a diagnostic run for this). Those things are going to blow up loudly.").

Runs against a scratch root (STACK_READY_TEST_ROOT) with stand-in podman, systemctl and alert commands. Never
touches podman, systemd, /run or /var/lib.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent.parent
SR = REPO / "scripts" / "stack-ready.py"
DROPIN = REPO / ".config/containers/systemd/container.d/10-stack-ready.conf"
CHECK = REPO / "scripts" / "check-timer-requires.sh"
BOOT = "00000000-0000-0000-0000-000000000001"

FAKE_PODMAN = r"""#!/bin/bash
# fake podman: state per container in $FAKE_DB/<name>.{status,health,ready}
d="$FAKE_DB"
case "$1 $2" in
  "container inspect")
    fmt="$4"; n="$5"
    if [[ "$fmt" == *Health* ]]; then cat "$d/$n.health" 2>/dev/null; else cat "$d/$n.status" 2>/dev/null || exit 125; fi ;;
  "healthcheck run") [[ "$(cat "$d/$3.health" 2>/dev/null)" == healthy ]] ;;
  exec*) n="$2"; exit "$(cat "$d/$n.ready" 2>/dev/null || echo 1)" ;;
esac
"""
FAKE_SYSTEMCTL = r"""#!/bin/bash
echo "${FAKE_OFFICE:-disabled}"
"""
FAKE_NOTIFY = r"""#!/bin/bash
echo "$1|$2" >> "$FAKE_NOTIFIED"
"""


@pytest.fixture
def box(tmp_path):
    root = tmp_path / "root"
    for d in ("run/ctdc-boot-guard", "var/lib/ctdc-lockdown", "proc/sys/kernel/random", "run/user/1"):
        (root / d).mkdir(parents=True)
    (root / "proc/sys/kernel/random/boot_id").write_text(BOOT + "\n")
    (root / "run/ctdc-boot-guard/verified").write_text("cleared\n")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name, body in (("podman", FAKE_PODMAN), ("systemctl", FAKE_SYSTEMCTL), ("notify", FAKE_NOTIFY)):
        (bindir / name).write_text(body)
        (bindir / name).chmod(0o755)
    db = tmp_path / "db"
    db.mkdir()
    notified = tmp_path / "notified"
    notified.touch()

    def set_db(name, status="running", health="healthy", ready=0):
        (db / f"{name}.status").write_text(status + "\n")
        (db / f"{name}.health").write_text(health + "\n")
        (db / f"{name}.ready").write_text(f"{ready}\n")

    for n in ("corporatetraveldc-pgsql", "nextcloud-db", "corporatetraveldc-pgsql-office"):
        set_db(n)

    def run(*args, office="disabled", env=None):
        e = {k: v for k, v in os.environ.items() if not k.startswith("STACK_READY")}
        e.update({"STACK_READY_TEST_ROOT": str(root), "XDG_RUNTIME_DIR": "/run/user/1",
                  "STACK_READY_PODMAN": str(bindir / "podman"), "STACK_READY_SYSTEMCTL": str(bindir / "systemctl"),
                  "STACK_READY_NOTIFY": str(bindir / "notify"), "FAKE_DB": str(db), "FAKE_OFFICE": office,
                  "FAKE_NOTIFIED": str(notified), "STACK_READY_GATE_WAIT_S": "0", "STACK_READY_HOLD_WAIT_S": "0",
                  "STACK_READY_DB_WAIT_S": "0", "STACK_READY_SAMPLE_S": "0"})
        e.update(env or {})
        return subprocess.run(["python3", "-I", str(SR), *args], env=e, capture_output=True, text=True, timeout=60)

    run.root = root
    run.set_db = set_db
    run.notified = lambda: [l for l in notified.read_text().splitlines() if l]
    run.state = root / "run/user/1/ctdc-stack-ready"
    return run


def test_a_quadlet_is_refused_loudly_before_the_mark(box):
    r = box("gate", "corporatetraveldc-faa-cifp-parse")
    assert r.returncode == 1
    assert "REFUSED start of corporatetraveldc-faa-cifp-parse" in r.stderr
    assert "stack-ready.py diag corporatetraveldc-faa-cifp-parse" in r.stderr
    n = box.notified()
    assert len(n) == 1 and n[0].startswith("corporatetraveldc-faa-cifp-parse|Start of ")
    # one alert per boot and reason: a second refused unit is named in the journal only
    assert box("gate", "corporatetraveldc-board-sweep").returncode == 1
    assert len(box.notified()) == 1


def test_mark_then_gate_passes(box):
    r = box("mark")
    assert r.returncode == 0, r.stderr
    m = json.loads((box.state / "ready.json").read_text())
    assert m["boot_id"] == BOOT and m["databases"] == ["corporatetraveldc-pgsql", "nextcloud-db"]
    r = box("gate", "corporatetraveldc-faa-cifp-parse")
    assert r.returncode == 0, r.stderr
    assert box.notified() == []


def test_a_mark_from_another_boot_does_not_count(box):
    assert box("mark").returncode == 0
    (box.root / "proc/sys/kernel/random/boot_id").write_text("00000000-0000-0000-0000-000000000002\n")
    assert box("gate", "corporatetraveldc-web").returncode == 1


@pytest.mark.parametrize("marker", ["var/lib/ctdc-lockdown/uncommanded-reboot-hold", "var/lib/ctdc-lockdown/lockdown-active"])
def test_mark_refuses_while_a_safety_is_red(box, marker):
    (box.root / marker).write_text("x\n")
    r = box("mark")
    assert r.returncode == 1 and "NOT READY" in r.stderr
    assert not (box.state / "ready.json").exists()
    assert len(box.notified()) == 1


def test_mark_refuses_without_the_boot_guard_verification(box):
    (box.root / "run/ctdc-boot-guard/verified").unlink()
    assert box("mark").returncode == 1
    assert box("wait-safeties").returncode == 1


def test_an_uncommanded_hold_refuses_even_with_a_mark(box):
    assert box("mark").returncode == 0
    (box.root / "var/lib/ctdc-lockdown/uncommanded-reboot-hold").write_text("x\n")
    r = box("gate", "corporatetraveldc-poller")
    assert r.returncode == 1 and "uncommanded-reboot hold" in r.stderr


def test_a_lockdown_later_in_the_session_keeps_lockdown_sh_behaviour(box):
    assert box("mark").returncode == 0
    (box.root / "var/lib/ctdc-lockdown/lockdown-active").write_text("x\n")
    assert box("gate", "corporatetraveldc-poller").returncode == 0


def test_database_units_wait_for_the_safeties_only(box):
    assert box("gate", "corporatetraveldc-pgsql").returncode == 0          # no mark needed
    assert box("gate", "corporatetraveldc-pgsql-office").returncode == 0
    (box.root / "var/lib/ctdc-lockdown/uncommanded-reboot-hold").write_text("x\n")
    assert box("gate", "nextcloud-db").returncode == 1


@pytest.mark.parametrize("name,kw,why", [
    ("corporatetraveldc-pgsql", {"status": "exited"}, "is not running"),
    ("corporatetraveldc-pgsql", {"health": "unhealthy"}, "health is 'unhealthy'"),
    ("nextcloud-db", {"ready": 1}, "does not accept connections"),
])
def test_a_database_that_went_away_after_the_mark_refuses_starts(box, name, kw, why):
    assert box("mark").returncode == 0
    box.set_db(name, **kw)
    r = box("gate", "corporatetraveldc-runner")
    assert r.returncode == 1 and why in r.stderr


def test_mark_waits_for_every_database_health_check(box):
    box.set_db("corporatetraveldc-pgsql", health="starting")
    assert box("mark").returncode == 1


def test_diagnostic_pass_is_one_unit_and_expires(box):
    r = box("diag", "corporatetraveldc-faa-cifp-parse", "--minutes", "30")
    assert r.returncode == 0 and "DIAGNOSTIC PASS" in r.stdout
    r = box("gate", "corporatetraveldc-faa-cifp-parse")
    assert r.returncode == 0 and "checks skipped" in r.stdout
    assert box("gate", "corporatetraveldc-faa-cifp-pull").returncode == 1       # another unit: no pass
    p = box.state / "diag/corporatetraveldc-faa-cifp-parse.json"
    d = json.loads(p.read_text())
    d["expires"] = time.time() - 1
    p.write_text(json.dumps(d))
    assert box("gate", "corporatetraveldc-faa-cifp-parse").returncode == 1
    assert box("diag", "--clear", "corporatetraveldc-faa-cifp-parse").returncode == 0
    assert not p.exists()


@pytest.mark.parametrize("minutes", ["0", "1441"])
def test_diagnostic_pass_length_is_bounded(box, minutes):
    assert box("diag", "corporatetraveldc-web", "--minutes", minutes).returncode == 2


def test_diagnostic_pass_refuses_a_path_as_a_unit(box):
    assert box("diag", "../../etc/x").returncode != 0


def test_office_joins_the_lists_only_when_enabled(box):
    assert box("members", "--dbs").stdout.split() == ["corporatetraveldc-pgsql", "nextcloud-db"]
    assert box("members", "--late").stdout.split() == []
    on = box("members", "--dbs", office="enabled").stdout.split()
    assert on == ["corporatetraveldc-pgsql", "nextcloud-db", "corporatetraveldc-pgsql-office"]
    late = box("members", "--late", office="enabled").stdout.split()
    assert late == ["corporatetraveldc-freshrss", "corporatetraveldc-whisper"]
    # enabled office: the mark needs the office database too
    box.set_db("corporatetraveldc-pgsql-office", health="unhealthy")
    assert box("mark", office="enabled").returncode == 1
    assert box("mark").returncode == 0


def _conditions(unit):
    f = REPO / f".config/containers/systemd/emcomm-radio/{unit}.container"
    return [l.split("=", 1)[1].strip() for l in f.read_text().splitlines() if l.startswith("ConditionPathExists=")]


def test_a_radio_unit_joins_only_when_its_hardware_and_secrets_exist(box):
    assert box("members", "--late").stdout.split() == []
    for c in _conditions("corporatetraveldc-pat"):
        p = box.root / c.lstrip("/")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("")
    assert box("members", "--late").stdout.split() == ["corporatetraveldc-pat"]
    # one of two conditions is not enough
    c = _conditions("corporatetraveldc-aprs-igate")
    assert len(c) >= 2
    p = box.root / c[0].lstrip("/")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("")
    assert "corporatetraveldc-aprs-igate" not in box("members", "--late").stdout.split()


def test_the_blog_stack_joins_only_when_its_quadlets_are_installed(box):
    # 2027-01-02: es-postgres, es-artalk and es-newsletter (executivestandard-website) carried WantedBy=default.target
    # and started inside the 2027-01-01 reboot hold. Without [Install], the bring-up must start them, in order.
    home = {"HOME": "/home/t"}
    assert box("members", "--dbs", env=home).stdout.split() == ["corporatetraveldc-pgsql", "nextcloud-db"]
    assert box("members", "--late", env=home).stdout.split() == []
    q = box.root / "home/t/.config/containers/systemd"
    q.mkdir(parents=True)
    for u in ("es-postgres", "es-artalk", "es-newsletter"):
        (q / f"{u}.container").write_text("[Container]\n")
    box.set_db("es-postgres")
    assert box("members", "--dbs", env=home).stdout.split() == ["corporatetraveldc-pgsql", "nextcloud-db", "es-postgres"]
    assert box("members", "--late", env=home).stdout.split() == ["es-artalk", "es-newsletter"]
    # the blog database waits for the safeties only; the mark needs it healthy; its apps need the mark
    assert box("gate", "es-postgres", env=home).returncode == 0
    assert box("gate", "es-artalk", env=home).returncode == 1
    box.set_db("es-postgres", health="unhealthy")
    assert box("mark", env=home).returncode == 1
    box.set_db("es-postgres")
    assert box("mark", env=home).returncode == 0
    assert box("gate", "es-artalk", env=home).returncode == 0


def test_status_changes_nothing(box):
    r = box("status")
    assert r.returncode == 0
    assert "safeties: green" in r.stdout and "mark for this boot: ABSENT" in r.stdout
    assert not (box.state / "ready.json").exists()
    assert box("status", "--no-manifest").returncode == 0
    assert box("status", "--bogus").returncode == 2


# ------------------------------------------------------------------------------------------- tracked tree --
def test_the_drop_in_gates_every_quadlet():
    lines = [l for l in DROPIN.read_text().splitlines() if l and not l.startswith("#")]
    assert lines == ["[Service]", "ExecStartPre=/usr/bin/python3 -I "
                     "/opt/corporatetraveldc/private/ctdi-dispatch-internal/scripts/stack-ready.py gate %N"]
    assert os.access(SR, os.X_OK)


def test_no_tracked_quadlet_starts_itself():
    hits = []
    for p in (REPO / ".config/containers/systemd").rglob("*.container"):
        if "retired" in str(p.relative_to(REPO)):
            continue
        for line in p.read_text().splitlines():
            if line.strip().startswith(("WantedBy=", "RequiredBy=", "UpheldBy=")):
                hits.append(p.name)
    assert hits == []


@pytest.mark.skipif(not Path("/usr/libexec/podman/quadlet").exists(), reason="no quadlet generator here")
def test_the_generator_puts_the_gate_in_every_container_service(tmp_path):
    q = tmp_path / "q"
    shutil.copytree(REPO / ".config/containers/systemd", q, ignore=shutil.ignore_patterns("retired*"))
    r = subprocess.run(["/usr/libexec/podman/quadlet", "-dryrun", "-user"], capture_output=True, text=True,
                       env={**os.environ, "QUADLET_UNIT_DIRS": str(q)}, timeout=120)
    units, cur = {}, None
    for line in r.stdout.splitlines():
        if line.startswith("---") and line.endswith("---"):
            cur = line.strip("-")
            units[cur] = []
        elif cur:
            units[cur].append(line)
    containers = {p.stem for p in q.rglob("*.container")}
    assert containers
    for name in containers:
        body = units.get(f"{name}.service")
        assert body is not None, name
        assert any("stack-ready.py gate %N" in l for l in body if l.startswith("ExecStartPre=")), name
        assert not any(l.startswith("WantedBy=") for l in body), name


def test_the_check_fails_on_a_live_quadlet_that_starts_itself(tmp_path):
    live = tmp_path / "home/.config/containers/systemd/sub"
    live.mkdir(parents=True)
    (live / "corporatetraveldc-example.container").write_text("[Container]\nImage=x\n[Install]\nWantedBy=default.target\n")
    r = subprocess.run(["bash", str(CHECK)], capture_output=True, text=True, timeout=120,
                       env={**os.environ, "HOME": str(tmp_path / "home")})
    assert r.returncode == 1
    assert "quadlet starts itself outside the bring-up" in r.stdout
    (live / "corporatetraveldc-example.container").write_text("[Container]\nImage=x\n")
    r = subprocess.run(["bash", str(CHECK)], capture_output=True, text=True, timeout=120,
                       env={**os.environ, "HOME": str(tmp_path / "home")})
    assert r.returncode == 0, r.stdout
