#!/usr/bin/env bash
# config/captive/apply.sh -- 2026-12-01 (operator): captive-portal detection on the box's own uplinks, with
# neverssl.com as the trigger page and the one name ever asked of a venue's DNS. Root only; root never runs code from
# the checkout: the two scripts are copied to /usr/local/libexec/ctdc-captive/. README.md beside this file.
#
#   install   copy the scripts, units and the NetworkManager trigger; enable the 5-minute timer; run one check now
#   status    each uplink's last state; the units
#   remove    disable and remove everything (the state file is kept)
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LIB=/usr/local/libexec/ctdc-captive
NMD=/etc/NetworkManager/dispatcher.d/98-ctdc-captive-check
UNITS=(ctdc-captive-check.service ctdc-captive-check.timer ctdc-captive-notify.service)
STATE=/var/lib/ctdc-captive/state.json
die() { echo "captive: $*" >&2; exit 1; }
(( EUID == 0 )) || die "run as root (sudo)"

show() {
  if [[ -r "$STATE" ]]; then
    python3 - "$STATE" <<'PY'
import json, sys, time
s = json.load(open(sys.argv[1]))
for k, v in s.items():
    if k.startswith("_"): continue
    age = int(time.time()) - v.get("checked", 0)
    print(f"   {k:10} {v.get('state'):10} since {time.strftime('%H:%MZ', time.gmtime(v.get('since', 0)))}, checked {age}s ago"
          + (f"  portal: {v.get('portal_host') or 'page'}" if v.get("state") == "captive" else "")
          + (f"  ({v['why']})" if v.get("why") else ""))
PY
  else
    echo "   (no check has run yet)"
  fi
}

case "${1:-}" in
  install)
    install -d -m 0755 -o root -g root "$LIB"
    install -m 0755 -o root -g root "$HERE/captive_check.py" "$HERE/captive_notify.py" "$LIB/"
    local_u=""; for local_u in "${UNITS[@]}"; do install -m 0644 -o root -g root "$HERE/$local_u" "/etc/systemd/system/$local_u"; done
    install -m 0755 -o root -g root "$HERE/98-ctdc-captive-check" "$NMD"
    command -v restorecon >/dev/null && restorecon -F "$NMD" "$LIB" "$LIB"/* /etc/systemd/system/ctdc-captive-* 2>/dev/null || true
    systemctl daemon-reload
    systemctl enable --now ctdc-captive-check.timer >/dev/null
    systemctl start ctdc-captive-check.service || true
    echo "captive: installed; first check:"
    show
    ;;
  status)
    show
    systemctl show -p ActiveState,Result ctdc-captive-check.service ctdc-captive-check.timer --no-pager | paste -sd' ' -
    ;;
  remove)
    systemctl disable --now ctdc-captive-check.timer 2>/dev/null || true
    rm -f "$NMD" "${UNITS[@]/#//etc/systemd/system/}"
    rm -rf "$LIB"
    systemctl daemon-reload
    echo "captive: removed (state kept at $STATE)"
    ;;
  *) die "usage: apply.sh install | status | remove" ;;
esac
