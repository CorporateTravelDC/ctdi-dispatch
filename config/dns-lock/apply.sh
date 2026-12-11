#!/usr/bin/env bash
# config/dns-lock/apply.sh -- 2026-11-27 (operator): Pi-hole -> Unbound is the ONLY DNS path, on every uplink and for
# every tailnet peer, and Unbound forwards only THIS tailnet's MagicDNS names to Tailscale. Run as root (sudo), from
# the signed checkout. README.md beside this file explains the design.
#
#   --unbound    render 60-tailscale-magicdns.conf with this tailnet's suffix (from `tailscale status --json`), check
#                it with unbound-checkconf, install it, restart Unbound, and resolve this host's own MagicDNS name
#   --audit      install the nft table with verdict accept: bypassers are counted and logged (UID), nothing blocked;
#                the tailnet port-53 redirect to Pi-hole is live
#   --enforce    the same table with verdict reject: only Unbound reaches outside DNS
#                2026-11-29: both modes also cover ENCRYPTED DNS from this box (DoT 853, DoQ 8853, DoH = 443 to a known
#                resolver address). The address list is copied from the live exit-node table, or downloaded from
#                HaGeZi (never on the metered hotspot); the ctdc-probe group (the uplink health probes) may reach only
#                the probe addresses on tcp/443. CTDC_PROBE_IPS overrides the probe list (default 1.1.1.1 8.8.8.8 9.9.9.9).
#   --doh-audit  encrypted DNS: count and log by UID, block nothing (the plain-DNS mode is kept as installed)
#   --doh-enforce encrypted DNS: reject (the plain-DNS mode is kept as installed)
#                --audit / --enforce keep the installed encrypted-DNS mode (audit when none is installed yet)
#   --status     counters, mode, and whether the unit is active
#   --remove     unload the table, disable and remove the unit and the rendered file (and the weekly refresh)
#   2026-12-11: HaGeZi's list has no IPv6 entries, so doh_ip6 was empty; doh_list.py now merges doh_ip6_known.txt (the
#                major resolvers' own published IPv6 addresses) into every IPv6 list. And the IPv4 list was copied once
#                (12-02) and never refreshed:
#   --refresh    re-render the DoH sets from a FRESH download (never on the metered hotspot; a short or failed download
#                falls back to the exit-node table, then to the set already loaded), keeping BOTH installed modes
#   --install-refresh  copy this folder's engine to /usr/local/libexec/ctdc-dnslock (root-owned; the timer runs that
#                copy, never the checkout) and enable the weekly corporatetraveldc-dnslock-refresh.timer. Re-run it
#                after any change to this folder lands.
# Prints counts and names only; never a query, a payload or a secret.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
NFT=/usr/sbin/nft
NFT_FILE=/etc/nftables.d/ctdc-dnslock.nft
UNIT=corporatetraveldc-dnslock.service
UNIT_FILE=/etc/systemd/system/$UNIT
UB_CONF=/etc/unbound/conf.d/60-tailscale-magicdns.conf
DOH_URL='https://raw.githubusercontent.com/hagezi/dns-blocklists/main/ips/doh.txt'
PROBE_GROUP=ctdc-probe
LIB=/usr/local/libexec/ctdc-dnslock
REFRESH_UNITS=(corporatetraveldc-dnslock-refresh.service corporatetraveldc-dnslock-refresh.timer)
ENGINE=(apply.sh doh_list.py doh_ip6_known.txt ctdc-dnslock.nft corporatetraveldc-dnslock.service tailnet_suffix.py
        60-tailscale-magicdns.conf.in)
DOH_MIN=500          # a fresh IPv4 download shorter than this is not trusted (HaGeZi had 1468 on 2026-12-11)
DOH_FRESH=""         # "fresh" (set by --refresh): prefer a new download over the exit-node table
PROBE_MEMBER="${CTDC_PROBE_MEMBER:-corporatetraveldc}"
PROBE_IPS="${CTDC_PROBE_IPS:-1.1.1.1 8.8.8.8 9.9.9.9}"
die() { echo "dns-lock: $*" >&2; exit 1; }
(( EUID == 0 )) || die "run as root (sudo)"

download_list() {   # $1 = 4 | 6 -> nft element lines from a fresh HaGeZi download (empty on the hotspot or a failure)
  if [[ "$(awk '$2=="00000000"{print $8, $1}' "${CTDC_DNSLOCK_PROC_ROUTE:-/proc/net/route}" | sort -n | head -1 | cut -d' ' -f2)" == enu1 ]]; then
    echo "dns-lock: the uplink is the metered hotspot: no download" >&2
    return 0
  fi
  curl -fsS --max-time 30 "$DOH_URL" 2>/dev/null | python3 "$HERE/doh_list.py" from-text "$1" || true
}

