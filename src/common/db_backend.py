"""
Backend-selecting database access layer -- Postgres migration Phase 1.

See docs/POSTGRES_MIGRATION.md §4 (Phase 1) for the plan this implements,
and §3.1 for why a bare unix-socket-path host means "fall back to TCP
loopback" instead of "fail" (a podman 5.8 pasta quirk already solved in
Phase 0, not re-derived here).

~~DISPATCH_DB_BACKEND=sqlite (the default, and the only thing this module
changes when it is active: NOTHING) -- common.db.conn() keeps using its
existing thread-local sqlite3 connection exactly as it does today.~~
2026-10-20: postgres is the default (unset or empty) and the only backend a
deployed process may run; `sqlite` is honoured only under
CTDC_ALLOW_SQLITE_FOR_TESTS=1 (tests/conftest.py) and otherwise raises
SqliteRetired (operator decision 2026-10-19: only Pi-hole, vnstat and ACARS
Hub touch SQLite on this box; every platform SQLite file is destroyed).

2026-10-16 (operator rule: the public demo is logically AND physically
separated from production): _pg_conninfo() and pg_conn() REFUSE (raise
PostgresRefused) when DISPATCH_DB_BACKEND is anything but postgres --
until then a process that pinned itself to sqlite (the demo containers,
via demo-secrets.env) could still reach production through any direct
pg_conn() caller (src/demo/profiles.py did, failing only for lack of a
password). With DISPATCH_DEMO_ISOLATION=1 (set by the demo quadlets)
they also refuse any conninfo whose dbname or user is the production
pair, so a demo container that inherits dispatch.env's DISPATCH_PG_*
can never open the production database even once a demo Postgres
instance and role exist. See _refuse_unless_postgres_allowed().

2026-10-16 (later, demo/production database SPLIT, relay 1): a second
instance exists -- corporatetraveldc-pgsql-demo, database
corporatetraveldc_demo, roles demo / demo_owner -- reached ONLY through
demo_pg_conn() (its own pool, DEMO_PG_* env). pg_conn() refuses outright
under DISPATCH_ROLE=demo; _pg_conninfo() refuses the demo db/roles by name;
_demo_pg_conninfo() refuses the production db/role by name. common.db.conn()
goes through role_conn(), which picks the pool by DISPATCH_ROLE. The only
process holding both credentials is scripts/scrub-demo-source.py, the one
bridge from production to the demo instance (the push-public pattern).

DISPATCH_DB_BACKEND=postgres -- common.db.conn() delegates to pg_conn()
below: one psycopg_pool.ConnectionPool per process, dict_row rows,
autocommit off, the same "with conn() as c: ... commit on success,
rollback on exception" contract db.py's sqlite path has always had
(psycopg_pool's own pool.connection() context manager already provides
exactly that, so pg_conn() just wraps it for SQL translation rather than
reimplementing it).

Why accessor bodies do not need to change for the postgres path (per the
Phase 1 mandate): every statement string that reaches conn().execute(...)
is run through translate_sql() first, which:
  - doubles bare `%` (LIKE '%foo%' etc.) -- psycopg needs `%%` for a
    literal `%` regardless of SQL quoting, sqlite text never legitimately
    contains an unescaped `%s`/`%(name)s` so this is always safe;
  - rewrites the two SQLite date/JSON functions actually used in current
    queries (`strftime('%s','now',?)`, `date(x,'unixepoch')`,
    `json_extract(x,'$.key')`) to their Postgres equivalents;
  - rewrites `INSERT OR IGNORE INTO` / `INSERT OR REPLACE INTO` (SQLite
    syntax Postgres has no equivalent keyword for at all -- placeholder
    translation alone cannot fix these, so the shim does it) to
    `... ON CONFLICT DO NOTHING` / `... ON CONFLICT (<first col>) DO
    UPDATE SET ...`;
  - translates `?` -> `%s` (positional) and `:name` -> `%(name)s` (named,
    psycopg's native pyformat style) outside of quoted literals/comments,
    so tuple and dict params both keep working unchanged.

~~ref_conn() is a second, independent, SQLite-ONLY handle for the 11
reference tables~~ -- deleted 2026-10-20 (no callers since the 2026-09-19
reference-table move; it would have re-created the platform SQLite file).
"""

from __future__ import annotations

import ast
import hashlib
import logging
import os
import re
import sys
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Generator, Iterable

from common import config

log = logging.getLogger(__name__)


# ── Table inventory (docs/POSTGRES_MIGRATION.md §2) ─────────────────────────
#
# Verified against src/common/db.py + src/common/db_swim.py on 2026-09-17
# (every CREATE TABLE / ALTER TABLE / CREATE INDEX ... ON target, including
# the three lazy `_ensure_*()` inline-DDL functions the doc's "19
# executescript blocks" inventory did not cover -- see pg_schema/0047 and
# 0048's headers). This was 65 tables, matching the doc's original "65 of
# 76" count, with an 11-table reference-only list held back deliberately.
#
# 2026-09-19: the 11 reference tables moved too, under §2's own stated
# exception -- "a reference table that a write-path query needs to JOIN
# gets copied into Postgres too." Geometric reasoning's Phase 0 JOINs
# cifp_fixes/cifp_procedure_legs against flight_events (fix-proximity) and
# faa_aircraft_registry/opensky_aircraft_registry (airframe correlation) --
# that JOIN materializing, not a policy override. Schema: pg_schema/0052-
# 0054. REFERENCE_TABLES is left as an empty frozenset (not deleted) --
# the mechanism (ref_conn()/_guard_cross_engine() below) stays live for
# genuinely future SQLite-only reference sets (GTFS static, UAS registry,
# MMSI registry -- named as likely candidates in §2) that don't get
# JOINed against the write path.

REFERENCE_TABLES: frozenset[str] = frozenset()

