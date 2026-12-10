"""2026-12-10 (operator standing rule, guarded land): code lands through scripts/lib/guarded-land.sh.

On 2026-12-10 a relay applied a 78-file patch to the live checkout and failed at the drift check; the tree
stayed unsigned, scripts/heavy-job-policy.py (it verifies the manifest on every admit) crash-looped the
heavy-job manager 1,806 times (06:09Z), and the rerun's unsigned window did it again (12:20Z). Every relay
now builds, tests, drift-checks, signs and commits in a guard worktree, and the live checkout only
fast-forwards to the signed commit with the heavy jobs paused.

(a) check-platform-drift.sh section 10 resolves the hooks dir in a git worktree (.git is a file there);
(b) land_guarded end to end in a throwaway repo with stub steps: the live checkout is untouched while the
    guard steps run, a failing test step leaves it untouched and removes the guard worktree, success
    fast-forwards it to the new commit (and pauses/resumes the heavy jobs around the move);
(c) relay-lint's `unguarded_land` flags a hand-rolled land and passes a guarded one.
Everything runs inside tmp_path; no live unit, repo or remote is touched.
"""
from __future__ import annotations

import hashlib
import importlib.util
import os
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
LIB = REPO / "scripts/lib/guarded-land.sh"
DRIFT = REPO / "scripts/check-platform-drift.sh"
GITC = ["-c", "commit.gpgsign=false", "-c", "user.name=t", "-c", "user.email=t@example.com"]


def _git(cwd: Path, *args: str, env: dict | None = None) -> str:
    p = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, env=env, timeout=60)
    assert p.returncode == 0, (args, p.stderr)
    return p.stdout.strip()


def _exe(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o755)


# ---------------------------------------------------------------- (a) hooks dir in a worktree
def _section_10() -> str:
    text = DRIFT.read_text()
    return text[text.index("# -- 10."):text.index("# -- 11.")]


def _run_section_10(cwd: Path) -> subprocess.CompletedProcess:
    script = ("set -uo pipefail\nQUIET=0\nDRIFT=0\n"
              'drift() { DRIFT=1; echo "[DRIFT] $*"; }\nok() { echo "[OK] $*"; }\nwarn() { echo "[WARN] $*"; }\n'
              + _section_10() + '\necho "DRIFT=${DRIFT}"\n')
    return subprocess.run(["bash", "-c", script], cwd=cwd, capture_output=True, text=True, timeout=60)


def test_drift_hook_check_resolves_the_hooks_dir_in_a_worktree(tmp_path):
    assert '".git/hooks/${hook}"' not in DRIFT.read_text()
    assert "git rev-parse --git-path hooks" in _section_10()
    main = tmp_path / "main"
    main.mkdir()
    _git(main, "init", "-q")
    sources = {"pre-commit": "scripts/pre-commit", "pre-push": "scripts/pre-push",
               "post-commit": "scripts/post-commit-doc-verify.sh"}
    for hook, src in sources.items():
        _exe(main / src, f"#!/bin/sh\n# {hook} fixture\nexit 0\n")
    _git(main, "add", "-A")
    _git(main, *GITC, "commit", "-qm", "base", "--no-verify")
    hooks = Path(_git(main, "rev-parse", "--path-format=absolute", "--git-common-dir")) / "hooks"
    hooks.mkdir(exist_ok=True)
    for hook, src in sources.items():
        _exe(hooks / hook, (main / src).read_text())
    wt = tmp_path / "guard"
    _git(main, "worktree", "add", "-q", "--detach", str(wt), "HEAD")
    assert (wt / ".git").is_file()                       # the case the literal .git/hooks path broke

    for cwd in (main, wt):
        out = _run_section_10(cwd)
        assert "DRIFT=0" in out.stdout, (cwd, out.stdout, out.stderr)
        assert out.stdout.count("[OK]") == 3, out.stdout
        assert "not installed at all" not in out.stdout

    (hooks / "pre-push").write_text("#!/bin/sh\nexit 1\n")   # an installed hook that drifted from its source
    out = _run_section_10(wt)
    assert "DRIFT=1" in out.stdout and "does not match scripts/pre-push" in out.stdout


