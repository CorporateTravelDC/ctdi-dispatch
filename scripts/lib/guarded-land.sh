# scripts/lib/guarded-land.sh -- sourced by every relay that lands code (operator standing rule, 2026-12-10).
# Tracked copy of the relay-side /srv/ctdc-ea/lib/guarded-land.sh; docs/DEV_RELAY.md "Guarded land".
# scripts/relay-lint.py rule `unguarded_land` refuses a relay that signs and runs `git apply` outside it.
#
# WHY: a relay used to apply its patch to the LIVE checkout, then run tests, skills-sync, the drift check and the
# signature. For that whole window the live tree did not match the signed manifest, and anything that verifies the
# manifest when it runs refused: on 2026-12-10 the heavy-job manager crash-looped 1,806 times (06:09Z, a land that
# failed at the drift check and left the patch applied) and again during the 12:20Z land of the same patch (a
# successful land whose unsigned window was minutes long). Every heavy job was refused and the health alerts fired.
#
# RULE (every relay, however short the change):
#   1. Build, test, drift-check, sign and commit in a GUARD WORKTREE (a separate checkout of HEAD). The live
#      checkout is never touched until there is a signed commit.
#   2. Pause the heavy jobs (timers stopped at runtime, running members stopped and recorded) for the moment the live
#      checkout moves, then resume them whatever happened, starting anything interrupted or due during the pause.
#   3. Move the live checkout with `git merge --ff-only <signed commit>`: it goes from one signed tree to the next.
#      Verify the manifest on the live tree before resuming.
#   4. A failure anywhere before step 3 leaves the live checkout exactly as it was; the guard worktree is removed.
#
# Needs from the relay: cd into the live checkout ($R), `declare -A RES`. gate(): the relay's own if it defined one
# before sourcing this file (or redefines it after); otherwise relay_gate from scripts/lib/relay-gate.sh, the live
# policy-driven hold that never waits for a member whose tier has relay_hold false (operator 2026-12-10).
# Usage: land_guarded NAME PATCH SHA256 "COMMIT MESSAGE" "TEST FILES" [PRE_DRIFT_FN]
#   PRE_DRIFT_FN runs inside the guard worktree after the tests, before the drift check (install units, live configs).
#   Works called plainly under `set -euo pipefail` or as `land_guarded ... || ...`: no guard step relies on errexit
#   (bash ignores `set -e` inside a subshell that is an `if`/`||` condition, so each step checks itself).
# Overridable: GUARD_BASE (guard worktrees), HJ_PAUSE_BASE (pause records).

source "$(dirname "${BASH_SOURCE[0]}")/relay-gate.sh"
declare -F gate >/dev/null || gate() { relay_gate "$@"; }

GUARD_BASE="${GUARD_BASE:-$HOME/.cache/ctdc-guard}"
HJ_PAUSE_BASE="${HJ_PAUSE_BASE:-/srv/ctdc-ea}"
HJ_PAUSE_DIR=""

hj_pause() {   # stop every heavy-job member's timer and any running member; record them for hj_resume
  local units svc tmr pers nxt
  HJ_PAUSE_DIR="${HJ_PAUSE_BASE}/guard-pause-$(date -u +%Y%m%dT%H%M%SZ)"; mkdir -p "$HJ_PAUSE_DIR"
  : > "$HJ_PAUSE_DIR/timers"; : > "$HJ_PAUSE_DIR/services"; : > "$HJ_PAUSE_DIR/due"
  units=$(python3 - <<'PY'
import json
try:
    m = json.load(open("config/heavy-job-policy.json"))["members"]
except Exception:
    m = []
extra = ["corporatetraveldc-ops-brief.service", "corporatetraveldc-ep-advance.service",
         "corporatetraveldc-daily-opsplan.service", "corporatetraveldc-llama-council-responder.service"]
print(" ".join(sorted(set(m) | set(extra))))
PY
)
  for svc in $units; do
    tmr="${svc%.service}.timer"
    if [[ "$(systemctl --user is-active "$tmr" </dev/null 2>/dev/null)" == active ]]; then
      pers="$(systemctl --user show -p Persistent --value "$tmr" </dev/null 2>/dev/null)"
      nxt="$(systemctl --user show -p NextElapseUSecRealtime --value "$tmr" </dev/null 2>/dev/null)"
      systemctl --user stop "$tmr" </dev/null && echo "$tmr ${pers:-no} ${nxt:-}" >> "$HJ_PAUSE_DIR/timers"
    fi
    if [[ "$(systemctl --user is-active "$svc" </dev/null 2>/dev/null)" =~ ^(active|activating)$ ]]; then
      systemctl --user stop "$svc" </dev/null && echo "$svc" >> "$HJ_PAUSE_DIR/services"
    fi
  done
  HJ_PAUSED_AT=$(date +%s)
  echo "   heavy jobs paused: $(wc -l < "$HJ_PAUSE_DIR/timers") timer(s), $(wc -l < "$HJ_PAUSE_DIR/services") running job(s) stopped"
}