PG_TABLES: frozenset[str] = frozenset({
    "acars_messages", "amtrak_status", "approval_requests", "atcscc_opsplan",
    "audit_log", "auth_tokens", "bandwidth_priority_state",
    # 2026-10-03: added by migrations 0056-0063 after this set was last
    # synced (tests/scripts/test_pg_migrate.py's table-set assertion is the
    # drift detector that caught it -- 8 tables).
    "chat_messages", "demo_profiles", "demo_snapshots", "audit_checkpoints",
    "audit_archive_stubs", "aircraft_type_designators", "station_coordinates",
    "faa_ladd_removals",
    # 2026-10-04: Wave 2 (pg_schema/0069) -- signed approvals, council, workspace
    "approval_signers", "council_sessions", "workspace_grants",
    # 2026-11-27: the operator's amateur licence row(s), FCC ULS cross-check for radio-tx (pg_schema/0093)
    "radio_licenses",
    # 2026-10-05: agent gateway (pg_schema/0071)
    "agent_connectors", "oauth_clients", "oauth_pending", "agent_connections", "oauth_tokens",
    # 2026-10-05: Executive Standard invites + promo codes (pg_schema/0072)
    "es_grants", "es_promos", "es_exchanges", "es_sessions", "es_invite_settings", "es_invite_events",
    "exec_standard_sources",
    # 2027-01-01: paid-plan invites, the reviewed batches and the plan-event ledger (pg_schema/0116)
    "es_plan_batches", "es_plan_rows", "es_plan_events",
    # 2026-10-05: gateway kill switch + operator console (pg_schema/0073)
    "agent_gateway_settings", "console_sessions",
    # 2026-10-09: reference-data import ledger (pg_schema/0074)
    "reference_import_ledger",
    # 2026-10-14: append-only surface event log (pg_schema/0075)
    "surface_event_log",
    # 2026-10-18: gate/baggage assignment model + AeroAPI fallback ledger (pg_schema/0079)
    "gate_baggage_observations", "gate_baggage_assignments",
    "gate_baggage_assignment_history", "aeroapi_gate_calls",
    "board_enroll_nonces", "board_messages", "board_presence",
    "board_refresh_grace", "board_signers", "board_tokens", "brief_archive",
    "cifp_fixes", "cifp_holds", "cifp_meta", "cifp_procedure_legs",
    "codeshare_map",
    "convective_sigmet_archive", "cps_scores", "datis_snapshots",
    "faa_aircraft_reference", "faa_aircraft_registry", "faa_ladd_aircraft",
    "faa_registry_meta",
    "fdps_destination_changes", "fdps_diversion_continuations",
    "fdps_route_versions", "feed_data_usage", "feed_state", "flight_events",
    "flight_ooooi_times", "hot_alerts", "international_aviation_feed",
    "itws_alerts", "local_aircraft", "local_airspace_alerts",
    # 2026-11-27: ITWS recorded products (pg_schema/0090_itws_products)
    "itws_forecast_accuracy", "itws_runway_alerts", "itws_wx_hourly", "itws_wind_profiles",
    # 2026-12-26: ITWS TRACON hazard map detections (pg_schema/0113)
    "itws_detections",
    # 2026-12-30: scoped Pi-hole action requests (pg_schema/0114)
    "pihole_requests",
    # 2026-12-31: over-cap batches of agent slice changes, signed by a human (pg_schema/0115)
    "slice_batches",
    # 2026-11-27: TFMS de-icing and RAPT (pg_schema/0091)
    "tfms_deicing_status", "tfms_rapt_route_status",
    # 2026-11-27: FDPS holds (pg_schema/0092)
    "fdps_holds",
    "metar_history", "metar_snapshot", "nas_programs", "notams",
    "nws_alerts", "nws_forecast", "ops_plan",
    "opensky_aircraft_registry", "opensky_registry_meta",
    "osint_items", "osint_scopes",
    "pull_path_status", "runsheet", "session_grants", "stdds_rvr",
    "stdds_rvr_history", "stdds_safety_status", "stdds_safety_status_history",
    "surface_movement_events", "surface_tracks", "swim_alerts",
    "tbfm_sequences", "tdes_departure_events", "tdls_messages",
    "terminal_tracks", "tfms_edct_slots", "tfms_param_delay_stats",
    "tfms_plan_removals", "tfms_reroutes", "tfrs", "train_events",
    "trigger_log", "ustrains_departures", "vessel_events",
    # 2026-10-22: pg_schema/0084 (semantic vessel/drone geometry) created these two without registering them,
    # so queries routed by this set would miss Postgres and test_pg_migrate failed on the extra tables.
    "drone_events", "ais_sample_positions",
    # 2026-11-04: push parity lock state (pg_schema/0087)
    "push_policy_state",
    # 2026-11-24: NAS tripwire Phase 1, ERAM host-status transitions (pg_schema/0097)
    "nas_status_transitions",
    # 2026-12-12: NAS tripwire spec v4 11.1, STDDS ISMC link state and DS meters (pg_schema/0102)
    "stdds_ismc_links", "stdds_ds_meters", "stdds_ds_meter_hours",
    # 2026-12-12: NAS tripwire spec v4 11.2, TBFM interface status + release mode (pg_schema/0101)
    "tbfm_interface_state", "tbfm_release_state", "tbfm_release_changes", "tbfm_release_plans",
    # 2026-12-12: NAS tripwire spec v4 0103, episodes, events, signals, breadth, advisories, D-ATIS history
    "nas_infra_errors", "nas_disruption_events", "nas_disruption_signals", "nas_breadth_samples",
    "nas_advisories", "datis_history",
    # 2026-12-13: NAS tripwire spec v4 section 8, NASR reference data for placement (pg_schema/0104)
    "nasr_cycles", "nasr_airports", "nasr_tracon_airports", "nasr_artcc_boundaries",
    # 2026-12-14: arrival gate pressure from TFDM, conflict episodes and hourly counters (pg_schema/0105)
    "tfdm_gate_conflicts", "tfdm_arrival_hours",
    # 2026-12-14: ordinary-day baselines mined from the Borg archives (pg_schema/0106)
    "baseline_series", "baseline_anomalies", "baseline_runs",
    # 2026-12-14: actual takeoffs and landings from TFMS, the collapse tripwire's departure count (pg_schema/0107)
    "flight_movements",
    # 2026-12-22: events detected from the intel feeds (pg_schema/0109)
    "event_series", "event_editions", "event_mentions",
    # 2026-12-24: busy-feed minute counts and purge references (pg_schema/0110)
    "feed_minute_counts", "feed_discard_refs",
    # 2026-12-26: METAR, SPECI and TAF reports from NWWS, nationwide (pg_schema/0111)
    "wx_reports",
    # 2026-12-26: tripwire candidates, their Calls, the add-only rule list and its hash-chained ledger (pg_schema/0112)
    "tripwire_candidates", "tripwire_calls", "tripwire_rules", "tripwire_ledger",
    "demo_archive_days",
    # 2026-11-24: created by 0085-0089 without being registered here, so test_pg_migrate's table-set check
    # failed on the operator's scratch schema (it skips without one). The only reader of this set is
    # scripts/snapshot-db-manifest.py (content hashes and row counts, no row content).
    "withheld_audit", "withheld_identifiers", "withheld_masters", "withheld_pairings",
    "withheld_settings",                                                    # 0085
    "pia_callsign_prefixes", "pia_watch_state",                             # 0086
    "agent_lapse_dismissals", "agent_lapse_state",                          # 0088
    "flight_expiry_state", "swim_message_census",                           # 0089
    "watchlist_entries", "watchlist_history", "watchlist_sessions",
    "webhook_events", "wpc_discussions",
    "faa_ladd_lookaside",                                                   # 0095 (LADD look-aside, hashes only)
    "faa_ladd_relists",                                                     # 0096 (removed, then listed again)
})


