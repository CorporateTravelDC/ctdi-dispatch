#!/usr/bin/env bash
# config/dns-latency/apply.sh -- 2026-11-28: the DNS latency guard (docs/DNS_LATENCY.md). Run as root (sudo).
# Root never runs code from the checkout: the engine is copied to /usr/local/libexec/ctdc-dnslat/.
#
#   install [--move-dns]   copy the engine, write /etc/ctdc-dnslat/dnslat.conf from the example if missing, install
#                          dns.slice and the guard unit, start the guard. --move-dns also puts Pi-hole and Unbound in
#                          dns.slice and restarts them once (about a second without DNS); without it the drop-ins are
#                          installed and take effect at their next restart.
#   set KEY=VALUE [...]    change one or more config keys (validated together); the guard restarts once
#   probe                  one timed window through Pi-hole, printed (before/after checks)
#   status                 units, slices, and the guard's last report
#   remove                 stop the guard (the model server's CPU values are restored), remove the drop-ins and the slice
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LIB=/usr/local/libexec/ctdc-dnslat
CONF=/etc/ctdc-dnslat/dnslat.conf
DNS_UNITS=(pihole-FTL.service unbound.service)
die() { echo "dns-latency: $*" >&2; exit 1; }
(( EUID == 0 )) || die "run as root (sudo)"

install_all() {
  local move=0
  [[ "${1:-}" == --move-dns ]] && move=1
  install -d -m 0755 -o root -g root "$LIB" /etc/ctdc-dnslat
  install -m 0755 -o root -g root "$HERE/dns_latency_guard.py" "$LIB/dns_latency_guard.py"
  [[ -f "$CONF" ]] || { install -m 0644 -o root -g root "$HERE/dnslat.conf.example" "$CONF"; echo "dns-latency: wrote $CONF"; }
  python3 "$LIB/dns_latency_guard.py" status --conf "$CONF" >/dev/null || die "$CONF does not validate"
  install -m 0644 -o root -g root "$HERE/dns.slice" /etc/systemd/system/dns.slice
  install -m 0644 -o root -g root "$HERE/ctdc-dnslat-guard.service" /etc/systemd/system/ctdc-dnslat-guard.service
  local u; for u in "${DNS_UNITS[@]}"; do
    install -d -m 0755 -o root -g root "/etc/systemd/system/$u.d"
    install -m 0644 -o root -g root "$HERE/60-dns-slice.conf" "/etc/systemd/system/$u.d/60-dns-slice.conf"
  done
  systemctl daemon-reload
  if (( move )); then
    for u in "${DNS_UNITS[@]}"; do
      systemctl restart "$u"
      for _ in $(seq 1 20); do systemctl is-active --quiet "$u" && break; sleep 0.5; done
      systemctl is-active --quiet "$u" || die "$u did not come back after the restart: check it now (systemctl status $u)"
    done
    echo "dns-latency: Pi-hole and Unbound now run in dns.slice"
  fi
  systemctl enable --now ctdc-dnslat-guard.service >/dev/null 2>&1
  systemctl restart ctdc-dnslat-guard.service
  status
}

set_key() {   # 2026-11-28: one or more KEY=VALUE, validated together, ONE restart (four in a row hit systemd's start limit)
  (( $# )) || die "set needs KEY=VALUE [KEY=VALUE ...]"
  local tmp nxt kv key keys=(); tmp="$(mktemp)"; cp "$CONF" "$tmp"
  for kv in "$@"; do
    [[ "$kv" =~ ^([A-Z_]{2,40})=(.*)$ && "$kv" != *$'\n'* ]] || { rm -f "$tmp"; die "set needs KEY=VALUE (one line each)"; }
    key="${BASH_REMATCH[1]}"; keys+=("$key"); nxt="$(mktemp)"
    { grep -v -E "^${key}=" "$tmp" || true; printf '%s\n' "$kv"; } > "$nxt"; mv -f "$nxt" "$tmp"
  done
  python3 "$LIB/dns_latency_guard.py" status --conf "$tmp" >/dev/null || { rm -f "$tmp"; die "${keys[*]}: does not validate; unchanged"; }
  install -m 0644 -o root -g root "$tmp" "$CONF"; rm -f "$tmp"
  systemctl reset-failed ctdc-dnslat-guard.service 2>/dev/null || true
  systemctl restart ctdc-dnslat-guard.service || true
  echo "dns-latency: ${keys[*]} set"
}

status() {
  printf '   %-28s %s\n' ctdc-dnslat-guard.service "$(systemctl is-active ctdc-dnslat-guard.service 2>/dev/null || true)"
  local u; for u in "${DNS_UNITS[@]}"; do
    printf '   %-28s %s\n' "$u" "$(systemctl show -p Slice --value "$u" 2>/dev/null || true)"
  done
  python3 "$LIB/dns_latency_guard.py" status --conf "$CONF" | sed 's/^/   /' || true
}

remove_all() {
  systemctl disable --now ctdc-dnslat-guard.service 2>/dev/null || true
  rm -f /etc/systemd/system/ctdc-dnslat-guard.service
  local u; for u in "${DNS_UNITS[@]}"; do rm -f "/etc/systemd/system/$u.d/60-dns-slice.conf"; done
  systemctl daemon-reload
  echo "dns-latency: guard stopped (targets restored); Pi-hole and Unbound return to system.slice at their next"
  echo "             restart, and dns.slice can then be removed: rm /etc/systemd/system/dns.slice && systemctl daemon-reload"
}

case "${1:-}" in
  install) shift; install_all "$@" ;;
  set) shift; set_key "$@" ;;
  probe) python3 "$LIB/dns_latency_guard.py" probe --conf "$CONF" ;;
  status) status ;;
  remove) remove_all ;;
  *) die "usage: apply.sh install [--move-dns] | set KEY=VALUE [...] | probe | status | remove" ;;
esac
