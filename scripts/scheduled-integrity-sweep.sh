#!/usr/bin/env bash
# scripts/scheduled-integrity-sweep.sh
# Periodic collective signed-manifest check (docs/COMPLIANCE_SECURITY.md
# "Signed Manifest Integrity"), run on a timer as defense in depth beyond
# the entrypoint-level checks (fail2ban actions, build-models.sh,
# scripts/verified-exec.sh wrapping every skill container, llm.py's
# per-call hook). Those catch tampering at the moment something is about
# to run; this catches tampering that landed on disk but hasn't been
# exercised by any of those entrypoints yet (or ever, for files nothing
# currently invokes) -- and it's the one thing that actually re-checks the
# whole tree, not just whatever path happened to run.
#
# Usage:
#   scripts/scheduled-integrity-sweep.sh          # normal run (timer)
#   scripts/scheduled-integrity-sweep.sh --status # last result, no new check
set -uo pipefail
# 2026-10-05 (argv-token sweep): a bearer token never goes on a command line --
# /proc/<pid>/cmdline is world-readable here (no hidepid), i.e. readable by
# every team account. authhdr NAME TOKEN puts the header on a private fd and
# sets NAME=(-H @/dev/fd/N) for ONE curl call (re-run it before each call).
authhdr() { local -n _ah="$1"; [[ -n "${_AUTHHDR_FD:-}" ]] && exec {_AUTHHDR_FD}<&-; exec {_AUTHHDR_FD}<<<"Authorization: Bearer $2"; _ah=(-H "@/dev/fd/${_AUTHHDR_FD}"); }

REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
STATE_DIR="/var/lib/corporatetraveldc/integrity-sweep"
LOG_FILE="${STATE_DIR}/sweep.log"
STATE_FILE="${STATE_DIR}/last-result.json"
ENV_FILE="/etc/corporatetraveldc/dispatch.env"
SECRETS_FILE="/etc/corporatetraveldc/dispatch-secrets.env"

mkdir -p "${STATE_DIR}"

read_env_var() {
    local key="$1" file="$2"
    [[ -f "${file}" ]] || return 0
    grep -m1 "^${key}=" "${file}" 2>/dev/null | cut -d'=' -f2-
}

NTFY_BASE="$(read_env_var NTFY_BASE_URL "${ENV_FILE}")"
NTFY_BASE="${NTFY_BASE:-http://127.0.0.1:2586}"
NTFY_OPS="$(read_env_var NTFY_OPS_TOPIC "${ENV_FILE}")"
NTFY_OPS="${NTFY_OPS:-ops-health}"
NTFY_TOKEN="$(read_env_var NTFY_TOKEN "${SECRETS_FILE}")"
NTFY_TOKEN="${NTFY_TOKEN%%:*}"

log() {
    local level="$1"; shift
    local ts; ts=$(date '+%Y-%m-%d %H:%M:%S')
    echo "[${ts}] [${level^^}] $*" >> "${LOG_FILE}" 2>/dev/null
    echo "[${ts}] [${level^^}] $*"
}

# 2026-10-23 (operator): ntfy_post is the raw sender; ntfy_send / ntfy_clear
# (scripts/lib/sweep_alerts.sh) de-duplicate on a failure fingerprint: first
# occurrence at its own priority, a p4 reminder at most every 2 h while it
# persists, one p3 "CLEARED" on recovery. State lives in ${STATE_DIR}/alerts.
SWEEP_ALERT_DIR="${STATE_DIR}/alerts"
# shellcheck source=lib/sweep_alerts.sh
source "${REPO_DIR}/scripts/lib/sweep_alerts.sh"