# 2026-10-20 (operator decision 2026-10-19: the only things on the box allowed
# to touch SQLite are Pi-hole, vnstat and ACARS Hub; every platform SQLite file
# is destroyed). The sqlite backend survives ONLY for the test suite, which
# still runs the SQLite twin migrators on throwaway files under tmp_path:
# tests/conftest.py sets this flag before common.config is imported. Nothing
# outside tests/ may set it (tests/common/test_no_platform_sqlite.py).
SQLITE_TEST_FLAG = "CTDC_ALLOW_SQLITE_FOR_TESTS"
BACKENDS = ("postgres", "sqlite")


class SqliteRetired(RuntimeError):
    """DISPATCH_DB_BACKEND=sqlite (or an unknown value) outside the test
    suite. Platform SQLite is retired (2026-10-19); production and the demo
    run on Postgres only. Raised before any file is opened."""


def sqlite_allowed_for_tests() -> bool:
    return os.environ.get(SQLITE_TEST_FLAG, "").strip() == "1"


def backend() -> str:
    """DISPATCH_DB_BACKEND. ~~defaulting to sqlite~~ -- 2026-10-20: defaults
    to postgres (unset or empty). `sqlite` is honoured ONLY when
    CTDC_ALLOW_SQLITE_FOR_TESTS=1 (set by tests/conftest.py); otherwise, and
    for any value that is neither, this raises SqliteRetired -- a process
    that would have opened the destroyed platform SQLite file fails loudly
    at its first database call instead. Nothing in this codebase writes the
    variable; it is an operator setting in the env files."""
    raw = config.get("DISPATCH_DB_BACKEND", "").strip().lower() or "postgres"
    if raw == "postgres":
        return raw
    if raw == "sqlite" and sqlite_allowed_for_tests():
        return raw
    if raw == "sqlite":
        raise SqliteRetired(
            "db_backend: DISPATCH_DB_BACKEND=sqlite -- platform SQLite is retired "
            "(operator 2026-10-19); production and the demo run on Postgres only. "
            f"The sqlite backend exists only for the test suite ({SQLITE_TEST_FLAG}=1, "
            "tests/conftest.py). Remove the setting or set it to postgres."
        )
    raise SqliteRetired(
        f"db_backend: DISPATCH_DB_BACKEND={raw!r} is not one of {BACKENDS}"
    )


# The production database/role pair (one Postgres instance, one database,
# one superuser role as of 2026-10-16 -- docs/DEMO_DATA_ISOLATION_PLAN_
# 2026-08-13.md status note). A demo-side process must never hold a
# connection to either.
PRODUCTION_PG_DB = "corporatetraveldc"
PRODUCTION_PG_USER = "dispatch"

# The demo instance (2026-10-16, demo/production database split, relay 1):
# a SECOND Postgres server, corporatetraveldc-pgsql-demo, with its own data
# and socket volumes, its own database and its own roles. `demo` is the
# read-mostly application role the public-demo containers connect as;
# `demo_owner` is that instance's bootstrap owner, used only host-side by
# scripts/pg_migrate.py --instance demo and scripts/scrub-demo-source.py
# (the one process that holds both the production and the demo credential,
# by design -- exactly as push-public.sh is the one bridge to the public
# tree). Neither role exists on the production instance, and
# config/pg_hba.conf rejects them there by name.
DEMO_PG_DB = "corporatetraveldc_demo"
DEMO_PG_USER = "demo"
DEMO_PG_OWNER = "demo_owner"
DEMO_PG_DEFAULT_HOST = "/var/run/postgresql-demo"
# TCP publish of the demo instance on the host (PublishPort=127.0.0.1:5433:
# 5432 in the quadlet) -- used only when DEMO_PG_HOST is a socket path that
# does not exist on this host (bare-host tools), mirroring _pg_host().
DEMO_PG_HOST_FALLBACK_PORT = "5433"

_TRUTHY = frozenset({"1", "true", "yes", "on"})


class PostgresRefused(RuntimeError):
    """This process is not allowed to open a Postgres connection: either
    DISPATCH_DB_BACKEND is not `postgres` (only possible under the test
    flag since 2026-10-20; ~~the public-demo containers pinned sqlite~~) or DISPATCH_DEMO_ISOLATION=1
    and the resolved dbname/user is the production pair. Raised BEFORE any
    socket is opened; the message never carries a password."""


class DemoIsolationError(PostgresRefused):
    """A demo-side process reached for the production instance, or a
    production-side accessor was pointed at the demo database/role
    (2026-10-16 demo/production split). Subclass of PostgresRefused so every
    existing `except PostgresRefused` still catches it. Raised before any
    pool is built or socket opened; never carries a password."""


def demo_isolation() -> bool:
    """DISPATCH_DEMO_ISOLATION=1 -- set by the public-demo quadlets
    (corporatetraveldc-demo-api, corporatetraveldc-runner-demo), never in
    the shared dispatch.env (it would refuse production itself)."""
    return config.get("DISPATCH_DEMO_ISOLATION", "").strip().lower() in _TRUTHY


def dispatch_role() -> str:
    """DISPATCH_ROLE -- `demo` for the public-demo containers (set in
    config/demo.env, relay 2 of the split), empty/anything else for
    production. A demo-role process is routed to demo_pg_conn() by
    common.db.conn() and REFUSED by pg_conn(); nothing in this codebase
    writes it."""
    return config.get("DISPATCH_ROLE", "").strip().lower()


def is_demo_role() -> bool:
    return dispatch_role() == "demo"


def _refuse_unless_postgres_allowed(dbname: str | None = None, user: str | None = None) -> None:
    """2026-10-16 demo/production isolation guard, called by _pg_conninfo()
    and pg_conn() before anything touches a socket. Two independent
    refusals:

    1. DISPATCH_DB_BACKEND != postgres. The sqlite override used to be
       honoured only by common.db.conn()'s branch; every direct pg_conn()
       caller (demo.profiles, demo.db, second_brain.index_db, audit_chain)
       ignored it and went to Postgres anyway -- the demo-api container,
       pinned to sqlite, was targeting the production database and only
       failed for lack of a password (verified live 2026-10-16 12:13Z).
    2. DISPATCH_DEMO_ISOLATION=1 and the dbname OR user is the production
       pair. Either half alone is production: the production role on a
       demo database is still the superuser; a demo role on the production
       database is still production data.
    """
    b = backend()
    if b != "postgres":
        raise PostgresRefused(
            f"db_backend: DISPATCH_DB_BACKEND={b!r} -- this process is pinned "
            "off Postgres; a direct pg_conn()/_pg_conninfo() caller must not "
            "reach it (demo/production isolation, 2026-10-16)"
        )
    if demo_isolation():
        if dbname is None:
            dbname = config.get("DISPATCH_PG_DB", PRODUCTION_PG_DB)
        if user is None:
            user = config.get("DISPATCH_PG_USER", PRODUCTION_PG_USER)
        if dbname == PRODUCTION_PG_DB or user == PRODUCTION_PG_USER:
            raise PostgresRefused(
                "db_backend: DISPATCH_DEMO_ISOLATION=1 refuses the production "
                f"database/role (dbname={dbname!r}, user={user!r}) -- a demo "
                "process gets its own Postgres instance and role or none at all"
            )


