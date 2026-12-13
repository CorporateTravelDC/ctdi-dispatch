#!/usr/bin/env bash
# scripts/override-order.sh -- issue a signed PRESENCE LOCK or ACCOUNT BLOCK order (operator 2026-12-13).
#
# Why: the gateway's operator dead-man is reset by presence evidence, and an inert account can log in again or
# re-register a key. An admin needs switches a rogue user or agent cannot undo by logging in. Both are signed orders
# with the kill-order authorization rule (scripts/kill-order.sh), executed by the root liveness switch
# (scripts/team-liveness.sh) and enforced from its state file (common/access_override.py):
#
#   lock     every agent-gateway refresh, call and new link is refused until an unlock (sessions are kept)
#   unlock   lifts the lock
#   block    <account>: no connector link/relink, refresh or call; no liveness reactivation; no signer
#            reactivation or re-key; no approval or board signature accepted; its logins never count as presence
#   unblock  <account>: lifts the block (the account then needs the normal reactivation and re-link)
#
# Quorum: ONE admin issuer, or two distinct non-admin issuers; a block/unblock of an ADMIN needs two distinct
# issuers of any role. Lifting needs the same quorum, from orders signed after the lock/block took effect.
# The operator (root of trust) and root can never be blocked. An order is valid 7 days; pending orders wait in a
# root-only staging tree. Orders take effect at the next liveness run (hourly, or within minutes via its .path unit).
#
#   override-order.sh issue lock "<reason>"
#   override-order.sh issue unlock "<reason>"
#   override-order.sh issue block <account> "<reason>"
#   override-order.sh issue unblock <account> "<reason>"
#   override-order.sh status                     the decided state (lock, blocked accounts)
#   override-order.sh list                       orders waiting in the drop box
# Signs with ~/.ssh/<account>_ed25519 (or OVERRIDE_ORDER_KEY). Env for tests: OVERRIDE_ORDERS_DIR,
# OVERRIDE_ORDER_ISSUER, ACCESS_OVERRIDE_STATE.
set -euo pipefail
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
STATE_DIR="/var/lib/corporatetraveldc/team-liveness"
DROP="${OVERRIDE_ORDERS_DIR:-${STATE_DIR}/override-orders}"
NS="corporatetraveldc-override"
usage() { sed -n '2,32p' "$0" | sed 's/^# \{0,1\}//'; exit 64; }
CMD="${1:-}"; shift || true
case "$CMD" in
  issue)
    ACTION="${1:-}"; shift || true
    case "$ACTION" in
      lock|unlock) TARGET="*"; REASON="${1:-}" ;;
      block|unblock) TARGET="${1:-}"; REASON="${2:-}"
        [[ "$TARGET" =~ ^[a-z_][a-z0-9_-]{0,31}$ ]] || { echo "bad account name" >&2; exit 65; } ;;
      *) usage ;;
    esac
    [[ -n "$REASON" ]] || usage
    ISSUER="${OVERRIDE_ORDER_ISSUER:-$(id -un)}"
    [[ "$ISSUER" != "$TARGET" ]] || { echo "an account cannot issue an order against itself" >&2; exit 65; }
    KEY="${OVERRIDE_ORDER_KEY:-}"
    if [[ -z "$KEY" ]]; then
      for k in "$HOME/.ssh/$(id -un)_ed25519" "$HOME/.ssh/id_ed25519"; do [[ -r "$k" ]] && { KEY="$k"; break; }; done
    fi
    [[ -n "$KEY" && -r "$KEY" ]] || { echo "no private key (looked for ~/.ssh/<account>_ed25519; or set OVERRIDE_ORDER_KEY)" >&2; exit 66; }
    [[ -d "$DROP" ]] || { echo "no drop box at ${DROP} (it is created by the root liveness run)" >&2; exit 73; }
    TS=$(date +%s); BASE="${DROP}/${ISSUER}.${TS}"
    PYTHONPATH="${REPO_ROOT}/src" python3 - "$ACTION" "$ISSUER" "$TARGET" "$REASON" "$TS" "${BASE}.json" <<'PYEOF'
import sys
from common import access_override as ao
action, issuer, target, reason, ts, out = sys.argv[1:7]
doc = ao.make_order(action, issuer, target, reason, int(ts))
open(out, "wb").write(ao.canonical(doc))
PYEOF
    ssh-keygen -Y sign -f "$KEY" -n "$NS" -q <"${BASE}.json" >"${BASE}.sig" 2>/dev/null \
      || { rm -f "${BASE}.json" "${BASE}.sig"; echo "ssh-keygen -Y sign failed (key unreadable or not ed25519?)" >&2; exit 67; }
    chmod 0644 "${BASE}.json" "${BASE}.sig" 2>/dev/null || true
    touch "${STATE_DIR}/orders/.new" 2>/dev/null || true     # nudge the liveness .path unit
    echo "override order filed: ${ACTION} ${TARGET} by ${ISSUER} -> ${BASE}.json (+.sig)"
    echo "it takes effect when the liveness switch verifies it and quorum is met (one admin, or two non-admins; an admin target needs two)."
    ;;
  status)
    PYTHONPATH="${REPO_ROOT}/src" python3 - <<'PYEOF'
import time
from common import access_override as ao
s = ao.load_state()
lk = s.get("lock")
print("presence lock: " + (f"ACTIVE since {time.strftime('%Y-%m-%d %H:%MZ', time.gmtime(lk['since'])) if lk.get('since') else '?'}"
                           f" by {', '.join(lk.get('issuers') or []) or '?'}: {lk.get('reason')}" if lk else "none"))
b = s.get("blocked") or {}
print(f"blocked accounts: {len(b)}")
for a, e in sorted(b.items()):
    print(f"   {a}: since {time.strftime('%Y-%m-%d %H:%MZ', time.gmtime(e['since']))} by {', '.join(e.get('issuers') or [])}: {e.get('reason')}")
PYEOF
    ;;
  list)
    shopt -s nullglob; n=0
    for f in "$DROP"/*.json; do n=$((n+1)); printf '   %s\n' "$(basename "$f" .json)"; done
    echo "${n} order(s) in the drop box (pending orders awaiting quorum are in the root-only staging tree)"
    ;;
  *) usage ;;
esac
