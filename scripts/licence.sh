#!/usr/bin/env bash
# scripts/licence.sh -- the CTDI Dispatch licence key, install side (phase 1, report only, operator 2026-12-24).
#
#   licence.sh request --holder NAME --class personal|research|commercial|api --use "STATEMENT" [--capabilities a,b]
#   licence.sh import FILE          a licence key, a refresh token or a revocation list from the developer
#   licence.sh checkin              a signed check-in file (licence id, fingerprint, log head and counts)
#   licence.sh export-log           a signed export of the usage log (counts by type and capability only)
#   licence.sh status               the verdict for each capability
#
# It sends nothing. You send each file by email to the contact address that it prints (LICENCE_CONTACT).
# Design and flow: docs/LICENCE_KEYS.md.
set -euo pipefail
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export PYTHONPATH="$REPO_ROOT/src${PYTHONPATH:+:$PYTHONPATH}"
exec python3 "$REPO_ROOT/scripts/licence.py" "$@"
