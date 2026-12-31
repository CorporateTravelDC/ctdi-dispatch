"""2026-12-31: an apply.sh whose own usage text runs it as `sudo config/<dir>/apply.sh` must be executable in git.

Why: config/pihole-actions/apply.sh landed as mode 644. A relay ran it directly and sudo answered "command not
found"; the rehearsal ran it under `bash` and passed. git apply only warns on a mode mismatch, so the mode-only fix
also looked "already landed" to the guarded land. This test holds the mode at the source.
"""
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]


def _direct_run_scripts():
    for f in sorted((REPO / "config").glob("*/apply.sh")):
        head = "\n".join(f.read_text(errors="replace").splitlines()[:15])
        if f"sudo config/{f.parent.name}/apply.sh" in head:
            yield f


def test_apply_scripts_run_directly_are_executable():
    found = list(_direct_run_scripts())
    assert found, "expected at least config/pihole-actions/apply.sh"
    for f in found:
        rel = str(f.relative_to(REPO))
        out = subprocess.run(["git", "-C", str(REPO), "ls-files", "-s", rel],
                             capture_output=True, text=True).stdout
        if out:
            assert out.startswith("100755"), f"{rel}: git mode {out[:6]}, its usage runs it directly"
        else:                       # not a git checkout (an image): check the file itself
            assert f.stat().st_mode & 0o111, f"{rel}: not executable"
