#!/usr/bin/env bash
# scripts/worktree-sweep.sh -- daily: save, then remove, every worktree that has been stale for more than 48 h
# (operator rule 2026-12-15: a worktree goes when its work is done, and never more than 48 h after it goes stale).
#
# WHY: on 2026-12-15 the live checkout still carried 20 worktrees from 10-22..10-27 (49-53 days; 19 with uncommitted
# changes, one with two commits not in main). Stale copies hold old quadlets and old code that a scan must never use.
#
# Scope: every main checkout under $REPOS_DIR (a .git DIRECTORY) and every worktree git lists for it (never the main
# checkout itself), plus guard worktrees a killed relay left in $GUARD_BASE. Stale = no file outside .git changed in
# $STALE_H hours. Before removal each one is saved to $SAVE_DIR/<date>/:
#   <name>.head, <name>.diff (every uncommitted change, binary-safe), <name>-untracked.tgz,
#   <name>-commits/ (each commit it holds that its checkout's HEAD does not, as patch files)
# A worktree whose save fails is KEPT and named, and the run exits 1 (the unit's OnFailure notifies).
#   --dry-run   name what would go and change nothing
set -uo pipefail
REPOS_DIR="${REPOS_DIR:-/opt/corporatetraveldc/private}"
GUARD_BASE="${GUARD_BASE:-$HOME/.cache/ctdc-guard}"
SAVE_DIR="${SAVE_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/corporatetraveldc/worktree-saves}"
STALE_H="${STALE_H:-48}"
DRY=0; [[ "${1:-}" == --dry-run ]] && DRY=1
OUT="$SAVE_DIR/$(date -u +%Y%m%d)"
g() { git -c safe.directory='*' -C "$1" "${@:2}"; }
stale() { [[ -z "$(find "$1" -path "$1/.git" -prune -o -type f -newermt "-${STALE_H} hours" -print -quit 2>/dev/null)" ]]; }

swept=0; kept=0; fresh=0
save_and_remove() {   # save_and_remove MAIN WORKTREE
  local m="$1" w="$2" name tip head ahead ok=1
  name="$(basename "$w")"; tip="$(g "$m" rev-parse HEAD)"; head="$(g "$w" rev-parse HEAD 2>/dev/null)"
  ahead="$(g "$m" rev-list --count "$tip..$head" 2>/dev/null || echo '?')"
  echo "   $name ($(basename "$m")): stale, $(g "$w" status --porcelain | wc -l) changed, $ahead commit(s) not in HEAD"
  (( DRY )) && return 0
  mkdir -p "$OUT"
  echo "$head" > "$OUT/$name.head" || ok=0
  g "$w" diff HEAD --binary > "$OUT/$name.diff" || ok=0
  g "$w" ls-files --others --exclude-standard -z | tar --null -C "$w" -T - -czf "$OUT/$name-untracked.tgz" || ok=0
  if [[ "$ahead" != 0 ]]; then g "$w" format-patch -q -o "$OUT/$name-commits" "$tip..$head" >/dev/null || ok=0; fi
  if (( ! ok )); then echo "!! $name: save failed; KEPT"; kept=$((kept + 1)); return 0; fi
  if g "$m" worktree remove --force "$w" </dev/null; then swept=$((swept + 1)); echo "      saved to $OUT and removed"
  else echo "!! $name: remove failed (its saved copy is in $OUT)"; kept=$((kept + 1)); fi
}

for m in "$REPOS_DIR"/*/; do
  m="${m%/}"; [[ -d "$m/.git" ]] || continue
  while read -r w; do
    [[ "$w" == "$m" || ! -d "$w" ]] && continue
    if stale "$w"; then save_and_remove "$m" "$w"; else fresh=$((fresh + 1)); fi
  done < <(g "$m" worktree list --porcelain | awk '/^worktree /{print $2}')
  (( DRY )) || g "$m" worktree prune
done
for w in "$GUARD_BASE"/*/; do
  [[ -d "$w" ]] || continue; w="${w%/}"
  stale "$w" || { fresh=$((fresh + 1)); continue; }
  m="$(cd "$w" && realpath "$(g "$w" rev-parse --git-common-dir)/.." 2>/dev/null)"
  [[ -n "$m" && -d "$m/.git" ]] && save_and_remove "$m" "$w" || echo "   guard leftover $(basename "$w"): not a worktree of a checkout; left for a person"
done
echo "worktree-sweep$( ((DRY)) && echo ' (dry run)'): $swept swept, $kept kept (failed save or remove), $fresh within ${STALE_H} h left alone"
(( kept == 0 ))
