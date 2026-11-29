#!/usr/bin/env bash
# scripts/device-release-gate.sh -- the forced command for a device's release key (2026-11-28, operator).
# Thin wrapper: loads the dispatch env verbatim and runs scripts/device-release-gate.py (see its docstring).
#
#   key list:         restrict,command="<repo>/scripts/device-release-gate.sh <host>" <device key>
#                     on the gate's own sshd (tcp/2242, config/device-release-sshd, 2026-11-29): Tailscale SSH owns
#                     port 22 and never reads authorized_keys, so a line there was never applied
#                     (a FIDO2 laptop key also gets verify-required: its PIN is then required too)
#   scripts/device-release-gate.sh locks             which devices are locked, and why
#   scripts/device-release-gate.sh unlock <host>     your own shell only; refused through a device key
set -euo pipefail
REPO_DIR="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/.." && pwd)"
exec "${REPO_DIR}/scripts/with-dispatch-env.sh" env PYTHONPATH="${REPO_DIR}/src" \
  python3 "${REPO_DIR}/scripts/device-release-gate.py" "$@"
