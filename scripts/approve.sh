#!/usr/bin/env bash
# scripts/approve.sh -- a HUMAN approves or denies one pending request by
# signing its exact content (Wave 2, 2026-10-04). Nothing else allows: the
# phone push only notifies and offers Deny.
#
#   approve.sh list                       pending requests (sudo, council, council-close)
#   approve.sh show  <id>                 the full request, exactly what you would sign
#   approve.sh allow <id>                 show, confirm, sign with YOUR approval key, submit
#   approve.sh deny  <id>                 same, deny
#   approve.sh message <id> allow|deny    print the canonical text only (off-box signing:
#                                         ssh-keygen -Y sign -f KEY -n corporatetraveldc-approval < msg > msg.sig)
#   approve.sh submit  <id> allow|deny <msg.sig>   submit an off-box signature
#   approve.sh withdraw <id>              REQUESTER only: withdraw your own pending request
#                                         (signed with your board key; no approval key needed)
#
# Approval key: $APPROVE_KEY, default ~/.ssh/<you>_approver_ed25519 --
# passphrase-protected (scripts/approver-ctl.sh refuses to register one that
# isn't). ssh-keygen asks for the passphrase on your terminal; that typed
# passphrase is the human step an agent cannot perform.
# The canonical text is rebuilt HERE from the command this script displays
# (sha256 computed locally), so what you read is what you sign:
#   corporatetraveldc-approval v2 / id / action / kind / requester /
#   expires_at / command-sha256 / pattern-sha256 / reason-sha256
#                                       (common/governance.py approval_canonical)
# SUPERSEDED 2026-10-07: v1 (no pattern/reason lines -- the reason you read was not signed)
set -euo pipefail
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BASE="${BOARD_API_BASE:-http://127.0.0.1:8000}"
NS=corporatetraveldc-approval
ME="$(id -un)"
KEY="${APPROVE_KEY:-$HOME/.ssh/${ME}_approver_ed25519}"
usage() { sed -n '2,26p' "$0" | sed 's/^# \{0,1\}//'; exit 64; }

signed_get() {   # PATH -> body on stdout; non-200 is fatal
  local out code
  out="$("${REPO_ROOT}/scripts/board-sign.sh" GET "$1" --send)"
  code="$(printf '%s\n' "$out" | tail -1 | awk '{print $2}')"
  [[ "$code" == 200 ]] || { printf '%s\n' "$out" >&2; echo "approve: GET $1 -> HTTP ${code}" >&2; exit 1; }
  printf '%s\n' "$out" | sed '$d'
}

