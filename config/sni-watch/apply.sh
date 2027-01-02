#!/usr/bin/env bash
# config/sni-watch/apply.sh -- 2027-01-01: install, configure and remove the SNI watch (README.md). Run as root.
#   apply.sh init-conf --group G [--users A[,B]] --ranges NET[,NET] --suffixes D[,D] --brand T[,T] [--org NAME] [--force]
#   apply.sh install          copy the code and units, reload systemd (the conf must exist)
#   apply.sh enable           enable and start the capture unit and the timer
#   apply.sh status           the report summary and the unit states
#   apply.sh remove [--purge] stop and remove the units (--purge also removes the conf, the ring and the database)
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LIB=/usr/local/libexec/ctdc-sniwatch
CONF=/etc/ctdc-sniwatch/sniwatch.conf
STATE=/var/lib/ctdc-sniwatch
UNITS=(ctdc-sniwatch-capture.service ctdc-sniwatch.service ctdc-sniwatch.timer)
die() { echo "sni-watch: $*" >&2; exit 1; }
(( EUID == 0 )) || die "run as root (sudo)"

copy_lib() {
  install -d -m 0755 -o root -g root "$LIB"
  install -m 0755 -o root -g root "$HERE/sni_watch.py" "$LIB/sni_watch.py"
  # 2027-01-02: the tracker firm list (config/trackers/tracker-firms.json) sits beside the script; flag 8 and 16 use it.
  [[ -f "$HERE/../trackers/tracker-firms.json" ]] || die "config/trackers/tracker-firms.json is missing"
  python3 -I -m json.tool "$HERE/../trackers/tracker-firms.json" >/dev/null || die "tracker-firms.json does not parse"
  install -m 0644 -o root -g root "$HERE/../trackers/tracker-firms.json" "$LIB/tracker-firms.json"
}

init_conf() {
  local group="" users="" ranges="" suffixes="" brand="" org="" force=0
  while (( $# )); do
    case "$1" in
      --group) group="$2"; shift 2 ;;
      --users) users="$2"; shift 2 ;;
      --ranges) ranges="$2"; shift 2 ;;
      --suffixes) suffixes="$2"; shift 2 ;;
      --brand) brand="$2"; shift 2 ;;
      --org) org="$2"; shift 2 ;;
      --force) force=1; shift ;;
      *) die "init-conf: unknown option $1" ;;
    esac
  done
  [[ -n "$group" && -n "$ranges" && -n "$suffixes" && -n "$brand" ]] || die "init-conf needs --group, --ranges, --suffixes and --brand"
  getent group "$group" >/dev/null || die "group $group does not exist"
  local u; for u in ${users//,/ }; do id -u "$u" >/dev/null 2>&1 || die "user $u does not exist"; done
  [[ -f "$CONF" && $force -eq 0 ]] && die "$CONF exists (use --force to replace it)"
  local self; self="$(tailscale ip 2>/dev/null | paste -sd, -)" || true
  [[ -n "$self" ]] || die "tailscale ip gave no address; is tailscaled up?"
  install -d -m 0750 -o root -g root /etc/ctdc-sniwatch
  copy_lib
  local tmp; tmp="$(mktemp)"
  sed -e "s|^EXCLUDE_SRC=.*|EXCLUDE_SRC=${self}|" -e "s|^READ_GROUP=.*|READ_GROUP=${group}|" -e "s|^READ_USERS=.*|READ_USERS=${users}|" \
      -e "s|^FLAG_RANGES=.*|FLAG_RANGES=${ranges}|" -e "s|^FLAG_SUFFIXES=.*|FLAG_SUFFIXES=${suffixes}|" \
      -e "s|^FLAG_BRAND=.*|FLAG_BRAND=${brand}|" -e "s|^FLAG_ORG=.*|FLAG_ORG=${org}|" "$HERE/sniwatch.conf.example" > "$tmp"
  python3 "$LIB/sni_watch.py" render-bpf --conf "$tmp" >/dev/null || { rm -f "$tmp"; die "the new config does not validate; nothing written"; }
  install -m 0640 -o root -g root "$tmp" "$CONF"; rm -f "$tmp"
  echo "sni-watch: wrote $CONF (group ${group}, ${users:-no} read users, excluded self ${self//,/ })"
}

install_all() {
  [[ -f "$CONF" ]] || die "$CONF is missing: run init-conf first"
  command -v dumpcap >/dev/null || die "dumpcap is missing (dnf install wireshark-cli)"
  command -v tshark >/dev/null || die "tshark is missing (dnf install wireshark-cli)"
  command -v setfacl >/dev/null || die "setfacl is missing"
  copy_lib
  python3 "$LIB/sni_watch.py" render-bpf --conf "$CONF" >/dev/null || die "config invalid"
  install -d -m 0750 -o root -g root "$STATE"
  install -d -m 0700 -o root -g root "$STATE/ring"
  local u; for u in "${UNITS[@]}"; do install -m 0644 -o root -g root "$HERE/$u" "/etc/systemd/system/$u"; done
  systemctl daemon-reload
  echo "sni-watch: installed $LIB/sni_watch.py and ${#UNITS[@]} unit(s)"
}

case "${1:-}" in
  init-conf) shift; init_conf "$@" ;;
  install) install_all ;;
  enable) systemctl enable --now ctdc-sniwatch-capture.service ctdc-sniwatch.timer
          systemctl show -p ActiveState,SubState ctdc-sniwatch-capture.service ;;
  status) python3 "$LIB/sni_watch.py" status --conf "$CONF"
          systemctl show -p ActiveState,SubState,NRestarts ctdc-sniwatch-capture.service
          systemctl show -p ActiveState,LastTriggerUSec ctdc-sniwatch.timer ;;
  remove)
    systemctl disable --now ctdc-sniwatch.timer ctdc-sniwatch-capture.service 2>/dev/null || true
    for u in "${UNITS[@]}"; do rm -f "/etc/systemd/system/$u"; done
    systemctl daemon-reload
    if [[ "${2:-}" == --purge ]]; then rm -rf /etc/ctdc-sniwatch "$STATE" "$LIB"; fi
    echo "sni-watch: removed" ;;
  *) die "usage: apply.sh init-conf|install|enable|status|remove [--purge]" ;;
esac
