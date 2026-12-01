#!/usr/bin/env bash
# config/pihole/profiles/app-allow/apply.sh -- 2026-11-30: allow one app through Pi-hole with the rules in
# <app>.allow, instead of blocking it (operator: move WhatsApp from the blocklist to an allowlist). Pi-hole's allow
# always beats a block, so the rules work whichever adlist (Blocklist Project, the merged list, HaGeZi) carries the
# names. Root only. The rules file is parsed and validated line by line, never sourced or evaluated.
#
#   add APP     put APP's rules in (idempotent; each carries the comment ctdc-app-allow:APP), then run the checks
#   remove APP  take APP's rules out, then show what resolves
#   check APP   allowed names must resolve through Pi-hole; blocked names must still be blocked
#   status      every Pi-hole allow rule this profile put in
#   rules APP   print APP's validated rules (no root; the tests use it)
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PIHOLE_DNS="${PIHOLE_DNS:-127.0.0.1}"
die() { echo "app-allow: $*" >&2; exit 1; }
root() { (( EUID == 0 )) || die "run as root (sudo)"; }

DOMAIN_RE='^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$'
REGEX_RE='^\^[][a-z0-9.\\()?+*|-]+\$$'

rules() {   # APP -> "KIND VALUE" lines, validated
  local app="$1" f kind val rest n=0
  [[ "$app" =~ ^[a-z0-9-]{1,32}$ ]] || die "app name: letters, digits and - only"
  f="$HERE/$app.allow"
  [[ -f "$f" ]] || die "no rules file $f"
  while IFS= read -r line || [[ -n "$line" ]]; do
    n=$((n + 1))
    line="${line%%#*}"
    [[ -z "${line// /}" ]] && continue
    read -r kind val rest <<< "$line"
    [[ -z "$rest" && -n "$val" ]] || die "$f line $n: KIND VALUE"
    case "$kind" in
      wild|exact|allowed|blocked) [[ "$val" =~ $DOMAIN_RE ]] || die "$f line $n: not a domain name" ;;
      regex) [[ "$val" =~ $REGEX_RE ]] || die "$f line $n: an anchored ^...\$ pattern of [a-z0-9.\\()?+*|-] only"
             [[ "$val" == *"$app"* ]] || die "$f line $n: a regex must name the app ($app), so it cannot open other names" ;;
      *) die "$f line $n: unknown kind $kind" ;;
    esac
    echo "$kind $val"
  done < "$f"
}

resolve() {   # NAME -> "STATUS ANSWER..." through Pi-hole
  local out st
  out="$(dig +tries=1 +time=3 "@$PIHOLE_DNS" "$1" A 2>/dev/null || true)"
  st="$(sed -n 's/.*status: \([A-Z]*\).*/\1/p' <<< "$out" | sed -n 1p)"
  echo "${st:-TIMEOUT} $(awk '$3 == "IN" && $4 == "A" {print $5}' <<< "$out" | paste -sd' ' -)"
}

check() {
  local app="$1" kind name r st ans fails=0
  while read -r kind name; do
    [[ "$kind" == allowed || "$kind" == blocked ]] || continue
    r="$(resolve "$name")"; st="${r%% *}"; ans="${r#* }"
    if [[ "$kind" == allowed ]]; then
      if [[ "$st" == NOERROR && -n "$ans" && "$ans" != 0.0.0.0 ]]; then echo "   PASS  $name resolves"; else echo "   FAIL  $name: $st ${ans:-no answer} (should resolve)"; fails=$((fails + 1)); fi
    else
      if [[ "$st" == NXDOMAIN || -z "$ans" || "$ans" == 0.0.0.0 ]]; then echo "   PASS  $name still blocked"; else echo "   FAIL  $name resolves to $ans (should stay blocked)"; fails=$((fails + 1)); fi
    fi
  done < <(rules "$app")
  (( fails == 0 )) || die "$fails check(s) failed"
  echo "app-allow: $app checks pass"
}

add() {
  local app="$1" kind val c="ctdc-app-allow:$1"
  mapfile -t R < <(rules "$app")
  for r in "${R[@]}"; do
    read -r kind val <<< "$r"
    case "$kind" in
      wild)  pihole --allow-wild -q --comment "$c" "$val" </dev/null ;;
      regex) pihole --allow-regex -q --comment "$c" "$val" </dev/null ;;
      exact) pihole allow -q --comment "$c" "$val" </dev/null ;;
    esac
    [[ "$kind" == allowed || "$kind" == blocked ]] || echo "   allow $kind $val"
  done
  sleep 2
  check "$app"
}

remove() {
  local app="$1" kind val
  mapfile -t R < <(rules "$app")
  for r in "${R[@]}"; do
    read -r kind val <<< "$r"
    case "$kind" in
      wild)  pihole --allow-wild -q -d "$val" </dev/null || true ;;
      regex) pihole --allow-regex -q -d "$val" </dev/null || true ;;
      exact) pihole allow -q -d "$val" </dev/null || true ;;
    esac
    [[ "$kind" == allowed || "$kind" == blocked ]] || echo "   removed $kind $val"
  done
  sleep 2
  while read -r kind val; do
    [[ "$kind" == allowed ]] && echo "   $val: $(resolve "$val")"
  done < <(rules "$app")
  return 0
}

status() {
  echo "app-allow: Pi-hole allow rules from this profile (comment ctdc-app-allow:*)"
  pihole-FTL sqlite3 /etc/pihole/gravity.db \
    "SELECT CASE type WHEN 0 THEN 'exact' WHEN 2 THEN 'regex' END, enabled, domain, comment FROM domainlist WHERE type IN (0, 2) AND comment LIKE 'ctdc-app-allow:%' ORDER BY comment, type, domain;" </dev/null
}

case "${1:-}" in
  add)    [[ -n "${2:-}" ]] || die "usage: apply.sh add APP"; root; add "$2" ;;
  remove) [[ -n "${2:-}" ]] || die "usage: apply.sh remove APP"; root; remove "$2" ;;
  check)  [[ -n "${2:-}" ]] || die "usage: apply.sh check APP"; root; check "$2" ;;
  status) root; status ;;
  rules)  [[ -n "${2:-}" ]] || die "usage: apply.sh rules APP"; rules "$2" ;;
  *) die "usage: apply.sh add APP | remove APP | check APP | status | rules APP" ;;
esac
