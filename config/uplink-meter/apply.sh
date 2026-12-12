#!/usr/bin/env bash
# config/uplink-meter/apply.sh -- install, check or remove the uplink meter (operator 2026-12-12). Run as root.
#   --install   copy meter.py + watch-domains.txt to /usr/local/libexec/ctdc-uplink-meter (root-owned: root never
#               runs the group-readable checkout), syntax-check and load the nft table, install the units, enable the
#               every-minute timer. Safe to rerun: an already loaded table is left alone (its counters keep running).
#   --status    table loaded?, timer state, watched addresses, last tick, data files (counts only, no addresses)
#   --report [DAY]  meter.py --report (per-device totals, per hour, upload bursts; dev-<tag> only)
#   --remove    stop and disable the timer, delete the table, remove the units and the engine copy (data is kept)
# Re-run --install after any change here lands, so the root copy matches the signed tree.
set -euo pipefail
# 2026-12-12: under pipefail a grep that matches nothing fails its whole pipeline, and with set -e an assignment from
# such a pipeline ends the script (the first install stopped in --status on an empty watch set). Every grep that
# may legitimately match nothing ends in "|| true" (held by tests/scripts/test_uplink_meter.py).
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LIB=/usr/local/libexec/ctdc-uplink-meter
NFT_FILE=/etc/nftables.d/ctdc-uplink-meter.nft
UNITS=(corporatetraveldc-uplink-meter.service corporatetraveldc-uplink-meter.timer)
TABLE=ctdc_uplink_meter
NFT=/usr/sbin/nft
die() { echo "uplink-meter: $*" >&2; exit 1; }
[[ $EUID -eq 0 ]] || die "run as root"

status() {
  if "$NFT" list table inet "$TABLE" >/dev/null 2>&1; then
    w4="$({ "$NFT" -j list set inet "$TABLE" watch4 2>/dev/null | grep -o '"val"' || true; } | wc -l)"
    w6="$({ "$NFT" -j list set inet "$TABLE" watch6 2>/dev/null | grep -o '"val"' || true; } | wc -l)"
    echo "uplink-meter: table loaded; watched addresses v4 ${w4}, v6 ${w6}"
  else
    echo "uplink-meter: table NOT loaded"
  fi
  echo "uplink-meter: timer $(systemctl is-enabled corporatetraveldc-uplink-meter.timer 2>/dev/null || true)/$(systemctl is-active corporatetraveldc-uplink-meter.timer 2>/dev/null || true); last run $(systemctl show -p Result --value corporatetraveldc-uplink-meter.service 2>/dev/null || true)"
  if [[ -f /var/lib/ctdc-uplink-meter/state.json ]]; then
    python3 - <<'PY'
import json
s = json.load(open("/var/lib/ctdc-uplink-meter/state.json"))
print(f"uplink-meter: last tick {s.get('last_tick')}; addresses added that tick {s.get('addresses_added_last_tick')}; "
      f"clients counted {sum(len(v) for v in s.get('counters', {}).values())}")
PY
  fi
  echo "uplink-meter: data files $(find /var/lib/ctdc-uplink-meter -maxdepth 1 -name '*.jsonl' 2>/dev/null | wc -l)"
}

case "${1:-}" in
  --install)
    "$NFT" -c -f "$HERE/uplink-meter.nft" || die "nft syntax check failed; nothing installed"
    install -d -m 0755 -o root -g root "$LIB" /etc/nftables.d
    install -m 0644 -o root -g root "$HERE/meter.py" "$LIB/meter.py"
    install -m 0644 -o root -g root "$HERE/watch-domains.txt" "$LIB/watch-domains.txt"
    install -m 0644 -o root -g root "$HERE/uplink-meter.nft" "$NFT_FILE"
    if "$NFT" list table inet "$TABLE" >/dev/null 2>&1; then
      echo "uplink-meter: table already loaded; left as is (counters keep running)"
    else
      "$NFT" -f "$NFT_FILE" || die "could not load $NFT_FILE"
      echo "uplink-meter: table loaded"
    fi
    for u in "${UNITS[@]}"; do install -m 0644 -o root -g root "$HERE/$u" "/etc/systemd/system/$u"; done
    systemctl daemon-reload
    systemctl enable --now corporatetraveldc-uplink-meter.timer >/dev/null
    systemctl start corporatetraveldc-uplink-meter.service || true
    status ;;
  --status) status ;;
  --report) shift; /usr/bin/python3 "$LIB/meter.py" --report "$@" ;;
  --remove)
    systemctl disable --now corporatetraveldc-uplink-meter.timer 2>/dev/null || true
    "$NFT" delete table inet "$TABLE" 2>/dev/null || true
    for u in "${UNITS[@]}"; do rm -f "/etc/systemd/system/$u"; done
    rm -f "$NFT_FILE"; rm -rf "$LIB"
    systemctl daemon-reload
    echo "uplink-meter: removed (data kept in /var/lib/ctdc-uplink-meter)" ;;
  *) echo "usage: apply.sh --install | --status | --report [YYYY-MM-DD] | --remove" >&2; exit 64 ;;
esac
