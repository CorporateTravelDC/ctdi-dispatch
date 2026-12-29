"""scripts/ladd-intake-watch.sh + scripts/ladd_intake_report.py + the two user units (operator 2026-12-22): a path
watcher on the RAM intake runs scripts/import-ladd.sh and sends counts-only ntfy alerts.

The watcher runs for real against a stand-in checkout (LADD_INTAKE_REPO) whose import, manifest check and load wait
are stubs; alerts go to an outbox folder (LADD_INTAKE_OUTBOX) instead of ntfy. File contents are placeholders: the
stubs never read them, and no identifier appears anywhere in this file."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
WATCH = REPO / "scripts/ladd-intake-watch.sh"
REPORT = REPO / "scripts/ladd_intake_report.py"
UNITS = REPO / ".config/systemd/user"
PATH_UNIT = UNITS / "corporatetraveldc-ladd-intake.path"
SVC_UNIT = UNITS / "corporatetraveldc-ladd-intake.service"

sys.path.insert(0, str(REPO / "scripts"))
import ladd_intake_report as rep  # noqa: E402

FILTER = "LADD_Industry_Filter_20990105.txt"     # synthetic names; FAA-style date far in the future
SOURCE = "LADD_Source_Filter_20990105.txt"
REMOVE = "LADD_remove_20990105.txt"
NAME_RX = re.compile(r"[A-Za-z0-9_-]+\.txt|LADD_[A-Za-z0-9]|Industry_|Source_|remove_")
HASH_RX = re.compile(r"\b[0-9a-f]{12,}\b")

STUB_OK = """\
[import-ladd-filter] removed, then listed again in a later week: 2 (pending 2, confirmed 0, cautionary 0); same-week clashes 0 (fail)
[import-ladd-filter] filter-0.txt: 70010 unique identifiers
[import-ladd-filter] vs loaded table: +12 new; 3 listed but not in this file (kept: only a removal file takes an entry off) -- adds nothing new: no
[import-ladd-filter] STAMP ONLY (tables unchanged): ledger seq 410 0123456789abcdef (2 source file(s) hashed)
[import-ladd-filter] vs loaded table: +12 new; 3 listed but not in this file (kept: only a removal file takes an entry off) -- adds nothing new: no
[import-ladd-filter] remove-1.txt: 4 removal(s), 4 newly recorded
[import-ladd-filter] relisted after a removal: 2 (pending 2, confirmed 0, cautionary 1); removed again after a relist: 0
[import-ladd-filter] removals: 120 recorded, 2 deleted from faa_ladd_aircraft this run
[import-ladd-filter] faa_ladd_aircraft: 70000 -> 70010 entries
[import-ladd-filter] ledger: seq 411 fedcba9876543210 (2 source file(s) hashed)
"""


def _stub_repo(root: Path) -> Path:
    s = root / "repo/scripts"
    s.mkdir(parents=True)
    # the guard greps the import for these three markers, as /srv/ctdc-ea/rl does
    (s / "import-ladd.sh").write_text(textwrap.dedent("""\
        #!/usr/bin/env bash
        # stub: ladd_lookaside.py wait_ctr --same-week
        INTAKE="${LADD_INTAKE:?}"
        echo "call $*" >> "$STUB_CALLS"
        du -cb "$INTAKE"/*.txt | tail -1 | cut -f1 >> "$STUB_SIZES"
        echo "== 1. Encrypt the intake with a per-run key (held in this process only)"
        for f in "$INTAKE"/*.txt; do echo "  ${f##*/}  role=x  (9 bytes ciphertext)"; done
        echo "== 2. Stamp-only comparison, then the import"
        case "${STUB_MODE:-ok}" in
          fail3) echo "[import-ladd-filter] REFUSED: a same-week clash (counts only)" >&2
                 echo "   the 2 file(s) are back in $INTAKE (RAM); nothing was imported."; exit 3 ;;
          fail1) printf '%s' "$STUB_SUMMARY"
                 echo "== 3. Look-aside check by hash"
                 echo "[ladd-lookaside] LOOK-ASIDE CHECK FAILED"
                 echo "LOOK-ASIDE CHECK FAILED -- the run stops"; rm -f "$INTAKE"/*.txt; exit 1 ;;
        esac
        printf '%s' "$STUB_SUMMARY"
        echo "== 3. Look-aside check by hash: before still protected"
        echo "[ladd-lookaside] LOOK-ASIDE CHECK PASSED"
        echo "== 4. Crypto-erase: destroy the key, remove the ciphertext and the container copies"
        rm -f "$INTAKE"/*.txt
        echo "ledger: ladd-source-deleted seq 412 for import seq 411, 2 file(s) by sha256"
        echo "import ledger chain: intact"
        rm -f "${LADD_INTAKE_HOLD:-$HOME/.local/state/ctdc/ladd-intake.hold}"
        echo "import-ladd.sh complete -- delete the phone copies yourself"
        """))
    (s / "verify-manifest.sh").write_text('#!/usr/bin/env bash\nexit "${STUB_VERIFY_RC:-0}"\n')
    (s / "relay-wait-load.sh").write_text('#!/usr/bin/env bash\nexit "${STUB_LOAD_RC:-0}"\n')
    for f in s.iterdir():
        f.chmod(0o755)
    return root / "repo"


@pytest.fixture
def env(tmp_path):
    run = tmp_path / "run"
    run.mkdir(mode=0o700)
    (tmp_path / "home").mkdir()
    (tmp_path / "outbox").mkdir()
    e = dict(os.environ)
    e.update({
        "HOME": str(tmp_path / "home"),
        "XDG_RUNTIME_DIR": str(run),
        "LADD_INTAKE": str(run / "ladd-intake"),
        "LADD_INTAKE_REPO": str(_stub_repo(tmp_path)),
        "LADD_INTAKE_OUTBOX": str(tmp_path / "outbox"),
        "LADD_INTAKE_SETTLE_S": "1",
        "LADD_INTAKE_POLL_S": "0.2",
        "LADD_INTAKE_SETTLE_MAX_S": "30",
        "STUB_CALLS": str(tmp_path / "calls"),
        "STUB_SIZES": str(tmp_path / "sizes"),
        "STUB_SUMMARY": STUB_OK,
    })
    (run / "ladd-intake").mkdir(mode=0o700)
    return e


def _drop(e, *names, data=b"placeholder\n"):
    for n in names:
        (Path(e["LADD_INTAKE"]) / n).write_bytes(data)


def _run(e, *args, **kw):
    return subprocess.run(["bash", str(WATCH), *args], env=e, capture_output=True, text=True, timeout=60, **kw)


def _calls(e) -> int:
    p = Path(e["STUB_CALLS"])
    return len(p.read_text().splitlines()) if p.exists() else 0


def _outbox(e) -> list[dict]:
    return [json.loads(p.read_text()) for p in sorted(Path(e["LADD_INTAKE_OUTBOX"]).glob("*.json"))]


def _hold(e) -> Path:
    return Path(e["HOME"]) / ".local/state/ctdc/ladd-intake.hold"


def _clean(text: str) -> None:
    assert not NAME_RX.search(text), NAME_RX.search(text).group(0)
    assert not HASH_RX.search(text), HASH_RX.search(text).group(0)


# ---- the watcher, end to end ---------------------------------------------------------------------------------------

def test_success_runs_the_import_once_and_alerts_counts_only(env):
    _drop(env, FILTER, REMOVE)
    r = _run(env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert _calls(env) == 1
    msgs = _outbox(env)
    assert [m["kind"] for m in msgs] == ["ok"] and msgs[0]["title"] == "LADD import OK: 70000 -> 70010 (+12 -2, 3 held)"
    body = msgs[0]["body"]
    for part in ("Previous list: 70000. Current list: 70010.", "Added: 12. Removed: 2.",
                 "Held (named by a removal file, still protected): 3. Cautionary: 1, of which same-week protect: 0. "
                 "Pending a second import week: 2.", "Look-aside check: PASSED.",
                 "Crypto-erase: done. Intake now holds 0 file(s).", "import seq 411, deletion seq 412, chain intact"):
        assert part in body, part
    _clean(body)
    _clean(r.stdout + r.stderr)                     # the journal gets counts only
    assert not _hold(env).exists()
    assert not list(Path(env["XDG_RUNTIME_DIR"]).glob("ladd-intake-out.*"))   # the private copy is removed


def test_a_failed_import_sets_the_hold_and_nothing_reruns_while_held(env):
    env["STUB_MODE"] = "fail3"
    _drop(env, FILTER, REMOVE)
    assert _run(env).returncode == 0
    assert _calls(env) == 1 and _hold(env).exists()
    assert "exit=3" in _hold(env).read_text()
    (fail,) = _outbox(env)
    assert fail["kind"] == "fail" and fail["priority"] == 4
    for part in ("exit 3 at step 2", "nothing was written", "Intake now holds 2 file(s).", "HELD",
                 "scripts/ladd-intake-watch.sh --clear", "One file in two roles, or one file under two dates",
                 "Cause: the import refused before it wrote anything."):
        assert part in fail["body"], part
    assert "--same-week protect" not in fail["body"]   # the watcher already runs with it (operator 2026-12-29)
    _clean(fail["body"])
    # the files are still in the intake (exit 3 puts them back); new triggers must not loop the import
    for _ in range(3):
        _drop(env, SOURCE)
        assert _run(env).returncode == 0
    assert _calls(env) == 1
    kinds = [m["kind"] for m in _outbox(env)]
    assert kinds.count("wait") == 1                 # one "held" notice per hold, not one per trigger
    assert "notified=1" in _hold(env).read_text()


def test_a_look_aside_failure_is_held_and_named_generically(env):
    env["STUB_MODE"] = "fail1"
    _drop(env, FILTER)
    _run(env)
    (fail,) = _outbox(env)
    assert "exit 1 at step 3 (look-aside check)" in fail["body"]
    assert "Cause: the look-aside check failed" in fail["body"]
    assert "--same-week protect" not in fail["body"]
    _clean(fail["body"])
    assert _hold(env).exists()


def test_a_successful_run_clears_the_hold_wherever_it_was_started(env):
    """The manual `bash /srv/ctdc-ea/rl` clears the hold: import-ladd.sh removes the same marker on success."""
    s = (REPO / "scripts/import-ladd.sh").read_text()
    line = 'rm -f "${LADD_INTAKE_HOLD:-$HOME/.local/state/ctdc/ladd-intake.hold}"'
    assert line in s and s.index(line) < s.index('echo "import-ladd.sh complete')
    w = WATCH.read_text()
    assert 'STATE="${LADD_INTAKE_STATE:-$HOME/.local/state/ctdc}"' in w and 'HOLD="$STATE/ladd-intake.hold"' in w
    # and --clear removes it, then starts the service once (no import here: no user manager in a test)
    _hold(env).parent.mkdir(parents=True)
    _hold(env).write_text("exit=3\n")
    fake = Path(env["HOME"]) / "bin"
    fake.mkdir()
    (fake / "systemctl").write_text('#!/bin/sh\necho "$@" > "$HOME/systemctl.args"\n')
    (fake / "systemctl").chmod(0o755)
    env["PATH"] = f"{fake}:{env['PATH']}"
    assert _run(env, "--clear").returncode == 0
    assert not _hold(env).exists()
    assert (Path(env["HOME"]) / "systemctl.args").read_text().split() == [
        "--user", "start", "--no-block", "corporatetraveldc-ladd-intake.service"]


def test_a_remove_only_drop_waits_and_says_so_once(env):
    _drop(env, REMOVE)
    _run(env)
    _run(env)
    assert _calls(env) == 0
    msgs = _outbox(env)
    assert [m["kind"] for m in msgs] == ["wait"] and "none is an Industry or Source filter file" in msgs[0]["body"]
    _drop(env, "LADD_remove_20990112.txt")          # a different drop: one more notice
    _run(env)
    assert len(_outbox(env)) == 2 and _calls(env) == 0
    _drop(env, FILTER)                              # the filter file arrives: the import runs
    _run(env)
    assert _calls(env) == 1 and _outbox(env)[-1]["kind"] == "ok"


def test_settle_waits_for_a_growing_file(env):
    env["LADD_INTAKE_SETTLE_S"] = "2"
    target = Path(env["LADD_INTAKE"]) / FILTER
    writer = subprocess.Popen(["bash", "-c", f'for i in $(seq 12); do echo line >> "{target}"; sleep 0.3; done'])
    time.sleep(0.2)
    r = _run(env)
    writer.wait(timeout=30)
    assert r.returncode == 0 and _calls(env) == 1
    assert int(Path(env["STUB_SIZES"]).read_text().strip()) == 12 * len("line\n")   # the whole file, not a part


def test_settle_gives_up_with_an_alert_and_no_import(env):
    env["LADD_INTAKE_SETTLE_MAX_S"] = "2"
    target = Path(env["LADD_INTAKE"]) / FILTER
    writer = subprocess.Popen(["bash", "-c", f'for i in $(seq 25); do echo line >> "{target}"; sleep 0.2; done'])
    r = _run(env)
    writer.wait(timeout=30)
    assert r.returncode == 0 and _calls(env) == 0
    (m,) = _outbox(env)
    assert m["title"] == "LADD intake: copy did not settle" and "systemctl --user start" in m["body"]
    assert not _hold(env).exists()


def test_flock_means_one_run_at_a_time(env):
    _drop(env, FILTER)
    lock = Path(env["XDG_RUNTIME_DIR"]) / "ladd-intake-watch.lock"
    holder = subprocess.Popen(["flock", str(lock), "sleep", "4"])
    try:
        time.sleep(0.5)
        r = _run(env)
        assert r.returncode == 0 and "another run holds the lock" in r.stdout
        assert _calls(env) == 0 and _outbox(env) == []
    finally:
        holder.wait(timeout=10)
    _run(env)
    assert _calls(env) == 1


def test_files_the_import_cannot_take_are_refused_before_anything(env):
    _drop(env, FILTER, "LADD_notes_20990105.txt", "LADD_Industry_20990105.dat")
    _run(env)
    assert _calls(env) == 0 and len(list(Path(env["LADD_INTAKE"]).iterdir())) == 3   # nothing touched
    (m,) = _outbox(env)
    assert m["kind"] == "fail" and "2 file(s) that the import cannot take" in m["body"]
    _clean(m["body"])


def test_home_folder_files_need_the_manual_run(env):
    _drop(env, FILTER)
    (Path(env["HOME"]) / "LADD_Industry_Filter_20990105.txt").write_text("placeholder\n")
    _run(env)
    assert _calls(env) == 0
    (m,) = _outbox(env)
    assert "bash /srv/ctdc-ea/rl" in m["body"] and "1 LADD_* file(s)" in m["body"]


def test_a_checkout_that_fails_the_manifest_is_not_run(env):
    env["STUB_VERIFY_RC"] = "1"
    _drop(env, FILTER)
    _run(env)
    assert _calls(env) == 0 and "signed manifest" in _outbox(env)[0]["body"]


def test_a_load_wait_timeout_is_not_run(env):
    env["STUB_LOAD_RC"] = "1"
    _drop(env, FILTER)
    _run(env)
    assert _calls(env) == 0 and _outbox(env)[0]["title"] == "LADD intake: load too high"


def test_an_empty_or_missing_intake_does_nothing(env):
    assert _run(env).returncode == 0 and _outbox(env) == []
    shutil.rmtree(env["LADD_INTAKE"])
    assert _run(env).returncode == 0 and _outbox(env) == []


# ---- the parser and the message text -------------------------------------------------------------------------------

def test_the_parser_reads_the_real_scripts_own_lines():
    """The regexes follow the real print statements, not only the stub above."""
    f = re.sub(r'"\s*\n\s*f"', "", (REPO / "scripts/import-ladd-filter.py").read_text())   # join wrapped f-strings
    for part in ("faa_ladd_aircraft: {before} -> {after} entries", "vs loaded table: +{diff['would_add']} new",
                 "removals: {recorded} recorded, {deleted} deleted from faa_ladd_aircraft this run",
                 "relisted after a removal: {relists['relisted']} (pending {relists['pending']}, "
                 "confirmed {relists['confirmed']}, cautionary {relists['cautionary']}); "
                 "removed again after a relist: {relists['removed_again_after_relist']}",
                 "ledger: seq {entry['seq']} {entry['entry_hash'][:16]} "):
        assert part in f, part
    la = (REPO / "scripts/ladd_lookaside.py").read_text()
    assert '_say(r, "LOOK-ASIDE CHECK")' in la and '("PASSED" if r.get("ok") else "FAILED")' in la
    s = (REPO / "scripts/import-ladd.sh").read_text()
    for part in ('echo "== 4. Crypto-erase', "ledger: ladd-source-deleted seq {d['seq']} for import seq {imp['seq']}",
                 'print("import ledger chain:", "intact" if ok else "BROKEN")', 'echo "import-ladd.sh complete',
                 "LOOK-ASIDE CHECK FAILED", "unstage_to_intake; exit 3"):
        assert part in s, part
    for n in ("0", "1", "2", "3", "4", "5"):
        assert f'echo "== {n}.' in s, n                 # every step the message names exists in the import


def test_parse_success_and_its_message():
    d = rep.parse(STUB_OK + "== 3. x\n[ladd-lookaside] LOOK-ASIDE CHECK PASSED\n== 4. Crypto-erase: x\n"
                            "ledger: ladd-source-deleted seq 412 for import seq 411, 2 file(s) by sha256\n"
                            "import ledger chain: intact\nimport-ladd.sh complete -- x\n")
    assert (d["before"], d["after"], d["added"], d["removed"], d["relisted"], d["cautionary"]) == (70000, 70010, 12, 2, 2, 1)
    assert (d["import_seq"], d["deletion_seq"], d["chain"], d["lookaside"], d["erased"]) == (411, 412, "intact", "PASSED", True)
    title, body = rep.success(d, 0)
    _clean(body)
    assert len(body.encode()) <= rep.MAX_BODY


def test_failure_never_forwards_a_line_of_the_import():
    text = ("== 1. Encrypt\n  LADD_Industry_Filter_20990105.txt  role=filter  (9 bytes)\n"
            "!! copy mismatch for LADD_Industry_Filter_20990105.txt; disk copy left in place\n")
    d = rep.parse(text)
    _, body = rep.failure(d, 1, 1, "bash x --clear")
    _clean(body)
    assert "a stop line (!!)" in body and "step 1 (encrypt the intake)" in body


@pytest.mark.parametrize("code", sorted(rep.NOTICES))
def test_every_notice_is_counts_only_and_short(code):
    kind, title, body = rep.notice(code, 3, "bash /opt/x/scripts/ladd-intake-watch.sh --clear")
    assert kind in rep.PRIORITY
    _clean(title + "\n" + body)
    assert len(body.encode()) <= rep.MAX_BODY


def test_the_alert_goes_through_the_platform_helper_with_registered_kinds():
    s = REPORT.read_text()
    assert "ntfy_push.send(" in s and 'config.get("NTFY_OPS_TOPIC", "ops-health")' in s
    assert "requests" not in s and "curl" not in WATCH.read_text()     # no side channel around the push gate
    from common import push_policy_registry as reg
    for k in ("ok", "fail", "wait"):
        assert ("platform_ops", f"ladd_intake_{k}") in reg.KINDS
    assert 'with-dispatch-env.sh" python3 -B "$PY"' in WATCH.read_text()


# ---- units ---------------------------------------------------------------------------------------------------------

def _section(text: str, name: str) -> str:
    m = re.search(rf"^\[{name}\]\n(.*?)(?=^\[|\Z)", text, flags=re.S | re.M)
    return "\n".join(l for l in (m.group(1) if m else "").splitlines() if not l.lstrip().startswith("#"))


def test_the_path_unit_is_an_edge_trigger_with_no_dependency_on_its_service():
    p = PATH_UNIT.read_text()
    unit = _section(p, "Unit")
    assert not re.search(r"^(Requires|Wants|BindsTo)=", unit, flags=re.M)     # docs/BOOT_STORM_TIMER_REQUIRES.md
    path = _section(p, "Path")
    assert "PathChanged=/run/user/%U/ladd-intake" in path and "DirectoryNotEmpty" not in path
    assert "MakeDirectory=yes" in path and "DirectoryMode=0700" in path
    assert "Unit=corporatetraveldc-ladd-intake.service" in path
    assert "WantedBy=paths.target" in _section(p, "Install")


def test_the_service_is_a_oneshot_with_no_install_section():
    s = SVC_UNIT.read_text()
    svc = _section(s, "Service")
    assert "Type=oneshot" in svc and "Nice=" in svc and "TimeoutStartSec=8h" in svc
    assert "ExecStart=/opt/corporatetraveldc/private/ctdi-dispatch-internal/scripts/ladd-intake-watch.sh" in svc
    assert not re.search(r"^\[Install\]", s, flags=re.M)
    assert not re.search(r"^(Requires|Wants)=", _section(s, "Unit"), flags=re.M)


def test_the_units_pass_systemd_analyze_verify(tmp_path):
    if not shutil.which("systemd-analyze"):
        pytest.skip("systemd-analyze not installed")
    rt = tmp_path / "rt"
    rt.mkdir(mode=0o700)
    for u in (PATH_UNIT, SVC_UNIT):          # ExecStart pointed at this tree: the live checkout has no copy before the land
        (tmp_path / u.name).write_text(u.read_text().replace(
            "/opt/corporatetraveldc/private/ctdi-dispatch-internal", str(REPO)))
    r = subprocess.run(["systemd-analyze", "--user", "verify", str(tmp_path / PATH_UNIT.name),
                        str(tmp_path / SVC_UNIT.name)], env={**os.environ, "XDG_RUNTIME_DIR": str(rt)},
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr


def test_lock_and_hold_live_outside_the_intake():
    w = WATCH.read_text()
    assert 'LOCK="${LADD_INTAKE_LOCK:-$RUNDIR/ladd-intake-watch.lock}"' in w      # the import wants an empty intake
    assert 'INTAKE="${LADD_INTAKE:-$RUNDIR/ladd-intake}"' in w
    assert subprocess.run(["bash", "-n", str(WATCH)]).returncode == 0
    # operator 2026-12-29: the one flag is --same-week, protect by default
    assert '(cd "$REPO" && exec bash scripts/import-ladd.sh --same-week "$SAME_WEEK") </dev/null' in w
    assert 'SAME_WEEK="${LADD_INTAKE_SAME_WEEK:-protect}"' in w


# ---- same-week protect by default (operator 2026-12-29) -------------------------------------------------------------

def test_the_watcher_runs_the_import_with_same_week_protect(env):
    _drop(env, FILTER, REMOVE)
    r = _run(env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert Path(env["STUB_CALLS"]).read_text().split() == ["call", "--same-week", "protect"]
    assert "same-week protect" in r.stdout + r.stderr


def test_same_week_fail_can_be_set_and_keeps_the_old_advice(env):
    env["LADD_INTAKE_SAME_WEEK"] = "fail"
    env["STUB_MODE"] = "fail3"
    _drop(env, FILTER, REMOVE)
    assert _run(env).returncode == 0
    assert Path(env["STUB_CALLS"]).read_text().split() == ["call", "--same-week", "fail"]
    (fail,) = _outbox(env)
    assert "Same-week removal and listing" in fail["body"]
    assert "bash /srv/ctdc-ea/rl --same-week protect" in fail["body"]


def test_a_bad_same_week_value_runs_nothing(env):
    env["LADD_INTAKE_SAME_WEEK"] = "maybe"
    _drop(env, FILTER, REMOVE)
    r = _run(env)
    assert r.returncode == 64 and _calls(env) == 0 and not _outbox(env)


def test_the_ok_alert_counts_same_week_protect_holds(env):
    """Operator 2026-12-29: previous, current, added, removed and held lead the alert, title included."""
    env["STUB_SUMMARY"] = STUB_OK.replace("same-week clashes 0 (fail)", "same-week clashes 1 (protect)")
    _drop(env, FILTER, REMOVE)
    r = _run(env)
    assert r.returncode == 0, r.stdout + r.stderr
    (ok,) = _outbox(env)
    assert ok["title"] == "LADD import OK: 70000 -> 70010 (+12 -2, 3 held)"
    assert "Cautionary: 1, of which same-week protect: 1." in ok["body"]
    assert "same_week=1" in r.stdout + r.stderr and "pending=2" in r.stdout + r.stderr
    _clean(ok["body"] + ok["title"])


def test_the_failure_title_says_held():
    import importlib.util
    spec = importlib.util.spec_from_file_location("rep", REPO / "scripts/ladd_intake_report.py")
    m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
    title, body = m.failure({"step": "2", "causes": []}, 3, 2, "x --clear")
    assert title == "LADD import FAILED: exit 3, auto-import HELD"


def test_a_replay_resends_a_finished_run_and_says_so(tmp_path):
    """Operator 2026-12-29: one replay of a manual run's alert, from its log, marked as a replay in the title."""
    out = tmp_path / "manual.log"
    out.write_text(STUB_OK.replace("same-week clashes 0 (fail)", "same-week clashes 1 (protect)")
                   + "== 4. Crypto-erase\nledger: ladd-source-deleted seq 412 for import seq 411, 2 file(s)\n"
                     "import ledger chain: intact\nimport-ladd.sh complete -- x\n")
    box = tmp_path / "box"
    box.mkdir()
    r = subprocess.run([sys.executable, "-B", str(REPO / "scripts/ladd_intake_report.py"), "report", "--rc", "0",
                        "--out", str(out), "--intake", "0", "--hold-cmd", "x", "--replay"],
                       env={**os.environ, "LADD_INTAKE_OUTBOX": str(box)}, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    (msg,) = [json.loads(p.read_text()) for p in box.glob("*.json")]
    assert msg["title"] == "LADD import OK (replay of import seq 411): 70000 -> 70010 (+12 -2, 3 held)"
    assert "OK replay rc=0" in r.stdout
    _clean(msg["title"] + msg["body"])
