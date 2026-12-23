#!/usr/bin/env bash
# scripts/pg-canary-weekly.sh -- the weekly forced Postgres image update (operator 2026-12-23: "a timer that forces an
# update run every 7 days, during a maintenance window if needed"). Run by corporatetraveldc-pg-canary-weekly.timer.
#
# WHY: the full rollout and the stack refresh skip every Postgres container by design (their image changes only
# through scripts/safe-pg-image-update.sh), and only a repin ran that canary. On 12-23 nothing showed when the last
# canary had run for the main database, and the refresh log called both Postgres containers SKIPPED.
#
# Order:
#   1. take the heavy-work turn (scripts/lib/heavy_lock.sh), so it never overlaps a stack refresh, a rollout, the
#      nightly backup or the restore test; a metered uplink defers it (heavy_lock's default-deny);
#   2. wait for load headroom (scripts/relay-wait-load.sh, the baseline-following gate);
#   3. pause the heavy jobs (hj_pause), and ALWAYS resume them on exit, whatever happened (hj_resume, trap);
#   4. run scripts/build/repin-pg-canary.sh with APPLY=1: every Postgres gets the isolated canary, and the new image
#      only on a clean canary, the main database last;
#   5. write a dated run record with each instance's result line.
# Exit: 0 when every instance is current, applied or skipped as not running; 1 when any canary or apply FAILED;
# 75 when it was deferred (no turn, or no load headroom, in time). A nonzero exit fires the unit's OnFailure alert.
#
# Record: ~/rollout-logs/pg-canary-weekly-YYYYMMDD-HHMM.log (beside the stack-refresh logs, which
# /srv/ctdc-ea/rrread copies for the EA), and the same result lines go to the unit's journal.
#
# Test hooks (tests/scripts/test_pg_canary_weekly_20261223.py): PG_WEEKLY_REPIN, PG_WEEKLY_WAIT_LOAD,
# PG_WEEKLY_GUARD_LIB, PG_WEEKLY_LOG_DIR, PG_WEEKLY_TURN_MAX_S, HEAVY_LOCK_DIR, HJ_PAUSE_BASE.
set -uo pipefail
REPO="${REPO:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
cd "$REPO" || exit 1
REPIN="${PG_WEEKLY_REPIN:-$REPO/scripts/build/repin-pg-canary.sh}"
WAIT_LOAD="${PG_WEEKLY_WAIT_LOAD:-$REPO/scripts/relay-wait-load.sh}"
GUARD_LIB="${PG_WEEKLY_GUARD_LIB:-$REPO/scripts/lib/guarded-land.sh}"
LOG_DIR="${PG_WEEKLY_LOG_DIR:-$HOME/rollout-logs}"
TURN_MAX_S="${PG_WEEKLY_TURN_MAX_S:-10800}"
# the pause records stay in the operator's own state, never in an agent's folder
export HJ_PAUSE_BASE="${HJ_PAUSE_BASE:-$HOME/.local/state/ctdc/pg-canary-weekly}"
mkdir -p "$LOG_DIR" "$HJ_PAUSE_BASE"
REC="$LOG_DIR/pg-canary-weekly-$(date -u +%Y%m%d-%H%M).log"
say() { echo "$*" | tee -a "$REC"; }

say "== pg-canary-weekly $(date -u +%FT%TZ) at $(git rev-parse --short HEAD 2>/dev/null || echo '?')"

source "$REPO/scripts/lib/heavy_lock.sh"
# process substitution, not a pipeline: the lock (fd 8) and the pause record must belong to THIS shell
if ! heavy_lock_acquire "pg canary weekly" "$TURN_MAX_S" > >(tee -a "$REC") 2>&1; then
  say "RESULT: DEFERRED -- no heavy-work turn within ${TURN_MAX_S}s; nothing was started"; exit 75
fi

if ! RELAY_LOAD_WAIT_MAX_S="${RELAY_LOAD_WAIT_MAX_S:-5400}" "$WAIT_LOAD" </dev/null > >(tee -a "$REC") 2>&1; then
  say "RESULT: DEFERRED -- no load headroom in time; nothing was started"; exit 75
fi

source "$GUARD_LIB"
resumed=0
finish() { (( resumed )) && return; resumed=1; hj_resume > >(tee -a "$REC") 2>&1; }
trap finish EXIT
hj_pause > >(tee -a "$REC") 2>&1

out="$(APPLY=1 bash "$REPIN" </dev/null 2>&1)"; rc=$?
printf '%s\n' "$out" >> "$REC"
say "== results"
sed -n '/^######## Postgres canary summary/,$p' <<< "$out" | sed '1d' | tee -a "$REC"
if (( rc == 0 )); then say "RESULT: OK -- every Postgres is current, applied or skipped as not running"
else say "RESULT: FAILED -- at least one canary or apply failed (exit $rc); the live container of a failed one is untouched"; fi
finish
say "== record: $REC"
exit $(( rc == 0 ? 0 : 1 ))
