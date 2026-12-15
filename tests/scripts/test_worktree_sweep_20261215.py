"""scripts/worktree-sweep.sh (operator rule 2026-12-15): a worktree goes when its work is done, and never more than
48 h after it goes stale. A stand-in `git` on PATH answers the worktree list and records each call, so no real
repository, commit or signature is involved.

- A stale worktree (no file changed in 48 h) is saved (head, diff, untracked files, commits not in HEAD), then removed.
- A worktree changed within 48 h, and the main checkout itself, are left alone.
- A failed save keeps the worktree and fails the run. --dry-run changes nothing.
- The timer is daily and the service is light (oneshot, idle IO, OnFailure notify)."""
from __future__ import annotations

import os
import stat
import subprocess
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/worktree-sweep.sh"


def _fake_git(bin_: Path, log: Path, main: Path, wts: list[Path], fail_diff: bool = False):
    lines = "\\n".join(f"worktree {p}" for p in [main, *wts])
    body = f'''#!/usr/bin/env bash
echo "$*" >> {log}
args=("$@"); while [[ "${{args[0]}}" == -c || "${{args[0]}}" == -C ]]; do args=("${{args[@]:2}}"); done
case "${{args[0]}} ${{args[1]:-}}" in
  "worktree list") printf "{lines}\\n";;
  "worktree remove") rm -rf "${{args[3]}}";;
  "worktree prune") :;;
  "rev-parse HEAD") echo 0000000000000000000000000000000000000001;;
  "rev-list --count") echo 0;;
  "status --porcelain") echo " M a.txt";;
  "diff HEAD") {"exit 1" if fail_diff else "echo diff-body"};;
  "ls-files --others") :;;
  *) :;;
esac
'''
    p = bin_ / "git"
    p.write_text(body)
    p.chmod(p.stat().st_mode | stat.S_IXUSR)


def _tree(tmp: Path, fail_diff=False):
    repos = tmp / "private"
    main = repos / "repo"
    (main / ".git").mkdir(parents=True)
    old, new = repos / "repo-old", repos / "repo-new"
    for w in (old, new):
        w.mkdir()
        (w / ".git").write_text("gitdir: elsewhere\n")
        (w / "a.txt").write_text("x")
    past = time.time() - 72 * 3600
    for f in (old / "a.txt", old / ".git"):
        os.utime(f, (past, past))
    bin_ = tmp / "bin"
    bin_.mkdir()
    log = tmp / "git.log"
    _fake_git(bin_, log, main, [old, new], fail_diff)
    env = dict(os.environ, PATH=f"{bin_}:{os.environ['PATH']}", REPOS_DIR=str(repos),
               GUARD_BASE=str(tmp / "guard"), SAVE_DIR=str(tmp / "saves"), HOME=str(tmp))
    return env, main, old, new, log


def _run(env, *args):
    return subprocess.run(["bash", str(SCRIPT), *args], env=env, capture_output=True, text=True,
                          stdin=subprocess.DEVNULL, timeout=60)


def test_stale_worktree_is_saved_then_removed(tmp_path):
    env, main, old, new, log = _tree(tmp_path)
    r = _run(env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert not old.exists() and new.exists() and main.exists()
    saved = next((tmp_path / "saves").iterdir())
    assert (saved / "repo-old.head").is_file() and (saved / "repo-old.diff").read_text() == "diff-body\n"
    assert (saved / "repo-old-untracked.tgz").is_file()
    assert "1 swept, 0 kept" in r.stdout
    assert "worktree remove --force " + str(old) in log.read_text()


def test_dry_run_changes_nothing(tmp_path):
    env, main, old, new, log = _tree(tmp_path)
    r = _run(env, "--dry-run")
    assert r.returncode == 0 and old.exists() and not (tmp_path / "saves").exists()
    assert "worktree remove" not in log.read_text() and "(dry run)" in r.stdout


def test_failed_save_keeps_the_worktree_and_fails(tmp_path):
    env, main, old, new, log = _tree(tmp_path, fail_diff=True)
    r = _run(env)
    assert old.exists() and r.returncode == 1 and "KEPT" in r.stdout


def test_units_are_daily_and_light():
    timer = (ROOT / ".config/systemd/user/corporatetraveldc-worktree-sweep.timer").read_text()
    svc = (ROOT / ".config/systemd/user/corporatetraveldc-worktree-sweep.service").read_text()
    assert "OnCalendar=*-*-* 10:20:00 UTC" in timer and "Persistent=true" in timer
    assert not [l for l in timer.splitlines() if l.startswith(("Requires=", "Wants="))]
    for want in ("Type=oneshot", "IOSchedulingClass=idle", "OnFailure=corporatetraveldc-unit-failure-notify@%n.service",
                 "scripts/worktree-sweep.sh"):
        assert want in svc, want
