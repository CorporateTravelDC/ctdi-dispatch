"""2026-12-03 (operator): the owner-only admin reset is named in the README, and its public copy is empty."""
from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SCRUB = REPO / "scripts/scrub-public-tree.py"
FILE = "scripts/admin/devreset.sh"


def _scrub():
    spec = importlib.util.spec_from_file_location("scrub_public_tree_devreset", SCRUB)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_the_public_copy_is_empty_and_only_that_file_is_emptied():
    s = _scrub()
    body = (REPO / FILE).read_bytes()
    assert body and s.public_blob_bytes(body, "devreset.sh", FILE) == b""
    assert s.public_blob_bytes(b"echo hi\n", "other.sh", "scripts/admin/other.sh") != b""
    assert FILE not in s.DROP_PATHS and "devreset.sh" not in s.DROP_FILES      # kept by name, not dropped


def test_the_readme_names_it_and_nothing_more():
    readme = (REPO / "README.md").read_text()
    line = next(l for l in readme.splitlines() if FILE in l or "admin reset" in l)
    assert FILE in readme and "public" in readme.split(FILE, 1)[1][:80]
    assert "sudo" not in line and "ALLOW" not in line and "approve" not in line


def test_it_refuses_anyone_but_the_owner():
    body = (REPO / FILE).read_text()
    assert '[[ "$(id -un)" == corporatetraveldc ]]' in body
    assert subprocess.run(["bash", "-n", str(REPO / FILE)]).returncode == 0


def test_both_lockdowns_are_honoured():
    body = (REPO / FILE).read_text()
    # the network (compromise) lockdown markers stop it before anything is released
    for m in ("/run/corporatetraveldc-lockdown-active", "/var/lib/ctdc-lockdown/lockdown-active"):
        assert m in body
    net = body.index("NETWORK LOCKDOWN is active"); first_release = body.index("unlock_step \"$h\"")
    assert net < first_release and "exit 3" in body[net:net + 400]
    # a device lockdown ends only by the gate's own signed thaw, and while it stays on no device is cleared
    assert "gate thaw" in body and "the device lockdown is still on: no device is cleared" in body
    assert body.index("the device lockdown is still on") < first_release