# ---------------------------------------------------------------- (b) land_guarded end to end
SYSTEMCTL = r"""#!/bin/bash
echo "$*" >> "$SYSTEMCTL_LOG"
[[ "${1:-}" == --user ]] && shift
case "${1:-}" in
  is-active) [[ "${2:-}" == x-heavy.timer ]] && { echo active; exit 0; }; echo inactive; exit 3 ;;
  show) [[ "$*" == *Persistent* ]] && echo yes; exit 0 ;;
  *) exit 0 ;;
esac
"""

PROBE = r"""#!/bin/bash
# check-platform-drift stub: records the LIVE checkout while a guard step runs
{
  echo "HEAD=$(git -C "$LIVE" rev-parse HEAD)"
  echo "STATUS=[$(git -C "$LIVE" status --porcelain | tr '\n' ' ')]"
  echo "LIVE_HAS_PATCH=$([[ -f "$LIVE/docs/new.md" ]] && echo yes || echo no)"
  echo "GUARD_HAS_PATCH=$([[ -f docs/new.md ]] && echo yes || echo no)"
  echo "PWD=$PWD"
} >> "$PROBE"
"""


def _land_env(tmp_path: Path) -> dict:
    gcfg = tmp_path / "gitconfig"
    gcfg.write_text("[user]\n\tname = t\n\temail = t@example.com\n[commit]\n\tgpgsign = false\n"
                    "[init]\n\tdefaultBranch = main\n")
    shims = tmp_path / "bin"
    _exe(shims / "systemctl", SYSTEMCTL)
    return dict(os.environ, PATH=f"{shims}{os.pathsep}{os.environ['PATH']}", GIT_CONFIG_GLOBAL=str(gcfg),
                GIT_CONFIG_NOSYSTEM="1", GUARD_BASE=str(tmp_path / "guards"), HJ_PAUSE_BASE=str(tmp_path / "pause"),
                SYSTEMCTL_LOG=str(tmp_path / "systemctl.log"), PROBE=str(tmp_path / "probe.log"),
                LIVE=str(tmp_path / "live"), PYTHONDONTWRITEBYTECODE="1")


