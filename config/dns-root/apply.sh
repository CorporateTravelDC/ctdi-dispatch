#!/usr/bin/env bash
# config/dns-root/apply.sh -- 2026-12-01 (operator): a local, verified copy of the DNS root zone for Unbound (RFC 8806),
# pulled now and checked every 6 hours, plus the cache tightening (1-hour ceiling, 1-hour stale limit, 60 s floor,
# aggressive-nsec) and a local control socket. Root only; root never runs the engine from the checkout: it is copied to
# /usr/local/libexec/ctdc-dnsroot/ and the timer runs that copy as the unbound user. README.md beside this file.
#
#   install   copy the engine and units; pull the root zone (as unbound, written but not yet used); install
#             55-ctdc-resolver.conf and its include line; unbound-checkconf (on failure everything is put back and
#             Unbound is not restarted); restart Unbound; warm the cache; check the root SOA validates from the local
#             zone; pin Pi-hole's stale-answer window to at most an hour; enable the 6-hour timer
#   update    the engine and units only (no restart)
#   pull      run the timer's pull now
#   status    what Unbound has loaded, the timer, the settings in force
#   remove    take the include line and drop-in out, restart Unbound (it asks the root servers again), disable the timer
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LIB=/usr/local/libexec/ctdc-dnsroot
CONF=/etc/unbound/unbound.conf
DROPIN=/etc/unbound/conf.d/55-ctdc-resolver.conf
INCLUDE='include: "/etc/unbound/conf.d/55-ctdc-resolver.conf"'
UNITS=(ctdc-root-zone.service ctdc-root-zone.timer)
die() { echo "dns-root: $*" >&2; exit 1; }
(( EUID == 0 )) || die "run as root (sudo)"

copy_engine() {
  install -d -m 0755 -o root -g root "$LIB"
  install -m 0755 -o root -g root "$HERE/ctdc-root-zone.py" "$LIB/ctdc-root-zone.py"
  local u; for u in "${UNITS[@]}"; do install -m 0644 -o root -g root "$HERE/$u" "/etc/systemd/system/$u"; done
  systemctl daemon-reload
}

root_soa() { dig +tries=1 +time=3 -p 5335 @127.0.0.1 . SOA 2>/dev/null; }

do_install() {
  copy_engine
  install -d -m 0750 -o unbound -g unbound /var/lib/ctdc-dnsroot
  echo "== pull the root zone (written, not yet used)"
  runuser -u unbound -- env ROOTZONE_STATE_DIR=/var/lib/ctdc-dnsroot python3 "$LIB/ctdc-root-zone.py" pull --force --no-reload </dev/null \
    || die "the first pull failed; nothing else changed"
  [[ -s /var/lib/unbound/root.zone ]] || die "no root zone file after the pull; nothing else changed"
  echo "== the resolver settings"
  local bk; bk="$CONF.pre-dns-root-$(date -u +%Y%m%dT%H%MZ)"
  cp -a "$CONF" "$bk"
  [[ -f "$DROPIN" ]] && cp -a "$DROPIN" "$DROPIN.prev"
  install -m 0644 -o root -g root "$HERE/55-ctdc-resolver.conf" "$DROPIN"
  grep -qxF "$INCLUDE" "$CONF" || printf '%s\n' "$INCLUDE" >> "$CONF"
  if ! unbound-checkconf >/dev/null; then
    cp -a "$bk" "$CONF"
    if [[ -f "$DROPIN.prev" ]]; then mv -f "$DROPIN.prev" "$DROPIN"; else rm -f "$DROPIN"; fi
    unbound-checkconf || true
    die "unbound-checkconf failed; the previous config is back and Unbound was not restarted"
  fi
  echo "   unbound-checkconf: ok (config copy kept as $bk)"
  systemctl restart unbound
  sleep 3
  systemctl is-active --quiet unbound || { cp -a "$bk" "$CONF"; rm -f "$DROPIN"; systemctl restart unbound; die "Unbound did not come back; the previous config is back and Unbound restarted on it"; }
  systemctl start unbound-cache-warmup.service 2>/dev/null || echo "   (no unbound-cache-warmup.service; the cache fills as names are asked)"
  local out serial
  out="$(root_soa)"
  serial="$(awk '$4=="SOA"{print $7; exit}' <<< "$(grep -E '^\.\s' <<< "$out")")"
  if grep -qE 'flags:[^;]*\bad\b' <<< "$out" && [[ -n "$serial" ]]; then
    echo "   root SOA serial $serial, validated (ad), answered from the local zone"
  else
    echo "   !! the root SOA did not come back validated; Unbound falls back to the root servers. Check: journalctl -u unbound | grep -i -E 'zonemd|auth'"
  fi
  runuser -u unbound -- unbound-control -c "$CONF" list_auth_zones </dev/null || echo "   (control socket not answering)"
  dig +tries=1 +time=4 @127.0.0.1 -p 5335 iana.org A +short >/dev/null && echo "   a normal lookup through Unbound: ok" || echo "   !! a normal lookup through Unbound failed"
  echo "== Pi-hole's stale-answer window (dns.cache.optimizer), at most 3600 s"
  local opt; opt="$(pihole-FTL --config dns.cache.optimizer 2>/dev/null | tr -cd '0-9' || true)"
  if [[ -z "$opt" ]]; then echo "   (could not read dns.cache.optimizer; left alone)"
  elif (( opt > 3600 )); then pihole-FTL --config dns.cache.optimizer 3600 >/dev/null && echo "   set to 3600 (was $opt)"
  else echo "   $opt s already (no change)"; fi
  systemctl enable --now ctdc-root-zone.timer >/dev/null
  echo "   6-hour timer, next: $(systemctl show -p NextElapseUSecRealtime --value ctdc-root-zone.timer)"
}

do_status() {
  runuser -u unbound -- env ROOTZONE_STATE_DIR=/var/lib/ctdc-dnsroot python3 "$LIB/ctdc-root-zone.py" status </dev/null || true
  systemctl show -p ActiveState,Result ctdc-root-zone.service ctdc-root-zone.timer --no-pager | paste -sd' ' - || true
  grep -qxF "$INCLUDE" "$CONF" && echo "   include line: present" || echo "   include line: ABSENT"
  unbound-checkconf -o cache-max-ttl 2>/dev/null | sed 's/^/   cache-max-ttl /' || true
  unbound-checkconf -o serve-expired-ttl 2>/dev/null | sed 's/^/   serve-expired-ttl /' || true
  unbound-checkconf -o cache-min-ttl 2>/dev/null | sed 's/^/   cache-min-ttl /' || true
}

do_remove() {
  systemctl disable --now ctdc-root-zone.timer 2>/dev/null || true
  sed -i "\#^${INCLUDE//\//\\/}\$#d" "$CONF"
  rm -f "$DROPIN"
  unbound-checkconf >/dev/null || die "unbound-checkconf failed after removal; look at $CONF"
  systemctl restart unbound
  echo "dns-root: removed; Unbound asks the root servers again (the zone file and receipts are kept)"
}

case "${1:-}" in
  install) do_install ;;
  update)  copy_engine; echo "dns-root: engine and units updated" ;;
  pull)    systemctl start ctdc-root-zone.service; journalctl -u ctdc-root-zone.service -n 5 --no-pager -o cat ;;
  status)  do_status ;;
  remove)  do_remove ;;
  *) die "usage: apply.sh install | update | pull | status | remove" ;;
esac
