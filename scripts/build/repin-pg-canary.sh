#!/usr/bin/env bash
# scripts/build/repin-pg-canary.sh -- the repin's Postgres step (operator 2026-12-15): every Postgres the box runs gets
# the canary of scripts/safe-pg-image-update.sh, and the new image only on a clean canary.
#
# WHY: the full rollout skips Postgres by design (its image changes only through the canary), and nothing ran the
# canary on a schedule, so on 12-15 all three Postgres containers were on an image of unknown age while the 12-12
# repin reported "every image". The repin now runs this step for each of them.
#
# Per instance, in order (the main database last, so a failure there never blocks the others):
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

# The Executive Standard's own repository (its comments database, es-postgres, 2026-12-20).
ES_REPO="${ES_REPO:-/opt/corporatetraveldc/private/executivestandard-website}"

# name | container | unit | database | user | secrets file | canary port | config pair the live one runs (config/<x>.conf
# and config/pg_hba<suffix>.conf; "-" = the image's stock defaults; a pair of absolute paths = another repository's
# files), so the canary runs exactly what live runs | image ("-" or absent = the postgres:16-alpine tag) | quadlet that
# must pin that same image (absent = no check)
# 2026-12-20: es-postgres pins its image by digest in its quadlet. The canary tests that pinned image (a tag would test
# an image the live unit never runs) and refuses when the row and the quadlet disagree: bump both in signed changes.
INSTANCES=(
  "office|corporatetraveldc-pgsql-office|corporatetraveldc-pgsql-office.service|office|office_owner|/etc/corporatetraveldc/pgsql-office-secrets.env|15434|postgresql-office.conf:pg_hba-office.conf"
  "nextcloud|nextcloud-db|nextcloud-db.service|nextcloud|nextcloud|$HOME/.config/nextcloud/nextcloud-secrets.env|15433|-"
  "es|es-postgres|es-postgres.service|artalk|es_admin|/etc/corporatetraveldc/es-postgres.env|15435|$ES_REPO/comments/postgresql-es.conf:$ES_REPO/comments/pg_hba-es.conf|docker.io/library/postgres:16-alpine@sha256:e7642ac3e515e24afb33f63eb6a21f3326e4c0ae6110129f5ef206ee48502c93|$ES_REPO/.config/containers/systemd/es-postgres.container"
  "dispatch|corporatetraveldc-pgsql|corporatetraveldc-pgsql.service|corporatetraveldc|dispatch|/etc/corporatetraveldc/pgsql-secrets.env|15432|postgresql.conf:pg_hba.conf"
)

fail=0; declare -a RESULT=()
for row in "${INSTANCES[@]}"; do
  IFS='|' read -r name ctr unit db user secrets port conf image quadlet <<<"$row"
  echo "######## Postgres canary: $name ($ctr)  $(date -u +%H:%MZ)"
  if [[ "$(podman inspect --format '{{.State.Running}}' "$ctr" 2>/dev/null </dev/null)" != true ]]; then
    RESULT+=("$name: not running, skipped (no live schema to test against)"); echo "   not running: skipped"; continue
  fi
  if [[ -n "${quadlet:-}" ]]; then
    qimg="$(sed -n 's/^Image=//p' "$quadlet" 2>/dev/null | head -n 1)"
    if [[ "$qimg" != "$image" ]]; then
      RESULT+=("$name: PIN MISMATCH (row ${image##*@}, quadlet ${qimg:-missing}; live untouched)")
      echo "   !! the canary row and $quadlet pin different images: bump both in signed changes"; fail=1; continue
    fi
  fi
  envs=(LIVE_CONTAINER="$ctr" LIVE_SERVICE="$unit" PG_DB="$db" PG_USER="$user" LIVE_SECRETS="$secrets"
        CANARY_PORT="$port")
  if [[ -n "${image:-}" && "$image" != - ]]; then envs+=(IMAGE="$image"); fi
  if [[ "$conf" == - ]]; then envs+=(PGCONF= HBACONF=)
  elif [[ "$conf" == /* ]]; then envs+=(PGCONF="${conf%%:*}" HBACONF="${conf##*:}")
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