# ── SQL translation ──────────────────────────────────────────────────────────

_INSERT_OR_IGNORE_RE = re.compile(r"INSERT\s+OR\s+IGNORE\s+INTO", re.IGNORECASE)
_INSERT_OR_REPLACE_RE = re.compile(
    r"INSERT\s+OR\s+REPLACE\s+INTO\s+([A-Za-z0-9_]+)\s*\(([^)]*)\)",
    re.IGNORECASE,
)
_STRFTIME_NOW_RE = re.compile(
    r"strftime\(\s*'%s'\s*,\s*'now'\s*,\s*\?\s*\)", re.IGNORECASE
)
_DATE_UNIXEPOCH_RE = re.compile(
    r"\bdate\(\s*([A-Za-z0-9_.]+)\s*,\s*'unixepoch'\s*\)", re.IGNORECASE
)
_JSON_EXTRACT_RE = re.compile(
    r"json_extract\(\s*([A-Za-z0-9_.]+)\s*,\s*'\$\.([A-Za-z0-9_]+)'\s*\)",
    re.IGNORECASE,
)
_BARE_UNIXEPOCH_RE = re.compile(r"\bunixepoch\(\)", re.IGNORECASE)
# 2026-09-19: found live, actively flooding the postgres log (hundreds of
# errors/sec under real ingest traffic) -- get_watchlist_entries(),
# sweep_expired_watchlist_entries(), and a fourth site at db.py:4831 all
# wrap a TEXT timestamp column in SQLite's datetime() to normalize two
# differently-formatted ISO-ish strings before comparing them (2026-07-28
# fix, see get_watchlist_entries' docstring for the original root cause).
# Postgres has no datetime() function at all -- confirmed live:
# ERROR: function datetime(text) does not exist. The columns these wrap
# (auto_remove_at, confirmed live as `text` in the live pg schema) stay
# TEXT on Postgres too (never converted to a native timestamp type by the
# migration), so the fix is the same normalize-before-compare intent,
# expressed as a cast instead of a function call: datetime(?)/datetime(x)
# -> (?)::timestamptz/(x)::timestamptz. timestamptz's parser accepts the
# 'T'-separated, 'Z'-suffixed ISO format this codebase writes
# (time.strftime("%Y-%m-%dT%H:%M:%SZ", ...)) natively.
_DATETIME_CAST_RE = re.compile(r"\bdatetime\(\s*([^()]+?)\s*\)", re.IGNORECASE)
# 2026-09-19: found live in the same flood -- `col IS ?` is SQLite's
# NULL-safe parameterized equality (a bound NULL correctly matches via
# IS rather than needing separate NULL-vs-value branches). Postgres's IS
# only accepts the fixed keywords NULL/NOT NULL/TRUE/FALSE/UNKNOWN, never
# a parameter placeholder -- confirmed live: syntax error at or near "$3"
# (db_swim.py's tfms_plan_removals dedup check, db.py's codeshare lookup).
# `IS NOT DISTINCT FROM ?` is Postgres's (and standard SQL's) direct
# equivalent NULL-safe equality operator -- same semantics, not a
# workaround. Placeholder is still literal `?` here; _replace_placeholders
# runs after this in translate_sql()'s pipeline.
_IS_PARAM_RE = re.compile(r"\bIS\s+\?", re.IGNORECASE)


def _rewrite_sqlite_functions(sql: str) -> str:
    """SQLite date/JSON functions actually used in current DML queries
    (verified against src/common/db.py, src/poller/fetchers/nws.py,
    src/poller/skills/nms_v240_{baseline_capture,post_deploy_check}.py
    2026-09-17: 3x strftime('%s','now',?), 1x date(x,'unixepoch'), 2x
    json_extract, 3x bare unixepoch() used directly in a WHERE/INSERT
    expression rather than inside strftime() -- the doc's Appendix A
    counts "34 unixepoch()" but that tally is DDL DEFAULT-clause usage
    only (see pg_schema/*.sql, translated at migration-generation time,
    not here); these 3 DML sites are additional and were not in that
    count). 2026-09-19 adds datetime(x) -> (x)::timestamptz (see
    _DATETIME_CAST_RE above). Order matters: this runs BEFORE
    percent-doubling, since it matches literal '%s' SQLite syntax; and the
    bare-unixepoch() rewrite runs LAST so it does not also rewrite the
    unixepoch() text inside a strftime(...) call already handled above."""
    sql = _STRFTIME_NOW_RE.sub(
        "extract(epoch from (now() + (?)::interval))", sql
    )
    sql = _DATE_UNIXEPOCH_RE.sub(r"(to_timestamp(\1))::date", sql)
    sql = _JSON_EXTRACT_RE.sub(r"(\1::json->>'\2')", sql)
    sql = _DATETIME_CAST_RE.sub(r"(\1)::timestamptz", sql)
    sql = _IS_PARAM_RE.sub("IS NOT DISTINCT FROM ?", sql)
    sql = _BARE_UNIXEPOCH_RE.sub("extract(epoch from now())", sql)
    return sql


def _rewrite_sqlite_insert_dialect(sql: str) -> str:
    """INSERT OR IGNORE / INSERT OR REPLACE have no Postgres keyword
    equivalent at all -- `?`/`:name` placeholder translation cannot fix
    this, so the shim rewrites the statement text itself.

    INSERT OR IGNORE -> ON CONFLICT DO NOTHING (no target needed; verified
    against every current PG-bound call site -- tdes_departure_events,
    fdps_diversion_continuations, convective_sigmet_archive, osint_items,
    bandwidth_priority_state -- each already has exactly one PK/UNIQUE
    constraint an unqualified DO NOTHING correctly protects).

    INSERT OR REPLACE -> ON CONFLICT (<first listed column>) DO UPDATE SET
    the rest. Verified against the one current PG-bound call site
    (board_refresh_grace: PRIMARY KEY old_token_hash is exactly the first
    column in its INSERT's explicit column list). The other 5 raw
    INSERT-OR-REPLACE sites in db.py target reference tables (faa_*,
    opensky_*, cifp_*); ~~ref_conn() always executes on plain sqlite3,
    unmodified~~ (ref_conn() deleted 2026-10-20 -- they go through
    db.conn() like everything else). (2026-12-25: cifp_fixes has a two-column
    key, so this rewrite failed there on every CIFP load; it now names its own
    ON CONFLICT target. tests/common/test_upsert_keys_20261225.py checks every
    INSERT OR REPLACE against the key in pg_schema.)"""
    if _INSERT_OR_IGNORE_RE.search(sql):
        sql = _INSERT_OR_IGNORE_RE.sub("INSERT INTO", sql)
        return sql.rstrip() + "\nON CONFLICT DO NOTHING"

    m = _INSERT_OR_REPLACE_RE.search(sql)
    if m:
        table, cols_raw = m.group(1), m.group(2)
        cols = [c.strip() for c in cols_raw.split(",") if c.strip()]
        if not cols:
            raise ValueError(
                f"INSERT OR REPLACE INTO {table}: could not parse a column "
                "list to build an ON CONFLICT target -- fix the statement "
                "or extend _rewrite_sqlite_insert_dialect()."
            )
        conflict_col = cols[0]
        set_clause = ", ".join(f"{c}=EXCLUDED.{c}" for c in cols[1:])
        sql = _INSERT_OR_REPLACE_RE.sub(
            f"INSERT INTO {table} ({cols_raw})", sql, count=1
        )
        tail = f"\nON CONFLICT ({conflict_col})"
        tail += f" DO UPDATE SET {set_clause}" if set_clause else " DO NOTHING"
        return sql.rstrip() + tail

    return sql


