#!/usr/bin/env bash
# config/pihole-actions/apply.sh -- install the root side of the scoped Pi-hole actions (2026-12-30, operator).
#
#   sudo config/pihole-actions/apply.sh install        the applier, its units (timer every 2 min), protected.conf
#   sudo config/pihole-actions/apply.sh token FILE     install the applier's token from FILE (0600, root only)
#   sudo config/pihole-actions/apply.sh status         the units and the last run
#   sudo config/pihole-actions/apply.sh remove         stop and remove the applier (config, token and state kept)
#
# The token is minted by the relay with scope pihole.request.apply only (it reads the queue and writes outcomes; it
# cannot ask for a change). Every path below can be moved by its PHA_ variable for a rehearsal.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LIB="${PHA_LIB:-/usr/local/libexec/ctdc-pihole-actions}"
ETC="${PHA_ETC:-/etc/ctdc-pihole-actions}"
UNITDIR="${PHA_UNITDIR:-/etc/systemd/system}"
STATE="${PHA_STATE:-/var/lib/ctdc-pihole-actions}"
SYSTEMCTL="${PHA_SYSTEMCTL:-systemctl}"
UNITS=(ctdc-pihole-actions.service ctdc-pihole-actions.timer)
die() { echo "pihole-actions: $*" >&2; exit 1; }

install_all() {
  install -d -m 0755 "$LIB"
  install -d -m 0700 "$ETC" "$STATE"
  install -m 0755 "$HERE/applier.py" "$LIB/applier.py"
  install -m 0644 "$HERE/public_suffixes.py" "$LIB/public_suffixes.py"
  [[ -f "$ETC/protected.conf" ]] || install -m 0600 "$HERE/protected.conf.example" "$ETC/protected.conf"
  local u; for u in "${UNITS[@]}"; do install -m 0644 "$HERE/$u" "$UNITDIR/$u"; done
  install_approvers
  "$SYSTEMCTL" daemon-reload
  "$SYSTEMCTL" enable --now ctdc-pihole-actions.timer >/dev/null 2>&1
  echo "pihole-actions: installed ($LIB); timer enabled"
}

# 2026-12-31 (operator): the human keys whose GPG signature lets a change over the caps apply. From the signed tree:
# the deployment's pinned owner key (the root-owned pin first, else security/signing.env; the key itself is
# security/trusted-signing-key.pub.asc), then each `account FPR` line of security/slice-approvers.conf with its key in
# security/slice-approvers/<account>.asc (other humans, for the public version). The agent signing key never counts.
# The set is rebuilt on every install, so a removed approver is gone at once.
install_approvers() {
  local root d pin agent fpr acct
  root="$(cd "$HERE/../.." && pwd)"; d="$ETC/approvers"
  install -d -m 0700 "$d"
  rm -f "$d"/*.asc "$d/approvers.conf.new"
  : > "$d/approvers.conf.new"
  pin="${PHA_SIGNING_PIN:-/etc/corporatetraveldc/signing-pin}"
  [[ -f "$pin" && "$(stat -c %u "$pin")" == 0 ]] || pin="$root/security/signing.env"
  fpr="$(grep -m1 '^SIGNING_KEY_FINGERPRINT=' "$pin" 2>/dev/null | cut -d= -f2- | tr -cd 'A-Fa-f0-9' | tr a-f A-F || true)"
  agent="$(grep -m1 '^AGENT_SIGNING_KEY_FINGERPRINT=' "$root/security/signing.env" 2>/dev/null | cut -d= -f2- | tr -cd 'A-Fa-f0-9' | tr a-f A-F || true)"
  if [[ ${#fpr} -eq 40 && "$fpr" != "$agent" && -f "$root/security/trusted-signing-key.pub.asc" ]]; then
    install -m 0600 "$root/security/trusted-signing-key.pub.asc" "$d/owner.asc"
    echo "owner $fpr" >> "$d/approvers.conf.new"
  fi
  if [[ -f "$root/security/slice-approvers.conf" ]]; then
    for acct in $(awk '!/^[[:space:]]*#/ && NF == 2 && $1 ~ /^[a-z0-9][a-z0-9-]*$/ && $2 ~ /^[0-9A-Fa-f]{40}$/ {print $1 ":" toupper($2)}' "$root/security/slice-approvers.conf"); do
      fpr="${acct#*:}"; acct="${acct%%:*}"
      [[ "$acct" != owner && "$fpr" != "$agent" && -f "$root/security/slice-approvers/$acct.asc" ]] || continue
      install -m 0600 "$root/security/slice-approvers/$acct.asc" "$d/$acct.asc"
      echo "$acct $fpr" >> "$d/approvers.conf.new"
    done
  fi
  chmod 0600 "$d/approvers.conf.new"; mv -f "$d/approvers.conf.new" "$d/approvers.conf"
  echo "pihole-actions: $(wc -l < "$d/approvers.conf") human approver key(s) installed for over-cap batches"
}

install_token() {
  local f="${1:-}"
  [[ -f "$f" && -s "$f" ]] || die "token FILE: a non-empty file is needed"
  grep -q -E '^ctdc_[A-Za-z0-9_-]+$' "$f" || die "token FILE: not a dispatch token"
  install -d -m 0700 "$ETC"
  install -m 0600 "$f" "$ETC/token"
  echo "pihole-actions: token installed ($ETC/token, 0600)"
}

status() {
  local u; for u in "${UNITS[@]}"; do printf '   %-30s %s\n' "$u" "$("$SYSTEMCTL" is-active "$u" 2>/dev/null || true)"; done
  [[ -f "$ETC/token" ]] && echo "   token: present" || echo "   token: MISSING"
  [[ -f "$STATE/last.json" ]] && sed 's/^/   /' "$STATE/last.json" || echo "   no run yet"
}

remove_all() {
  "$SYSTEMCTL" disable --now ctdc-pihole-actions.timer 2>/dev/null || true
  local u; for u in "${UNITS[@]}"; do rm -f "$UNITDIR/$u"; done
  rm -rf "$LIB"; "$SYSTEMCTL" daemon-reload
  echo "pihole-actions: removed (config, token and state kept in $ETC and $STATE)"
}

case "${1:-}" in
  install) install_all ;;
  token) shift; install_token "${1:-}" ;;
  status) status ;;
  remove) remove_all ;;
  *) sed -n '2,10p' "$0" | sed 's/^# \{0,1\}//'; exit 2 ;;
esac
exit 0
