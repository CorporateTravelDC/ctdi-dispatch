#!/usr/bin/env bash
# scripts/build/repin-pg-canary.sh -- the repin's Postgres step (operator 2026-12-15): every Postgres the box runs gets
# the canary of scripts/safe-pg-image-update.sh, and the new image only on a clean canary.
#
# WHY: the full rollout skips Postgres by design (its image changes only through the canary), and nothing ran the
# canary on a schedule, so on 12-15 all three Postgres containers were on an image of unknown age while the 12-12
# repin reported "every image". The repin now runs this step for each of them.
#
# Per instance, in order (the main database last, so a failure there never blocks the other two):
#   test    pull the image; "no update available" -> current, nothing started; else an isolated canary loads the
#           live schema plus a real-data sample and checks it ("RESULT: PASS" / FAIL). Read-only against live.
#   apply   only after PASS, and only when APPLY=1 (the default in the repin relay): restart the live unit on the
#           validated image and wait for pg_isready. A FAIL leaves the live container untouched (canary kept for
#           inspection; `safe-pg-image-update.sh cleanup` with the same variables removes it).
#   skipped an instance whose container is not running: there is no live schema to test against (reported).
# The caller pauses the heavy jobs around this step (the repin relay: hj_pause / hj_resume).
# Exit 1 if any instance FAILED its canary or its apply.  APPLY=0 runs the canaries only.
set -uo pipefail
REPO="${REPO:-$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)}"
APPLY="${APPLY:-1}"
SAFE="${SAFE:-$REPO/scripts/safe-pg-image-update.sh}"

# name | container | unit | database | user | secrets file | canary port | config pair the live one runs (config/<x>.conf
# and config/pg_hba<suffix>.conf; "-" = the image's stock defaults), so the canary runs exactly what live runs
INSTANCES=(
  "office|corporatetraveldc-pgsql-office|corporatetraveldc-pgsql-office.service|office|office_owner|/etc/corporatetraveldc/pgsql-office-secrets.env|15434|postgresql-office.conf:pg_hba-office.conf"
  "nextcloud|nextcloud-db|nextcloud-db.service|nextcloud|nextcloud|$HOME/.config/nextcloud/nextcloud-secrets.env|15433|-"
  "dispatch|corporatetraveldc-pgsql|corporatetraveldc-pgsql.service|corporatetraveldc|dispatch|/etc/corporatetraveldc/pgsql-secrets.env|15432|postgresql.conf:pg_hba.conf"
)

fail=0; declare -a RESULT=()
for row in "${INSTANCES[@]}"; do
  IFS='|' read -r name ctr unit db user secrets port conf <<<"$row"
  echo "######## Postgres canary: $name ($ctr)  $(date -u +%H:%MZ)"
  if [[ "$(podman inspect --format '{{.State.Running}}' "$ctr" 2>/dev/null </dev/null)" != true ]]; then
    RESULT+=("$name: not running, skipped (no live schema to test against)"); echo "   not running: skipped"; continue
  fi
  envs=(LIVE_CONTAINER="$ctr" LIVE_SERVICE="$unit" PG_DB="$db" PG_USER="$user" LIVE_SECRETS="$secrets"
        CANARY_PORT="$port")
  if [[ "$conf" == - ]]; then envs+=(PGCONF= HBACONF=)
  else envs+=(PGCONF="$REPO/config/${conf%%:*}" HBACONF="$REPO/config/${conf##*:}"); fi
  out="$(env "${envs[@]}" bash "$SAFE" test </dev/null 2>&1)"; rc=$?
  printf '%s\n' "$out" | sed 's/^/   /'
  if (( rc == 0 )) && grep -q "no update available" <<<"$out"; then
    RESULT+=("$name: current (already runs the newest image)"); continue
  fi
  if (( rc != 0 )) || ! grep -q "RESULT: PASS" <<<"$out"; then
    RESULT+=("$name: CANARY FAILED (live untouched; see above)"); fail=1; continue
  fi
  if (( ! APPLY )); then RESULT+=("$name: canary PASS, not applied (APPLY=0)"); continue; fi
  if env "${envs[@]}" bash "$SAFE" apply </dev/null 2>&1 | sed 's/^/   /'; [[ ${PIPESTATUS[0]} == 0 ]]; then
    RESULT+=("$name: canary PASS, applied (live restarted on the new image)")
  else
    RESULT+=("$name: canary PASS, APPLY FAILED (see above)"); fail=1
  fi
done
echo "######## Postgres canary summary"
printf '   %s\n' "${RESULT[@]}"
exit "$fail"