def _double_percent(sql: str) -> str:
    """Every literal `%` doubled, unconditionally, wherever it appears
    (inside or outside quoted literals -- psycopg's placeholder scanner
    needs the escape regardless of SQL quoting). Safe because raw SQLite
    query text in this codebase never legitimately contains an unescaped
    `%s`/`%(name)s`/`%d`-shaped token -- SQLite has no such placeholder
    style -- so there is nothing for this to collide with. Run AFTER the
    SQLite-function and insert-dialect rewrites (which match on literal
    '%s' text) and BEFORE the ?/: placeholder pass."""
    return sql.replace("%", "%%")


def _replace_placeholders(sql: str) -> str:
    """Quote/comment-aware `?` -> `%s`, `:name` -> `%(name)s`. Never
    touches text inside '...' string literals (with '' as an escaped
    quote), "..." identifiers, `--` line comments, or `/* */` block
    comments, so a literal '?' or ':name'-shaped substring inside a
    string value is never mistaken for a placeholder."""
    out: list[str] = []
    i, n = 0, len(sql)
    while i < n:
        ch = sql[i]
        if ch == "'":
            j = i + 1
            while j < n:
                if sql[j] == "'":
                    if j + 1 < n and sql[j + 1] == "'":
                        j += 2
                        continue
                    j += 1
                    break
                j += 1
            out.append(sql[i:j])
            i = j
            continue
        if ch == '"':
            j = i + 1
            while j < n:
                if sql[j] == '"':
                    if j + 1 < n and sql[j + 1] == '"':
                        j += 2
                        continue
                    j += 1
                    break
                j += 1
            out.append(sql[i:j])
            i = j
            continue
        if ch == "-" and i + 1 < n and sql[i + 1] == "-":
            j = sql.find("\n", i)
            j = n if j == -1 else j
            out.append(sql[i:j])
            i = j
            continue
        if ch == "/" and i + 1 < n and sql[i + 1] == "*":
            j = sql.find("*/", i + 2)
            j = n if j == -1 else j + 2
            out.append(sql[i:j])
            i = j
            continue
        if ch == "?":
            out.append("%s")
            i += 1
            continue
        if ch == ":" and i + 1 < n and sql[i + 1] == ":":
            # Postgres `::` type-cast operator (introduced by our own
            # _rewrite_sqlite_functions() rewrites -- SQLite has no `::`
            # syntax so original query text never contains this). Must be
            # passed through literally, never mistaken for the start of a
            # `:name` placeholder.
            out.append("::")
            i += 2
            continue
        if ch == ":" and i + 1 < n and (sql[i + 1].isalpha() or sql[i + 1] == "_"):
            j = i + 1
            while j < n and (sql[j].isalnum() or sql[j] == "_"):
                j += 1
            out.append(f"%({sql[i + 1:j]})s")
            i = j
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def translate_sql(sql: str) -> str:
    """The full postgres-mode statement translation pipeline. Order is
    load-bearing -- see each helper's docstring for why."""
    sql = _rewrite_sqlite_functions(sql)
    sql = _rewrite_sqlite_insert_dialect(sql)
    sql = _double_percent(sql)
    sql = _replace_placeholders(sql)
    return sql


# ── Import-time ambiguous-%-formatting guard ─────────────────────────────────
#
# translate_sql()'s blind `%` -> `%%` doubling makes every LITERAL `%`
# character safe to send to psycopg regardless of where it came from. The
# one thing it cannot make safe is a statement that was itself ASSEMBLED
# with Python's old-style `%` string-formatting operator (e.g.
# `"...WHERE x=%s" % (value,)`) -- that is a SQL-injection-shaped bug
# class independent of backend, and by the time such a string reaches
# translate_sql() the %s is long gone (replaced with the interpolated
# value), so no runtime check can catch it. This module statically scans
# common.db / common.db_swim's source for exactly that shape at import
# time and refuses to import if it finds one.

def _scan_for_percent_formatted_sql(module_source: str, filename: str) -> list[str]:
    """Return a list of human-readable violation descriptions: any
    `.execute(...)`/`.executemany(...)` call whose first argument is a
    `<str> % <...>` BinOp -- i.e. the query text itself was built with
    old-style Python percent-formatting rather than a bind parameter."""
    violations = []
    tree = ast.parse(module_source, filename=filename)
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if not isinstance(node.func, ast.Attribute):
            continue
        if node.func.attr not in ("execute", "executemany"):
            continue
        if not node.args:
            continue
        first = node.args[0]
        if isinstance(first, ast.BinOp) and isinstance(first.op, ast.Mod):
            violations.append(
                f"{filename}:{node.lineno}: {node.func.attr}() called with a "
                "'%'-formatted SQL string -- ambiguous under the postgres "
                "shim's own '%' placeholder syntax and a SQL-injection-"
                "shaped pattern independent of backend. Use a ?/: bind "
                "parameter instead."
            )
    return violations


def _validate_known_modules() -> None:
    import inspect

    from common import db as _db
    from common import db_swim as _db_swim

    violations: list[str] = []
    for mod in (_db, _db_swim):
        try:
            src = inspect.getsource(mod)
        except (OSError, TypeError):
            continue
        violations += _scan_for_percent_formatted_sql(src, mod.__file__ or mod.__name__)
    if violations:
        raise ImportError(
            "db_backend: ambiguous '%'-formatted SQL found at import time:\n"
            + "\n".join(violations)
        )


# ── Connection pool (postgres mode) ──────────────────────────────────────────

_pool = None
_pool_lock = threading.Lock()


def _pg_host() -> str:
    """Bare-host fallback (docs/POSTGRES_MIGRATION.md §3.1): app
    CONTAINERS reach Postgres over the unix socket volume mounted at
    DISPATCH_PG_HOST (a directory path); a bare-host process (migration
    scripts, an interactive shell, a cron job run directly on the Pi) has
    no such mount, so if the configured host looks like a path and that
    path does not exist, fall back to TCP loopback instead of failing to
    connect at all. This is a one-time check at pool-build time, not
    per-connection -- the answer cannot change during a process's life."""
    host = config.get("DISPATCH_PG_HOST", "/var/run/postgresql")
    if host.startswith("/") and not Path(host).exists():
        log.info(
            "db_backend: DISPATCH_PG_HOST=%s does not exist on this host -- "
            "falling back to 127.0.0.1 (bare-host TCP loopback path, see "
            "docs/POSTGRES_MIGRATION.md §3.1)",
            host,
        )
        return "127.0.0.1"
    return host


