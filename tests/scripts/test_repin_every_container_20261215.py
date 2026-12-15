"""Operator 2026-12-15: a repin checks ALL local repositories for defined containers and rebuilds / refreshes each,
and runs the Postgres canary for all three databases.

- scripts/build/refresh-repo-containers.sh discovers every container in the OTHER checkouts (worktrees never), skips
  what this repository's rollout covers, hands Postgres to the canary, builds a local image only from a repository
  whose signed manifest verifies (from the Containerfile beside any quadlet naming it), restarts a running unit whose
  image changed, and reports digest pins that no longer match their tag (an index digest or a platform entry of the
  current index both count as current).
- scripts/build/repin-pg-canary.sh runs safe-pg-image-update.sh's canary for each database (the main one last),
  applies only after RESULT: PASS, skips one that is not running, and fails the step on any FAIL.
- the full rollout calls the repo scan; the repin relay template runs the canary step between hj_pause / hj_resume.
"""
from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCAN = ROOT / "scripts/build/refresh-repo-containers.sh"
CANARY = ROOT / "scripts/build/repin-pg-canary.sh"


def _exe(path: Path, body: str) -> None:
    path.write_text("#!/usr/bin/env bash\n" + body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def _quadlet(path: Path, image: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"[Container]\nImage={image}\n")


def _repos(tmp: Path, *, manifest_ok: bool = True):
    repos = tmp / "private"
    me = repos / "self"
    (me / ".git").mkdir(parents=True)
    (me / "scripts").mkdir()
    (me / "scripts/serialized-rollout.sh").write_text(
        'ROWS=(\n  "svc-a|local|localhost/shared-app:latest|$REPO|Containerfile.app|60"\n)\n')
    _quadlet(me / ".config/containers/systemd/svc-a.container", "localhost/shared-app:latest")
    site = repos / "site"
    (site / ".git").mkdir(parents=True)
    _quadlet(site / ".config/containers/systemd/site-api.container", "localhost/site-api:latest")
    _quadlet(site / "api/site-api.container", "localhost/site-api:latest")
    (site / "api/Containerfile").write_text("FROM scratch\n")
    _quadlet(site / ".config/containers/systemd/verifier.container", "localhost/shared-app:latest")
    _quadlet(site / ".config/containers/systemd/site-db.container", "docker.io/library/postgres:16-alpine")
    _quadlet(site / ".config/containers/systemd/old.container", "docker.io/example/thing:1.0")
    (site / "scripts").mkdir()
    _exe(site / "scripts/verify-manifest.sh", f"exit {0 if manifest_ok else 1}\n")
    wt = repos / "site-oldworktree"                       # a worktree: its .git is a FILE
    wt.mkdir()
    (wt / ".git").write_text("gitdir: elsewhere\n")
    _quadlet(wt / "api/site-api.container", "localhost/stale-copy:latest")
    (wt / "api/Containerfile").write_text("FROM scratch\n")
    empty = repos / "dns"
    (empty / ".git").mkdir(parents=True)
    return repos, me


def _run(cmd, env, cwd=None):
    return subprocess.run(cmd, env=env, cwd=cwd, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60)


def _env(tmp: Path, repos: Path, me: Path, extra_path: Path) -> dict:
    env = dict(os.environ)
    env.update(REPO=str(me), REPOS_DIR=str(repos), PATH=f"{extra_path}:{env['PATH']}",
               ROLLOUT_BUILD_LOG_DIR=str(tmp / "logs"), HOME=str(tmp))
    return env


def test_scan_lists_other_repos_only_never_worktrees(tmp_path):
    repos, me = _repos(tmp_path)
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    _exe(bin_ / "systemctl", "echo inactive\n")
    r = _run(["bash", str(SCAN), "--list"], _env(tmp_path, repos, me, bin_))
    assert r.returncode == 0, r.stdout + r.stderr
    out = r.stdout
    assert "build localhost/site-api:latest  <- api/Containerfile" in out      # beside the source quadlet
    assert "stale-copy" not in out and "site-oldworktree" not in out          # worktree never scanned
    assert "== self" not in out                                               # this repository: its own rollout
    assert "localhost/shared-app:latest: covered" in out
    assert "postgres:16-alpine: Postgres, refreshed by the canary" in out
    assert "pull  docker.io/example/thing:1.0" in out


def _shims(tmp: Path, *, active: str = "active") -> Path:
    bin_ = tmp / "bin"
    bin_.mkdir(exist_ok=True)
    calls = tmp / "calls"
    _exe(bin_ / "systemctl", f'echo "systemctl $*" >> {calls}\n[[ "$*" == *is-active* ]] && echo {active}\nexit 0\n')
    _exe(bin_ / "podman", f'echo "podman $*" >> {calls}\n'
                          'case "$1" in image) echo "sha256:$(date +%s%N)";; esac\nexit 0\n')
    _exe(bin_ / "skopeo", "exit 1\n")
    return bin_


def test_scan_builds_from_a_verified_repo_and_restarts_the_running_unit(tmp_path):
    repos, me = _repos(tmp_path)
    (me / "scripts/build").mkdir()
    _exe(me / "scripts/build/provenance.py", "exit 0\n")
    bin_ = _shims(tmp_path)
    r = _run(["bash", str(SCAN)], _env(tmp_path, repos, me, bin_))
    calls = (tmp_path / "calls").read_text()
    assert "podman build -f " + str(repos / "site/api/Containerfile") in calls
    assert "systemctl --user restart site-api.service" in calls
    assert "podman pull -q docker.io/example/thing:1.0" in calls
    assert "postgres" not in calls                                            # the canary's, never pulled here
    assert "1 built" in r.stdout and r.returncode == 0, r.stdout


def test_scan_refuses_to_build_from_an_unverified_tree(tmp_path):
    repos, me = _repos(tmp_path, manifest_ok=False)
    bin_ = _shims(tmp_path)
    r = _run(["bash", str(SCAN)], _env(tmp_path, repos, me, bin_))
    calls = (tmp_path / "calls").read_text()
    assert "podman build" not in calls and "restart site-api" not in calls
    assert "signed manifest does not verify" in r.stdout and r.returncode == 1


def test_pin_check_accepts_index_or_platform_entry(tmp_path):
    body = SCAN.read_text()
    assert 'skopeo inspect --raw' in body and 'sha256sum' in body and 'grep -qF -- "\\"$pin\\""' in body


# ── Postgres canary ──────────────────────────────────────────────────────────

def _canary_env(tmp: Path, outcomes: dict, running=("corporatetraveldc-pgsql-office", "nextcloud-db",
                                                    "corporatetraveldc-pgsql")) -> dict:
    bin_ = tmp / "bin"
    bin_.mkdir(exist_ok=True)
    calls = tmp / "calls"
    run = " ".join(running)
    _exe(bin_ / "podman", f'for c in {run}; do [[ "${{@: -1}}" == "$c" ]] && {{ echo true; exit 0; }}; done; echo false\n')
    cases = "\n".join(f'  {k}) {v};;' for k, v in outcomes.items())
    _exe(tmp / "safe.sh", f'echo "$1 $LIVE_CONTAINER PGCONF=${{PGCONF-unset}}" >> {calls}\n'
                          f'[[ "$1" == apply ]] && exit 0\ncase "$LIVE_CONTAINER" in\n{cases}\nesac\n')
    env = dict(os.environ)
    env.update(SAFE=str(tmp / "safe.sh"), PATH=f"{bin_}:{env['PATH']}", REPO=str(ROOT), HOME=str(tmp))
    return env


def test_canary_applies_only_after_pass_and_main_database_last(tmp_path):
    env = _canary_env(tmp_path, {
        "corporatetraveldc-pgsql-office": 'echo "no update available"; exit 0',
        "nextcloud-db": 'echo "RESULT: FAIL"; exit 1',
        "corporatetraveldc-pgsql": 'echo "RESULT: PASS"; exit 0'})
    r = _run(["bash", str(CANARY)], env)
    calls = (tmp_path / "calls").read_text().splitlines()
    assert [c.split()[1] for c in calls if c.startswith("test")] == [
        "corporatetraveldc-pgsql-office", "nextcloud-db", "corporatetraveldc-pgsql"]
    assert [c.split()[1] for c in calls if c.startswith("apply")] == ["corporatetraveldc-pgsql"]
    assert r.returncode == 1                                                  # nextcloud's FAIL fails the step
    assert "office: current" in r.stdout and "nextcloud: CANARY FAILED" in r.stdout
    assert "dispatch: canary PASS, applied" in r.stdout
    conf = {c.split()[1]: c.split()[2] for c in calls if c.startswith("test")}
    assert conf["nextcloud-db"] == "PGCONF="                                   # stock defaults, like live
    assert conf["corporatetraveldc-pgsql-office"].endswith("config/postgresql-office.conf")
    assert conf["corporatetraveldc-pgsql"].endswith("config/postgresql.conf")


def test_canary_only_mode_and_not_running(tmp_path):
    env = _canary_env(tmp_path, {"corporatetraveldc-pgsql": 'echo "RESULT: PASS"; exit 0'},
                      running=("corporatetraveldc-pgsql",))
    env["APPLY"] = "0"
    r = _run(["bash", str(CANARY)], env)
    calls = (tmp_path / "calls").read_text()
    assert "apply" not in calls and r.returncode == 0
    assert "office: not running, skipped" in r.stdout and "dispatch: canary PASS, not applied" in r.stdout


def test_configs_named_in_the_canary_exist():
    for name in ("postgresql.conf", "pg_hba.conf", "postgresql-office.conf", "pg_hba-office.conf"):
        assert (ROOT / "config" / name).is_file(), name


# ── wiring ───────────────────────────────────────────────────────────────────

def test_full_rollout_scans_the_other_repositories():
    rollout = (ROOT / "scripts/serialized-rollout.sh").read_text()
    block = rollout[rollout.index('if [[ -z "$SKIP_UNITS" && $FROM_REFRESH != 1 ]]'):]
    assert block.index("refresh-dormant-images.sh") < block.index("refresh-repo-containers.sh") < block.index("\nfi\n")


def test_repin_template_runs_the_canary_with_heavy_jobs_paused():
    tpl = (ROOT / "scripts/build/aptsnap-relay.template").read_text()
    rollout_at = tpl.index("bash scripts/serialized-rollout.sh")
    pause, canary, resume = tpl.index("hj_pause"), tpl.index("repin-pg-canary.sh"), tpl.index("hj_resume")
    assert rollout_at < pause < canary < resume
