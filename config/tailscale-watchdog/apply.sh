#!/usr/bin/env bash
# config/tailscale-watchdog/apply.sh -- 2026-12-04 (operator): restart tailscaled when the box has lost its control
# connection (casebook P63/G46). Root only; root never runs code from the checkout: the two scripts are copied to
# /usr/local/libexec/ctdc-ts-watchdog/. README.md beside this file.
#
#   install   copy the scripts, units and the NetworkManager trigger; enable the timer; run one check now
#   status    the last reading, restarts so far; the units
#   remove    disable and remove everything (the state file is kept)
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LIB=/usr/local/libexec/ctdc-ts-watchdog
NMD=/etc/NetworkManager/dispatcher.d/97-ctdc-ts-control-check
UNITS=(ctdc-ts-control-watchdog.service ctdc-ts-control-watchdog.timer ctdc-ts-control-notify.service)
STATE=/var/lib/ctdc-ts-watchdog/state.json
die() { echo "ts-watchdog: $*" >&2; exit 1; }
(( EUID == 0 )) || die "run as root (sudo)"

show() {
  if [[ -r "$STATE" ]]; then
    python3 - "$STATE" <<'PY'
import json, sys, time
s = json.load(open(sys.argv[1]))
last = s.get("last") or {}
f = lambda t: time.strftime("%Y-%m-%d %H:%MZ", time.gmtime(t)) if t else "never"
print(f"   last check {f(last.get('t'))}: {last.get('what', '?')}")
print(f"   restarts so far {s.get('restarts', 0)}, last restart {f(s.get('last_restart'))}")
PY
  else
    echo "   (no check has run yet)"
  fi
}

case "${1:-}" in
  install)
    install -d -m 0755 -o root -g root "$LIB"
    install -m 0755 -o root -g root "$HERE/ts_control_watchdog.py" "$HERE/ts_control_notify.py" "$LIB/"
    for u in "${UNITS[@]}"; do install -m 0644 -o root -g root "$HERE/$u" "/etc/systemd/system/$u"; done
    install -m 0755 -o root -g root "$HERE/97-ctdc-ts-control-check" "$NMD"
    command -v restorecon >/dev/null && restorecon -F "$NMD" "$LIB" "$LIB"/* /etc/systemd/system/ctdc-ts-control-* 2>/dev/null || true
    systemctl daemon-reload
    systemctl enable --now ctdc-ts-control-watchdog.timer >/dev/null
    systemctl start ctdc-ts-control-watchdog.service || true
    echo "ts-watchdog: installed; first check:"
    show
    ;;
  status)
    show
    systemctl show -p ActiveState,Result ctdc-ts-control-watchdog.service ctdc-ts-control-watchdog.timer --no-pager | paste -sd' ' -
    ;;
  remove)
    systemctl disable --now ctdc-ts-control-watchdog.timer 2>/dev/null || true
    rm -f "$NMD" "${UNITS[@]/#//etc/systemd/system/}"
    rm -rf "$LIB"
    systemctl daemon-reload
    echo "ts-watchdog: removed (state kept at $STATE)"
    ;;
  *) die "usage: apply.sh install | status | remove" ;;
esac
