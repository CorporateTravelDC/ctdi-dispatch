#!/usr/bin/env bash
# scripts/demo-isolation-check.sh -- LIVE demo/production database isolation
# check (2026-10-16, demo/production split, relay 1). Called by
# scripts/scheduled-integrity-sweep.sh every 15 min; runnable by hand.
#
# What it checks, against the running system (not the tracked files -- the
# tests cover those):
#   1. every RUNNING demo container (corporatetraveldc-demo-api,
#      corporatetraveldc-runner-demo, or any container whose environment
#      carries DISPATCH_ROLE=demo) mounts neither the production Postgres
#      socket volume (corporatetraveldc-pgsql-sock) nor the live state tree
#      (/var/lib/corporatetraveldc) nor the scoped secret directory
#      (/etc/corporatetraveldc/svc), and its environment carries no
#      DISPATCH_PG_PASSWORD. Only env NAMES are inspected; no value is ever
#      printed.
#   2. the PRODUCTION instance has zero pg_stat_activity rows for the demo
#      application names and no `demo` / `demo_owner` role.
#   3. the DEMO instance (when running) has no superuser but demo_owner, no
#      `dispatch` role, and no table outside the six demo tables (+
#      schema_migrations, the runner's bookkeeping).
#   4. (2026-10-19, relay 2) once pg_schema_demo/0002_demo_grants.sql is
#      applied: the `demo` role's table grants are EXACTLY DEMO_ROLE_GRANTS
#      below (SELECT-only on the four playback tables; the demo's own
#      demo_profiles / chat_messages writes), and it holds no role attribute,
#      no CREATE on schema public and no TEMP on the database.
#   1b. (2026-10-19, relay 2) a FLIPPED demo container (DISPATCH_ROLE=demo in
#      its environment) carries no DISPATCH_PG_* name at all (the production
#      identity dispatch.env used to hand it), mounts nothing from
#      /etc/corporatetraveldc, and has neither dispatch.env nor
#      dispatch-secrets.env at that path inside the container (common.config
#      loads those paths on import when they exist).
# Exit 0 clean, 1 any finding (one line per finding on stdout), 3 when
# podman is unusable. A demo instance that is not running is reported, not
# failed.
#
# 2026-12-10 (operator: the standing demo stack is retired; the demo is off
# by default): kept LIVE on purpose. Check 2 guards the PRODUCTION instance
# (no demo role, no demo session) whether or not a demo exists, and checks
# 1, 1b, 3 and 4 apply again by themselves while a one-off demo is stood up
# by hand from .config/containers/systemd/retired-20261210/ and the live
# scrubber (scripts/retired-20261210/README.md).
#
# Usage: scripts/demo-isolation-check.sh [--quiet]
set -uo pipefail

PROD_PG="${PROD_PG:-corporatetraveldc-pgsql}"
DEMO_PG="${DEMO_PG:-corporatetraveldc-pgsql-demo}"
DEMO_APP_NAMES="corporatetraveldc-demo-api corporatetraveldc-runner-demo"
PROD_SOCK_VOLUME="corporatetraveldc-pgsql-sock"
DEMO_TABLES="snapshots brief_archive meta demo_profiles chat_messages scrub_ledger schema_migrations"
# table:PRIVILEGE, sorted -- the same set tests/scripts/test_pg_schema_demo.py
# EXPECTED_DEMO_GRANTS holds and pg_schema_demo/0002_demo_grants.sql grants.
DEMO_ROLE_GRANTS="brief_archive:SELECT chat_messages:DELETE chat_messages:INSERT chat_messages:SELECT demo_profiles:INSERT demo_profiles:SELECT demo_profiles:UPDATE meta:SELECT scrub_ledger:SELECT snapshots:SELECT"
QUIET=0; [[ "${1:-}" == "--quiet" ]] && QUIET=1
FINDINGS=0

finding() { FINDINGS=$((FINDINGS + 1)); echo "[DEMO-ISOLATION] FAIL: $*"; }
ok() { [[ ${QUIET} -eq 1 ]] || echo "[DEMO-ISOLATION] ok: $*"; }
info() { [[ ${QUIET} -eq 1 ]] || echo "[DEMO-ISOLATION] info: $*"; }

command -v podman >/dev/null 2>&1 || { echo "[DEMO-ISOLATION] podman not available"; exit 3; }

