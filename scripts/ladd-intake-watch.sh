#!/usr/bin/env bash
# scripts/ladd-intake-watch.sh -- the LADD intake watcher (operator 2026-12-22): "a path watcher that looks for new
# data files in /run/user/1000/ladd-intake/ and just runs the import script when new files are seen", with an ntfy
# alert on success (the numbers) and on failure. docs/LADD_CUI_HANDLING.md "Intake watcher".
#
#   scripts/ladd-intake-watch.sh            the service run (corporatetraveldc-ladd-intake.path starts it)
#   scripts/ladd-intake-watch.sh --clear    remove the hold and start the service once
#   scripts/ladd-intake-watch.sh --status   hold yes/no and the intake file count
#
# One run:
#  1. LOCK: flock on a lock file beside the intake (never inside it: the import checks the intake is empty after the
#     erase). A second trigger while a run holds it does nothing.
#  2. HOLD: after any failed import the hold marker exists, and no new file starts a run (exit 3 puts the files back
#     in the intake; without the hold a new trigger could loop). The operator clears it with --clear, or a manual
#     `bash /srv/ctdc-ea/rl` that succeeds removes it (scripts/import-ladd.sh does that at the end).
#  3. SETTLE: scp writes in place, so the trigger can fire on a partial file. Wait until the folder's names, sizes and
#     times are unchanged for LADD_INTAKE_SETTLE_S (60 s), polling; give up after LADD_INTAKE_SETTLE_MAX_S.
#  4. CHECKS, before anything is touched: every file is a .txt with a role (the import encrypts and removes each file
#     as it goes, so a nameless role mid-loop would lose the files before it); at least one Industry or Source filter
#     file (a remove-only drop waits, one notice per distinct drop); no ~/LADD_* files from the last 2 days (that path
#     needs sudo and a terminal, which a service has not); the checkout's import passes rl's own guard and the signed
#     manifest.
#  5. LOAD: scripts/relay-wait-load.sh, the baseline-following relay gate that the import itself also calls.
#  6. IMPORT: `bash scripts/import-ladd.sh --same-week protect` from the signed checkout, as /srv/ctdc-ea/rl runs it
#     (operator 2026-12-29: the watcher assumes same-week protect; an aircraft in this week's remove file and in this
#     week's filter file stays protected as cautionary instead of stopping the import. LADD_INTAKE_SAME_WEEK=fail
#     restores the refusal). Its output
#     goes to a private file on tmpfs (it names the FAA files), is parsed for counts by scripts/ladd_intake_report.py
#     and is then removed. The journal and the alert get counts only.
# Handled outcomes exit 0 (the alert is the signal): a failed unit would sit in the drift check's Known bad list.
set -uo pipefail
SELF_DIR="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)"
REPO="${LADD_INTAKE_REPO:-$(cd "$SELF_DIR/.." && pwd)}"
RUNDIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
INTAKE="${LADD_INTAKE:-$RUNDIR/ladd-intake}"
STATE="${LADD_INTAKE_STATE:-$HOME/.local/state/ctdc}"
HOLD="$STATE/ladd-intake.hold"
WAITNOTE="$STATE/ladd-intake.waitnote"
LOCK="${LADD_INTAKE_LOCK:-$RUNDIR/ladd-intake-watch.lock}"
SETTLE_S="${LADD_INTAKE_SETTLE_S:-60}"
SETTLE_MAX_S="${LADD_INTAKE_SETTLE_MAX_S:-1800}"
POLL_S="${LADD_INTAKE_POLL_S:-5}"
LOAD_WAIT_S="${LADD_INTAKE_LOAD_WAIT_S:-7200}"
SAME_WEEK="${LADD_INTAKE_SAME_WEEK:-protect}"   # operator 2026-12-29: protect by default
UNIT=corporatetraveldc-ladd-intake.service
PY="$SELF_DIR/ladd_intake_report.py"
HOLD_CMD="bash $REPO/scripts/ladd-intake-watch.sh --clear"