def _pg_app_name() -> str:
    """2026-09-20: every connection this platform opens was showing up in
    pg_stat_activity with an empty application_name -- confirmed live,
    40/60 connections in use with zero attributable to a service, a real
    diagnosability gap during the PoolTimeout investigation.

    First attempt used PODMAN_SYSTEMD_UNIT, assuming podman injects it
    into the container's own process environment because it appears on
    every container's journal log lines -- wrong, confirmed live
    (`podman exec ... env` has no such var): that's podman/journald's own
    logging metadata, not something exported into the process. Real fix:
    every quadlet now sets Environment=CORPORATETRAVELDC_UNIT=%N, a
    systemd specifier that expands to the unit's own name at generation
    time (confirmed live) -- this is what actually reaches the process.

    Second bug in the original fallback, also found live: it used
    os.path.basename(sys.argv[0]), which collapses web/poller/ingest's
    main.py to the identical "main.py" (all three are literally named
    that, just in different directories) -- and os.getpid() is always 1
    inside a container's own PID namespace, so the pid suffix added zero
    differentiation either. Fixed to use the fuller relative path for
    whatever host/bare-script case still hits this fallback."""
    unit = os.environ.get("CORPORATETRAVELDC_UNIT")
    if unit:
        return unit
    argv0 = sys.argv[0] or "python"
    return "/".join(argv0.replace("\\", "/").split("/")[-3:])


def _pg_libpq_quote(value: str) -> str:
    """libpq keyword=value conninfo format: wrap in single quotes and
    escape any embedded backslash/quote -- needed since application_name
    can contain a literal '.service' (not special) but this keeps it
    correct for any value, not just the ones seen live."""
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def _refuse_demo_pair_on_production(dbname: str, user: str) -> None:
    """2026-10-16 split: the production accessor must never be pointed at
    the demo database or the demo roles -- that would be the production
    pool (and the production password, delivered to every production
    container) opening the public mirror, or a `demo`-named role existing
    on the production instance at all. Either half alone is refused."""
    if dbname == DEMO_PG_DB or user in (DEMO_PG_USER, DEMO_PG_OWNER):
        raise DemoIsolationError(
            "db_backend: _pg_conninfo() refuses the demo database/role "
            f"(dbname={dbname!r}, user={user!r}) -- the demo instance is reached "
            "only through demo_pg_conn() (demo/production split, 2026-10-16)"
        )


def _pg_conninfo() -> str:
    host = _pg_host()
    port = config.get("DISPATCH_PG_PORT", "5432")
    dbname = config.get("DISPATCH_PG_DB", "corporatetraveldc")
    user = config.get("DISPATCH_PG_USER", "dispatch")
    _refuse_unless_postgres_allowed(dbname, user)
    _refuse_demo_pair_on_production(dbname, user)
    password = config.get("DISPATCH_PG_PASSWORD", "")
    parts = [f"host={host}", f"port={port}", f"dbname={dbname}", f"user={user}"]
    if password:
        parts.append(f"password={password}")
    parts.append(f"application_name={_pg_libpq_quote(_pg_app_name())}")
    return " ".join(parts)


def _pool_max_size() -> int:
    """2026-09-20 (operator directive, real incident): raised 4->8 platform-
    wide. web hit psycopg_pool.PoolTimeout twice under concurrent request
    bursts with only 4 slots to go around -- that's a per-process pool
    exhaustion (psycopg_pool's own client-side error, never reaches
    Postgres's connection-acceptance layer), not a Postgres-side "too many
    clients" condition, so the fix is sizing each process's own pool
    larger, not just Postgres's global max_connections. Applied uniformly
    (not just web) so every service has equivalent headroom. Paired with
    max_connections=60->100 (config/postgresql.conf) as the global
    backstop: real worst-case math (see CLAUDE.md / second-brain
    checkpoint note) stays within the container's --memory-swap=3072m
    ceiling even if every connection simultaneously held work_mem --
    degrades gracefully into swap rather than OOM-killing.
    The previous docstring here ("ingest containers set
    DISPATCH_PG_POOL_MAX=2 in their own env") was aspirational and never
    actually wired up anywhere -- confirmed live, no such override exists
    in any quadlet or env file. Removed rather than left stale."""
    return int(config.get("DISPATCH_PG_POOL_MAX", "8"))


def _reset_pooled_connection(conn) -> None:
    """2026-09-19 (operator directive, post-cutover): before a connection
    goes back in the pool for the NEXT caller, force it to a genuinely
    clean slate rather than trust whatever state the previous caller left
    it in. Confirmed live: /healthz and other endpoints intermittently
    500'd/succeeded across repeated identical requests in a pattern that
    tracked which of the pool's few connections got handed out, not
    anything about the request itself -- every pg_stat_activity check
    during a failure window showed every connection cleanly idle (no
    stuck transaction), so whatever state was leaking was Python-side
    (row_factory/cursor description or similar), not a lingering SQL
    transaction. `check=` below (verify before handing out) and this
    `reset=` (force clean before returning) together are psycopg_pool's
    own purpose-built mechanism for exactly this: a suspect connection
    gets discarded and replaced rather than silently reused, so any
    caller's unit of work is effectively one-shot against a verified-
    fresh connection instead of trusting long-lived pooled state. This is
    the new STANDARD, not a one-off for this pool -- any future
    DISPATCH_DB_BACKEND=postgres-style pool on this platform should carry
    the same check=/reset= pair unless there's a specific, stated reason
    a given database's pool can't (e.g. a reset step that's provably
    unsafe/too expensive for that connection's workload)."""
    try:
        conn.rollback()
    except Exception:
        pass


def _build_pool():
    import psycopg_pool
    from psycopg.rows import dict_row

    _validate_known_modules()
    return psycopg_pool.ConnectionPool(
        conninfo=_pg_conninfo(),
        min_size=1,
        max_size=max(1, _pool_max_size()),
        kwargs={"row_factory": dict_row, "autocommit": False},
        open=True,
        check=psycopg_pool.ConnectionPool.check_connection,
        reset=_reset_pooled_connection,
    )


def _get_pool():
    global _pool
    if _pool is None:
        with _pool_lock:
            if _pool is None:
                _pool = _build_pool()
                # 2026-09-27: close the pool at interpreter exit. psycopg_pool's
                # ConnectionPool runs background worker threads; if it is still
                # open when the interpreter begins finalizing, its __del__ tries
                # to join those threads and Python 3.14 raises
                # PythonFinalizationError ("cannot join thread at interpreter
                # shutdown"). Long-lived services shut down cleanly anyway, but
                # bare-host CLIs (remember.py) and the pytest runner just fall
                # off the end and hit finalization with the pool open -- the
                # noisy traceback on every such exit. atexit runs BEFORE
                # finalization, so closing here avoids the join-at-finalization
                # path. close_pool() is idempotent and lock-guarded; registered
                # once per process (this block is the lazy singleton init).
                import atexit
                atexit.register(close_pool)
    return _pool