@pytest.fixture
def land(tmp_path):
    env = _land_env(tmp_path)
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True, env=env)
    live = tmp_path / "live"
    live.mkdir()
    _git(live, "init", "-q", "-b", "main", env=env)
    for stub in ("relay-wait-load.sh", "skills-sync.sh", "verify-manifest.sh"):
        _exe(live / "scripts" / stub, "#!/bin/bash\nexit 0\n")
    _exe(live / "scripts/check-platform-drift.sh", PROBE)
    _exe(live / "scripts/sign-manifest.sh",
         '#!/bin/bash\necho "SIGN_PWD=$PWD" >> "$PROBE"\ngit ls-files | sort > MANIFEST.sha256\n')
    _exe(live / "scripts/push-public.sh", '#!/bin/bash\necho "PUSH_PUBLIC" >> "$PROBE"\n')
    (live / "scripts/dependency-audit.py").write_text("import sys\nsys.exit(0)\n")
    (live / "config").mkdir()
    (live / "config/heavy-job-policy.json").write_text('{"members": ["x-heavy.service"]}\n')
    (live / "config/platform-context.md").write_text("# fixture\n")
    (live / "tests").mkdir()
    (live / "tests/test_ok.py").write_text("def test_ok():\n    assert True\n")
    (live / "tests/test_fail.py").write_text("def test_fail():\n    assert False\n")
    (live / "docs").mkdir()
    (live / "docs/README.md").write_text("fixture\n")
    _git(live, "add", "-A", env=env)
    _git(live, *GITC, "commit", "-qm", "base", env=env)
    _git(live, "remote", "add", "origin", str(origin), env=env)
    _git(live, "push", "-q", "-u", "origin", "main", env=env)
    # the patch to land: a new doc, written OUTSIDE the live checkout and passed by a relative path
    (live / "docs/new.md").write_text("landed through the guard\n")
    _git(live, "add", "docs/new.md", env=env)
    patch = tmp_path / "land.patch"
    patch.write_text(_git(live, "diff", "--cached", "--binary", env=env) + "\n")
    _git(live, "rm", "-q", "--cached", "docs/new.md", env=env)
    (live / "docs/new.md").unlink()
    assert _git(live, "status", "--porcelain", env=env) == ""
    sha = hashlib.sha256(patch.read_bytes()).hexdigest()
    base = _git(live, "rev-parse", "HEAD", env=env)

    def run(tests: str, suffix: str = "") -> subprocess.CompletedProcess:
        driver = tmp_path / "relay.sh"
        driver.write_text(
            "set -euo pipefail\n"
            f'cd "{live}"\n'
            'gate() { :; }\ndeclare -A RES\n'
            f'source "{LIB}"\n'
            "MSG=$'Guarded land fixture\\n\\nBody line naming the change.'\n"
            f'land_guarded demo ../land.patch {sha} "$MSG" "{tests}"{suffix}\n'
            'echo RELAY_END\n')
        return subprocess.run(["bash", str(driver)], capture_output=True, text=True, env=env, timeout=300,
                              stdin=subprocess.DEVNULL)

    return live, base, env, run, tmp_path


def _probe(tmp_path: Path) -> list[str]:
    p = tmp_path / "probe.log"
    return p.read_text().splitlines() if p.exists() else []


def test_failing_test_step_leaves_live_untouched_and_removes_the_guard(land):
    live, base, env, run, tmp = land
    # bash ignores `set -e` inside a subshell that is an `if !` condition: the library's first shape signed
    # and committed past a failing test. Every guard step now checks itself.
    out = run("tests/test_fail.py")
    assert "stopped in the guard worktree" in out.stdout, out.stdout + out.stderr
    assert out.returncode != 0 and "RELAY_END" not in out.stdout             # plain call under set -e stops
    assert _git(live, "rev-parse", "HEAD", env=env) == base
    assert _git(live, "status", "--porcelain", env=env) == ""
    assert not (live / "docs/new.md").exists()
    assert len(_git(live, "worktree", "list", "--porcelain", env=env).split("worktree ")) == 2   # live only
    assert not any((tmp / "guards").iterdir())
    probe = _probe(tmp)
    assert not any(l.startswith(("HEAD=", "SIGN_PWD=", "PUSH_PUBLIC")) for l in probe), probe   # never signed
    log = (tmp / "systemctl.log").read_text() if (tmp / "systemctl.log").exists() else ""
    assert "stop x-heavy.timer" not in log                                    # nothing paused: live never moved
    assert _git(live, "rev-parse", "origin/main", env=env) == base


def test_failing_step_in_an_or_context_does_not_sign(land):
    live, base, env, run, tmp = land
    out = run("tests/test_fail.py", " || echo LAND_FAILED")
    assert "LAND_FAILED" in out.stdout and "RELAY_END" in out.stdout, out.stdout + out.stderr
    assert not any(l.startswith("SIGN_PWD=") for l in _probe(tmp))
    assert _git(live, "rev-parse", "HEAD", env=env) == base
    assert not any((tmp / "guards").iterdir())


