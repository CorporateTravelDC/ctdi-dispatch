#!/usr/bin/env bash
# config/sshd-pq/apply.sh -- 2026-12-06 (operator, post-quantum; docs/PQ_CRYPTO.md): hybrid-only key exchange for the
# system sshd. Run as root (sudo). Only a config file is installed; root runs nothing from the checkout afterwards.
#
#   install   copy 40-ctdc-pq.conf into /etc/ssh/sshd_config.d/, validate the whole config (sshd -t), check that the
#             effective settings (sshd -T) are the pinned ones, then reload sshd (open sessions stay up). Any failure
#             removes the file again and leaves sshd as it was.
#   remove    take the file out, validate, reload (back to the system crypto policy)
#   status    the effective kexalgorithms / ciphers / macs, and whether the file is installed
# Tailscale SSH answers port 22 on the tailnet addresses and is not affected by any of this.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC="$HERE/40-ctdc-pq.conf"
DEST=/etc/ssh/sshd_config.d/40-ctdc-pq.conf
UNIT=sshd.service
die() { echo "sshd-pq: $*" >&2; exit 1; }
(( EUID == 0 )) || die "run as root (sudo)"

want() { awk -v k="$1" 'tolower($1)==k {print tolower($1) " " $2}' "$SRC"; }
# protocol markers (ext-info-*, kex-strict-*) are not algorithms; ignore them if sshd -T lists them
have() {
  sshd -T 2>/dev/null | awk -v k="$1" '$1==k {
    n = split($2, a, ","); out = ""
    for (i = 1; i <= n; i++) if (a[i] !~ /^(ext-info-|kex-strict-)/) out = out (out == "" ? "" : ",") a[i]
    print $1 " " out }'
}

status() {
  if [[ -f "$DEST" ]]; then
    cmp -s "$SRC" "$DEST" && echo "sshd-pq: $DEST installed (matches the tracked file)" \
                          || echo "sshd-pq: $DEST installed but DIFFERS from the tracked file"
  else
    echo "sshd-pq: $DEST not installed (system crypto policy applies)"
  fi
  for k in kexalgorithms ciphers macs; do echo "  $(have "$k")"; done
}

reload() {
  sshd -t || return 1
  if systemctl is-active --quiet "$UNIT"; then
    systemctl reload "$UNIT"
  else
    echo "sshd-pq: $UNIT is not running; nothing reloaded"
  fi
}

install_pq() {
  [[ -f "$SRC" ]] || die "$SRC missing"
  [[ -d /etc/ssh/sshd_config.d ]] || die "/etc/ssh/sshd_config.d missing"
  install -m 0600 -o root -g root "$SRC" "$DEST"
  command -v restorecon >/dev/null && restorecon -F "$DEST" 2>/dev/null || true
  if ! sshd -t; then
    rm -f "$DEST"
    die "the sshd config does not validate with the file; removed it, sshd untouched"
  fi
  local k bad=0
  for k in kexalgorithms ciphers macs; do
    if [[ "$(have "$k")" != "$(want "$k")" ]]; then
      echo "sshd-pq: effective $k is not the pinned one (an earlier include sets it):" >&2
      echo "  want: $(want "$k")" >&2
      echo "  have: $(have "$k")" >&2
      bad=1
    fi
  done
  if (( bad )); then
    rm -f "$DEST"
    die "removed the file; sshd untouched"
  fi
  reload || { rm -f "$DEST"; die "reload failed; removed the file"; }
  status
}

remove_pq() {
  rm -f "$DEST"
  reload || die "sshd -t failed after removal; check /etc/ssh/sshd_config.d by hand"
  status
}

case "${1:-}" in
  install) install_pq ;;
  remove)  remove_pq ;;
  status)  status ;;
  *) die "usage: $0 install|remove|status" ;;
esac
