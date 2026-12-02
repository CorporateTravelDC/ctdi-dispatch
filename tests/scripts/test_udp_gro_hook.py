"""config/network/97-ctdc-udp-gro (2026-12-01): the exit-node UDP offload hook acts only on interface-up, only on
physical uplinks, and only sets the two Tailscale-documented features."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

HOOK = Path(__file__).resolve().parents[2] / "config/network/97-ctdc-udp-gro"


def run(tmp_path, iface, action):
    log = tmp_path / "ethtool.log"
    bindir = tmp_path / "bin"; bindir.mkdir(exist_ok=True)
    fake = bindir / "ethtool"
    fake.write_text(f"#!/bin/bash\necho \"$@\" >> {log}\n"); fake.chmod(0o755)
    env = {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}"}
    r = subprocess.run(["bash", str(HOOK), iface, action], env=env, capture_output=True, text=True)
    return r.returncode, (log.read_text() if log.exists() else "")


def test_up_on_an_uplink_sets_exactly_the_two_features(tmp_path):
    rc, log = run(tmp_path, "end0", "up")
    assert rc == 0 and log.strip() == "-K end0 rx-udp-gro-forwarding on rx-gro-list off"


def test_other_actions_and_virtual_interfaces_are_left_alone(tmp_path):
    for iface, action in (("end0", "down"), ("end0", "dhcp4-change"), ("tailscale0", "up"), ("lo", "up"),
                          ("podman0", "up"), ("veth1", "up"), ("", "up")):
        rc, log = run(tmp_path, iface, action)
        assert rc == 0 and log == "", (iface, action)


def test_it_parses():
    assert subprocess.run(["bash", "-n", str(HOOK)]).returncode == 0