log() { echo "ladd-intake: $*"; }
[[ "$SAME_WEEK" == protect || "$SAME_WEEK" == fail ]] || { echo "ladd-intake: LADD_INTAKE_SAME_WEEK must be protect or fail" >&2; exit 64; }
alert() {   # alert ARGS... -> scripts/ladd_intake_report.py (the env loader carries the ntfy token; tests use an outbox)
  if [[ -n "${LADD_INTAKE_OUTBOX:-}" ]]; then python3 -B "$PY" "$@" </dev/null
  else "$REPO/scripts/with-dispatch-env.sh" python3 -B "$PY" "$@" </dev/null; fi
}
listing() {   # names, sizes and mtimes of the intake's entries (dot entries are the import's own); never printed
  find "$INTAKE" -mindepth 1 -maxdepth 1 ! -name '.*' -printf '%f\t%s\t%T@\t%y\n' 2>/dev/null | LC_ALL=C sort
}
count() { find "$INTAKE" -mindepth 1 -maxdepth 1 ! -name '.*' 2>/dev/null | wc -l; }

case "${1:-}" in
  --clear)
    rm -f "$HOLD" "$WAITNOTE"
    log "hold cleared; starting $UNIT once"
    exec systemctl --user start --no-block "$UNIT" ;;
  --status)
    if [[ -e "$HOLD" ]]; then echo "hold: yes ($(tr '\n' ' ' < "$HOLD"))"; else echo "hold: no"; fi
    echo "intake: $(count) file(s)"; exit 0 ;;
  "") ;;
  *) echo "usage: $0 [--clear|--status]" >&2; exit 64 ;;
esac

[[ -d "$STATE" ]] || install -d -m 0700 "$STATE"
exec 9>"$LOCK"
flock -n 9 || { log "another run holds the lock; this trigger does nothing"; exit 0; }

DONE=0; IMPORT_STARTED=0; OUT=""
on_exit() {
  local rc=$?
  [[ -n "$OUT" ]] && rm -f "$OUT"
  if (( ! DONE && IMPORT_STARTED )); then
    printf 'time=%s\nexit=%s\nstep=stopped\n' "$(date -u +%Y-%m-%dT%H:%MZ)" "$rc" > "$HOLD"
    alert notice crashed --count "$rc" --hold-cmd "$HOLD_CMD" || true
    log "stopped during the import (rc=$rc); hold set"
  fi
}
trap on_exit EXIT
trap 'exit 143' TERM INT

[[ -d "$INTAKE" ]] || { log "no intake folder; nothing to do"; DONE=1; exit 0; }
n="$(count)"
(( n > 0 )) || { log "intake empty; nothing to do"; DONE=1; exit 0; }

if [[ -e "$HOLD" ]]; then
  if ! grep -qx 'notified=1' "$HOLD"; then
    alert notice held --count "$n" --hold-cmd "$HOLD_CMD" && echo 'notified=1' >> "$HOLD"
  fi
  log "held after a failed run; $n file(s) in the intake; not imported (clear: --clear)"
  DONE=1; exit 0
fi

# 3. settle
start=$SECONDS; last="$(listing)"; stable=$SECONDS
log "$n entr(ies) in the intake; waiting until the copy is unchanged for ${SETTLE_S} s"
while (( SECONDS - stable < SETTLE_S )); do
  if (( SECONDS - start >= SETTLE_MAX_S )); then
    alert notice settle-timeout --count "$(( SETTLE_MAX_S / 60 ))" --hold-cmd "systemctl --user start $UNIT"
    log "the intake did not settle in ${SETTLE_MAX_S} s; not imported"
    DONE=1; exit 0
  fi
  sleep "$POLL_S"
  cur="$(listing)"
  [[ "$cur" == "$last" ]] || { last="$cur"; stable=$SECONDS; }
done
n="$(count)"
(( n > 0 )) || { log "intake empty after the settle; nothing to do"; DONE=1; exit 0; }

