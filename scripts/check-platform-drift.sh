#!/usr/bin/env bash
# scripts/check-platform-drift.sh
#
# Compares platform context's claims against the live system and emits an EDIT LIST,
# not prose. Read-only: reads files, systemd unit state, and the local API.
# Nothing is written, restarted, or modified.
#
# Exit 0 = no drift. Exit 1 = drift found (list on stdout).
#
# Wiring:
#   1. commit boundary (primary) -- called from scripts/sign-manifest.sh,
#      with --pre-sign, before it generates the manifest, so a change pass
#      cannot complete with platform context stale.
#   2. daily backstop -- corporatetraveldc-claude-md-drift-daily, full check
#      (no --pre-sign), catching drift from outside a signing pass (live
#      deploys, hand-edited units).
#   3. weekly doc-drift-weekly (Fable, broader prose check, unrelated tool)
#      is NOT this checker and does not call it.
#
# --pre-sign skips check 8 (manifest vs signature). sign-manifest.sh is the
# thing that brings MANIFEST.sha256/.asc back in sync -- calling this
# checker from inside it, before it has regenerated either file, would
# otherwise flag the exact stale-signature state a signing run exists to
# fix and block every pass. The daily/standalone run has no such exemption:
# it runs the full set including check 8.
#
# Usage: scripts/check-platform-drift.sh [--quiet] [--pre-sign]

set -uo pipefail

REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
cd "${REPO_DIR}"
DOC="config/platform-context.md"
API="${DISPATCH_API:-http://100.x.x.x:8000}"
DRIFT=0
QUIET=0
PRE_SIGN=0
for arg in "$@"; do
    case "${arg}" in
        --quiet) QUIET=1 ;;
        --pre-sign) PRE_SIGN=1 ;;
    esac
done

drift() { DRIFT=1; echo "[DRIFT] $*"; }
ok()    { [[ ${QUIET} -eq 1 ]] || echo "[OK] $*"; }
warn()  { echo "[WARN] $*"; }

[[ -f "${DOC}" ]] || { echo "[FAIL] ${DOC} not found in ${REPO_DIR}"; exit 1; }

# -- 1. retired terms still described as live -------------------------------
# Add a term here the same day you retire the thing it names, then remove it
# once platform context is confirmed to only mention it in past-tense/retirement
# context (this is a plain substring grep -- it cannot tell "X is live" from
# "X was retired", so it's a short-lived tripwire, not a permanent guard).
# mcpo / MCP bridge / gemma / dispatch-persona removed 2026-08-19: verified
# by hand that every remaining mention in platform context documents their removal
# (Ollama model-inventory section, Known bad section), not current live use.
RETIRED=(
  "ops.example.com"
)
for t in "${RETIRED[@]}"; do
    if grep -qiF -- "${t}" "${DOC}"; then
        drift "${DOC} still mentions retired item: ${t} -- line(s): $(grep -inF -- "${t}" "${DOC}" | cut -d: -f1 | tr '\n' ',' | sed 's/,$//')"
    fi
done
[[ ${DRIFT} -eq 0 ]] && ok "no retired terms in ${DOC}"

# -- 2. hardcoded unit counts ----------------------------------------------
if grep -qE '[0-9]{2,4} loaded units|[0-9]{2,4} (containers|units|quadlets)' "${DOC}"; then
    drift "${DOC} hardcodes a unit/container count -- these go stale weekly; cite the command instead"
else
    ok "no hardcoded unit counts"
fi

# -- 3. model inventory -----------------------------------------------------
# "N dedicated models" means N wired into build-models.sh's MODELS map, not
# raw `corporatetraveldc.*` Modelfiles on disk -- a staged/proposed Modelfile
# (e.g. a `.PROPOSED-...` draft awaiting operator review) is real drift for
# the scrub-coverage check (section 4) but is not yet a "model", so counting
# it here would false-positive on every legitimate staged draft.
if [[ -f "build-models.sh" ]]; then
    MF_COUNT=$(sed -n '/declare -A MODELS=(/,/^)/p' build-models.sh | grep -cE '^\s*\[corporatetraveldc-pi5-')