# REQ_JSON in the environment (never argv) -> fields / canonical text
req_py() { REQ_JSON="$1" python3 - "${@:2}" <<'PYEOF'
import hashlib, json, os, sys, time
r = json.loads(os.environ["REQ_JSON"])
mode = sys.argv[1]
def _when(ts):
    # UTC + ET together (operator rule 2026-10-06); the host runs in UTC.
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo
    u = datetime.fromtimestamp(ts, timezone.utc)
    return f"{u:%Y-%m-%d %H:%MZ} / {u.astimezone(ZoneInfo('America/New_York')):%H:%M ET}"


def explain(r):
    """2026-10-11 (operator): every approval states WHAT it is, WHY it exists,
    and what APPROVE / DENY each do -- like the ntfy notices -- so nobody signs
    an opaque id. Display only: the signed canonical text is unchanged."""
    kind = r.get("kind") or "sudo"
    try:
        c = json.loads(r.get("command") or "")
    except ValueError:
        c = {}
    c = c if isinstance(c, dict) else {}
    left = max(0, int(r["expires_at"] - time.time()))
    ua = (c.get("ua") or "")
    dev = ("Linux x86_64 (laptop/desktop)" if "X11; Linux x86_64" in ua else "Android" if "Android" in ua
           else "iPhone/iPad" if ("iPhone" in ua or "iPad" in ua) else "Windows" if "Windows" in ua
           else "macOS" if "Mac OS X" in ua else (ua[:60] or "unknown"))
    what = {
        "console-login": (f"An operator CONSOLE sign-in from a browser on {dev}.",
                          "Approve ONLY if you just started a console sign-in from that device; otherwise DENY (someone else is trying to open the console).",
                          "APPROVE: that browser session gets the operator console. DENY: the sign-in fails; nothing else changes."),
        "connector-link": ("An agent connector (OAuth client) asking to be linked to an agent account.",
                           "Approve only if you are linking that connector right now.",
                           "APPROVE: the connector can act as that agent, within its scopes. DENY: no link."),
        # 2026-12-13: was "hold (freeze) ... the connector stops working until thawed" -- the opposite of what a hold
        # does (common.agent_gateway.on_approval_resolved: status held, refresh grant kept open to the hold's end).
        "connector-hold": (f"A HOLD on agent connector {c.get('connector')!r} ({c.get('account')}): keep our side of its link open"
                           f" until {time.strftime('%Y-%m-%d %H:%MZ', time.gmtime(c['hold_until'])) if c.get('hold_until') else '?'}.",
                           "Approve if you want this agent's link to survive a quiet spell or a vendor outage without a re-link.",
                           "APPROVE: the session is held (never marked dormant) and its refresh grant stays valid to that date; "
                           "the agent keeps working as soon as the vendor calls again. DENY: no hold; after a quiet spell the "
                           "session goes dormant, and once its refresh grant idles out the vendor must re-link."),
        # 2026-12-13: thaw only unfreezes; kill-all also revoked every connection and disabled every connector
        # (common.agent_gateway.kill_all), and nothing re-enables them.
        "gateway-thaw": ("A request to thaw the agent gateway kill switch.", "Recovery after a freeze; only if the cause is resolved.",
                         "APPROVE: the gateway answers again, but every connector stays disabled and every vendor must "
                         "re-link (agent-gateway.sh enable SLUG, then a signed connector-link). DENY: the gateway stays frozen."),
        "withheld-pass": (f"A WITHHELD-CATEGORY PASS ({', '.join(c.get('categories') or [])}) for device {c.get('device')!r}, {c.get('hours')} h, issued by {c.get('issued_by')}.",
                          "Approve ONLY if you just ran withheld.sh issue for that device; the pass shows privileged aircraft / trains / vessels on that screen.",
                          "APPROVE: the pairing code works for 10 minutes, once, and the device sees those categories until the pass expires or is revoked. DENY: no pass."),
        "withheld-master": (f"A MASTER WITHHELD TOKEN (every category, present and future) for device {c.get('device')!r}, {c.get('hours')} h, holder {c.get('issued_by')}.",
                            "Approve ONLY if you just ran withheld.sh master yourself and already GPG-signed it; admin humans only.",
                            "APPROVE: after its GPG signature verifies, the pairing code works once within 10 minutes. Any lockdown or kill wipes it. DENY: no token."),
        "withheld-thaw": ("A request to thaw the withheld-category kill switch.", "Recovery after withheld.sh off or a lockdown; only if the cause is resolved.",
                          "APPROVE: passes can be issued and a master minted again (old ones stay revoked or wiped). DENY: every category stays withheld from every caller."),
        "council": (f"A {(c.get('mode') or 'council')} convene on {c.get('subject')!r}, participants "
                    f"{', '.join(p.get('account', '?') for p in (c.get('participants') or []))}.",
                    "Agents debate and draft only; nothing is published.",
                    "APPROVE: the council goes active until its deadline. DENY: nothing happens."),
        "council-close": ("A request to CLOSE a council.", "Ends contributions.",
                          "APPROVE: the council closes and further contributions are refused. DENY: it stays open."),
        "backup-sync": ("The WEEKLY BACKUP SYNC gate: the encrypted Borg repository on the USB stick may sync to Proton for the next 7 days.",
                        "Approve if you expect the nightly backup to keep its off-box copy current this week.",
                        "APPROVE: the nightly run syncs to Proton for 7 days. DENY or ignore: backups stay on the stick only; nothing on Proton is changed or deleted."),
        "captive-portal-release": (f"A CAPTIVE-PORTAL RELEASE for one device the DNS leak watch is holding: {r.get('command_pattern')}.",
                                   "Approve only if you know why that device left the tunnel (a hotel or airport Wi-Fi login page you passed) and it is back on the tunnel now.",
                                   "APPROVE: the next leak-watch run (within about 3 minutes) lifts the hold on that one device. DENY or let it expire: the hold stays until the device passes the connection check on its own."),
        "device-access": (f"DEVICE ACCESS to the box over Tailscale: {r.get('command_pattern')} (thaw = end the device lockdown; unlock-<host> = lift one device's lock; pass-<host> = full access for one device during the lockdown).",
                          "Approve only if you started this yourself, for exactly this device or for the thaw.",
                          "APPROVE: within about a minute the box's device-access firewall applies it. DENY or let it expire: nothing changes; locked stays locked."),
        # (operator 2026-11-27)
        "radio-tx": (f"An ATTENDED AMATEUR TRANSMIT session: call sign {c.get('callsign')}, unit {c.get('unit')}, {c.get('band')} {c.get('mode')}, {c.get('minutes')} min from when you sign.",
                     "Approve ONLY if you are at the radio as control operator right now, for exactly this call sign, band and mode. The call sign was checked against the FCC ULS data when this was requested and is checked again when you sign and when the unit starts.",
                     "APPROVE: that unit may key the transmitter until the session ends; identify every 10 minutes and at the end (47 CFR 97.119), no encryption (97.113(a)(4)). DENY: nothing transmits."),
        "liveness": (f"Liveness switch authority under an OFFLINE LOCKDOWN: {r.get('command_pattern')}.",
                     "Approve only during a compromise lockdown you started, for exactly this account and action; online, the switch needs no approval.",
                     "APPROVE: the next liveness run may make that account inert (or reactivate it) while offline, within 12 h of the lockdown start. DENY: the action stays held."),
        # (operator 2026-12-23) scripts/vault-master-promote.py: one batch of filed entries for one vault master
        "ledger-promote": (f"A VAULT MASTER PROMOTION: {r.get('command_pattern')}. The entries listed below are appended, verbatim, to the end of that master.",
                           "Read the entry list below (ids and headings). Approve if they belong in the master; to leave one out, deny and run vault-master-promote.py drop --id <id>.",
                           "APPROVE: the next sentinel run (within 3 h) appends exactly these entries; nothing in the master is edited or removed. DENY: they stay filed as contributions, out of the master, and are not asked again."),
        # (operator 2026-12-24) scripts/licence-issue.py: one CTDI Dispatch licence key or refresh token
        "licence-issue": (f"A LICENCE ISSUE: {r.get('command_pattern')}. The text below names the holder, class, term, capabilities and machine fingerprint.",
                          "Read the holder, the class and the use statement. Approve only if the use matches the class and a check-in (if listed) passed its tamper checks.",
                          "APPROVE: licence-issue.py may write exactly this key or refresh token once; you send it by email. DENY or let it expire: nothing is issued."),
        # (operator 2026-12-31) common/slice_overcap.py: agent slice changes over the caps (50 a day, 10 an hour)
        "slice-overcap": (f"AN OVER-CAP BATCH of agent changes: {r.get('command_pattern')}. The text below lists every change in it, one per line.",
                          "Read every line. Approve only if you want all of them; scripts/slice-approve.sh sign already checked your GPG signature over this exact text.",
                          "APPROVE: the applier takes exactly these changes (it checks the GPG signature again and every normal rule still applies). DENY or let it expire: none of them is applied."),
        "sudo": ("A privileged (sudo) command on the host.", "Read the exact command below before signing.",
                 "APPROVE: that exact command may run once. DENY: it does not run."),
        # (operator 2026-10-16)
        "board-gate": (f"Cowork's board-write token gate: {r.get('command_pattern')} -- a courtesy GATE reply on the Cowork board, requested by {r.get('requester') or 'the board'}.",
                       "Low stakes: it only posts GATE: APPROVED or GATE: DENIED back to the token-gate thread so Cowork can refresh its own board-write token. It authorizes nothing the server enforces (the weekly presence attestation is separate and cannot be satisfied here).",
                       "APPROVE: the next board sweep posts GATE: APPROVED. DENY or let it expire: it posts GATE: DENIED."),
    }.get(kind, (f"An approval of kind {kind!r}.", "No plain-language template for this kind yet: read the request below.", ""))
    print("--- what this is ---\n" + what[0] + "\n--- why / when to approve ---\n" + what[1]
          + ("\n--- effect ---\n" + what[2] if what[2] else "")
          + f"\n--- requested {_when(r['created_at']) if r.get('created_at') else '?'}; expires {_when(r['expires_at'])} ({left // 60}m {left % 60}s left)")


if mode == "show":
    print(f"id:         {r['id']}\nkind:       {r.get('kind') or 'sudo'}\nstatus:     {r['status']}\n"
          f"requester:  {r.get('requester') or '-'}\npattern:    {r.get('command_pattern')}\n"
          f"expires:    {_when(r['expires_at'])}\n"
          f"reasoning:  {r.get('reasoning') or ''}")
    explain(r)
    print("--- exact command / request (what you sign) ---")
    cmd = r.get("command") or ""
    try:
        print(json.dumps(json.loads(cmd), indent=2, sort_keys=True))
    except ValueError:
        print(cmd)
    print("--- sha256: " + hashlib.sha256(cmd.encode()).hexdigest())
    if r.get("status") in ("withdrawn", "expired", "denied", "allowed"):
        print(f"--- this request is {r['status'].upper()}: nothing left to sign")
elif mode == "status":
    print(r["status"])
elif mode == "canonical":
    action = sys.argv[2]
    h = lambda v: hashlib.sha256((v or "").encode()).hexdigest()
    sys.stdout.write("\n".join([
        "corporatetraveldc-approval v2", f"id: {r['id']}", f"action: {action}",
        f"kind: {r.get('kind') or 'sudo'}", f"requester: {r.get('requester') or '-'}",
        f"expires_at: {int(r['expires_at'])}",
        "command-sha256: " + h(r.get("command")),
        "pattern-sha256: " + h(r.get("command_pattern")),
        "reason-sha256: " + h(r.get("reasoning"))]))
elif mode == "list":
    for p in r.get("pending", []):
        left = int(p["expires_at"] - time.time())
        print(f"{p['id']}  {p.get('kind') or 'sudo':<13} {p.get('requester') or '-':<22} {left//60:>4}m left  {p.get('command_pattern')}")
    if not r.get("pending"):
        print("(nothing pending)")
PYEOF
}