# 4. checks (names are matched here, never printed)
filters=0; removes=0; bad=0
while IFS= read -r -d '' f; do
  b="${f##*/}"
  [[ -f "$f" && "$b" == *.txt ]] || { bad=$((bad + 1)); continue; }
  case "$b" in *[Rr]emove*) removes=$((removes + 1)) ;; *Industry*|*Source*) filters=$((filters + 1)) ;; *) bad=$((bad + 1)) ;; esac
done < <(find "$INTAKE" -mindepth 1 -maxdepth 1 ! -name '.*' -print0)
log "settled: $n file(s): $filters filter, $removes remove, $bad without a role"
if (( bad > 0 )); then
  alert notice refuse-names --count "$bad"; log "not imported: $bad file(s) the import cannot take"; DONE=1; exit 0
fi
if (( filters == 0 )); then
  key="$(listing | sha256sum | cut -d' ' -f1)"
  if [[ "$(cat "$WAITNOTE" 2>/dev/null)" != "$key" ]]; then
    alert notice wait-filter --count "$n" && (umask 077; echo "$key" > "$WAITNOTE")
  fi
  log "remove-only drop ($removes file(s)); waiting for a filter file"; DONE=1; exit 0
fi
home="$(find "$HOME" -maxdepth 1 -type f -name 'LADD_*' -newermt '-2 days' 2>/dev/null | wc -l)"
if (( home > 0 )); then
  alert notice refuse-home --count "$home"; log "not imported: $home ~/LADD_* file(s) need the manual run"; DONE=1; exit 0
fi
IMP="$REPO/scripts/import-ladd.sh"
if ! { [[ -f "$IMP" ]] && grep -qF "ladd_lookaside.py" "$IMP" && grep -qF "wait_ctr" "$IMP" && grep -qF -- "--same-week" "$IMP"; } \
   || ! (cd "$REPO" && bash scripts/verify-manifest.sh scripts/import-ladd.sh scripts/import-ladd-filter.py \
           scripts/ladd_lookaside.py scripts/relay-wait-load.sh scripts/ladd-intake-watch.sh \
           scripts/ladd_intake_report.py </dev/null >/dev/null 2>&1); then
  alert notice guard --count "$n" --hold-cmd "systemctl --user start $UNIT"
  log "not imported: the import failed rl's guard or the signed manifest"; DONE=1; exit 0
fi

# 5. load
if ! RELAY_LOAD_WAIT_MAX_S="$LOAD_WAIT_S" "$REPO/scripts/relay-wait-load.sh" </dev/null; then
  alert notice load --count "$(( LOAD_WAIT_S / 60 ))" --hold-cmd "systemctl --user start $UNIT"
  log "not imported: load wait timed out"; DONE=1; exit 0
fi

# 6. import. A pipe, not a plain redirect: the import tees its own output through a process substitution, and `cat`
# ends only when that tee has closed too, so the summary lines are all in the file before it is parsed.
OUT="$(umask 077; mktemp -p "$RUNDIR" ladd-intake-out.XXXXXX)"
log "importing ($filters filter, $removes remove file(s); same-week $SAME_WEEK)"
IMPORT_STARTED=1
(cd "$REPO" && exec bash scripts/import-ladd.sh --same-week "$SAME_WEEK") </dev/null 2>&1 | cat > "$OUT"
rc=${PIPESTATUS[0]}
left="$(count)"
alert report --rc "$rc" --out "$OUT" --intake "$left" --hold-cmd "$HOLD_CMD" --same-week "$SAME_WEEK"
if (( rc == 0 )) && grep -qF "import-ladd.sh complete" "$OUT"; then
  rm -f "$HOLD" "$WAITNOTE"
  log "import complete; intake holds $left file(s)"
else
  step="$(grep -oE '^== [0-9]\.' "$OUT" | tail -1 | tr -dc '0-9')"
  printf 'time=%s\nexit=%s\nstep=%s\n' "$(date -u +%Y-%m-%dT%H:%MZ)" "$rc" "${step:-none}" > "$HOLD"
  log "import FAILED (exit $rc, step ${step:-none}); intake holds $left file(s); HELD (clear: --clear)"
fi
rm -f "$OUT"; OUT=""
DONE=1
exit 0