def close_pool() -> None:
    """Close and drop the process pool, if any. Tests use this between
    cases that need a fresh pool (e.g. after changing DISPATCH_PG_* env
    vars); production code never needs to call it."""
    global _pool
    with _pool_lock:
        if _pool is not None:
            try:
                _pool.close()
            except Exception:
                pass
            _pool = None


class _TranslatingCursor:
    """Proxies a psycopg cursor, translating SQL on every execute."""

    __slots__ = ("_raw",)

    def __init__(self, raw):
        object.__setattr__(self, "_raw", raw)

    def execute(self, sql, params=None, **kw):
        return self._raw.execute(translate_sql(sql), params, **kw)

    def executemany(self, sql, params_seq, **kw):
        # Cursor-level twin of _TranslatingConnection.executemany (2026-10-04):
        # psycopg3 returns None here; sqlite3 returns the cursor. Return self
        # so `cur.executemany(...).rowcount` works on both backends.
        self._raw.executemany(translate_sql(sql), params_seq, **kw)
        return self

    def __getattr__(self, name):
        return getattr(self._raw, name)

    def __setattr__(self, name, value):
        setattr(self._raw, name, value)

    def __iter__(self):
        return iter(self._raw)


class _TranslatingConnection:
    """Proxies a pooled psycopg connection. `.execute()`/`.executemany()`
    (the shorthand db.py's accessor code universally uses, mirroring
    sqlite3.Connection's own shorthand -- verified zero `.cursor()` call
    sites in db.py/db_swim.py 2026-09-17) run SQL through translate_sql()
    first; everything else (commit/rollback/etc.) passes straight through
    to the real connection, which is what pool.connection() already
    commits-on-exit / rolls-back-on-exception for us."""

    __slots__ = ("_raw",)

    def __init__(self, raw):
        object.__setattr__(self, "_raw", raw)

    def execute(self, sql, params=None, **kw):
        return self._raw.execute(translate_sql(sql), params, **kw)

    def executemany(self, sql, params_seq, **kw):
        """2026-09-19: psycopg.Connection has no executemany() at all --
        unlike sqlite3.Connection (which has always had this shorthand)
        and unlike this class's own execute() (a real psycopg3 Connection
        convenience method), executemany() exists ONLY on Cursor. This
        was a latent bug: db.py has 7 call sites of `c.executemany(...)`
        (the accessor-code shorthand every caller uses, mirroring
        sqlite3.Connection's API -- see this class's own docstring) that
        would all have hit this exact AttributeError the first time any
        of them actually ran on Postgres. Found live via
        second_brain.semantic.compile.assign()'s first real compile_layer()
        run against Postgres. Fixed by opening a cursor explicitly --
        inherits this connection's row_factory (dict_row) by default, so
        callers see no behavior change."""
        # 2026-10-04: psycopg3's Cursor.executemany() returns None (unlike
        # Cursor.execute(), which returns the cursor), so this shim returned
        # None where sqlite3.Connection.executemany() returns the cursor.
        # db.enrich_flight_arrival_times() reads `.rowcount` off the result
        # and died with "'NoneType' object has no attribute 'rowcount'" on
        # every 5-minute tbfm-arrival-enrichment run since the Postgres
        # cutover (first journal occurrence 2026-10-03 05:15; 200+ runs,
        # exit 0, never a failed unit). Return the cursor for sqlite parity.
        # Not a context manager here: closing the cursor would reset
        # rowcount on some drivers; the connection owns its lifetime.
        # returning=True makes psycopg accumulate rowcount across the whole
        # batch (default is the last statement's count only).
        cur = self._raw.cursor()
        cur.executemany(translate_sql(sql), params_seq, returning=True, **kw)
        return cur

    def executescript(self, sql, *a, **kw):
        """No-op on Postgres. 2026-09-18: every common.db.init_db[_vN]()
        function (~44 of them) calls `with conn() as c: c.executescript(
        SCHEMA_VN)` unconditionally -- real, SQLite-only DDL -- and psycopg
        has no executescript() at all, so __getattr__ below forwarded this
        straight to the raw connection and crashed every single ingest/web/
        poller container on first startup after the cutover (confirmed
        live: AttributeError: 'Connection' object has no attribute
        'executescript', src/common/db.py:223). On Postgres the schema is
        already fully built by the 48 files in src/common/pg_schema/,
        applied and tracked by scripts/pg_migrate.py -- re-running SQLite's
        CREATE-TABLE DDL here would be both the wrong dialect and pure
        redundancy, never a real bootstrap step on this backend. Silently
        doing nothing is correct, not a swallowed error."""
        return None

    def cursor(self, *a, **kw):
        return _TranslatingCursor(self._raw.cursor(*a, **kw))

    def __getattr__(self, name):
        return getattr(self._raw, name)

    def __setattr__(self, name, value):
        setattr(self._raw, name, value)


@contextmanager
def pg_conn() -> Generator[_TranslatingConnection, None, None]:
    """Postgres counterpart to common.db.conn()'s sqlite contract:
    `with pg_conn() as c: ...` commits on normal exit, rolls back on
    exception -- provided by psycopg_pool.ConnectionPool.connection()
    itself, not reimplemented here.

    2026-10-16: refuses (PostgresRefused) unless DISPATCH_DB_BACKEND is
    postgres and, under DISPATCH_DEMO_ISOLATION=1, the target is not the
    production database/role -- checked on every call, not only when the
    pool is first built, so an already-open pool cannot outlive a flip of
    the switch. Under DISPATCH_ROLE=demo it refuses outright
    (DemoIsolationError): a demo-role process has demo_pg_conn() and
    nothing else, whatever its DISPATCH_PG_* say."""
    if is_demo_role():
        raise DemoIsolationError(
            "db_backend: pg_conn() refused -- DISPATCH_ROLE=demo; the production "
            "instance is not reachable from a demo-role process (use demo_pg_conn())"
        )
    _refuse_unless_postgres_allowed()
    pool = _get_pool()
    with pool.connection() as raw:
        yield _TranslatingConnection(raw)


# ── Demo instance pool (2026-10-16 demo/production split, relay 1) ──────────
#
# A second, independent pool to the demo Postgres instance
# (corporatetraveldc-pgsql-demo). Same translating connection, same
# check=/reset= standard as the production pool (see _reset_pooled_connection).
# Nothing demo-facing uses it until relay 2 sets DISPATCH_ROLE=demo in the
# demo quadlets; until then the only caller is scripts/scrub-demo-source.py
# (host-side, as demo_owner).

_demo_pool = None
_demo_pool_lock = threading.Lock()