else
    MF_COUNT=$(ls -1 corporatetraveldc.* 2>/dev/null | grep -vcE '\.(bak|example|template)' || echo 0)
fi
DOC_COUNT=$(grep -oE '[0-9]+ dedicated models' "${DOC}" | grep -oE '[0-9]+' | head -1)
if [[ -n "${DOC_COUNT}" && "${DOC_COUNT}" != "${MF_COUNT}" ]]; then
    drift "model count: ${DOC} says ${DOC_COUNT}, build-models.sh wires up ${MF_COUNT}"
else
    ok "model count matches (${MF_COUNT})"
fi

BASES=$(grep -h '^FROM' corporatetraveldc.* 2>/dev/null | awk '{print $2}' | sort -u | tr '\n' ' ')
BASE_N=$(echo "${BASES}" | wc -w)
if [[ ${BASE_N} -gt 1 ]]; then
    warn "mixed model bases in tree: ${BASES}-- confirm ${DOC} describes the split correctly"
else
    ok "single model base: ${BASES}"
fi

# -- 4. Modelfile scrub coverage (EXPOSURE CHECK) ---------------------------
# Every corporatetraveldc.* Modelfile carries the operator persona. Coverage
# is satisfied either by an exact-basename entry in DROP_FILES, or by the
# pattern rule in scrub_tree() that drops any blob whose basename starts
# with "corporatetraveldc." (added 2026-08-18 to stop variant names from
# silently bypassing the enumerated list -- see the EXPOSURE finding that
# motivated it). Only fall back to per-file DROP_FILES membership if that
# pattern rule isn't present.
SCRUB="scripts/scrub-public-tree.py"
if [[ -f "${SCRUB}" ]]; then
    if grep -qF 'name.startswith("corporatetraveldc.")' "${SCRUB}"; then
        ok "all Modelfiles covered by scrub_tree()'s corporatetraveldc. pattern rule"
    else
        UNCOVERED=0
        while IFS= read -r mf; do
            [[ -z "${mf}" ]] && continue
            grep -qF "\"${mf}\"" "${SCRUB}" || { drift "EXPOSURE: ${mf} is not in DROP_FILES -- publishes on next push-public.sh"; UNCOVERED=1; }
        done < <(ls -1 corporatetraveldc.* 2>/dev/null | grep -vE '\.(bak|example|template)')
        [[ ${UNCOVERED} -eq 0 ]] && ok "all Modelfiles covered by DROP_FILES"
    fi
else
    warn "${SCRUB} not found -- scrub coverage unchecked"
fi

# -- 5. failed units vs the Known bad section -------------------------------
# 2026-08-26: was `awk '$0 ~ /failed|auto-restart/ {print $2}'` over the
# unfiltered --all listing -- matched the literal word anywhere on the
# line, including inside a unit's own DESCRIPTION text (e.g.
# corporatetraveldc-unit-failure-notify@... whose description is "ntfy
# alert for a failed weekly unit"), and $2 is only really the unit name
# when the line has no leading bullet and a short-enough unit name for
# awk's default field splitting to line up -- false positives printed
# "loaded" as the unit. --state= filters server-side on the real ACTIVE/
# SUB state, --plain drops the bullet, so $1 is always the actual unit.
FAILED=$(systemctl --user list-units 'corporatetraveldc-*' --all --plain --no-legend \
             --state=failed,auto-restart --no-pager 2>/dev/null \
         | awk '{print $1}' | sed 's/\.service$//')