ntfy_post() {
    local title="$1" msg="$2" priority="${3:-2}"
    local auth_args=()
    [[ -n "${NTFY_TOKEN}" ]] && authhdr auth_args "${NTFY_TOKEN}"
    curl -sf --max-time 5 \
        "${auth_args[@]}" \
        -H "Title: ${title}" \
        -H "Priority: ${priority}" \
        -H "Tags: warning" \
        -d "${msg}" \
        "${NTFY_BASE}/${NTFY_OPS}" >/dev/null 2>&1 \
        || log "warn" "ntfy_post failed (token_set=$([[ -n \"${NTFY_TOKEN}\" ]] && echo yes || echo no))"
}

if [[ "${1:-}" == "--status" ]]; then
    if [[ -f "${STATE_FILE}" ]]; then cat "${STATE_FILE}"; else echo '{"status":"never run"}'; fi
    exit 0
fi

output="$("${REPO_DIR}/scripts/verify-manifest.sh" 2>&1)"
rc=$?
now_epoch=$(date +%s)

# 2026-09-05: also re-check for quoted env values on every sweep (not just
# pre-commit) -- catches a live-only edit (someone hand-editing
# /etc/corporatetraveldc/*.env directly, no commit involved) that
# pre-commit alone would never see. See check-env-quoting.sh and
# dispatch-secrets.env.template's file-header banner for why this matters:
# a single stray quote broke NWWS-OI auth for ~1hr and Amtrak route
# matching, both silently, both live-only edits.
env_quoting_output="$("${REPO_DIR}/scripts/check-env-quoting.sh" 2>&1)"
env_quoting_rc=$?

# 2026-09-05: same live-only-edit reasoning for timer units -- this checks
# the DEPLOYED copies under ~/.config/systemd/user, not just the tracked
# ones, because a .timer reinstalled or hand-edited on the box is exactly
# how a self-referential Requires=/Wants= comes back. That line makes the
# service run at every boot instead of on schedule; 61 of 67 timers had it
# and the 2026-09-05 17:47 reboot fired them all at once, tripping
# thermal-guard LOCKDOWN into a ~30min platform outage. See
# check-timer-requires.sh and docs/BOOT_STORM_TIMER_REQUIRES.md.
timer_requires_output="$("${REPO_DIR}/scripts/check-timer-requires.sh" 2>&1)"
timer_requires_rc=$?

# 2026-10-07: the audit_log hash chain is re-verified on every sweep
# (src/common/audit_chain.py) -- before this nothing ever checked it. The head
# hash is logged each run, so the journal keeps an anchor outside the
# database. A web container that is down is "unavailable" (warning), not a
# chain failure; a recompute mismatch or broken link IS a failure.
chain_rc=0
chain_output="$(podman exec systemd-corporatetraveldc-web python3 -m common.audit_chain 2>&1)"
chain_exec_rc=$?
if [[ ${chain_exec_rc} -eq 1 ]] && grep -q '"intact": false' <<<"${chain_output}"; then
    chain_rc=1
    log "error" "SWEEP FAILED -- audit_log hash chain does not verify: $(tr -d '\n' <<<"${chain_output}")"
elif [[ ${chain_exec_rc} -ne 0 ]]; then
    log "warn" "audit chain check unavailable (web container): $(tail -1 <<<"${chain_output}")"
else
    log "info" "audit chain intact; head $(grep -o '"head_hash": "[0-9a-f]*"' <<<"${chain_output}")"
fi

# 2026-10-07 (security review 05, docs/REPRODUCIBLE_BUILDS.md): build integrity.
# (a) the static build policy over the signed tree (locks current and hashed,
# base images by digest, apt from the snapshot, no unverified downloads);
# (b) provenance of every RUNNING locally built image: receipt for its image id,
# SBOM digest, signed source commit + manifest. FAILED fails the sweep;
# UNVERIFIED (an image built before provenance existed) is logged, never hidden.
build_rc=0
build_policy_output="$("${REPO_DIR}/scripts/build/build-policy.py" --quiet 2>&1)" || build_rc=1
prov_output="$("${REPO_DIR}/scripts/build/provenance.py" verify --running 2>&1)" || build_rc=1
log "info" "build provenance (running local images): $(grep -c '^VERIFIED' <<<"${prov_output}") verified, $(grep -c '^UNVERIFIED' <<<"${prov_output}") unverified, $(grep -c '^FAILED' <<<"${prov_output}") failed"
if [[ ${build_rc} -ne 0 ]]; then
    log "error" "SWEEP FAILED -- build policy / provenance:"
    log "error" "$(grep -v '^ *VERIFIED\|^ *UNVERIFIED\|^ *NOT APPLICABLE' <<<"${build_policy_output}