def test_success_keeps_live_untouched_until_signed_then_fast_forwards(land):
    live, base, env, run, tmp = land
    out = run("tests/test_ok.py")      # plain call under set -euo pipefail
    assert out.returncode == 0 and "RELAY_END" in out.stdout, out.stdout + out.stderr
    probe = _probe(tmp)
    # while the guard steps ran, the live checkout was on the base commit, clean, without the patch
    assert f"HEAD={base}" in probe and "STATUS=[]" in probe and "LIVE_HAS_PATCH=no" in probe, probe
    assert "GUARD_HAS_PATCH=yes" in probe
    guard_pwd = next(l for l in probe if l.startswith("PWD=")).split("=", 1)[1]
    assert guard_pwd.startswith(str(tmp / "guards")) and guard_pwd != str(live)
    assert any(l == f"SIGN_PWD={guard_pwd}" for l in probe)                    # signed in the guard
    # after: live fast-forwarded to the new signed commit and pushed
    head = _git(live, "rev-parse", "HEAD", env=env)
    assert head != base and _git(live, "rev-parse", "HEAD~1", env=env) == base
    assert _git(live, "log", "-1", "--format=%s", env=env) == "Guarded land fixture"
    assert (live / "docs/new.md").read_text() == "landed through the guard\n"
    assert "docs/new.md" in (live / "MANIFEST.sha256").read_text()
    assert _git(live, "status", "--porcelain", env=env) == ""
    assert _git(live, "rev-parse", "origin/main", env=env) == head
    assert "PUSH_PUBLIC" in probe
    assert len(_git(live, "worktree", "list", "--porcelain", env=env).split("worktree ")) == 2
    # heavy jobs: the active member timer was stopped for the move and started again afterwards
    log = (tmp / "systemctl.log").read_text().splitlines()
    stop = log.index("--user stop x-heavy.timer")
    start = log.index("--user start x-heavy.timer")
    assert stop < start
    # rerun: already committed and pushed, nothing moves
    again = run("tests/test_ok.py")
    assert again.returncode == 0 and "already committed" in again.stdout and "already pushed" in again.stdout
    assert _git(live, "rev-parse", "HEAD", env=env) == head


# ---------------------------------------------------------------- (c) relay-lint unguarded_land
def _lint_mod():
    spec = importlib.util.spec_from_file_location("relay_lint", REPO / "scripts/relay-lint.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_relay_lint_flags_an_unguarded_land_and_passes_a_guarded_one():
    m = _lint_mod()
    sign = "scripts/sign-manifest.sh"
    # the pre-2026-12-10 shape: the guard's batch applied to the LIVE checkout, then signed there
    old = ['git -C "$G" diff --cached --binary | git apply --index', "scripts/relay-wait-load.sh", sign]
    assert [why for _n, why, _f in m.unguarded_land(old) if "guard worktree" in why]
    assert m.unguarded_land(["git apply --index /srv/x.patch", "scripts/relay-wait-load.sh", sign])
    guarded = ['source "$R/scripts/lib/guarded-land.sh"',
               'land_guarded demo /srv/ctdc-dev/submissions/x.patch "$SHA" "$MSG" "tests/scripts/test_x.py"']
    assert m.unguarded_land(guarded) == []
    # a hand-rolled guard subshell is fine; an apply after it (back in the live checkout) is not
    sub = ["if ! (", '  cd "$GW"', '  git apply --index "$P"', "  scripts/relay-wait-load.sh", f"  {sign}",
           "); then exit 1; fi", "git apply --index x.patch"]
    hits = m.unguarded_land(sub)
    assert [n for n, _w, _f in hits] == [7]
    assert m.unguarded_land(['git -C "$GW" apply --index "$P"', sign]) == []
    assert m.unguarded_land(['git apply --check "$P"', sign]) == []          # a check changes nothing
    assert m.unguarded_land(["git apply --index x.patch"]) == []            # no signing: not a land
    # land_guarded without the library
    assert any("without sourcing" in w for _n, w, _f in m.unguarded_land(guarded[1:]))
    # the library itself lints clean
    assert m.unguarded_land(LIB.read_text().splitlines()) == []
