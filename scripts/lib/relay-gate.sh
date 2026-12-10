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

relay_gate() {   # relay_gate NAME -- return 0 once nothing the relay must wait for is running
  local n=0 why held rc tier poll="${RELAY_GATE_POLL_S:-60}"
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
      why+="${why:+; }$(sed 's/^corporatetraveldc-//; s/\.service$//' <<< "$held" | paste -sd, -) running or due"
    fi
    [[ -z "$why" ]] && return 0
    (( n++ % 5 == 0 )) && echo "   holding before ${1:-the relay}: ${why}  ($(date -u +%H:%MZ); live check every ${poll} s)"
    sleep "$poll"
  done
}
