#!/usr/bin/env bash
# scripts/slice-approve.sh -- sign an over-cap batch of agent slice changes (2026-12-31, operator: "anything over 50 or
# anything more than 10 an hour must be signed by a GPG-signed approval, either for myself or on the public version,
# from a human account for pihole or other similar permissions slice work").
#
#   scripts/slice-approve.sh list                     the batches waiting (open or sealed) and their change counts
#   scripts/slice-approve.sh show BATCH               the changes in one batch, one per line
#   scripts/slice-approve.sh sign BATCH [--key FPR]   seal it, GPG-sign its exact text, then the SSH approval
#
# sign: 1/3 seals the batch (later changes open a new one) and creates the slice-overcap approval; 2/3 makes a detached
# GPG signature over that exact text with your key (default: the deployment's pinned owner key in
# security/signing.env; --key for another human listed in security/slice-approvers.conf) and the platform verifies it;
# 3/3 runs approve.sh allow, your SSH approver signature. Run it as a human account: the platform refuses an agent key
# at each step, and the root applier verifies the GPG signature again before it applies a change over the caps.
# Rerun-safe: a sealed batch is not sealed again, and a verified signature is checked again, not duplicated.
set -euo pipefail
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck source=lib/gov-exec.sh
. "${REPO_ROOT}/scripts/lib/gov-exec.sh"
ME="$(id -un)"
usage() { sed -n '5,9p' "$0" | sed 's/^# \{0,1\}//'; exit 64; }
valid_batch() { [[ "${1:-}" =~ ^spb_[0-9a-f]{16}$ ]] || { echo "BATCH: spb_ and 16 hex characters" >&2; exit 64; }; }

CMD="${1:-}"; shift || true
case "$CMD" in
  list)
    gov_py <<'PYEOF'
from common import slice_overcap as so
bs = so.listing()
for b in bs:
    print(f"  {b['id']}  {b['slice']:<8} {b['actor']:<34} {b['state']:<7} {len(so.lines_for(b['id'])):>4} change(s)  since {b['created_at']}")
print(f"{len(bs)} batch(es) waiting")
PYEOF
    ;;
  show)
    valid_batch "${1:-}"
    gov_py "$1" <<'PYEOF'
import sys
from common import slice_overcap as so
b = so.get(sys.argv[1])
if not b:
    sys.exit("no such batch")
print(b["command"] if b["state"] != "open" else so.batch_text(b, so.lines_for(b["id"])), end="")
PYEOF
    ;;
  sign)
    valid_batch "${1:-}"; BATCH="$1"; shift
    FPR=""
    while [[ $# -gt 0 ]]; do case "$1" in --key) FPR="${2:?}"; shift 2 ;; *) usage ;; esac; done
    if [[ -z "$FPR" ]]; then
      FPR="$(grep -m1 '^SIGNING_KEY_FINGERPRINT=' "${REPO_ROOT}/security/signing.env" | cut -d= -f2- | tr -cd 'A-Fa-f0-9')"
    fi
    [[ ${#FPR} -eq 40 ]] || { echo "no GPG key: pin one in security/signing.env or pass --key FPR" >&2; exit 78; }
    echo "1/3 seal: batch ${BATCH}"
    OUT="$(gov_py "$BATCH" "$ME" <<'PYEOF'
import sys
from common import slice_overcap as so
try:
    b = so.seal(sys.argv[1], so.lines_for(sys.argv[1]), sys.argv[2])
except so.OverCapError as e:
    sys.exit(f"refused: {e}")
print(b["approval_id"])
print(b["command"], end="")
PYEOF
)"
    AID="$(sed -n 1p <<<"$OUT")"
    TMP="$(mktemp -d "${XDG_RUNTIME_DIR:-/tmp}/slice-approve.XXXXXX")"
    trap 'rm -rf "$TMP"' EXIT
    sed -n '2,$p' <<<"$OUT" > "$TMP/text"
    echo "    approval ${AID}; the text you sign:"
    sed 's/^/      /' "$TMP/text"
    echo "2/3 GPG: signing that exact text with key ...${FPR: -16}"
    gpg --armor --detach-sign --local-user "${FPR}" --output "$TMP/text.asc" "$TMP/text"
    SLICE_GPG_SIG="$(cat "$TMP/text.asc")"; export SLICE_GPG_SIG
    GOV_PASS_ENV="SLICE_GPG_SIG" gov_py "$BATCH" <<'PYEOF'
import os, sys
from common import slice_overcap as so
try:
    b = so.attach_gpg(sys.argv[1], os.environ.get("SLICE_GPG_SIG", ""))
except so.OverCapError as e:
    sys.exit(f"refused: {e}")
print(f"    GPG signature verified ({b['gpg_account']}, ...{b['gpg_fpr'][-16:]})")
PYEOF
    unset SLICE_GPG_SIG
    echo "3/3 SSH: approval signature"
    "${REPO_ROOT}/scripts/approve.sh" allow "$AID"
    echo "signed: the applier takes these changes within about 2 minutes (every normal rule still applies)" ;;
  *) usage ;;
esac
exit 0