running=$(podman ps --format '{{.Names}}' 2>/dev/null) || { echo "[DEMO-ISOLATION] podman ps failed"; exit 3; }

# psql inside a Postgres container with its OWN environment (the credential
# never touches this shell, the same pattern scripts/backup/ctdi-backup.sh uses).
psql_in() {   # container, sql -> stdout (rows, -At)
    podman exec -i "$1" sh -c 'PGPASSWORD="$POSTGRES_PASSWORD" psql -At -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "$1"' sh "$2" </dev/null 2>/dev/null
}

is_demo_container() {   # name -> 0 if it is a demo app container
    local n="$1" base="${1#systemd-}"
    for d in ${DEMO_APP_NAMES}; do [[ "${base}" == "${d}" ]] && return 0; done
    podman inspect "${n}" --format '{{range .Config.Env}}{{println .}}{{end}}' 2>/dev/null | grep -qx 'DISPATCH_ROLE=demo'
}

# -- 1. running demo containers: mounts + env names ---------------------------
demo_seen=0
for c in ${running}; do
    is_demo_container "${c}" || continue
    demo_seen=$((demo_seen + 1))
    before=${FINDINGS}
    # three columns always: name-or-dash, source, destination (a bind mount has no name)
    mounts=$(podman inspect "${c}" --format '{{range .Mounts}}{{println (or .Name "-") " " .Source " " .Destination}}{{end}}' 2>/dev/null)
    if grep -q "${PROD_SOCK_VOLUME}" <<<"${mounts}"; then
        finding "${c} mounts the production Postgres socket volume ${PROD_SOCK_VOLUME}"
    fi
    if awk '{print $2}' <<<"${mounts}" | grep -qE '^/var/lib/corporatetraveldc(/|$)'; then
        finding "${c} mounts the live state tree /var/lib/corporatetraveldc"
    fi
    if awk '{print $2}' <<<"${mounts}" | grep -qE '^/etc/corporatetraveldc/svc(/|$)'; then
        finding "${c} mounts the scoped secret directory /etc/corporatetraveldc/svc"
    elif awk '{print $2}' <<<"${mounts}" | grep -qE '^/etc/corporatetraveldc(/|$)'; then
        finding "${c} mounts from /etc/corporatetraveldc (env files belong in --env-file, never a mount)"
    fi
    env_all=$(podman inspect "${c}" --format '{{range .Config.Env}}{{println .}}{{end}}' 2>/dev/null)
    env_names=$(cut -d= -f1 <<<"${env_all}")
    if grep -qx 'DISPATCH_PG_PASSWORD' <<<"${env_names}"; then
        finding "${c} carries DISPATCH_PG_PASSWORD in its environment (the production credential)"
    fi
    # 1b. flipped (relay 2) demo containers: no production identity at all
    if grep -qx 'DISPATCH_ROLE=demo' <<<"${env_all}"; then
        pg_names=$(grep -E '^DISPATCH_PG_' <<<"${env_names}" | grep -vx 'DISPATCH_PG_PASSWORD' | sort -u | tr '\n' ' ')
        [[ -n "${pg_names}" ]] && finding "${c} is DISPATCH_ROLE=demo but carries production name(s): ${pg_names}(dispatch.env loaded?)"
        if ! podman exec "${c}" sh -c 'test ! -e /etc/corporatetraveldc/dispatch.env && test ! -e /etc/corporatetraveldc/dispatch-secrets.env' </dev/null >/dev/null 2>&1; then
            finding "${c}: /etc/corporatetraveldc/dispatch.env or dispatch-secrets.env is visible inside the container"
        fi
    fi
    unset env_all
    [[ ${FINDINGS} -eq ${before} ]] && ok "${c}: no production socket, no live tree, no svc dir, no production password name"
done
[[ ${demo_seen} -gt 0 ]] || info "no demo app container running"

