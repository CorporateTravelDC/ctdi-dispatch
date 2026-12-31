#!/usr/bin/env bash
# scripts/mint-agent-api-token.sh -- give a team account its OWN dispatch-API
# token, scoped to named actions, delivered into the account's home and never
# shown (2026-10-05; replaces shared/over-broad tokens such as Cowork's
# admin-tier remote-admin/cowork).
#
#   scripts/mint-agent-api-token.sh ACCOUNT --actions "a,b,c" [--tier admin|shares|cert] [--keep-old] [--execute]
#   scripts/mint-agent-api-token.sh --expire-orphans ACCOUNT [--execute]
#   scripts/mint-agent-api-token.sh --revoke-label USER_LABEL DEVICE_LABEL [--execute]   (incident only)
#
# Rotation (operator 2026-12-31): a mint is a NON-INCIDENT rotation by default. After the new token is delivered,
# every other active ACCOUNT/ACCOUNT-api-scoped token gets expires_at = now: it stops working at once, and it is
# not a revoke, so the liveness switch (which counts REVOKED tokens as a kill signal for 24 h) does not mark the
# account stale. --keep-old keeps the old tokens. --expire-orphans does the same cleanup with no mint: it keeps
# the token in the account's delivered file (matched by its sha256, never printed) and expires the rest; it
# refuses, and changes nothing, when that file matches no active token. --revoke-label is for an incident only:
# a revoke IS the liveness kill signal.
#
# The token is minted inside the web container (common/auth.generate_token, the
# signed image's code), its row gets allowed_actions (pg_schema/0070), and the
# value goes straight into /home/ACCOUNT/.config/ctdc/api-token (0600, owned by
# the account) through a pipe -- not argv, not stdout. user_label = ACCOUNT, so
# the liveness switch's revoke-tokens kills it with the account. Action names
# are the ones require_admin() audits (e.g. admin.healthz, watchlist.flight.add).
set -euo pipefail
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
. "${REPO_ROOT}/scripts/lib/gov-exec.sh"
usage() { sed -n '2,24p' "$0" | sed 's/^# \{0,1\}//'; exit 64; }
EXEC=0; ACCT=""; ACTIONS=""; TIER=admin; RL=""; RD=""; KEEP_OLD=0; ORPH=""
while (( $# )); do case "$1" in
  --execute) EXEC=1 ;; --actions) ACTIONS="${2:-}"; shift ;; --tier) TIER="${2:-}"; shift ;;
  --revoke-label) RL="${2:-}"; RD="${3:-}"; shift 2 ;;
  --keep-old) KEEP_OLD=1 ;; --expire-orphans) ORPH="${2:-}"; shift ;;
  -*) usage ;; *) ACCT="$1" ;; esac; shift; done

if [[ -n "$RL" ]]; then
  [[ -n "$RD" ]] || usage
  if (( ! EXEC )); then echo "plan: revoke active tokens with user_label=${RL} device_label=${RD}"; exit 0; fi
  gov_py "$RL" "$RD" <<'PYEOF'
import sys, time
from common import db
ul, dl = sys.argv[1:3]
with db.conn() as c:
    cur = c.execute("UPDATE auth_tokens SET revoked_at = ? WHERE user_label = ? AND device_label = ? AND revoked_at IS NULL",
                    (time.time(), ul, dl))
print(f"revoked {cur.rowcount} token(s) {ul}/{dl}")
PYEOF
  exit 0
fi