# 2026-09-22: a unit whose ONLY failure is verified-exec refusing to run
# against an unsigned tree is NOT documentation drift -- it is the expected,
# designed behaviour during the window between editing a file under src/ and
# re-signing the manifest. Counting it as drift created a genuine deadlock,
# hit for real today:
#
#   edit src/ -> every timer that fires fails verify-manifest -> drift check
#   sees failed units -> drift blocks sign-manifest.sh -> tree stays unsigned
#   -> more timers fire and fail...
#
# `reset-failed` cannot win that race (three more units failed within 90s of
# clearing the last batch), so the only escapes were SKIP_DRIFT_CHECK=1 --
# bypassing a safety gate to fix a problem the gate itself caused -- or
# stopping 36 timers by hand, which is what we did tonight.
#
# The narrow exemption below breaks the loop without weakening the check: a
# unit is skipped ONLY if its recent log contains the integrity refusal AND
# the tree currently fails verify-manifest. The moment the manifest is signed,
# that second condition goes false and any still-failing unit is reported
# normally -- so a real failure can never hide behind this, and the exemption
# cannot persist past the signing window that justifies it.
_tree_unsigned=0
if ! "${REPO_DIR}/scripts/verify-manifest.sh" >/dev/null 2>&1; then
    _tree_unsigned=1
fi

# 2026-12-06 (load budget): the thermal guard's LOCKDOWN sheds the runner and ingest-core/itws/notam on purpose; a shed
# stop that ended in SIGKILL left the runner "failed" and this check held the next relay as a crash loop. A unit is
# skipped ONLY if it is one the guard sheds AND the guard is in lockdown now or restored within the last 30 min
# (its own state file says so); outside that window every failure is reported as before.
_GUARD_STATE="${THERMAL_GUARD_STATE_FILE:-/var/lib/corporatetraveldc/thermal_ingest_guard_state.json}"
_SHED_UNITS="corporatetraveldc-runner corporatetraveldc-ingest-core corporatetraveldc-ingest-itws corporatetraveldc-ingest-notam"
_shed_window=0
if [[ -r "${_GUARD_STATE}" ]] && python3 - "${_GUARD_STATE}" <<'PYEOF' >/dev/null 2>&1
import json, sys, time
st = json.load(open(sys.argv[1]))
tier = int(st.get("tier") or 0)
restored = float(st.get("restored_at") or 0)
sys.exit(0 if tier >= 2 or time.time() - restored <= 1800 else 1)
PYEOF
then
    _shed_window=1
fi

if [[ -n "${FAILED}" ]]; then
    _integrity_skipped=0
    _shed_skipped=0
    while IFS= read -r u; do
        [[ -z "${u}" ]] && continue
        if [[ ${_tree_unsigned} -eq 1 ]] \
           && journalctl --user -u "${u}.service" -n 40 --no-pager -q 2>/dev/null \
              | grep -q "INTEGRITY CHECK FAILED"; then
            _integrity_skipped=$((_integrity_skipped + 1))
            continue
        fi
        if [[ ${_shed_window} -eq 1 && " ${_SHED_UNITS} " == *" ${u} "* ]]; then
            _shed_skipped=$((_shed_skipped + 1))
            continue
        fi
        grep -qF "${u}" "${DOC}" || drift "unit ${u} is failed/crash-looping and is absent from ${DOC}'s Known bad section"
    done <<< "${FAILED}"
    if [[ ${_shed_skipped} -gt 0 ]]; then
        warn "${_shed_skipped} unit(s) shed by the thermal guard's lockdown (in lockdown or restored < 30 min ago) -- not counted as drift"
    fi
    if [[ ${_integrity_skipped} -gt 0 ]]; then
        warn "${_integrity_skipped} unit(s) failed only on the signed-manifest gate against an unsigned tree -- not counted as drift; they clear once scripts/sign-manifest.sh runs"
    fi
else
    ok "no failed or crash-looping units"
fi

# -- 5b. failed SYSTEM units -------------------------------------------------
# 2026-10-04: nginx, fail2ban and the legacy verifier.service sat failed for
# ~1.5h after the 19:53 hard reset and nobody saw it -- this check only looked
# at the operator's user units. Every failed system unit (any name: nginx,
# fail2ban and sshd matter as much as ours) must be in the Known bad section.
SYS_FAILED=$(systemctl list-units --all --plain --no-legend --state=failed,auto-restart --no-pager 2>/dev/null \
             | awk '{print $1}' | sed 's/\.service$//')
if [[ -n "${SYS_FAILED}" ]]; then
    while IFS= read -r u; do
        [[ -z "${u}" ]] && continue
        grep -qF "${u}" "${DOC}" || drift "SYSTEM unit ${u} is failed/crash-looping and is absent from ${DOC}'s Known bad section"
    done <<< "${SYS_FAILED}"
