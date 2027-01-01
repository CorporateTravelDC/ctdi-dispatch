#!/usr/bin/env bash
# config/device-access/apply.sh -- 2026-11-28: install / remove the device-access firewall (docs/DEVICE_ACCESS.md).
# Run as root (sudo). Root never runs code from the checkout: the engine is copied to /usr/local/libexec/ctdc-devaccess/.
#
#   install [--owner USER]   copy the engine, write /etc/ctdc-devaccess/devaccess.conf from the example if missing,
#                            create the state directories (owned by USER, the operator, who runs the release gate),
#                            syntax-check the table, install + enable the timer and the path unit, run one pass
#                            (binds the root firewall ledger to this box first, and enables the boot-time table)
#   set KEY=VALUE            change one config key (validated by the installed copy); applied on the next pass
#   signers FILE             pin the approval signers (allowed_signers lines, public keys) the ledger re-verifies
#                            signed unlock / thaw / pass receipts against; make FILE with: device-release-gate.sh signers
#   edge-token               store the Tailscale API token for EDGE_EXPIRE (typed blind; root 0600; never echoed)
#   release HOST|TAG | thaw  drop a lock or a re-login hold (2026-12-06) / the lockdown from the root ledger by hand (sudo)
#   rebind                   after a deliberate move to new hardware: bind the ledger to this box
#   window captive|open HOST [--minutes N] [--allow D1,D2 | --all] [--lan IP] --reason "..."
#   window bypass HOST [--minutes N] [--lan IP] --reason "..." --i-understand-no-records
#   window travel HOST [--minutes N] [--lan IP] --reason "..."
#                            2027-01-01: a timed privacy window for ONE pinned device. captive: at most 10 minutes,
#                            no block by default. open: at most 30. bypass: at most 30, the WHOLE device outside the
#                            stack and every record on this box. travel: like bypass, at most 24 hours. The window
#                            policy (WINDOW_POLICY) decides who may have which; --override-policy is recorded.
#                            Closed by the minute pass at its end, or by hand:
#   window close HOST | window status | window policy (the resolved class of each pinned device, by tag)
#   status                   units and the last pass's report
#   remove                   stop the units and DELETE the table and the boot table (config, ledger, state kept)
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LIB=/usr/local/libexec/ctdc-devaccess
CONF=/etc/ctdc-devaccess/devaccess.conf
UNITS=(ctdc-devaccess.service ctdc-devaccess.timer ctdc-devaccess.path ctdc-devaccess-boot.service)
die() { echo "device-access: $*" >&2; exit 1; }
(( EUID == 0 )) || die "run as root (sudo)"
get() {   # the installed config's value, else the example's default (a key added after the config was written)
  local v; v="$(grep -m1 -E "^$1=" "$CONF" | cut -d= -f2- || true)"
  [[ -n "$v" ]] || v="$(grep -m1 -E "^$1=" "$HERE/devaccess.conf.example" | cut -d= -f2- || true)"
  printf '%s' "$v"
}

install_all() {
  local owner="${SUDO_USER:-root}"
  [[ "${1:-}" == --owner ]] && owner="$2"
  install -d -m 0755 -o root -g root "$LIB" /etc/ctdc-devaccess
  install -m 0755 -o root -g root "$HERE/device_access.py" "$LIB/device_access.py"
  [[ -f "$CONF" ]] || { install -m 0644 -o root -g root "$HERE/devaccess.conf.example" "$CONF"; echo "device-access: wrote $CONF"; }
  python3 "$LIB/device_access.py" status --conf "$CONF" >/dev/null || die "$CONF does not validate"
  install -d -m 0700 -o "$owner" -g "$owner" "$(get STATE_DIR)" "$(get STATE_DIR)/passes" "$(get STATE_DIR)/receipts" "$(get LOCK_DIR)"
  install -d -m 0700 -o "$owner" -g "$owner" "$(get STATE_DIR)/window-requests" "$(get STATE_DIR)/window-results"
  # 2027-01-01: the window policy template, only when none is there (never overwritten: it is the operator's file)
  if [[ ! -e "$(get WINDOW_POLICY)" ]]; then
    install -m 0644 -o root -g root "$HERE/window-policy.conf.example" "$(get WINDOW_POLICY)"
    echo "device-access: wrote $(get WINDOW_POLICY) (edit the device lines: every device is class default until then)"
  fi
  [[ -f "$(get LEDGER)" ]] || python3 "$LIB/device_access.py" bind --conf "$CONF" || die "could not bind the firewall ledger"
  local tmp; tmp="$(mktemp)"
  python3 "$LIB/device_access.py" render --conf "$CONF" > "$tmp" || { rm -f "$tmp"; die "could not render (is Tailscale up?)"; }
  nft -c -f "$tmp" || { rm -f "$tmp"; die "nft syntax check failed; nothing installed"; }
  rm -f "$tmp"
  local u; for u in "${UNITS[@]}"; do install -m 0644 -o root -g root "$HERE/$u" "/etc/systemd/system/$u"; done
  systemctl daemon-reload
  systemctl enable --now ctdc-devaccess.timer ctdc-devaccess.path >/dev/null 2>&1
  systemctl enable ctdc-devaccess-boot.service >/dev/null 2>&1
  systemctl start ctdc-devaccess.service || true
  status
}