# expire_others ACCOUNT plan|apply: keep the active ACCOUNT/ACCOUNT-api-scoped token whose sha256 is $KEEP_HASH
# (passed by name in the environment, never argv) and set expires_at = now on every other active one.
expire_others() {
  KEEP_HASH="$KEEP_HASH" GOV_PASS_ENV="KEEP_HASH" gov_py "$1" "$1-api-scoped" "$2" <<'EXPIREEOF'
import os, sys, time
from common import db
ul, dl, mode = sys.argv[1:4]
keep = os.environ.get("KEEP_HASH", "")
if len(keep) != 64:
    raise SystemExit("expire: no kept token hash; nothing changed")
now = time.time()
with db.conn() as c:
    rows = c.execute("SELECT id, token_hash FROM auth_tokens WHERE user_label = ? AND device_label = ? "
                     "AND revoked_at IS NULL AND (expires_at IS NULL OR expires_at > ?)", (ul, dl, now)).fetchall()
    if not any(r["token_hash"] == keep for r in rows):
        raise SystemExit(f"expire: the kept token is not an active {ul}/{dl} token; nothing changed")
    others = [r["id"] for r in rows if r["token_hash"] != keep]
    print(f"{ul}/{dl}: {len(rows)} active, keep 1, expire {len(others)}" + ("" if mode == "apply" else " (plan; nothing changed)"))
    if mode == "apply":
        for i in others:
            c.execute("UPDATE auth_tokens SET expires_at = ? WHERE id = ? AND revoked_at IS NULL", (now, i))
        print(f"expired {len(others)} token(s) {ul}/{dl} (expires_at = now; not revoked, so not a liveness kill signal)")
EXPIREEOF
}

if [[ -n "$ORPH" ]]; then
  [[ "$ORPH" =~ ^ctdc-[a-z0-9-]+$ ]] || usage
  getent passwd "$ORPH" >/dev/null || { echo "no such account $ORPH" >&2; exit 65; }
  sudo -v
  KEEP_HASH="$(sudo cat "/home/${ORPH}/.config/ctdc/api-token" 2>/dev/null | sha256sum | cut -d' ' -f1)"
  [[ "$KEEP_HASH" != e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855 ]] \
    || { echo "expire: /home/${ORPH}/.config/ctdc/api-token is missing or empty; nothing changed" >&2; exit 66; }
  if (( EXEC )); then expire_others "$ORPH" apply; else expire_others "$ORPH" plan; fi
  exit 0
fi

[[ "$ACCT" =~ ^ctdc-[a-z0-9-]+$ && -n "$ACTIONS" && "$TIER" =~ ^(admin|shares|cert)$ ]] || usage
getent passwd "$ACCT" >/dev/null || { echo "no such account $ACCT" >&2; exit 65; }
DEST="/home/${ACCT}/.config/ctdc/api-token"
echo "plan: mint ${TIER} token for ${ACCT} scoped to: ${ACTIONS}"
echo "      deliver to ${DEST} (0600 ${ACCT}); never printed"
(( EXEC )) || { echo "plan only -- add --execute"; exit 0; }
sudo -v
TOK="$(gov_py "$ACCT" "$TIER" "$ACTIONS" <<'PYEOF'
import sys
from auth.auth import generate_token, _hash_token
from common import db
acct, tier, actions = sys.argv[1:4]
tok = generate_token(acct, tier, f"{acct}-api-scoped")
with db.conn() as c:
    c.execute("UPDATE auth_tokens SET allowed_actions = ? WHERE token_hash = ?", (actions, _hash_token(tok)))
sys.stdout.write(tok)
PYEOF
)"
[[ "$TOK" == ctdc_* ]] || { echo "mint failed" >&2; exit 4; }
sudo install -d -m 0700 -o "$ACCT" -g "$ACCT" "/home/${ACCT}/.config" "/home/${ACCT}/.config/ctdc"
printf '%s' "$TOK" | sudo install -m 0600 -o "$ACCT" -g "$ACCT" /dev/stdin "$DEST"
code=$(curl -s -o /dev/null -w '%{http_code}' -H @<(printf 'Authorization: Bearer %s\n' "$TOK") http://127.0.0.1:8000/admin/healthz)
KEEP_HASH="$(printf '%s' "$TOK" | sha256sum | cut -d' ' -f1)"
unset TOK
echo "minted and delivered to ${DEST}; probe /admin/healthz -> ${code} ($( [[ ",${ACTIONS}," == *",admin.healthz,"* ]] && echo 'want 200' || echo 'want 403 -- not in scope'))"
if (( KEEP_OLD )); then echo "rotation: --keep-old, the account's older tokens stay active"
else expire_others "$ACCT" apply; fi