hj_resume() {  # restart what hj_pause stopped; start anything interrupted or due during the pause
  [[ -n "$HJ_PAUSE_DIR" && -d "$HJ_PAUSE_DIR" ]] || return 0
  local line tmr pers nxt due svc
  local -a TL SL
  mapfile -t TL < "$HJ_PAUSE_DIR/timers"
  for line in "${TL[@]}"; do
    tmr="${line%% *}"; [[ -z "$tmr" ]] && continue
    pers="$(awk '{print $2}' <<< "$line")"; nxt="$(cut -d' ' -f3- <<< "$line")"
    systemctl --user start "$tmr" </dev/null || echo "   !! could not restart $tmr"
    if [[ "$pers" != yes && -n "$nxt" && "$nxt" != n/a ]]; then
      due=$(date -d "$nxt" +%s 2>/dev/null || echo 0)
      (( due > 0 && due < $(date +%s) )) && echo "${tmr%.timer}.service" >> "$HJ_PAUSE_DIR/due"
    fi
  done
  mapfile -t SL < <(sort -u "$HJ_PAUSE_DIR/services" "$HJ_PAUSE_DIR/due")
  for svc in "${SL[@]}"; do
    [[ -z "$svc" ]] && continue
    systemctl --user start --no-block "$svc" </dev/null && echo "   started $svc (interrupted or due during the pause)"
  done
  echo "   heavy jobs resumed after $(( $(date +%s) - HJ_PAUSED_AT )) s"
  HJ_PAUSE_DIR=""
}

guard_cleanup() {
  [[ -n "${GW:-}" && -d "$GW" ]] && git worktree remove --force "$GW" >/dev/null 2>&1
  git worktree prune >/dev/null 2>&1
  GW=""
}

# 2026-12-11 (operator follow-up): a public-mirror refusal after a GOOD private push used to fail the whole land, so
# the next relay in a chain never ran (12-10: an email-shaped retired address, then git@github.com, were refused).
# The private push is the land; the public mirror is a separate publication. A refusal now leaves a loud note and a
# pending marker, and the next land retries it. A refusal means nothing was published, so nothing leaked.
PUBLIC_PENDING="${PUBLIC_PENDING:-${HOME}/.local/state/ctdc/public-push-pending}"
_public_push() {
  if scripts/push-public.sh; then
    rm -f "$PUBLIC_PENDING"
  else
    mkdir -p "$(dirname "$PUBLIC_PENDING")"
    echo "$1 $(date -u +%FT%H:%MZ)" > "$PUBLIC_PENDING"
    echo "!! the PUBLIC mirror push was refused (see above). $1 is committed, signed and pushed privately; the public"
    echo "!! mirror is behind until a later land or \`scripts/push-public.sh\` succeeds. Marker: $PUBLIC_PENDING"
  fi
  return 0
}