set_key() {
  [[ "${1:-}" =~ ^([A-Z_]{2,40})=(.*)$ && "$1" != *$'\n'* ]] || die "set needs KEY=VALUE (one line)"
  local key="${BASH_REMATCH[1]}" tmp; tmp="$(mktemp)"
  { grep -v -E "^${key}=" "$CONF" || true; printf '%s\n' "$1"; } > "$tmp"
  python3 "$LIB/device_access.py" status --conf "$tmp" >/dev/null || { rm -f "$tmp"; die "$key: does not validate; unchanged"; }
  install -m 0644 -o root -g root "$tmp" "$CONF"; rm -f "$tmp"
  systemctl start ctdc-devaccess.service || true
  echo "device-access: $key set"
}

signers() {
  local f="${1:-}" tmp
  [[ -s "$f" ]] || die "signers needs a non-empty FILE of allowed_signers lines"
  grep -qvE '^[A-Za-z0-9_.@-]+ namespaces="corporatetraveldc-approval" (ssh-ed25519|sk-ssh-ed25519@openssh.com|ecdsa-sha2-nistp256|sk-ecdsa-sha2-nistp256@openssh.com) [A-Za-z0-9+/=]+( .*)?$' "$f" \
    && die "$f: every line must be one approval signer (name namespaces=\"corporatetraveldc-approval\" type key); unchanged"
  install -m 0644 -o root -g root "$f" "$(get SIGNERS)"
  echo "device-access: $(grep -c . "$(get SIGNERS)") approval signer(s) pinned"
  systemctl start ctdc-devaccess.service || true
}

edge_token() {
  local t
  [[ -t 0 ]] || die "edge-token reads from the terminal"
  read -r -s -p "   Tailscale API access token (not shown): " t; echo
  [[ "$t" =~ ^tskey-[A-Za-z0-9-]{8,}$ ]] || { t=""; die "that does not look like a tskey- token; unchanged"; }
  ( umask 077; printf '%s\n' "$t" > "$(get TS_API_TOKEN_FILE).tmp" ); t=""
  chown root:root "$(get TS_API_TOKEN_FILE).tmp"; chmod 0600 "$(get TS_API_TOKEN_FILE).tmp"
  mv -f "$(get TS_API_TOKEN_FILE).tmp" "$(get TS_API_TOKEN_FILE)"
  echo "device-access: token stored; turn the push on with: apply.sh set EDGE_EXPIRE=locked"
}

status() {
  local u; for u in "${UNITS[@]}"; do printf '   %-26s %s\n' "$u" "$(systemctl is-active "$u" 2>/dev/null || true)"; done
  python3 "$LIB/device_access.py" status --conf "$CONF" | sed 's/^/   /' || true
}

remove_all() {
  # 2027-01-01: a bypass or travel window has live rules in other tables; the minute pass must close it first
  if python3 "$LIB/device_access.py" window status --conf "$CONF" 2>/dev/null | grep -q '^OPEN'; then
    die "a privacy window is open: apply.sh window close HOST first (or wait for its end)"
  fi
  nft delete table inet ctdc_privwin 2>/dev/null || true
  systemctl disable --now ctdc-devaccess.timer ctdc-devaccess.path 2>/dev/null || true
  systemctl disable ctdc-devaccess-boot.service 2>/dev/null || true
  nft delete table inet ctdc_devaccess 2>/dev/null || true
  rm -f "$(get BOOT_TABLE)"
  local u; for u in "${UNITS[@]}"; do rm -f "/etc/systemd/system/$u"; done
  rm -rf "$LIB"; systemctl daemon-reload
  echo "device-access: removed; the table is gone (config and state kept)"
}

case "${1:-}" in
  install) shift; install_all "$@" ;;
  set) shift; set_key "${1:-}" ;;
  status) status ;;
  signers) shift; signers "${1:-}" ;;
  edge-token) edge_token ;;
  release) shift; [[ "${1:-}" =~ ^[A-Za-z0-9][A-Za-z0-9-]{0,62}$ ]] || die "release HOST"
           python3 "$LIB/device_access.py" release "$1" --conf "$CONF"; systemctl start ctdc-devaccess.service || true ;;
  thaw) python3 "$LIB/device_access.py" release --thaw --conf "$CONF"; systemctl start ctdc-devaccess.service || true ;;
  rebind) python3 "$LIB/device_access.py" bind --conf "$CONF"; systemctl start ctdc-devaccess.service || true ;;
  window) shift; rc=0
          python3 "$LIB/device_access.py" window "$@" --conf "$CONF" || rc=$?
          systemctl start ctdc-devaccess.service || true
          exit "$rc" ;;
  remove) remove_all ;;
  *) die "usage: apply.sh install [--owner USER] | set KEY=VALUE | signers FILE | edge-token | release HOST | thaw | rebind | window ... | status | remove" ;;
esac