else
    ok "no failed or crash-looping system units"
fi

# -- 6. Known bad staleness -------------------------------------------------
KB_DATE=$(grep -oE '## Known bad \(as of ([0-9]{4}-[0-9]{2}-[0-9]{2})\)' "${DOC}" | grep -oE '[0-9]{4}-[0-9]{2}-[0-9]{2}')
if [[ -n "${KB_DATE}" ]]; then
    AGE=$(( ( $(date +%s) - $(date -d "${KB_DATE}" +%s) ) / 86400 ))
    if [[ ${AGE} -gt 7 ]]; then
        drift "Known bad section is ${AGE} days old (${KB_DATE}) -- re-verify or restamp"
    else
        ok "Known bad section is ${AGE} days old"
    fi
else
    warn "${DOC} has no dated Known bad section"
fi

# -- 7. paths cited by the doc still exist ----------------------------------
while IFS= read -r p; do
    [[ -e "${p}" ]] || drift "path cited in ${DOC} does not exist: ${p}"
done < <(grep -oE '`(/(opt|etc|var|run)/[a-zA-Z0-9._/-]+)`' "${DOC}" | tr -d '`' | sort -u)

# -- 7b. env values that must never be quoted (2026-09-21) -------------------
# dispatch.env is read by FOUR parsers that disagree about quoting, and
# podman --env-file is the one that cannot tolerate quotes -- it passes them
# through literally, so a quoted value silently stops matching at the
# consumer (poller/fetchers/amtrak.py) with no error anywhere. This has been
# "helpfully fixed" by adding quotes more than once. The full reasoning lives
# beside the value in config/dispatch.env; this check is what makes it stick.
#
# Deliberately checks BOTH the tracked copy and the live /etc copy: they
# drift independently, and the live one is what podman actually reads.
for _f in "${REPO_DIR}/config/dispatch.env" /etc/corporatetraveldc/dispatch.env; do
    [[ -r "${_f}" ]] || continue
    while IFS= read -r _line; do
        drift "quoted value in ${_f} -- podman --env-file passes quotes through literally, breaking the consumer: ${_line}"
    done < <(grep -nE '^(AMTRAK_CORE_ROUTES|AMTRAK_WATCHLIST_STATIONS|AMTRAK_REGIONAL_STATIONS)=["'"'"']' "${_f}" 2>/dev/null)
done
ok "no quoted env values in dispatch.env (podman --env-file safe)"

# -- 7b. HTTP/2 stays off (operator 2026-11-19: nginx HTTP/2 CVE; re-enable only on nginx >= 1.31.9) --
# Tracked configs AND the live /etc/nginx tree (incl. live-only vhosts tracked nowhere). An active
# `http2 on` or a legacy `listen ... http2` anywhere would re-open the CVE silently.
_h2=0
for _d in "${REPO_DIR}/nginx" "${REPO_DIR}/config" "${REPO_DIR}/scripts/templates" /etc/nginx; do
    [[ -d "${_d}" ]] || continue
    while IFS= read -r _hit; do
        _h2=1; drift "HTTP/2 enabled (must stay off until nginx >= 1.31.9): ${_hit}"
    done < <(grep -rnE '^[[:space:]]*http2[[:space:]]+on[[:space:]]*;|^[[:space:]]*listen[^;#]*[[:space:]]http2' \
                 --include='*.conf' --include='*.tmpl' --include='nginx.conf' "${_d}" 2>/dev/null | grep -v '/retired-')
done
(( _h2 )) || ok "HTTP/2 off in every tracked and live nginx config"

# -- 8. manifest signature freshness ----------------------------------------
if [[ ${PRE_SIGN} -eq 1 ]]; then
    warn "check 8 (manifest vs signature) skipped -- --pre-sign, sign-manifest.sh is about to regenerate both"
elif git diff --quiet MANIFEST.sha256 MANIFEST.sha256.asc 2>/dev/null; then
    ok "manifest and signature both clean"
