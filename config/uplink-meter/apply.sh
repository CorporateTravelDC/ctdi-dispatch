#!/usr/bin/env bash
# config/uplink-meter/apply.sh -- install, check or remove the uplink meter (operator 2026-12-12). Run as root.
#   --install   check sdk-map.json, copy meter.py + sdk-map.json to /usr/local/libexec/ctdc-uplink-meter (root-owned:
#               root never runs the group-readable checkout), syntax-check and load the nft table, install the units,
#               enable the every-minute timer. Safe to rerun. 2026-12-24: the table file loads in place, so a loaded
#               table gets the per-category sets and rules, keeps the counters it keeps, and loses the 2026-12-12
#               watch sets. The old watch-domains*.txt copies are removed (sdk-map.json replaces them).
#   --status    table loaded?, timer state, addresses per category set, last tick, data files (counts only, no addresses)
#   --report [DAY]  meter.py --report (per device, per category and per SDK; dev-<tag> only)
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
    line="uplink-meter: table loaded; addresses per set (v4/v6):"
    for s in fp cloud cover other seen; do
      a4="$({ "$NFT" -j list set inet "$TABLE" "${s}4" 2>/dev/null | grep -o '"val"' || true; } | wc -l)"
      a6="$({ "$NFT" -j list set inet "$TABLE" "${s}6" 2>/dev/null | grep -o '"val"' || true; } | wc -l)"
      line+=" ${s} ${a4}/${a6}"
    done
    echo "$line"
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
if s.get("map_error"):
    print(f"uplink-meter: SDK MAP NOT USABLE at the last tick: {s['map_error']}")
PY
  fi
  echo "uplink-meter: data files $(find /var/lib/ctdc-uplink-meter -maxdepth 1 -name '*.jsonl' 2>/dev/null | wc -l)"
}

case "${1:-}" in
  --install)
    "$NFT" -c -f "$HERE/uplink-meter.nft" || die "nft syntax check failed; nothing installed"
    /usr/bin/python3 "$HERE/meter.py" --check-map "$HERE/sdk-map.json" || die "sdk-map.json is not valid; nothing installed"
    install -d -m 0755 -o root -g root "$LIB" /etc/nftables.d
    install -m 0644 -o root -g root "$HERE/meter.py" "$LIB/meter.py"
    install -m 0644 -o root -g root "$HERE/sdk-map.json" "$LIB/sdk-map.json"
    rm -f "$LIB/watch-domains.txt" "$LIB/watch-domains-extra.txt"
    install -m 0644 -o root -g root "$HERE/uplink-meter.nft" "$NFT_FILE"
    # 2026-12-24: the file loads in place (sets kept, chain flushed and refilled, the 2026-12-12 sets destroyed, all
    # in one transaction). A rerun adds the sets and rules to a loaded table and keeps the counters of the kept sets.
    if "$NFT" list table inet "$TABLE" >/dev/null 2>&1; then
      "$NFT" -f "$NFT_FILE" || die "could not reload $NFT_FILE in place; the loaded table is unchanged"
      echo "uplink-meter: table reloaded in place (counters and addresses of the kept sets kept)"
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
