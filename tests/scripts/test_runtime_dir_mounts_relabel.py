"""Fedora 45 (2026-12-06): a container that bind-mounts a file or directory from the user runtime dir (%t, labelled
user_tmp_t) must relabel it (:Z private, or :z shared), or SELinux denies the container opening it and the unit
restart-loops. Found live on Fedora 45: corporatetraveldc-pat 161 restarts / 154 AVC denials."""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
QUADLETS = sorted((ROOT / ".config/containers/systemd").rglob("*.container"))


def _runtime_mounts(text: str) -> list[str]:
    return [ln for ln in text.splitlines() if re.match(r"^Volume=(%t|/run/user)/", ln)]


def test_every_runtime_dir_mount_is_relabelled():
    seen = 0
    for q in QUADLETS:
        for ln in _runtime_mounts(q.read_text()):
            seen += 1
            opts = ln.rsplit(":", 1)[-1].split(",") if ln.count(":") >= 2 else []
            assert "Z" in opts or "z" in opts, f"{q.name}: {ln} needs :Z (private) or :z"
    assert seen >= 4          # pat, fldigi, direwolf, aprs-igate today


def test_rendered_secrets_use_the_private_label():
    pat = (ROOT / ".config/containers/systemd/emcomm-radio/corporatetraveldc-pat.container").read_text()
    assert "Volume=%t/ctdc-emcomm/pat/config.json:/app/pat/config.json:ro,Z" in pat
    assert ":z" not in "\n".join(_runtime_mounts(pat))   # never shared: the rendered config carries the CMS password