else
    if git diff --quiet MANIFEST.sha256 2>/dev/null && ! git diff --quiet MANIFEST.sha256.asc 2>/dev/null; then
        drift "MANIFEST.sha256.asc modified but MANIFEST.sha256 is not -- signature no longer covers the manifest; re-run scripts/sign-manifest.sh"
    fi
fi

# -- 9. API reachable (routes are never transcribed into the doc) -----------
CODE=$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 "${API}/healthz" 2>/dev/null)
if [[ "${CODE}" == "200" ]]; then
    ok "API healthy at ${API}"
else
    warn "API at ${API} returned ${CODE:-no response} -- live checks limited"
fi

# -- 10. installed git hooks match their tracked source (2026-08-26, Opus
# blind review C-34) -- .git/hooks/* is never tracked by git itself, so a
# hook edited in scripts/ (pre-commit, pre-push, post-commit-doc-verify.sh)
# silently stops being what's actually installed and enforced unless
# someone remembers to re-copy it by hand. Confirmed live: post-commit had
# drifted this same way before this check existed. Runs on every check
# (not just --pre-sign) since hook drift has nothing to do with manifest
# signing timing.
declare -A HOOK_SOURCES=(
    [pre-commit]="scripts/pre-commit"
    [pre-push]="scripts/pre-push"
    [post-commit]="scripts/post-commit-doc-verify.sh"
)
# 2026-12-10 (guarded land): resolve the hooks dir through git, not ".git/hooks" -- in a guard
# worktree .git is a FILE and the hooks live in the common dir, so the literal path failed the
# pre-sign check there. --git-path works in the main checkout and in every worktree (the same
# common-dir hooks scripts/install-git-hooks.sh installs into).
HOOKS_DIR="$(git rev-parse --git-path hooks 2>/dev/null)"
[[ -n "${HOOKS_DIR}" ]] || HOOKS_DIR=".git/hooks"
for hook in "${!HOOK_SOURCES[@]}"; do
    src="${HOOK_SOURCES[${hook}]}"
    installed="${HOOKS_DIR}/${hook}"
    if [[ ! -f "${src}" ]]; then
        warn "hook source ${src} not found -- skipping drift check for ${hook}"
    elif [[ ! -f "${installed}" ]]; then
        drift "${installed} is not installed at all (source: ${src})"
    elif ! diff -q "${src}" "${installed}" >/dev/null 2>&1; then
        drift "${installed} does not match ${src} -- re-run: cp ${src} ${installed} && chmod +x ${installed}"
    else
        ok "${installed} matches ${src}"
    fi
done

# -- 11. tracked .config/ mirrors (systemd units, podman quadlets) match
# their live installed copy where both exist (2026-08-26) -- same root
# cause as check 10, one directory up: this repo tracks a mirror of
# ~/.config/systemd/user/ and ~/.config/containers/systemd/ at the same
# relative path, kept in sync by hand via cp, with nothing enforcing it.
# Confirmed live: the C-22 quadlet edits (DEMO_MODE=true, demo-secrets.env
# EnvironmentFile) were made only to the installed copy and drifted from
# the tracked mirror for hours before an unrelated doc-verify pass caught
# it. Deliberately does NOT flag "tracked but not installed" as drift --
# a *.disabled file or a deliberately-dormant timer (e.g.
# research-board-mirror.timer, documented elsewhere as intentionally not
# installed) is a real, legitimate state this repo carries on purpose;
# only a genuine CONTENT disagreement between two copies that both exist
# is the failure mode this check exists to catch.
HOME_DIR="${HOME:-/home/corporatetraveldc}"
for rel in .config/systemd/user .config/containers/systemd; do
    [[ -d "${rel}" ]] || continue
    while IFS= read -r -d '' src; do
        installed="${HOME_DIR}/${src}"
        if [[ ! -f "${installed}" ]]; then
            if [[ "${src}" == ".config/systemd/user/humans.slice" ]]; then
                ok "humans.slice is an opt-in multi-human deployment template -- no operator installation required"
                continue
            fi
            # 2026-11-12: the header above already calls *.disabled legitimate;
            # the code warned anyway (acarsdec, staged pending a third dongle).
            if [[ "${src}" == *.disabled ]]; then
                ok "${src} is staged disabled (never installed by design)"
                continue
            fi
            warn "tracked ${src} has no live installed copy at ${installed} -- fine if deliberately disabled/dormant, otherwise install it"
        elif ! diff -q "${src}" "${installed}" >/dev/null 2>&1; then
            drift "${installed} does not match tracked ${src} -- re-run: cp ${src} ${installed}"
        else
            ok "${installed} matches tracked ${src}"
        fi
    done < <(find "${rel}" -maxdepth 1 -type f -print0)
