"""tests/runner/test_frontend_glob_minimatch_20270102.py -- the runner frontend's build tools are on patched glob and
minimatch (operator 2027-01-02: bump the lockfile and rebuild what uses it). Dependabot had 5 open alerts on
src/runner/frontend/package-lock.json, all development scope: glob 14.0.7 (CVE-2026-162274, fixed in 14.0.9;
CVE-2026-162277, fixed in 14.0.8) and minimatch 11.0.10 (CVE-2026-162207, fixed in 11.0.25; CVE-2026-162211 and
CVE-2026-162249, fixed in 11.0.12 and 11.0.11). The overrides pin the floors so that npm ci cannot resolve below them."""
from __future__ import annotations

import json
from pathlib import Path

FE = Path(__file__).resolve().parents[2] / "src" / "runner" / "frontend"
FLOORS = {"glob": (14, 0, 9), "minimatch": (11, 0, 25)}


def _ver(s):
    return tuple(int(p) for p in s.split("-", 1)[0].split("."))


def test_overrides_pin_the_patched_floors():
    ov = json.loads((FE / "package.json").read_text())["overrides"]
    assert ov["glob"] == "^14.0.9"
    assert ov["minimatch"] == "^11.0.25"


def test_every_locked_copy_is_at_or_above_the_floor():
    lock = json.loads((FE / "package-lock.json").read_text())["packages"]
    seen = set()
    for key, meta in lock.items():
        name = key.rsplit("node_modules/", 1)[-1]
        if name in FLOORS:
            seen.add(name)
            assert _ver(meta["version"]) >= FLOORS[name], f"{key} {meta['version']}"
    assert seen == set(FLOORS)
