#!/usr/bin/env bash
# config/app-shape/apply.sh -- 2026-12-31: install, configure and remove app shape (README.md). Run as root.
#   apply.sh init-conf --family NAME --clients A[,B] --ranges NET[,NET] --group G [--cap] [--force]
#   apply.sh install          copy the code and units, reload systemd (the conf must exist)
#   apply.sh enable           enable and start the timer, run once now
#   apply.sh cap on|off       set CAP in the conf; the table follows at the next run (or `systemctl start` now)
#   apply.sh status           the report summary and the timer state
#   apply.sh remove [--purge] stop and remove the units and the nft table (--purge also removes conf and reports)
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LIB=/usr/local/libexec/ctdc-appshape
CONF=/etc/ctdc-appshape/appshape.conf
UNITS=(ctdc-appshape.service ctdc-appshape.timer)
die() { echo "app-shape: $*" >&2; exit 1; }
(( EUID == 0 )) || die "run as root (sudo)"

copy_lib() {
  install -d -m 0755 -o root -g root "$LIB"
  install -m 0755 -o root -g root "$HERE/app_shape.py" "$LIB/app_shape.py"
}

init_conf() {
  local family=app clients="" ranges="" group="root" cap=no force=0
  while (( $# )); do
    case "$1" in
      --family) family="$2"; shift 2 ;;
      --clients) clients="$2"; shift 2 ;;
      --ranges) ranges="$2"; shift 2 ;;
      --group) group="$2"; shift 2 ;;
      --cap) cap=yes; shift ;;
      --force) force=1; shift ;;
      *) die "init-conf: unknown option $1" ;;
    esac
  done
  [[ -n "$clients" && -n "$ranges" ]] || die "init-conf needs --clients and --ranges"
  getent group "$group" >/dev/null || die "group $group does not exist"
  [[ -f "$CONF" && $force -eq 0 ]] && die "$CONF exists (use --force to replace it)"
  install -d -m 0750 -o root -g root /etc/ctdc-appshape
  copy_lib
  local tmp; tmp="$(mktemp)"
  [[ "$family" =~ ^[a-z0-9_-]{1,32}$ ]] || die "--family: lower-case letters, digits, _ or - only"
  sed -e "s|^FAMILY=.*|FAMILY=${family}|" -e "s|^CLIENTS=.*|CLIENTS=${clients}|" -e "s|^RANGES=.*|RANGES=${ranges}|" -e "s|^READ_GROUP=.*|READ_GROUP=${group}|" \
      -e "s|^CAP=.*|CAP=${cap}|" "$HERE/appshape.conf.example" > "$tmp"
  python3 "$LIB/app_shape.py" render-nft --conf "$tmp" > "$tmp.nft" || { rm -f "$tmp" "$tmp.nft"; die "the new config does not validate; nothing written"; }
  nft -c -f "$tmp.nft" || { rm -f "$tmp" "$tmp.nft"; die "nft check failed; nothing written"; }
  install -m 0640 -o root -g root "$tmp" "$CONF"; rm -f "$tmp" "$tmp.nft"
  echo "app-shape: wrote $CONF (cap ${cap}, group ${group})"
}

install_all() {
  [[ -f "$CONF" ]] || die "$CONF is missing: run init-conf first"
  copy_lib
  local tmp; tmp="$(mktemp)"
  python3 "$LIB/app_shape.py" render-nft --conf "$CONF" > "$tmp" || { rm -f "$tmp"; die "config invalid"; }
  nft -c -f "$tmp" || { rm -f "$tmp"; die "nft check failed; nothing installed"; }
  rm -f "$tmp"
  local u; for u in "${UNITS[@]}"; do install -m 0644 -o root -g root "$HERE/$u" "/etc/systemd/system/$u"; done
  systemctl daemon-reload
  echo "app-shape: installed $LIB/app_shape.py and ${#UNITS[@]} unit(s)"
}

cap() {
  local v
  case "${1:-}" in on) v=yes ;; off) v=no ;; *) die "cap on|off" ;; esac
  [[ -f "$CONF" ]] || die "$CONF is missing"
  if grep -q "^CAP=${v}$" "$CONF"; then echo "app-shape: cap already ${1}"; return 0; fi
  sed -i "s|^CAP=.*|CAP=${v}|" "$CONF"
  python3 "$LIB/app_shape.py" render-nft --conf "$CONF" >/dev/null || die "config invalid after the change"
  echo "app-shape: cap ${1}; it takes effect at the next run (systemctl start ctdc-appshape.service for now)"
}

case "${1:-}" in
  init-conf) shift; init_conf "$@" ;;
  install) install_all ;;
  enable) systemctl enable --now ctdc-appshape.timer; systemctl start ctdc-appshape.service; python3 "$LIB/app_shape.py" status --conf "$CONF" ;;
  cap) shift; cap "${1:-}" ;;
  status) python3 "$LIB/app_shape.py" status --conf "$CONF"; systemctl show -p ActiveState,LastTriggerUSec ctdc-appshape.timer ;;
  remove)
    systemctl disable --now ctdc-appshape.timer 2>/dev/null || true
    nft destroy table inet ctdc_appshape 2>/dev/null || true
    for u in "${UNITS[@]}"; do rm -f "/etc/systemd/system/$u"; done
    systemctl daemon-reload
    if [[ "${2:-}" == --purge ]]; then rm -rf /etc/ctdc-appshape /var/lib/ctdc-appshape "$LIB"; fi
    echo "app-shape: removed" ;;
  *) die "usage: apply.sh init-conf|install|enable|cap on|off|status|remove [--purge]" ;;
esac