${prov_output}" | head -40)"
    # 2026-10-23 (operator): name the failing image(s) + reason class (no
    # receipt / source behind / digest mismatch / ...) and failing policy
    # checks in the body -- names only. Same body = same fingerprint = no re-page.
    prov_summary="$(printf '%s\n%s\n' "${build_policy_output}" "${prov_output}" | sweep_prov_summary | head -12)"
    ntfy_send "BUILD PROVENANCE FAILED" \
        "$(basename "${REPO_DIR}"): check build-provenance failed. ${prov_summary:-build policy / provenance returned non-zero with no FAILED row}" \
        5
else
    ntfy_clear "BUILD PROVENANCE FAILED"
fi

# 2026-10-16 (demo/production database split): the LIVE isolation check --
# running demo containers' mounts and env NAMES, the production instance's
# sessions/roles, the demo instance's roles/tables (scripts/demo-isolation-
# check.sh). A finding is an ops-health p4 and fails the sweep; the check
# prints findings only, never a value. Tracked-file checks live in
# tests/scripts/test_demo_isolation.py. 2026-12-10: kept with the demo stack retired -- it still
# guards production against a demo role/session, and covers a one-off demo while one runs.
demo_iso_rc=0
demo_iso_output="$("${REPO_DIR}/scripts/demo-isolation-check.sh" --quiet 2>&1)" || demo_iso_rc=$?
if [[ ${demo_iso_rc} -ne 0 ]]; then
    log "error" "SWEEP FAILED -- demo/production isolation check:"
    log "error" "${demo_iso_output}"
    # 2026-10-23 (operator): the check prints findings only, never a value.
    demo_iso_summary="$(grep -o 'FAIL: .*' <<<"${demo_iso_output}" | cut -c7- | head -3 | cut -c1-200 | paste -sd';')"
    ntfy_send "DEMO ISOLATION CHECK FAILED" \
        "$(basename "${REPO_DIR}"): check demo-isolation failed: ${demo_iso_summary:-exit ${demo_iso_rc}}. A running demo container or a Postgres instance crosses the demo/production boundary." \
        4
else
    log "info" "demo/production isolation: clean"
    ntfy_clear "DEMO ISOLATION CHECK FAILED"
fi

# 2026-10-25 (operator): the Claude Code managed policy (no SSH/GPG agent, no
# keys, no sign/commit/push for Claude or any subagent) must be installed,
# root-owned, equal to the signed copy, behaviourally intact; the Claude Code
# version must equal its pin and the user settings their signed baseline, so a
# silent upstream or local change surfaces here. Findings only, never a value.
claude_rc=0
claude_output="$("${REPO_DIR}/scripts/claude-policy-check.sh" --quiet 2>&1)" || claude_rc=$?
if [[ ${claude_rc} -ne 0 ]]; then
    log "error" "SWEEP FAILED -- Claude Code policy check:"
    log "error" "${claude_output}"
    claude_summary="$(grep -o 'FAIL: .*' <<<"${claude_output}" | cut -c7- | head -3 | cut -c1-200 | paste -sd';')"
    ntfy_send "CLAUDE POLICY DRIFT" \
        "$(basename "${REPO_DIR}"): check claude-policy failed: ${claude_summary:-exit ${claude_rc}}. Claude's agent/key/sign/push lockout or a pinned setting changed." \
        4