def _demo_pg_host() -> tuple[str, bool]:
    """(host, fell_back). Mirrors _pg_host(): a container reaches the demo
    instance over the socket volume mounted at DEMO_PG_HOST (a directory
    path); a bare-host process (the scrub, pg_migrate --instance demo) has no
    such mount, so a path that does not exist falls back to TCP loopback,
    where the quadlet publishes the instance on 127.0.0.1:5433."""
    host = config.get("DEMO_PG_HOST", DEMO_PG_DEFAULT_HOST)
    if host.startswith("/") and not Path(host).exists():
        log.info(
            "db_backend: DEMO_PG_HOST=%s does not exist on this host -- falling "
            "back to 127.0.0.1:%s (bare-host TCP loopback path)",
            host, config.get("DEMO_PG_PORT", DEMO_PG_HOST_FALLBACK_PORT),
        )
        return "127.0.0.1", True
    return host, False


def _demo_pg_conninfo() -> str:
    """Conninfo for the demo instance from DEMO_PG_HOST / DEMO_PG_PORT /
    DEMO_PG_DB / DEMO_PG_USER / DEMO_PG_PASSWORD. Refuses (before any
    socket) unless DISPATCH_DB_BACKEND is postgres, and refuses
    (DemoIsolationError) the production database or role by name: the demo
    pool pointed at production would be the whole split undone by one env
    line."""
    b = backend()
    if b != "postgres":
        raise PostgresRefused(
            f"db_backend: DISPATCH_DB_BACKEND={b!r} -- this process is pinned off "
            "Postgres; demo_pg_conn() must not reach the demo instance either"
        )
    host, fell_back = _demo_pg_host()
    port = config.get("DEMO_PG_PORT", "") or (DEMO_PG_HOST_FALLBACK_PORT if fell_back else "5432")
    dbname = config.get("DEMO_PG_DB", DEMO_PG_DB)
    user = config.get("DEMO_PG_USER", DEMO_PG_USER)
    if dbname == PRODUCTION_PG_DB or user == PRODUCTION_PG_USER:
        raise DemoIsolationError(
            "db_backend: _demo_pg_conninfo() refuses the production database/role "
            f"(dbname={dbname!r}, user={user!r}) -- the demo pool never opens "
            "production (demo/production split, 2026-10-16)"
        )
    password = config.get("DEMO_PG_PASSWORD", "")
    parts = [f"host={host}", f"port={port}", f"dbname={dbname}", f"user={user}"]
    if password:
        parts.append(f"password={password}")
    parts.append(f"application_name={_pg_libpq_quote(_pg_app_name())}")
    return " ".join(parts)


def _build_demo_pool():
    import psycopg_pool
    from psycopg.rows import dict_row

    return psycopg_pool.ConnectionPool(
        conninfo=_demo_pg_conninfo(),
        min_size=1,
        max_size=max(1, int(config.get("DEMO_PG_POOL_MAX", "4"))),
        kwargs={"row_factory": dict_row, "autocommit": False},
        open=True,
        check=psycopg_pool.ConnectionPool.check_connection,
        reset=_reset_pooled_connection,
    )


def _get_demo_pool():
    global _demo_pool
    if _demo_pool is None:
        with _demo_pool_lock:
            if _demo_pool is None:
                _demo_pool = _build_demo_pool()
                import atexit
                atexit.register(close_demo_pool)
    return _demo_pool


def close_demo_pool() -> None:
    global _demo_pool
    with _demo_pool_lock:
        if _demo_pool is not None:
            try:
                _demo_pool.close()
            except Exception:
                pass
            _demo_pool = None


@contextmanager
def demo_pg_conn() -> Generator[_TranslatingConnection, None, None]:
    """The demo instance's counterpart to pg_conn(): same commit-on-exit /
    rollback-on-exception contract, same SQL translation, its own pool.
    Refusals (backend not postgres; production db/role by name) happen in
    _demo_pg_conninfo() before the pool exists, and are re-checked on every
    call so an open pool cannot outlive an env flip."""
    _demo_pg_conninfo()
    pool = _get_demo_pool()
    with pool.connection() as raw:
        yield _TranslatingConnection(raw)


@contextmanager
def role_conn() -> Generator[_TranslatingConnection, None, None]:
    """The ONE Postgres entry point common.db.conn() uses: the demo pool
    under DISPATCH_ROLE=demo, the production pool otherwise. Keeps the two
    accessors out of common.db itself, so the import-boundary test
    (tests/demo/test_demo_accessor_boundary.py) can hold that only this
    module and scripts/scrub-demo-source.py name both."""
    if is_demo_role():
        with demo_pg_conn() as c:
            yield c
        return
    with pg_conn() as c:
        yield c


# ── ~~ref_conn(): SQLite-only handle for the 11 reference tables~~ ───────────
#
# 2026-10-20 (operator decision 2026-10-19: only Pi-hole, vnstat and ACARS Hub
# may touch SQLite on this box): ref_conn(), _open_ref_connection(),
# close_ref_thread_connection(), _guard_cross_engine() and
# _RefGuardedConnection are deleted. ref_conn() had no caller since the
# 2026-09-19 reference-table move (REFERENCE_TABLES is empty) and, if anything
# had called it, it would have re-created the platform SQLite file at
# config.db_path() -- which the 2026-10-19 relay shredded.
# tests/common/test_no_platform_sqlite.py holds that it stays gone.


# ── sqlite3.Row positional-access audit (informational) ─────────────────────
#
# dict_row makes `dict(row)` and `row["col"]` keep working unchanged under
# postgres (a dict_row *is* a plain dict, so `dict(row)` is just a shallow
# copy). Positional `row[0]`-style access does NOT: a dict raises KeyError
# on an int key. Per the Phase 1 mandate accessor bodies are not rewritten
# in this phase (the postgres path is inert/unused in production), but
# every current positional-access site is listed here so Phase 2/3 do not
# have to rediscover them. Audited 2026-09-17 against src/common/db.py
# (src/common/db_swim.py has none; PRAGMA table_info() introspection
# sites, e.g. init_db_v46, are SQLite-schema-only code that never runs
# under postgres and are excluded):
#
#   db.py:1070, 1237, 1315, 3407, 3517, 3615, 4066, 6195, 6257
#       `row[0]` on a single-column SELECT's fetchone() result
#   db.py:2033, 2038                    `row[0] for row in c.execute(...)`
#   db.py:2052                          `{r[0] for r in rows}`
#   db.py:2154-2161                     `r[0]` through `r[5]` (feed_data_usage
#                                        usage-stats row unpacked positionally)
#
# 2026-10-16 correction: the sentence that stood here ("none of these are
# reachable today -- DISPATCH_DB_BACKEND defaults to and stays sqlite in
# every env file") has been false since the 2026-09-19 cutover:
# config/dispatch.env sets DISPATCH_DB_BACKEND=postgres, so every accessor
# runs under Postgres in production. Only the two public-demo containers
# pin sqlite (demo-secrets.env). The line numbers above are the 2026-09-17
# audit and have drifted; any positional access still present must be
# rewritten to `row["col"]` when touched.
