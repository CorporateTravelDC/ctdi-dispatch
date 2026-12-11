# scripts/lib/relay-gate.sh -- the relay hold, LIVE and driven by the signed heavy-job policy (operator 2026-12-10).
# Sourced by scripts/lib/guarded-land.sh, which uses relay_gate as gate() when the relay did not define one.
#
# WHY: a relay held for 80+ minutes on corporatetraveldc-personal-notes-import (timer OnUnitActiveSec=2min, timeout
# 300 s): it is almost always running, and the old gate waited for every running heavy-job member (from a status
# snapshot taken every 5 minutes, so it nearly always caught the poller mid-run). The box-side stopgap
# /srv/ctdc-ea/lib/gate.sh exempted it by name and by live timer interval; this moves the classification into
# config/heavy-job-policy.json "tiers": a member whose tier has relay_hold false is never waited for.
#
# RULE: relay_gate NAME holds while
#   - `scripts/heavy-job-policy.py relay-hold` lists a member (relay_hold tier, running, or queued and dispatchable
#     now), checked live every RELAY_GATE_POLL_S seconds (default 60); or
#   - the load guard's tier is not 0 (its state file, read live); or
#   - the policy cannot answer (relay-hold failed): fail closed, named in the hold line, retried every poll.
# No time limit (relays wait; a lone relay is stopped by hand). A line is printed on the first poll and every 5th.
# Overridable: RELAY_GATE_POLL_S, RELAY_GATE_GUARD_STATE.

RELAY_GATE_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"

# 2026-12-11 (operator): rpubhist and rrootzone each held 40-60 min behind a heavy MODEL job (aam-daily-watch,
# trains-yachts-daily-watch) that was only waiting on the model server and used almost no CPU of its own. A held member
# whose own CPU use over the last sampling interval is below RELAY_GATE_IDLE_CPU_S seconds (default 3) is no longer
# waited for; one whose CPU accounting can't be read still is. The land itself still pauses every heavy job for its
# fast-forward and starts it again afterwards (hj_pause / hj_resume), so a waiting job is rerun, not lost.
_relay_gate_cpu_ns() { local v; v="$(systemctl --user show -p CPUUsageNSec --value "$1" </dev/null 2>/dev/null)"; [[ "$v" =~ ^[0-9]+$ ]] && echo "$v"; }

relay_gate() {   # relay_gate NAME -- return 0 once nothing the relay must wait for is running
  local n=0 why held rc tier u cur busy idle poll="${RELAY_GATE_POLL_S:-60}" idle_s="${RELAY_GATE_IDLE_CPU_S:-3}"
  local -A prev=()
  local state="${RELAY_GATE_GUARD_STATE:-/var/lib/corporatetraveldc/thermal_ingest_guard_state.json}"
  [[ "$poll" =~ ^[0-9]+$ ]] || poll=60
  while :; do
    why=""
    tier="$(RELAY_GATE_STATE="$state" python3 - <<'PY'
import json, os
try:
    print(json.load(open(os.environ["RELAY_GATE_STATE"])).get("tier", 0) or "")
except Exception:
    print("")
PY
)"
    [[ -n "$tier" && "$tier" != 0 ]] && why="the load guard is at tier $tier"
    held="$(python3 -B "$RELAY_GATE_ROOT/scripts/heavy-job-policy.py" relay-hold </dev/null 2>/dev/null)" && rc=0 || rc=$?
    if (( rc != 0 )); then
      why+="${why:+; }the heavy-job policy could not answer (relay-hold rc=$rc)"
    elif [[ -n "$held" ]]; then
      busy=""; idle=""
      for u in $held; do
        # only a RUNNING member can be "waiting on the model"; a queued or due one is still waited for, as before
        if [[ "$(systemctl --user is-active "$u" </dev/null 2>/dev/null)" != active* ]]; then busy+="${u}"$'\n'; continue; fi
        cur="$(_relay_gate_cpu_ns "$u")"
        if [[ -n "$cur" && -z "${prev[$u]:-}" ]]; then sleep "${RELAY_GATE_SAMPLE_S:-20}"; prev[$u]="$cur"; cur="$(_relay_gate_cpu_ns "$u")"; fi
        if [[ -n "$cur" && -n "${prev[$u]:-}" ]] && (( cur - prev[$u] < idle_s * 1000000000 )); then
          idle+="${u} "
        else
          busy+="${u}"$'\n'
        fi
        [[ -n "$cur" ]] && prev[$u]="$cur"
      done
      [[ -n "$idle" ]] && (( n % 5 == 0 )) && echo "   not holding for (waiting on the model, almost no CPU of their own): $(sed 's/corporatetraveldc-//g; s/\.service//g' <<< "$idle")"
      [[ -n "${busy//$'\n'/}" ]] && why+="${why:+; }$(sed '/^$/d; s/^corporatetraveldc-//; s/\.service$//' <<< "$busy" | paste -sd, -) running or due"
    fi
    [[ -z "$why" ]] && return 0
    (( n++ % 5 == 0 )) && echo "   holding before ${1:-the relay}: ${why}  ($(date -u +%H:%MZ); live check every ${poll} s)"
    sleep "$poll"
  done
}