else
    log "info" "Claude Code policy: in force, matches signed copy"
    ntfy_clear "CLAUDE POLICY DRIFT"
fi

if [[ ${rc} -eq 0 && ${env_quoting_rc} -eq 0 && ${timer_requires_rc} -eq 0 && ${chain_rc} -eq 0 && ${build_rc} -eq 0 && ${demo_iso_rc} -eq 0 && ${claude_rc} -eq 0 ]]; then
    log "info" "sweep OK: ${output}"
    printf '{"status":"ok","last_run_epoch":%s,"last_run_iso":"%s"}\n' \
        "${now_epoch}" "$(date -u '+%Y-%m-%dT%H:%M:%SZ')" > "${STATE_FILE}"
else
    if [[ ${rc} -ne 0 ]]; then
        log "error" "SWEEP FAILED -- integrity check did not pass:"
        log "error" "${output}"
    fi
    if [[ ${env_quoting_rc} -ne 0 ]]; then
        log "error" "SWEEP FAILED -- quoted env value(s) found:"
        log "error" "${env_quoting_output}"
    fi
    if [[ ${timer_requires_rc} -ne 0 ]]; then
        log "error" "SWEEP FAILED -- self-referential timer dependency found:"
        log "error" "${timer_requires_output}"
    fi
    printf '{"status":"FAILED","last_run_epoch":%s,"last_run_iso":"%s","detail":%s}\n' \
        "${now_epoch}" "$(date -u '+%Y-%m-%dT%H:%M:%SZ')" \
        "$(printf '%s\n%s\n%s' "${output}" "${env_quoting_output}" "${timer_requires_output}" | python3 -c 'import json,sys;print(json.dumps(sys.stdin.read()))' 2>/dev/null || echo '"(unavailable)"')" \
        > "${STATE_FILE}"
    if [[ ${rc} -ne 0 ]]; then
        ntfy_send "INTEGRITY SWEEP FAILED" \
            "$(basename "${REPO_DIR}"): check signed-manifest failed: $(sweep_manifest_summary <<<"${output}"). Possible tampering, or tracked files edited but not re-signed." \
            5
    fi
    if [[ ${chain_rc} -ne 0 ]]; then
        ntfy_send "AUDIT CHAIN BROKEN" \
            "$(basename "${REPO_DIR}"): check audit-chain failed: audit_log hash chain failed verification -- rows edited, removed or reordered." \
            5
    fi
    if [[ ${env_quoting_rc} -ne 0 ]]; then
        # 2026-10-23 (operator): file names only -- the hit lines carry values.
        ntfy_send "ENV QUOTING REGRESSION" \
            "$(basename "${REPO_DIR}"): check env-quoting failed in: $(grep -o 'quoted value(s) in [^:]*' <<<"${env_quoting_output}" | sed 's/^quoted value(s) in //' | LC_ALL=C sort -u | paste -sd' '). A quoted value WILL silently corrupt it (podman --env-file never strips quotes)." \
            5
    fi
fi
# 2026-10-23 (operator): one p3 "CLEARED" for each alert that had been firing
# and now passes. The audit chain clears only on a real intact result, not on
# "web container unavailable".
[[ ${rc} -eq 0 ]] && ntfy_clear "INTEGRITY SWEEP FAILED"
[[ ${chain_rc} -eq 0 && ${chain_exec_rc} -eq 0 ]] && ntfy_clear "AUDIT CHAIN BROKEN"
[[ ${env_quoting_rc} -eq 0 ]] && ntfy_clear "ENV QUOTING REGRESSION"
if [[ ${rc} -ne 0 || ${env_quoting_rc} -ne 0 || ${timer_requires_rc} -ne 0 || ${chain_rc} -ne 0 || ${build_rc} -ne 0 || ${demo_iso_rc} -ne 0 || ${claude_rc} -ne 0 ]]; then
    exit 1
fi
