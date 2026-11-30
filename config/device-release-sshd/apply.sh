#!/usr/bin/env bash
# config/device-release-sshd/apply.sh -- 2026-11-29: the release gate's own sshd (docs/DEVICE_RELEASE_SSHD.md).
# Run as root (sudo). Root never runs code from the checkout: release_sshd.py is copied to /usr/local/libexec/.
#
#   install [--owner USER]   copy the helper, the sshd config and the unit; label PORT as ssh_port_t for SELinux; take
#                            the gate lines (only) from USER's authorized_keys into the root key list; check; start
#   add HOST                 paste HOST's public key line when asked. Each device holds at most ONE file key (a new one
#                            replaces it) and TWO FIDO keys (YubiKeys or other FIDO2 keys, told apart by their comment)
#   remove HOST [file|fido|COMMENT]   drop that device's release keys: all, one kind, or the key with that comment
#   sync [--owner USER]      copy the gate lines (only) from USER's authorized_keys again; ordinary keys never copy
#   status                   the unit, the listen addresses, and which devices have a release key (no key material)
#   remove                   stop and remove the unit and the config (the key list and the port label are kept)
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LIB=/usr/local/libexec/ctdc-release-sshd
ETC=/etc/ctdc-release-sshd
PORT=2242
UNIT=ctdc-release-sshd.service
OWNER=corporatetraveldc
KEYS="$ETC/keys/$OWNER"
die() { echo "release-sshd: $*" >&2; exit 1; }
(( EUID == 0 )) || die "run as root (sudo)"
helper() { python3 "$LIB/release_sshd.py" "$@"; }
owner_keys() { local h; h="$(getent passwd "$OWNER" | cut -d: -f6)"; [[ -n "$h" ]] || die "no account $OWNER"; printf '%s/.ssh/authorized_keys' "$h"; }

label_port() {
  if semanage port -l 2>/dev/null | awk '$1=="ssh_port_t" && $2=="tcp"' | grep -qE "(^|[ ,])${PORT}(,|$)"; then
    return 0
  fi
  semanage port -a -t ssh_port_t -p tcp "$PORT" 2>/dev/null || semanage port -m -t ssh_port_t -p tcp "$PORT"
  echo "release-sshd: tcp/$PORT labelled ssh_port_t"
}

do_sync() {
  local src; src="$(owner_keys)"
  [[ -f "$src" ]] || { echo "release-sshd: $src not found; no gate lines to copy"; return 0; }
  helper sync "$src" "$KEYS"
}

install_all() {
  [[ "${1:-}" == --owner ]] && { OWNER="${2:?--owner USER}"; KEYS="$ETC/keys/$OWNER"; }
  [[ "$OWNER" == corporatetraveldc ]] || die "the sshd config allows only corporatetraveldc; change AllowUsers and the unit too"
  install -d -m 0755 -o root -g root "$LIB" "$ETC" "$ETC/keys"
  install -m 0755 -o root -g root "$HERE/release_sshd.py" "$LIB/release_sshd.py"
  install -m 0644 -o root -g root "$HERE/sshd_config" "$ETC/sshd_config"
  install -m 0644 -o root -g root "$HERE/ctdc-release-sshd.service" "/etc/systemd/system/$UNIT"
  [[ -f "$KEYS" ]] || install -m 0644 -o root -g root /dev/null "$KEYS"
  command -v restorecon >/dev/null && restorecon -RF "$ETC" "$LIB" "/etc/systemd/system/$UNIT" 2>/dev/null || true
  label_port
  do_sync
  helper listen "$ETC/listen.conf" "$PORT" || die "no tailnet address: is tailscaled up?"
  sshd -t -f "$ETC/sshd_config" || die "the sshd config does not validate; nothing started"
  systemctl daemon-reload
  systemctl enable "$UNIT" >/dev/null 2>&1
  systemctl reset-failed "$UNIT" 2>/dev/null || true
  systemctl restart "$UNIT"
  sleep 2
  status
}

add_key() {
  local host="${1:-}" k
  [[ "$host" =~ ^[A-Za-z0-9][A-Za-z0-9-]{0,62}$ ]] || die "add needs the device's tailnet name"
  helper known "$host" || die "$host is not a device on the tailnet. Use the device's own tailnet name; a laptop's FIDO
              key and file key both go under that one name (a new key replaces only the same kind)"
  read -r -p "public key line for $host: " k </dev/tty
  printf '%s\n' "$k" | helper add "$host" "$KEYS"
  k=""
}

status() {
  printf '   %-26s %s\n' "$UNIT" "$(systemctl is-active "$UNIT" 2>/dev/null || true)"
  printf '   %-26s %s\n' "listening on tcp/$PORT" "$(ss -ltnH "sport = :$PORT" 2>/dev/null | wc -l) tailnet address(es)"
  printf '   %-26s %s\n' "port label" "$(semanage port -l 2>/dev/null | awk '$1=="ssh_port_t" && $2=="tcp"' | grep -qE "(^|[ ,])${PORT}(,|$)" && echo "ssh_port_t" || echo MISSING)"
  echo "   release keys:"
  helper check "$KEYS" | sed 's/^/     /' || true
}

remove_all() {
  systemctl disable --now "$UNIT" 2>/dev/null || true
  rm -f "/etc/systemd/system/$UNIT" "$ETC/sshd_config" "$ETC/listen.conf"
  systemctl daemon-reload
  echo "release-sshd: stopped and removed (kept: $ETC/keys, the tcp/$PORT label; semanage port -d -p tcp $PORT drops it)"
}

case "${1:-}" in
  install) shift; install_all "$@" ;;
  add) shift; add_key "$@" ;;
  sync) shift; [[ "${1:-}" == --owner ]] && { OWNER="${2:?}"; KEYS="$ETC/keys/$OWNER"; }; do_sync ;;
  status) status ;;
  remove)
    if [[ -n "${2:-}" ]]; then
      [[ "$2" =~ ^[A-Za-z0-9][A-Za-z0-9-]{0,62}$ ]] || die "remove HOST [file|fido|COMMENT], or remove alone for the whole service"
      if [[ -n "${3:-}" ]]; then helper remove "$2" "$3" "$KEYS"; else helper remove "$2" "$KEYS"; fi
    else
      remove_all
    fi ;;
  *) die "usage: apply.sh install [--owner USER] | add HOST | remove HOST [file|fido|COMMENT] | sync [--owner USER] | status | remove" ;;
esac
