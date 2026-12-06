#!/usr/bin/env bash
# config/dnf-host/apply.sh -- host package maintenance (2026-12-06; docs/DNF_HOST.md). Run as root (sudo).
# Root never runs code from the checkout: the helper is copied to /usr/local/libexec/ctdc/.
#
#   install   kernel retention (installonly_limit=2, no Pi 4 kernel build), the tracked automatic.conf, the helper and
#             three timers (check every 6 h, apply daily, maintain daily); the stock dnf5-automatic.timer is disabled
#             because ctdc-dnf-apply replaces it. Shows the result.
#   remove    stop and remove the three timers and the helper, re-enable the stock dnf5-automatic.timer
#   status    timers, the retention settings and the helper's state file
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LIB=/usr/local/libexec/ctdc
UNITS="ctdc-dnf-check ctdc-dnf-apply ctdc-dnf-maintain"
die() { echo "dnf-host: $*" >&2; exit 1; }
(( EUID == 0 )) || die "run as root (sudo)"

status() {
  for u in $UNITS; do
    printf '   %-22s %s\n' "$u.timer" "$(systemctl show -p UnitFileState,ActiveState "$u.timer" | paste -sd' ')"
  done
  printf '   %-22s %s\n' dnf5-automatic.timer "$(systemctl show -p UnitFileState,ActiveState dnf5-automatic.timer | paste -sd' ')"
  echo "   installonly_limit: $(dnf config-manager --dump 2>/dev/null | awk -F' = ' '$1=="installonly_limit"{print $2}' | head -1)"
  echo "   kernel-rpi excludepkgs: $(dnf config-manager --dump kernel-rpi 2>/dev/null | awk -F' = ' '$1=="excludepkgs"{print $2}' | head -1)"
  [[ -x "$LIB/ctdc-dnf-host.py" ]] && python3 "$LIB/ctdc-dnf-host.py" status | sed 's/^/   /' || true
}

install_all() {
  dnf config-manager setopt installonly_limit=2
  dnf config-manager setopt "kernel-rpi.excludepkgs=kernel-rpi4*"
  [[ -f /etc/dnf/automatic.conf ]] && cp -p /etc/dnf/automatic.conf "/etc/dnf/automatic.conf.pre-ctdc-$(date -u +%Y%m%dT%H%MZ)"
  install -m 0644 -o root -g root "$HERE/automatic.conf" /etc/dnf/automatic.conf
  install -d -m 0755 -o root -g root "$LIB"
  install -m 0755 -o root -g root "$HERE/ctdc-dnf-host.py" "$LIB/ctdc-dnf-host.py"
  for u in $UNITS; do
    install -m 0644 -o root -g root "$HERE/systemd/$u.service" "/etc/systemd/system/$u.service"
    install -m 0644 -o root -g root "$HERE/systemd/$u.timer" "/etc/systemd/system/$u.timer"
  done
  command -v restorecon >/dev/null && restorecon -F "$LIB/ctdc-dnf-host.py" /etc/dnf/automatic.conf /etc/systemd/system/ctdc-dnf-* 2>/dev/null || true
  systemctl daemon-reload
  systemctl disable --now dnf5-automatic.timer >/dev/null 2>&1 || true
  for u in $UNITS; do systemctl enable --now "$u.timer" >/dev/null; done
  status
}

remove_all() {
  for u in $UNITS; do
    systemctl disable --now "$u.timer" >/dev/null 2>&1 || true
    rm -f "/etc/systemd/system/$u.service" "/etc/systemd/system/$u.timer"
  done
  rm -f "$LIB/ctdc-dnf-host.py"
  systemctl daemon-reload
  systemctl enable --now dnf5-automatic.timer >/dev/null 2>&1 || true
  echo "dnf-host: removed; the stock dnf5-automatic.timer is back (installonly_limit and the Pi 4 exclude stay)"
}

case "${1:-}" in
  install) install_all ;;
  remove)  remove_all ;;
  status)  status ;;
  *) die "usage: $0 install|remove|status" ;;
esac