# -- 2. production instance: no demo sessions, no demo roles ------------------
if grep -qx "${PROD_PG}" <<<"${running}"; then
    sessions=$(psql_in "${PROD_PG}" "SELECT count(*) FROM pg_stat_activity WHERE application_name IN ('corporatetraveldc-demo-api', 'corporatetraveldc-runner-demo', 'corporatetraveldc-demo-api.service', 'corporatetraveldc-runner-demo.service')")
    if [[ -z "${sessions}" ]]; then
        finding "${PROD_PG}: could not read pg_stat_activity"
    elif [[ "${sessions}" != "0" ]]; then
        finding "${PROD_PG}: ${sessions} session(s) from a demo application name on the PRODUCTION instance"
    else
        ok "${PROD_PG}: no demo application sessions"
    fi
    roles=$(psql_in "${PROD_PG}" "SELECT count(*) FROM pg_roles WHERE rolname IN ('demo', 'demo_owner')")
    if [[ -z "${roles}" ]]; then
        finding "${PROD_PG}: could not read pg_roles"
    elif [[ "${roles}" != "0" ]]; then
        finding "${PROD_PG}: a demo role exists on the PRODUCTION instance"
    else
        ok "${PROD_PG}: no demo roles"
    fi
else
    finding "${PROD_PG} is not running"
fi

# -- 3. demo instance: owner only, no dispatch, six tables --------------------
if grep -qx "${DEMO_PG}" <<<"${running}"; then
    supers=$(psql_in "${DEMO_PG}" "SELECT string_agg(rolname, ',') FROM pg_roles WHERE rolsuper AND rolname <> 'demo_owner'")
    [[ -n "${supers}" ]] && finding "${DEMO_PG}: superuser role(s) other than demo_owner: ${supers}"
    dispatch=$(psql_in "${DEMO_PG}" "SELECT count(*) FROM pg_roles WHERE rolname = 'dispatch'")
    if [[ -z "${dispatch}" ]]; then
        finding "${DEMO_PG}: could not read pg_roles"
    elif [[ "${dispatch}" != "0" ]]; then
        finding "${DEMO_PG}: a 'dispatch' role exists on the demo instance"
    fi
    tables=$(psql_in "${DEMO_PG}" "SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY 1")
    extra=""
    for t in ${tables}; do
        grep -qw "${t}" <<<"${DEMO_TABLES}" || extra="${extra} ${t}"
    done
    [[ -n "${extra}" ]] && finding "${DEMO_PG}: table(s) outside the demo set:${extra}"
    [[ -n "${supers}" || -n "${extra}" ]] || ok "${DEMO_PG}: demo_owner is the only superuser, no dispatch role, tables within the demo set"
else
    info "${DEMO_PG} is not running (standing demo retired 2026-12-10; runs only for a one-off demo)"
fi

# -- 4. demo instance: the `demo` role's grants (after 0002) ------------------
if grep -qx "${DEMO_PG}" <<<"${running}"; then
    g0002=$(psql_in "${DEMO_PG}" "SELECT count(*) FROM schema_migrations WHERE filename = '0002_demo_grants.sql'")
    if [[ "${g0002}" == "1" ]]; then
        grants=$(psql_in "${DEMO_PG}" "SELECT table_name || ':' || privilege_type FROM information_schema.role_table_grants WHERE grantee = 'demo' ORDER BY 1" | sort | tr '\n' ' ' | sed 's/ $//')
        if [[ "${grants}" != "${DEMO_ROLE_GRANTS}" ]]; then
            finding "${DEMO_PG}: the demo role's grants differ from the audited set (have: ${grants:-none})"
        fi
        attrs=$(psql_in "${DEMO_PG}" "SELECT (rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls OR rolinherit)::text || ',' || has_schema_privilege('demo', 'public', 'CREATE')::text || ',' || has_database_privilege('demo', current_database(), 'TEMP')::text FROM pg_roles WHERE rolname = 'demo' /* rolbypassrls */")
        if [[ "${attrs}" != "false,false,false" ]]; then
            finding "${DEMO_PG}: the demo role holds a role attribute, CREATE on schema public or TEMP (${attrs:-unreadable})"
        fi
        [[ "${grants}" == "${DEMO_ROLE_GRANTS}" && "${attrs}" == "false,false,false" ]] && ok "${DEMO_PG}: demo role grants match the audited set"
    elif [[ "${g0002}" == "0" ]]; then
        info "${DEMO_PG}: 0002_demo_grants.sql not applied yet (relay 2) -- grants not compared"
    else
        finding "${DEMO_PG}: could not read schema_migrations"
    fi
fi

if [[ ${FINDINGS} -eq 0 ]]; then
    [[ ${QUIET} -eq 1 ]] || echo "[DEMO-ISOLATION] clean"
    exit 0
fi
echo "[DEMO-ISOLATION] ${FINDINGS} finding(s)"
exit 1