doh_elements() {   # $1 = 4 | 6 -> nft element lines (may be empty for 4; 6 always carries the curated list)
  local fam="$1" js out=""
  if [[ "$DOH_FRESH" == fresh && "$fam" == 4 ]]; then
    out="$(download_list 4)"
    if (( $(grep -c '[0-9]' <<< "$out") < DOH_MIN )); then
      echo "dns-lock: the fresh download gave fewer than $DOH_MIN IPv4 entries; keeping the older list" >&2
      out=""
    fi
  fi
  if [[ -z "${out//[[:space:]]/}" ]]; then
    js="$("$NFT" -j list set inet ctdc_exitnode "doh_ip${fam}" 2>/dev/null || true)"
    out="$(python3 "$HERE/doh_list.py" from-nft-json "$fam" <<< "$js")"
  fi
  if [[ "$fam" == 4 && -z "${out//[[:space:]]/}" && "$DOH_FRESH" != fresh ]]; then
    out="$(download_list 4)"                       # first install: the exit-node list is not loaded
  fi
  if [[ "$fam" == 4 && -z "${out//[[:space:]]/}" && "$DOH_FRESH" == fresh ]]; then
    js="$("$NFT" -j list set inet ctdc_dnslock doh_ip4 2>/dev/null || true)"
    out="$(python3 "$HERE/doh_list.py" from-nft-json 4 <<< "$js")"   # refresh never shrinks to nothing
  fi
  printf '%s' "$out"
}

probe_group() {   # the uplink health probes' group; ensures it exists and the operator is in it
  getent group "$PROBE_GROUP" >/dev/null || groupadd -r "$PROBE_GROUP"
  id -nG "$PROBE_MEMBER" 2>/dev/null | tr ' ' '\n' | grep -qx "$PROBE_GROUP" || gpasswd -a "$PROBE_MEMBER" "$PROBE_GROUP" >/dev/null
}

installed_verdict() {   # $1 = dns_bypass | doh_out -> accept | reject | (empty)
  grep -oE "name \"$1\" (accept|reject)" "$NFT_FILE" 2>/dev/null | awk '{print $NF}' | head -1
}

install_table() {   # $1 = plain-DNS verdict, $2 = encrypted-DNS verdict (accept | reject)
  local verdict="$1" doh_verdict="$2" tmp d4 d6 probes rules
  tmp="$(mktemp)"; trap 'rm -f "$tmp"' RETURN
  probe_group
  probes="$(python3 "$HERE/doh_list.py" probes "$PROBE_IPS")" || die "CTDC_PROBE_IPS is not a list of public IPv4 addresses"
  d4="$(doh_elements 4)"; d6="$(doh_elements 6)"
  [[ -n "$d4" ]] || echo "dns-lock: WARNING: no DoH address list (DoH by address is not covered until a re-run); DoT/DoQ are" >&2
  rules="        meta skgid \"${PROBE_GROUP}\" ip daddr { ${probes} } tcp dport 443 accept"
  python3 - "$HERE/ctdc-dnslock.nft" "$tmp" "$verdict" "$rules" "$d4" "$d6" "$doh_verdict" <<'PY'
import sys
src, out, verdict, rules, d4, d6, doh_verdict = sys.argv[1:8]
s = open(src).read()
def elems(lines):
    return f"        elements = {{\n{lines}\n        }}" if lines.strip() else ""
s = (s.replace("@DOH_VERDICT@", doh_verdict).replace("@VERDICT@", verdict).replace("@PROBE_RULES@", rules)
      .replace("@DOH_IP4_ELEMENTS@", elems(d4)).replace("@DOH_IP6_ELEMENTS@", elems(d6)))
open(out, "w").write(s)
PY
  grep -q '@[A-Z0-9_]*@' "$tmp" && die "a placeholder was left in the rendered table"
  "$NFT" -c -f "$tmp" || die "nft syntax check failed; nothing installed"
  install -d -m 0755 /etc/nftables.d
  install -m 0644 -o root -g root "$tmp" "$NFT_FILE"
  install -m 0644 -o root -g root "$HERE/$UNIT" "$UNIT_FILE"
  systemctl daemon-reload
  systemctl enable "$UNIT" >/dev/null 2>&1
  systemctl restart "$UNIT"
  echo "dns-lock: table loaded, plain-DNS bypass = ${verdict}, encrypted DNS = ${doh_verdict}"
}

status() {
  echo "dns-lock: unit $(systemctl is-active "$UNIT" 2>/dev/null || true), plain DNS $(installed_verdict dns_bypass || true), encrypted DNS $(installed_verdict doh_out || true) (accept = audit, reject = enforce)"
  "$NFT" list counter inet ctdc_dnslock dns_bypass 2>/dev/null | grep -oE 'packets [0-9]+' | sed 's/^/   bypass /' || echo "   (table not loaded)"
  "$NFT" list counter inet ctdc_dnslock dns_tailnet_redirect 2>/dev/null | grep -oE 'packets [0-9]+' | sed 's/^/   tailnet redirect /' || true
  "$NFT" list counter inet ctdc_dnslock doh_out 2>/dev/null | grep -oE 'packets [0-9]+' | sed 's/^/   encrypted DNS (DoH\/DoT\/DoQ) /' || true
  printf '   DoH address list: %s v4, %s v6\n' \
    "$("$NFT" -j list set inet ctdc_dnslock doh_ip4 2>/dev/null | python3 "$HERE/doh_list.py" from-nft-json 4 | grep -c . || true)" \
    "$("$NFT" -j list set inet ctdc_dnslock doh_ip6 2>/dev/null | python3 "$HERE/doh_list.py" from-nft-json 6 | grep -c . || true)"
  echo "   who tried (last 24 h, UIDs only):"
  journalctl -k --since -24h -g 'ctdc-doh-out |ctdc-dns-bypass ' -o cat 2>/dev/null | grep -oE 'UID=[0-9]+' | sort | uniq -c | sed 's/^/     /' || true
}