done

# -- 12. tracked cloudflared/config.yml matches the live tunnel config
# (2026-10-03). Same failure class as check 11, one file: the live
# ~/.cloudflared/config.yml gained the members.executivestandard ingress
# and the tracked mirror didn't follow for days, unnoticed, because nothing
# compared them. Content disagreement only; a missing live file is a WARN.
CF_TRACKED="cloudflared/config.yml"
CF_LIVE="${HOME_DIR}/.cloudflared/config.yml"
if [[ -f "${CF_TRACKED}" ]]; then
    if [[ ! -f "${CF_LIVE}" ]]; then
        warn "tracked ${CF_TRACKED} has no live copy at ${CF_LIVE}"
    elif ! diff -q "${CF_TRACKED}" "${CF_LIVE}" >/dev/null 2>&1; then
        drift "${CF_LIVE} does not match tracked ${CF_TRACKED} -- reconcile (the live file is what cloudflared actually runs)"
    else
        ok "${CF_LIVE} matches tracked ${CF_TRACKED}"
    fi
fi

# -- 13. skills twin gate (backlog 2A). 2026-10-03: was WARN-only while the
# sync direction was undecided. Decided tonight: the repo is canonical and
# scripts/skills-sync.sh is the gate. A TRACKED skill whose live copy under
# ~/.claude/skills differs is now DRIFT (signed artifact != executing
# artifact -- the live flight-hifi-track was found still carrying the
# pre-2026-08-31 banned-API procedure this way). A project-authored live
# dir that is not tracked anywhere stays a WARN. Vendor/bundled dirs are
# ignored via scripts/lib/skills-vendor-ignore.txt (shared with the sync
# script -- one list).
SKILLS_LIVE="${HOME_DIR}/.claude/skills"
SKILLS_SYNC="scripts/skills-sync.sh"
if [[ -d "${SKILLS_LIVE}" && -x "${SKILLS_SYNC}" ]]; then
    skills_out="$(SKILLS_LIVE_ROOT="${SKILLS_LIVE}" "${SKILLS_SYNC}" check 2>&1)"; skills_rc=$?
    skills_summary="$(printf '%s\n' "${skills_out}" | grep -m1 '^skills-sync check:')"
    if [[ ${skills_rc} -ne 0 ]]; then
        drift "skills: tracked skill(s) differ from the executing copies under ${SKILLS_LIVE} -- ${skills_summary#skills-sync check: }. Run: ${SKILLS_SYNC} check (then apply --i-am-the-operator once the repo copy is signed)"
        printf '%s\n' "${skills_out}" | grep -E '^\[(DIVERGENT|MISSING-LIVE)\]|^    ' | sed 's/^/        /'
    elif printf '%s\n' "${skills_out}" | grep -q '^\[WARN\]'; then
        warn "skills: ${skills_summary#skills-sync check: } -- untracked project skill dir(s) execute live:"
        printf '%s\n' "${skills_out}" | grep '^\[WARN\]' | sed 's/^\[WARN\]  */        /'
    else
        ok "skills: ${skills_summary#skills-sync check: }"
    fi
elif [[ -d "${SKILLS_LIVE}" ]]; then
    warn "skills: ${SKILLS_SYNC} missing or not executable -- twin gate not checked"
fi

echo "--"
if [[ ${DRIFT} -eq 1 ]]; then
    echo "[FAIL] drift found -- reconcile ${DOC} above, then re-run"
    exit 1
fi
echo "[OK] ${DOC} matches live state"
exit 0