land_guarded() {   # land_guarded NAME PATCH SHA "MSG" "TESTS" [PRE_DRIFT_FN]
  local name="$1" patch="$2" sha="$3" msg="$4" tests="$5" pre="${6:-}"
  local idx rc new e u kind subj live="$PWD"
  [[ "$patch" == /* ]] || patch="$live/$patch"    # the guard steps run after `cd "$GW"`
  subj="${msg%%$'\n'*}"; subj="${subj:0:100}"     # subject only: a newline in a -F pattern matches every line
  echo; echo "######## $name  ($(date -u +%H:%MZ))  [guarded land]"
  gate "$name"
  echo "${sha}  ${patch}" | sha256sum -c - || return 1
  # 2026-12-12 (operator): no land inside the Debian snapshot repin window (6 h or less left, or expired), except the
  # repin itself. rfix1212 landed and signed, then died at the image build on the expired pin and took its chain down.
  if [[ "$name" != aptsnap* && "${ALLOW_EXPIRED_SNAPSHOT:-0}" != 1 && -f scripts/build/apt-snapshot-guard.py ]]; then
    APT_GUARD_ROLLOUT_REFUSE_HOURS="${APT_GUARD_URGENT_HOURS:-6}" python3 scripts/build/apt-snapshot-guard.py --check-rollout </dev/null \
      || { echo "!! $name: inside the Debian snapshot repin window; run the repin relay printed above first. Nothing landed."; return 1; }
  fi
  [[ -z "$(git status --porcelain)" ]] || { echo "!! the live checkout is not clean; nothing done:"; git status --porcelain | sed -n '1,10p'; return 1; }
  idx="$(mktemp)"; GIT_INDEX_FILE="$idx" git read-tree HEAD
  GIT_INDEX_FILE="$idx" git apply -R --cached --check "$patch" 2>/dev/null && rc=0 || rc=$?; rm -f "$idx"
  # no `grep -q`: under pipefail its early exit can SIGPIPE git log and read as "not committed"
  if (( rc == 0 )) || git log -300 --format=%s | grep -F -- "$subj" >/dev/null; then
    echo "   already committed"
  else
    mkdir -p "$GUARD_BASE"
    GW="$GUARD_BASE/$name-$(date -u +%Y%m%dT%H%M%SZ)"
    git worktree add --detach "$GW" HEAD >/dev/null || { echo "!! could not create the guard worktree"; return 1; }
    echo "   guard worktree: $GW (the live checkout stays on $(git log -1 --format=%h) until a signed commit exists)"
    if ! (
      _gstep() { "$@" || { echo "!! guard step failed (rc=$?): $*"; exit 1; }; }
      cd "$GW" || exit 1
      _gstep git apply --index --check "$patch"
      _gstep git apply --index "$patch"; echo "   patch applied in the guard worktree (sha256 pinned)"
      _gstep scripts/relay-wait-load.sh
      if [[ -n "${tests// /}" ]]; then
        _gstep nice -n 19 env PYTHONPATH=src python3 -m pytest -q -p no:cacheprovider -p no:warnings $tests </dev/null
      else
        echo "   no test files named; pytest skipped (an empty list would run the whole suite)"
      fi
      if [[ -n "$pre" ]]; then _gstep "$pre"; fi
      for e in $(systemctl --user list-units 'corporatetraveldc-*' --all --plain --no-legend --state=failed,auto-restart --no-pager | awk '{print $1 ":user"}') \
               $(systemctl list-units --all --plain --no-legend --state=failed,auto-restart --no-pager | awk '{print $1 ":system"}'); do
        u="${e%:*}"; u="${u%.service}"; kind="${e##*:}"
        grep -qF "$u" config/platform-context.md || echo "- \`$u\` ($kind): failed at the $(date -u +%H:%MZ) pre-sign check; cause unverified, not reset." >> config/platform-context.md
      done
      _gstep git add -A
      _gstep scripts/relay-wait-load.sh
      _gstep scripts/skills-sync.sh apply --i-am-the-operator </dev/null
      _gstep git add -A
      _gstep scripts/relay-wait-load.sh
      _gstep scripts/check-platform-drift.sh --pre-sign
      _gstep scripts/relay-wait-load.sh
      _gstep scripts/sign-manifest.sh
      _gstep git add -A
      _gstep git commit -m "$msg"
      exit 0
    ); then
      echo "!! $name stopped in the guard worktree; the live checkout was never touched ($(git log -1 --format=%h))"
      guard_cleanup
      return 1
    fi
    new="$(git -C "$GW" rev-parse HEAD)"
    echo "   signed commit $(git -C "$GW" log -1 --format=%h) built; moving the live checkout"
    rc=0
    hj_pause
    if git merge --ff-only -q "$new"; then
      if bash scripts/verify-manifest.sh >/dev/null 2>&1; then echo "   live checkout on $(git log -1 --format=%h); manifest verified"
      else echo "!! the live checkout moved but verify-manifest did not pass; check it before anything else"; rc=1; fi
    else
      echo "!! fast-forward refused (the live checkout moved meanwhile?); the live checkout is unchanged"; rc=1
    fi
    hj_resume
    guard_cleanup
    (( rc == 0 )) || return 1
    git log -1 --format='   %h %s' | cut -c1-110
    # 2026-12-11 (operator follow-up): root never runs the checkout; it runs copies in /usr/local/libexec/ctdc. A land
    # that changes one of them used to leave root on the old copy until someone ran the installer by hand (12-10: the
    # pamphlet installer). Ask the installer's own --check, and reinstall only when something is stale.
    if sudo -n true </dev/null 2>/dev/null; then
      local stale; stale="$(sudo -n bash scripts/install-root-copies.sh --check </dev/null 2>&1 | grep -E 'STALE|DIFFERS|missing' || true)"
      if [[ -n "$stale" ]]; then
        echo "   root's installed copies are behind this land:"; echo "$stale" | sed 's/^/     /' | head -12
        if sudo -n bash scripts/install-root-copies.sh </dev/null >/dev/null 2>&1 && sudo -n systemctl daemon-reload </dev/null; then
          echo "   root copies reinstalled from the signed tree; systemd reloaded"
        else
          echo "!! root copy install failed: run \`sudo bash scripts/install-root-copies.sh && sudo systemctl daemon-reload\` by hand"
        fi
      else
        echo "   root's installed copies are current"
      fi
    else
      echo "   (sudo not warm: root copies not checked; run \`sudo bash scripts/install-root-copies.sh --check\`)"
    fi
  fi
  if [[ -n "$(git log origin/main..main --format=%h)" ]]; then
    scripts/relay-wait-load.sh || return 1
    python3 scripts/dependency-audit.py --repo . </dev/null || { echo "!! dependency audit failed; $name is committed and signed, NOT pushed"; return 1; }
    git push origin main || return 1
    _public_push "$name"
  else
    echo "   already pushed"
    # a public push refused by an earlier land is retried here, once per land, until it goes through
    [[ -e "$PUBLIC_PENDING" ]] && { echo "   retrying the public mirror push left pending by: $(cat "$PUBLIC_PENDING")"; _public_push "$name"; }
  fi
  return 0
}