unbound_zone() {
  local js suffix tmp
  js="$(mktemp)"; tmp="$(mktemp)"; trap 'rm -f "$js" "$tmp"' RETURN
  tailscale status --json > "$js" 2>/dev/null || die "tailscale status failed"
  suffix="$(python3 "$HERE/tailnet_suffix.py" "$js")" || die "no MagicDNS suffix in tailscale status"
  [[ "$suffix" =~ ^[a-z0-9-]+\.ts\.net$ ]] || die "unexpected MagicDNS suffix shape; nothing changed"
  sed "s/@TAILNET_SUFFIX@/${suffix}/" "$HERE/60-tailscale-magicdns.conf.in" > "$tmp"
  [[ -f "$UB_CONF" ]] && cp -a "$UB_CONF" "${UB_CONF}.bak-$(date -u +%Y%m%dT%H%MZ)"
  install -m 0644 -o root -g root "$tmp" "$UB_CONF"
  if ! unbound-checkconf >/dev/null; then
    ls -t "${UB_CONF}".bak-* 2>/dev/null | head -1 | xargs -r -I{} cp -a {} "$UB_CONF"
    die "unbound-checkconf failed; previous config restored, Unbound not restarted"
  fi
  systemctl restart unbound
  sleep 2
  local me; me="$(python3 "$HERE/tailnet_suffix.py" "$js" --self)"
  if [[ -n "$(dig +short +time=3 +tries=1 "$me" @127.0.0.1 2>/dev/null)" ]]; then
    echo "dns-lock: Unbound forwards only this tailnet's names; this host's MagicDNS name resolves"
  else
    echo "dns-lock: WARNING: this host's MagicDNS name did not resolve through Pi-hole after the change"
  fi
}

case "${1:-}" in
  --unbound) unbound_zone ;;
  --audit)   e="$(installed_verdict doh_out)"; install_table accept "${e:-accept}"; status ;;
  --enforce) e="$(installed_verdict doh_out)"; install_table reject "${e:-accept}"; status ;;
  --doh-audit)   d="$(installed_verdict dns_bypass)"; install_table "${d:-accept}" accept; status ;;
  --doh-enforce) d="$(installed_verdict dns_bypass)"; [[ -n "$d" ]] || die "install the plain-DNS lock first (--audit)"
                 install_table "$d" reject; status ;;
  --refresh) if [[ ! -f "$NFT_FILE" ]]; then echo "dns-lock: not installed; nothing to refresh"; exit 0; fi
             d="$(installed_verdict dns_bypass)"; e="$(installed_verdict doh_out)"
             [[ -n "$d" && -n "$e" ]] || die "cannot read both installed modes from $NFT_FILE; nothing changed"
             DOH_FRESH=fresh; install_table "$d" "$e"; status ;;
  --install-refresh)
             install -d -m 0755 -o root -g root "$LIB"
             for f in "${ENGINE[@]}"; do install -m 0644 -o root -g root "$HERE/$f" "$LIB/$f"; done
             chmod 0755 "$LIB/apply.sh"
             for u in "${REFRESH_UNITS[@]}"; do install -m 0644 -o root -g root "$HERE/$u" "/etc/systemd/system/$u"; done
             systemctl daemon-reload
             systemctl enable --now corporatetraveldc-dnslock-refresh.timer >/dev/null
             echo "dns-lock: engine copied to $LIB; weekly refresh enabled, next: $(systemctl show -p NextElapseUSecRealtime --value corporatetraveldc-dnslock-refresh.timer)" ;;
  --status)  status ;;
  --remove)  systemctl disable --now "$UNIT" 2>/dev/null || true
             systemctl disable --now corporatetraveldc-dnslock-refresh.timer 2>/dev/null || true
             for u in "${REFRESH_UNITS[@]}"; do rm -f "/etc/systemd/system/$u"; done
             rm -rf "$LIB"
             "$NFT" delete table inet ctdc_dnslock 2>/dev/null || true
             rm -f "$NFT_FILE" "$UNIT_FILE"; systemctl daemon-reload; echo "dns-lock: removed" ;;
  *) die "usage: apply.sh --unbound | --audit | --enforce | --doh-audit | --doh-enforce | --refresh | --install-refresh | --status | --remove" ;;
esac