submit() {   # id action armored-sig-file
  local sig body
  sig="$(base64 -w0 < "$3")"
  body="$(SIG="$sig" python3 - "$2" "$ME" <<'PYEOF'
import json, os, sys
print(json.dumps({"action": sys.argv[1], "signer": sys.argv[2], "signature": os.environ["SIG"]}))
PYEOF
)"
  printf '%s' "$body" | curl -sS -X POST "${BASE}/api/v1/approvals/$1/resolve" -H 'Content-Type: application/json' \
      --data-binary @- -w '\nHTTP %{http_code}\n'
}

CMD="${1:-}"; ID="${2:-}"
[[ -z "$ID" || "$ID" =~ ^[0-9a-f-]{36}$ ]] || { echo "approve: '${ID}' is not a request id" >&2; exit 64; }
case "$CMD" in
  list) req_py "$(signed_get /api/v1/approvals)" list ;;
  show) [[ -n "$ID" ]] || usage; req_py "$(signed_get "/api/v1/approvals/${ID}")" show ;;
  message)
    ACT="${3:-}"; [[ -n "$ID" && "$ACT" =~ ^(allow|deny)$ ]] || usage
    req_py "$(signed_get "/api/v1/approvals/${ID}")" canonical "$ACT"; echo ;;
  submit)
    ACT="${3:-}"; SIGF="${4:-}"; [[ -n "$ID" && "$ACT" =~ ^(allow|deny)$ && -r "$SIGF" ]] || usage
    submit "$ID" "$ACT" "$SIGF" ;;
  withdraw)
    [[ -n "$ID" ]] || usage
    req_py "$(signed_get "/api/v1/approvals/${ID}")" show
    tmp="$(mktemp -d)"; trap 'rm -rf "$tmp"' EXIT; printf '{}' > "$tmp/body.json"
    out="$("${REPO_ROOT}/scripts/board-sign.sh" POST "/api/v1/approvals/${ID}/withdraw" "$tmp/body.json" --send)"
    printf '%s\n' "$out" ;;
  allow|deny)
    [[ -n "$ID" ]] || usage
    [[ -f "$KEY" ]] || { echo "approve: no approval key at ${KEY} (APPROVE_KEY=...; register one with scripts/approver-ctl.sh)" >&2; exit 66; }
    if ssh-keygen -y -P '' -f "$KEY" >/dev/null 2>&1; then
      echo "approve: ${KEY} has NO passphrase -- refusing (an agent running as ${ME} could use it). ssh-keygen -p -f ${KEY}" >&2; exit 66
    fi
    REQ="$(signed_get "/api/v1/approvals/${ID}")"
    req_py "$REQ" show
    [[ "$(req_py "$REQ" status)" == pending ]] || { echo "approve: request is not pending" >&2; exit 1; }
    [[ -t 0 ]] || { echo "approve: needs an interactive terminal (a human)" >&2; exit 1; }
    read -r -p "Type ${CMD^^} to sign this exact request as ${ME}: " ans
    [[ "$ans" == "${CMD^^}" ]] || { echo "approve: not confirmed -- nothing signed"; exit 1; }
    tmp="$(mktemp -d)"; trap 'rm -rf "$tmp"' EXIT
    req_py "$REQ" canonical "$CMD" > "$tmp/msg"
    ssh-keygen -Y sign -f "$KEY" -n "$NS" < "$tmp/msg" > "$tmp/msg.sig"
    submit "$ID" "$CMD" "$tmp/msg.sig" ;;
  *) usage ;;
esac
