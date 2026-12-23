# PostgreSQL — the dispatch write path

Verified against HEAD db64018 and live state on 2026-10-06 18:12Z / 14:12 ET.
Re-checked 2026-10-15 ~01:20Z against main 1491bf5a (plus the staged batch, which adds no migration) and the live
database (SELECT-only counts).

## Status

Cut over 2026-09-18 (write path) and finished 2026-09-20 (reference tables,
second-brain index, chat, demo archive). `DISPATCH_DB_BACKEND=postgres` is
set in the live `/etc/corporatetraveldc/dispatch.env` and in the tracked
`config/dispatch.env`. ~~`DISPATCH_DB_BACKEND=sqlite` remains a supported code
path for tests, dev and rollback; nothing in production runs it.~~ (2026-10-20,
operator decision 2026-10-19: ~~only Pi-hole, vnstat and ACARS Hub touch SQLite on
this box~~ (corrected 2026-10-25: besides Pi-hole (`/etc/pihole/gravity.db`), vnstat and
ACARS Hub (`messages.db`), Open WebUI (`/var/lib/openwebui/webui.db`, WAL files present)
and fail2ban (`/var/lib/fail2ban/fail2ban.sqlite3`) keep SQLite stores on this box;
`ls` 2026-10-26 02:25Z. NEEDS-OPERATOR-DECISION, see §3.7). `postgres` is the default when unset; `sqlite` is honoured only under
`CTDC_ALLOW_SQLITE_FOR_TESTS=1`, which only `tests/conftest.py` sets, and otherwise
raises `db_backend.SqliteRetired`. There is no rollback to SQLite: every platform
SQLite file was destroyed on 2026-10-19 (d5fde567). See §3.7.)

- `src/common/db_backend.py`: `PG_TABLES` lists ~~**102**~~ ~~**104**~~ tables (corrected 2026-10-15; corrected 2026-10-25: **110**, `len(db_backend.PG_TABLES)`);
  `REFERENCE_TABLES` is an empty frozenset ~~(machinery kept for any future
  SQLite-only reference set)~~ (2026-10-20: the machinery, `ref_conn()` and
  `_guard_cross_engine()`, is deleted; it had no callers and would have re-created
  the platform SQLite file).
- `src/common/pg_schema/`: ~~**73** migration files, `0001_bootstrap.sql`
  through `0073_console_and_gateway_switch.sql`, contiguous, defining **122**
  distinct tables~~ (corrected 2026-10-15: ~~**75** migration files, `0001_bootstrap.sql`
  through `0075_surface_event_log.sql`, contiguous; 124 distinct `CREATE TABLE` names
  across the files, and the live database holds 122 tables~~) (corrected 2026-10-25: **83** migration files,
  `0001_bootstrap.sql` through `0084_semantic_vessel_drone_geometry.sql` with no `0080`, so not contiguous;
  131 distinct `CREATE TABLE` names; the live database holds 129 tables -- `ls src/common/pg_schema`,
  `SELECT count(*) FROM pg_tables WHERE schemaname='public'` 21:22Z) (the `PG_TABLES` set plus the second-brain index, demo and
  newer governance/gateway tables). Applied in filename order by
  `scripts/pg_migrate.py` (wrapper `scripts/pg-migrate.sh [--dry-run] [--status]`),
  tracked in `schema_migrations`.
  ~~`[UNVERIFIED: which migrations are applied on the live instance — the
  database was not queried]`.~~ (verified 2026-10-15: `schema_migrations` has ~~75
  rows, the newest `0075_surface_event_log.sql`~~ (corrected 2026-10-25: 83 rows, newest
  `0084_semantic_vessel_drone_geometry.sql`, SELECT 21:22Z); its columns are `filename`,
  `applied_at`, `checksum`.)
- ~~The one deliberate SQLite store left: `src/demo/demo_api.py` reads
  `/var/lib/corporatetraveldc-demo-source/demo-source.db` (1.9 GB), the
  scrubbed public-playback derivative produced by
  `scripts/scrub-demo-source.py`.~~ ~~Its migration is a separate operator
  decision.~~ (decided 2026-10-16: it moves to a SECOND Postgres instance,
  not into this one -- §3.5 below; relay 1 tracks the instance, relay 2 flips
  demo-api to it, ~~relay 3 retires the file~~ (2026-10-19 renumbered: relay 3
  enables the nightly refresh, ~~relay 4 retires the file after
  `scripts/demo-sqlite-retire-check.py` verifies N hours on Postgres~~).) <!-- not-a-claim -->
  2026-10-20: done. The demo SQLite dirs were already empty; the code path, the
  two sovereign mounts and the `scripts/demo-env.py source sqlite` rollback are
  removed, and `demo-sqlite-retire-check.py` is retired
  (`scripts/retired-20261020/`). The demo runs on the demo instance only.

~~SQLite files still on disk under `/var/lib/corporatetraveldc/` (18:12Z):
`corporatetraveldc.db` 69 KB (the former 23 GB main file is no longer
there — `[UNVERIFIED: whether it was archived elsewhere]`), `demo.db`
4.45 GB (contents migrated to `demo_snapshots` 2026-09-20; file retained),
`demo_access.db`, `dispatch-chat.db`, and an empty `dispatch.db`.~~ (2026-10-20:
all destroyed by the 2026-10-19 relay, d5fde567, G26 proof record on-box. Copies
inside older Borg archives and the Proton mirror are not purged; that is a pending
operator decision. (unverified 2026-10-25: listing archive contents needs the Borg
passphrase, which this read-only pass does not open.))

**Decision record (operator, 2026-09-05):** everything written at runtime
lives in Postgres; a reference table that a write-path query must JOIN is
copied in too (this is why the CIFP, FAA, OpenSky, LADD and codeshare tables
moved on 2026-09-19 — geometric reasoning JOINs them against
`flight_events`). Retention floor policy: **90 days** for every time-series
table (not yet met by code — see §6).

## 1. Why (measured 2026-09-05, SQLite)

~728 `database is locked` failures per day, 672 of them the six SWIM ingest
containers contending for SQLite's single writer lock, each after a 10 s
busy-wait. The load was hot-row updates (~2,369 `flight_events` rows
updated per 15 min; ~8,200 `tbfm_sequences` upserts/hour), not volume.
Postgres MVCC removes that failure class: writers on different rows do not
block each other and readers never block. Write batching was rejected
because it trades freshness for throughput.

## 2. What lives where

- **Postgres:** all ingest, poller, pusher and web state (`flight_events`,
  `tbfm_sequences`, STDDS/TFMS/FDPS/ITWS/TDLS/D-ATIS sets, `acars_messages`,
  `local_aircraft`, `feed_state`, `watchlist_*`, `notams`, `nws_*`,
  `metar_*`, `cps_scores`, `tfrs`, `audit_log`, `auth_tokens`, `board_*`,
  trains, `vessel_events`, …); the 11 former reference tables
  (`cifp_fixes`, `cifp_holds`, `cifp_procedure_legs`, `cifp_meta`,
  `faa_aircraft_registry`, `faa_aircraft_reference`, `faa_registry_meta`,
  `faa_ladd_aircraft`, `opensky_aircraft_registry`, `opensky_registry_meta`,
  `codeshare_map` — migrations 0052–0054); the second-brain vault index
  (0055, 15 tables, `tsvector` + GIN replacing FTS5; not in `PG_TABLES`);
  `chat_messages` (0056); `demo_snapshots`, `demo_profiles` (0057).
- Migrations 0058–0073 add station coordinates, semantic geometry refs,
  aircraft type designators, site origin, audit tamper evidence (0062), LADD
  removals (0063), train phase ETA (0064), OOOI authority lock (0065), board
  signers and authz tiers (0066–0067), approval keys and signed approvals /
  council / workspace (0068–0069), token action scopes (0070), agent gateway
  (0071), ES invites (0072), console and gateway kill switch (0073).
- 0074 `reference_import_ledger`: an append-only, hash-chained record of every
  LADD filter/remove import and weekly FAA registry download (source basename,
  size, SHA-256, resulting row counts); each backup pins its head
  (`docs/BACKUP.md`). 0075 `surface_event_log` (2026-10-14): an append-only log
  of DCA/IAD/BWI surface events that keeps ramp exits for time-fidelity work,
  pruned at 120 days (280 rows at the 2026-10-15 check; 42,615 on 2026-10-25).
- 2026-10-18 (lean-out L1, ~~staged, not yet applied~~ (superseded 2026-10-25: 0076 and 0078 are applied -- both rows in `schema_migrations`, `nas_programs.source` present, `idx_flight_events_callsign` absent from `pg_indexes`; SELECT 21:22Z)): 0076 `nas_programs.source`
  (`'rest'` | `'tfms'`, which writer owns the row's lifecycle; backfill stamps
  `'rest'` on the ~450 rows of the REST program_id shape, `db.NAS_REST_SHAPE_SQL`;
  SQLite twin `db.init_db_v47`). The REST fetcher's `deactivate_absent_programs`
  now touches only active REST rows (it rewrote ~59k already-inactive rows every
  300 s, 39.4 M of 63.8 M updates in 59 h, and switched off every TFMS program
  within 5 min); TFMS rows end at their own `end_time`
  (`db.expire_ended_tfms_programs`). 0078 drops `idx_flight_events_callsign`, an
  exact duplicate of `idx_flight_events_airline_num` (both `btree (airline,
  flight_num)`, 0 scans). Both set `lock_timeout` 10 s so a held table fails the
  migration fast instead of queueing writers. The relay must apply 0076 before
  the rollout: the new code writes the `source` column.
- 2026-10-20 (bellwether batch, ~~staged, not yet applied~~ (superseded 2026-10-25: 0082 is applied -- `codeshare_map.relation/season/retired_at/superseded_by`, `idx_codeshare_current_atc` and `watchlist_entries.alert_topic` all present; SELECT 21:22Z)): 0082
  `codeshare_map` lookaside columns -- `relation` (`'codeshare'` default |
  `'atc_callsign'`, CHECK), `season`, `retired_at`, `superseded_by` (FK to the
  replacing row; history never deleted) -- the partial index
  `idx_codeshare_current_atc`, `watchlist_entries.alert_topic`, and the two
  seed links (EK231 = UAE3MX OMDB-KIAD, LH414 = DLH3Y EDDM-KIAD; IAD FIDS
  route-unique 2026-10-19, `fids_route_unique`, season `W26-pending`; inserted
  only if no current link exists). SQLite twin `db.init_db_v51`. `lock_timeout`
  10 s. The relay must apply 0082 before the rollout: every codeshare reader
  filters `retired_at`/`relation` and the watchlist upsert writes `alert_topic`.
- Future reference candidates named in the decision: GTFS static, UAS
  registry, MMSI registry (SQLite reference unless hot-joined).

## 3. Infrastructure

| Piece | Where | Value |
|---|---|---|
| Server | quadlet `corporatetraveldc-pgsql.container` | `postgres:16-alpine`, `Slice=production.slice`, `Memory=1536m`, `--memory-swap=3072m`, `MemoryLow=512M`, `CPUQuota=200%`; running, healthy at 18:04Z |
| Config | `config/postgresql.conf`, `config/pg_hba.conf` (bind-mounted `:ro`, signed like code) | §3.2 |
| Data | volume `corporatetraveldc-pgsql-data` | |
| Socket | volume `corporatetraveldc-pgsql-sock` → `/var/run/postgresql` | how app containers connect (§3.1); mounted by ~~55~~ (corrected 2026-10-25: 53) tracked quadlets |
| TCP | `PublishPort=127.0.0.1:5432:5432` | bare-host tools only |
| Server secret | `/etc/corporatetraveldc/pgsql-secrets.env` (0600) | `POSTGRES_PASSWORD` only |
| App secret | `DISPATCH_PG_PASSWORD` | kept in `dispatch-secrets.env`, delivered via the scoped `/etc/corporatetraveldc/svc/<service>.env` files |
| App config | `DISPATCH_DB_BACKEND`, `DISPATCH_PG_HOST/PORT/DB/USER`, optional `DISPATCH_PG_POOL_MAX` (default 8) | `dispatch.env` |
| Driver | `psycopg[binary,pool]>=3.2` | ~~`requirements.txt`~~ (corrected 2026-10-25: that spec is `requirements.in:28`; the hash-locked `requirements.txt` pins `psycopg==3.3.6`, `psycopg-binary==3.3.6`, `psycopg-pool==3.3.3`, lines 1015-1087) |
| Disk swap | `scripts/setup-disk-swap.sh` (root, btrfs) | 8 G NOCOW swapfile, priority 10 under zram's 100 |
| Image updates | `scripts/safe-pg-image-update.sh` | the only sanctioned Postgres image change path |
| Weekly forced update | `scripts/pg-canary-weekly.sh`, `corporatetraveldc-pg-canary-weekly.timer` (Sun 06:15Z) | 2026-12-23 (operator): every Postgres gets the canary every 7 days through `scripts/build/repin-pg-canary.sh` (APPLY=1), with the heavy-work turn, the load gate and the heavy jobs paused; record in `~/rollout-logs/pg-canary-weekly-*.log` |

### 3.5 Two instances (2026-10-16, demo/production database split)

Operator rule: the public demo is fed ONLY by a scrub from production into a
logically **and** physically separate database. So there are two servers,
never two databases on one:

| | production `corporatetraveldc-pgsql` | demo `corporatetraveldc-pgsql-demo` |
|---|---|---|
| Database / roles | `corporatetraveldc` / `dispatch` (superuser) | `corporatetraveldc_demo` / `demo_owner` (owner), `demo` (app role, LOGIN, ~~no password until the operator sets one~~ password set in relay 2 by `scripts/demo-env.py set-password`: a SCRAM verifier on psql's stdin, 2026-10-19) |
| Volumes | `corporatetraveldc-pgsql-data`, `-sock` | `corporatetraveldc-pgsql-demo-data`, `-demo-sock` (mounted at `/var/run/postgresql-demo` by the demo containers, relay 2) |
| TCP (host only) | `127.0.0.1:5432` | `127.0.0.1:5433` (the scrub and `pg_migrate --instance demo`, as `demo_owner`) |
| Config | `config/postgresql.conf`, `config/pg_hba.conf` (now rejects `demo`, `demo_owner` and `corporatetraveldc_demo` by name before the catch-alls) | `config/postgresql-demo.conf` (128 MB buffers, 30 connections), `config/pg_hba-demo.conf` (`demo` socket-only, `demo_owner` socket + TCP, all else `reject`) |
| Schema | `src/common/pg_schema/` (~~75~~ 83, corrected 2026-10-25), `scripts/pg_migrate.py` | `src/common/pg_schema_demo/0001_demo_core.sql` (six tables: `snapshots`, `brief_archive`, `meta`, `demo_profiles`, `chat_messages`, `scrub_ledger`), `0002_demo_grants.sql` (2026-10-19 grants re-audit: `demo` SELECT-only on the four playback tables, SELECT/INSERT/UPDATE `demo_profiles`, SELECT/INSERT/DELETE `chat_messages`, nothing else; no sequence, `schema_migrations`, CREATE or TEMP; CONNECTION LIMIT 12; compared live by `demo-isolation-check.sh` §4), `scripts/pg_migrate.py --instance demo` (refuses any role but `demo_owner`; own `schema_migrations`) |
| Secret | `pgsql-secrets.env` (`POSTGRES_PASSWORD`), `DISPATCH_PG_PASSWORD` | `pgsql-demo-secrets.env` (`POSTGRES_PASSWORD` = `demo_owner`'s; must differ), `DEMO_PG_PASSWORD` in ~~`demo-secrets.env`~~ `demo.env` (0600; the `demo` role; moved 2026-10-19, relay 2) |
| Access layer | `db_backend.pg_conn()` / `_pg_conninfo()` (`DISPATCH_PG_*`); refuses the demo db/roles by name; refuses outright under `DISPATCH_ROLE=demo` | `db_backend.demo_pg_conn()` / `_demo_pg_conninfo()` (`DEMO_PG_*`, own pool); refuses the production db/role by name. `common.db.conn()` routes through `role_conn()` by `DISPATCH_ROLE` |
| Boot / rollout | `stack-boot-ctl.sh` ORDER `pgsql:30` | ORDER `pgsql-demo:30` right before `demo-api`; `serialized-rollout.sh` external row (same image; postgres canary rule applies to both) |
| Backup | nightly dump (LADD data local-only) | **not dumped** -- rebuildable by `scrub-demo-source.py --backfill` (`docs/BACKUP.md`) |
| Memory | 1536m / swap 3072m | 512m / swap 1024m |

The bridge: `scripts/scrub-demo-source.py` (host-side, `corporatetraveldc-demo-source-refresh.service`)
reads production as `dispatch` and writes the demo instance as `demo_owner` --
the one process holding both credentials, by design (2026-10-19: its production
reads run in `SET TRANSACTION READ ONLY` transactions; the timer is enabled in
relay 3, daily 03:17 UTC, paced). Three table names
coincide across the instances (`demo_profiles`, `chat_messages`,
`brief_archive`) so that `src/demo/profiles.py`, `src/runner/main.py` and
`src/demo/demo_api.py` run unchanged on the demo instance; nothing else of the
production schema exists there (`tests/scripts/test_pg_schema_demo.py`).
Relay plan and hand steps: `docs/DEMO_DATA_ISOLATION_PLAN_2026-08-13.md`.

### 3.1 Unix socket, not TCP

podman 5.8's pasta maps `host.containers.internal` to the host's
default-route address, never loopback, so a loopback-bound Postgres is not
reachable that way. App containers mount the socket volume and set
`DISPATCH_PG_HOST=/var/run/postgresql`. Benefits: no network exposure,
independent of the wld0/enu1 failover, no pasta hop. Directory ~~3777~~
(corrected 2026-10-25: `drwxrwsr-t`, 3775, as the image ships it;
`podman exec corporatetraveldc-pgsql ls -ld /var/run/postgresql` 21:48Z), socket
0777; authentication is still scram-sha-256. Bare-host tools use TCP
`127.0.0.1:5432`; if `DISPATCH_PG_HOST` is a path that does not exist, the
layer falls back to TCP. The `host` hba rule is `all` because pasta rewrites
loopback sources; reachability is enforced by the loopback bind.

### 3.2 Configuration (`config/postgresql.conf`)

- `max_connections = 100` (raised from 60 on 2026-09-20 with the pool max
  4 → 8 after web hit `PoolTimeout`; worst case 100 × `work_mem` ≈ 1.64 G,
  over the 1.5 G cap but inside the 3 G swap ceiling).
  `superuser_reserved_connections = 3`.
- `shared_buffers = 384MB`, `effective_cache_size = 1GB`, `work_mem = 8MB`,
  `maintenance_work_mem = 128MB`, `autovacuum_work_mem = 64MB`.
- `synchronous_commit = off` (fsync stays on; a crash loses at most the
  last ~200 ms of upserts).
- Autovacuum: naptime 15 s, threshold 200, scale 0.05, cost delay 2 ms,
  cost limit 400. Hot tables use `fillfactor=70`.
- `wal_compression = zstd`, `max_wal_size = 1GB`, `checkpoint_timeout = 15min`.
- `random_page_cost = 1.1`, `effective_io_concurrency = 200`, `jit = off`,
  `max_parallel_workers = 2`.
- Guards: `statement_timeout = 60s`, `lock_timeout = 10s`,
  `idle_in_transaction_session_timeout = 60s`.
- Observability: `pg_stat_statements` preloaded, `track_io_timing = on`,
  `log_min_duration_statement = 500ms`. ~~(2026-10-18: `CREATE EXTENSION` was
  never run, so the view does not exist; the L1 relay creates it, §3.6.)~~ (superseded 2026-10-25:
  `pg_stat_statements` is in `pg_extension` and the view exists; SELECT 21:22Z.)

Config edits need `systemctl --user restart corporatetraveldc-pgsql` (the
files are bind-mounted individually; an editor that replaces the inode
leaves the container on the old file).

### 3.3 Password rotation

Change both `pgsql-secrets.env` and `DISPATCH_PG_PASSWORD` in
`dispatch-secrets.env`, regenerate the scoped env files, then
`ALTER ROLE dispatch PASSWORD …` (`POSTGRES_PASSWORD` is read only at
initdb). Never quote either value.

### 3.4 Backups and signed data manifests (added 2026-10-15)

- **Backups:** the nightly `ctdi-backup.sh` takes `pg_dump -Fc` inside the
  container (LADD table data excluded; it stays on the box) into an encrypted Borg
  archive synced to Proton Drive. The weekly restore test runs `pg_restore --list`
  on the dumps and nothing more. Details: `docs/BACKUP.md`.
- **Signed DB manifests:** `scripts/sign-db-manifest.sh` runs
  `scripts/snapshot-db-manifest.py` to write a point-in-time content-hash manifest
  of chosen tables and GPG-signs it (operator key, or the agent key under a grant or
  approval). It is the data counterpart of `scripts/sign-manifest.sh`. The tracked
  manifests are the 2026-09-19 checkpoints in `manifests/`
  (`DB_MANIFEST_checkpoint1_reference.json` and `..._second_brain.json`, each with an
  `.asc`). No timer runs it; it is manual.

### 3.7 Platform SQLite retired (added 2026-10-20)

Operator decision 2026-10-19: the only things on the box allowed to touch SQLite
are Pi-hole, vnstat and ACARS Hub. (2026-10-25: live, Open WebUI
(`/var/lib/openwebui/webui.db`) and fail2ban (`/var/lib/fail2ban/fail2ban.sqlite3`) also
keep SQLite stores, outside that list; `ls` 2026-10-26 02:25Z. NEEDS-OPERATOR-DECISION:
extend the list or move them.) The 2026-10-19 relay (d5fde567) destroyed
every platform SQLite file. The 2026-10-20 batch removed the fallbacks that
could have re-created one:

- `common.config.db_path()` has no default. `DISPATCH_DB` is gone from
  `config/dispatch.env` and `config/dispatch.env.example`; the live
  `/etc/corporatetraveldc/dispatch.env` still carries the line until the
  operator removes it. It is harmless there: nothing opens the path unless the
  test flag is set.
- `common.db_backend.backend()` defaults to `postgres`. `sqlite` runs only under
  `CTDC_ALLOW_SQLITE_FOR_TESTS=1` (set by `tests/conftest.py` alone); any other
  value raises `SqliteRetired`. `common.db._open_connection()` and the semantic
  compiler's explicit `db_path` refuse the same way, before any file is created.
  `scripts/board-signer-ctl.sh` and `scripts/lib/gov-exec.sh` apply the same rule.
- Deleted: `db_backend.ref_conn()`, along with its helpers and its tests.
- Removed: `scripts/snapshot-db-manifest.py --sqlite-db/--sqlite-only` (Postgres
  only now; the manifest keeps the old keys as null/false).
- `poller/fetchers/opensky_registry.py`'s bulk-upsert retry caught
  `sqlite3.OperationalError` "locked", which never matches on Postgres. It now
  retries on Postgres lock conflicts (deadlock, lock_timeout, serialization).
- Demo: the playback API, the profile store and `scripts/demo-env.py` are
  Postgres-only. The sovereign mounts are gone, and both demo quadlets set
  `DISPATCH_DB_BACKEND=postgres` as a signed `Environment=` line.
- Retired to `scripts/retired-20261020/`: `migrate-sqlite-to-pg.py`,
  `migrate-second-brain-to-pg.py`, `migrate-demo-to-pg.py` and
  `demo-sqlite-retire-check.py`.
- Guard: `tests/common/test_no_platform_sqlite.py` ~~checks five things~~ (corrected
  2026-10-25: has 15 test functions; besides the five checks below they pin the
  backend default and refusals, `db_path()` having no default, `ref_conn` staying deleted
  and the env files carrying no SQLite path; `grep -c 'def test_'`). ~~Only the
  ACARS Hub reader (`common/acars.py`, read-only) and the three test-flag files
  import `sqlite3`. Every other `sqlite3.connect` sits behind the flag.~~ (corrected
  2026-10-26: under `src/` that holds -- the allow-list is `common/acars.py` plus
  `common/db.py`, `common/db_swim.py`, `second_brain/semantic/compile.py`
  (`tests/common/test_no_platform_sqlite.py:38-43`). The guard scans `src/` only, and
  `scripts/sdk-attribution.py:65` also imports `sqlite3` and opens Pi-hole's own
  FTL database read-only at lines 150 and 171 with no flag; the
  `scripts/retired-20261020/` migrators import it too. `grep -rln 'import sqlite3' src scripts` at 5f7fca01.) Nothing
  outside `tests/` sets the flag. No quadlet mounts a `*-demo-source` or
  `*-demo-state` dir. No tracked unit or env file pins `sqlite`.

**Remaining code half, for a post-freeze batch** (the operator's freeze from
2026-10-19 allows only bug fixes and decided items; this is cleanup, so it waits).
This code is test-only now, and production cannot reach it:

- `src/common/db.py`: the SQLite `SCHEMA`, `init_db()` and the ~~47~~ (corrected 2026-10-25: 49, `grep -c 'def init_db_v'`)
  `init_db`/`init_db_vNN` twin migrators (v47-v50 were added in the 2026-10-18
  batches). Also the sqlite branches in `_ensure_pull_path_status`,
  `_ensure_board`, `_ensure_board_auth`, the watchlist cache key, `init_db_v21`
  and `surface_event_log`, plus the thread-local SQLite connection.
- `src/common/db_swim.py`: `init_db_swim_*` (6) and the two
  `except sqlite3.OperationalError` handlers. The one in the live reader
  (`acars corroboration`) never catches on Postgres.
- The `!= "postgres"` bootstrap branches in `src/ingest/main.py`,
  `src/poller/main.py`, `src/pusher/main.py` and `src/web/main.py`.
- `src/second_brain/semantic/compile.py`'s explicit-`db_path` test double.
- The SQLite test fixtures (`tests/conftest.py`'s backend pin and per-test file,
  and every test that builds an in-memory or tmp SQLite twin). They move to the
  `postgres_scratch` database or to fakes. After that, the flag, the sqlite
  branch of `backend()` and `common/db.py`'s `sqlite3` import can go, and
  `ALLOWED_SQLITE_IMPORTS` in the guard test shrinks to the ACARS Hub reader.

### 3.6 Index work outside migrations (added 2026-10-18)

`scripts/pg_migrate.py` applies each file in one transaction, and `CREATE INDEX
CONCURRENTLY` / `REINDEX ... CONCURRENTLY` refuse to run in one; a plain `CREATE
INDEX` blocks every writer for the whole build. So the read-path indexes and the
bloat rebuild live in `scripts/pg-maintenance.sh` (one `psql -c` per statement,
`statement_timeout=0`, `lock_timeout=300s`, idempotent: a valid index is skipped,
an invalid one is dropped `CONCURRENTLY` and rebuilt):

- `create-indexes-concurrently [NAME...]`: `idx_nas_programs_active` (`nas_programs
  (type, facility) WHERE active = 1`), `idx_flight_ooooi_times_callsign_updated`
  (`(callsign, updated_at)`), `idx_flight_events_registration_upper`
  (`(upper(registration), updated_at) INCLUDE (airline, flight_num) WHERE
  registration IS NOT NULL`), `idx_flight_events_flight_num_origin` (`(flight_num,
  origin)`).
- `reindex-flight-events-updated-at`: `REINDEX INDEX CONCURRENTLY
  idx_flight_events_updated_at` (2,151 MB for ~966k rows on 2026-10-18; skipped
  under 512 MB; the key changes on every upsert, so re-check monthly with `status`).
- `status`: read-only state and size of each.

Relays call the two write subcommands on the line after `scripts/relay-wait-load.sh`
(relay-lint treats them as heavy steps; 2026-10-20, next relay: so are
`transcript_leak_scan.py scan|redact`, `sign-manifest.sh`, `verify-manifest.sh`,
`scrub-public-tree.py`, `render-glossary.py`, `render-onboarding.sh` and
`demo-sqlite-retire-check.py`, each after a `relay-wait-load.sh` line). A fresh or restored instance gets these
indexes only from this script, after `pg_migrate`. `CREATE EXTENSION IF NOT EXISTS
pg_stat_statements` (operator D5, 2026-10-18) is a separate psql step in the same
relay; until it runs, the preloaded library has no view. EXPLAIN before/after for
each index: this batch's commit notes (lean-out L1).

### 3.7 Third instance: office skeletons (added 2026-10-20; template, disabled until after the feature freeze)

The CFO, Executive Assistant and Chief of Staff profiles get Firefly III, Paperless-ngx and (optionally) Vikunja
(`docs/deployment-profiles/office-skeletons/README.md`). Their databases go on a **third server**,
`corporatetraveldc-pgsql-office`, never on production. The reasons are the same as the demo split: production is
the SWIM write path and must not share buffers, autovacuum or `max_connections` with PHP and Django apps, and pack
gate 7 requires financial records to be isolated. The Nextcloud apps keep using `nextcloud-db`.

| | office `corporatetraveldc-pgsql-office` |
|---|---|
| Quadlet | `.config/containers/systemd/office-skeletons/corporatetraveldc-pgsql-office.container`: no `[Install]` section, not in `stack-boot-ctl.sh` ORDER or the rollout, no `AutoUpdate` (same image line as production) |
| Database / roles | `office` / `office_owner` (bootstrap owner); `firefly`, `paperless`, `vikunja`, each owning one database of the same name (`src/common/pg_schema_office/0001_office_roles.sql`, applied on stdin by `scripts/office-skeleton-ctl.py init-db`; no tables of ours, the apps migrate their own) |
| Network | `office-db.network`, `Internal=true`; no PublishPort, no host TCP; the apps connect by container name |
| Config | `config/postgresql-office.conf` (64 MB buffers, 40 connections, synchronous commit on), `config/pg_hba-office.conf` (each app role into its own database only; `dispatch`, `demo`, `demo_owner` rejected by name; catch-all reject); production `config/pg_hba.conf` rejects the office roles and databases by name before its catch-alls ~~(takes effect at the production instance's next config reload)~~ (superseded 2026-10-25: in effect -- `pg_conf_load_time()` 2026-10-25 01:01:37Z is after the file's last change, 6a062254 2026-10-20) |
| Secrets | `pgsql-office-secrets.env` (`POSTGRES_PASSWORD` = `office_owner`'s), and each app's own `<svc>-secrets.env`; role passwords applied as SCRAM verifiers on stdin (`office-skeleton-ctl.py set-passwords`) |
| Backup | not dumped yet; must be added to the Borg dump list, with a restore test, on activation (`docs/BACKUP.md`) |
| Memory | 384m / swap 768m |

## 4. Access layer (`src/common/db_backend.py`)

- `DISPATCH_DB_BACKEND=postgres` → one `psycopg_pool.ConnectionPool` per
  process (`max_size` = `DISPATCH_PG_POOL_MAX`, default 8), dict rows,
  `with db.conn() as c:` commits on exit.
- `?` placeholders are translated to `%s`; `%`-formatted SQL is rejected by
  an import-time guard.
- ~~`ref_conn()` / `_guard_cross_engine()` remain for SQLite-only reference
  sets (none today).~~ Deleted 2026-10-20 (no callers; §3.7).
- 2026-10-20: `backend()` defaults to `postgres` and raises `SqliteRetired` on
  `sqlite` unless `CTDC_ALLOW_SQLITE_FOR_TESTS=1`; `config.db_path()` has no
  default (`DISPATCH_DB` is removed from `config/dispatch.env` and its example).
- On Postgres the ingest containers skip the SQLite `init_db_v*` bootstrap
  chain entirely (it crash-looped every ingest container after the cutover).
- Timestamp conventions kept: REAL epoch (now `DOUBLE PRECISION`) on legacy
  tables, TEXT ISO-8601 on SWIM tables; newer tables use `TIMESTAMPTZ`.

Two silent-narrowing bugs the copy found (2026-09-18): SQLite `REAL` is an
8-byte double but PG `REAL` is `float4`, which rounded epoch timestamps —
fixed by `0050_widen_real_to_double_precision.sql`;
`feed_data_usage.bytes_in` exceeded 32-bit — `BIGINT` in
`0051_widen_feed_data_usage_bytes_in.sql`.

## 5. Cutover record (2026-09-18) and rollback

Copy tool: `scripts/migrate-sqlite-to-pg.py` (retired 2026-10-20 to <!-- not-a-claim -->
`scripts/retired-20261020/`; per-table, batched `COPY`,
row-count and spot-hash verification, idempotent). Lessons kept for any
future move: stop **every** unit that touches the database (web too, plus
every timer-driven skill — 20+ units), mask timers for the window, and gate
the delta copy on an empty `lsof` of the file, not on the unit list.
~~Rollback = set `DISPATCH_DB_BACKEND=sqlite` and restart; PG writes made in
between are re-derived from the feeds.~~ (2026-10-20: no SQLite rollback exists.
The files are destroyed and the backend refuses `sqlite` outside the test suite.
Recovery is from the nightly Postgres dump, `docs/BACKUP.md`.)

`scripts/pg-catchup-monitor.py --interval 15 --duration-min 30` watches
`pg_stat_activity` / `pg_locks` (connections against `max_connections`,
blocked locks) and doubles as the SWIM backlog catch-up stress test.
The SWIM backlog floor `SWIM_BACKLOG_STALE_SECONDS` now defaults to 28800 s
(8 h) in code; the live `dispatch.env` carries no override.

## 6. Retention and partitioning — not implemented

The planned weekly range partitions with partition-drop retention do
**not** exist: no migration creates a partitioned table (live
`pg_partitioned_table` count 0 on 2026-10-15). Retention today is
row deletion by poller skills:

- `flight_events_cleanup.py`: `RETENTION_DAYS = 30` — rows older than 30
  days (except watchlist-protected flights) are exported to gzipped JSONL
  in the Nextcloud vault (`corporatetraveldc/archives/flight_events/`) and
  then deleted.
- `retention_prune.py` (daily, `SKILL_SCHEDULE`): `train_events` (30 days),
  `board_messages` (180 days), `webhook_events`, `flight_ooooi_times`,
  `stdds_safety_status_history`, `local_airspace_alerts`,
  `international_aviation_feed`, expired session grants and board auth.
  `nas_programs` is deliberately never pruned.
- Full table (added 2026-10-15; defaults from `src/common/db.py`, `src/poller/main.py`):

  | Table | Window | How |
  |---|---|---|
  | `flight_events` | 30 days | `flight-cleanup` (daily): archive to the vault, then delete; watchlist-protected flights kept |
  | `surface_movement_events` | 30 days (`SURFACE_ARCHIVE_RETENTION_DAYS`) | `surface-cleanup`: archive to the vault (`archives/surface_movement_events`), then delete |
  | `train_events`, `international_aviation_feed` | 30 days | `retention-prune` (daily) |
  | `osint_items` | 30 days | `osint-monitor` skill (every 900 s), `db.osint_prune_items` |
  | `webhook_events`, `flight_ooooi_times`, `local_airspace_alerts` | 90 days | `retention-prune` |
  | `surface_event_log` | 120 days | `retention-prune` (since 2026-10-14) |
  | `gate_baggage_*`, `aeroapi_gate_calls` | 120 days | `retention-prune` (`db.prune_gate_baggage`, since 2026-10-18; row added 2026-10-25, `src/poller/skills/retention_prune.py:28`) |
  | `board_messages`, `stdds_safety_status_history` | 180 days | `retention-prune` |
  | session grants, board enrol nonces and tokens | 30 days after expiry (session grants); 7 days after expiry (board enrol nonces and tokens) | `retention-prune` |
  | `audit_log` | never deleted in place | `audit-log-archive` (daily, maintenance window): rows past `AUDIT_ARCHIVE_RETENTION_DAYS` (90) are exported to the Nextcloud vault (which runs on this same box) with a GPG-signed checkpoint and replaced by a signed stub; the old 90-day prune is a refusing stub |
  | `convective_sigmet_archive` | never pruned, append-only by design | written every 10 min by `corporatetraveldc-convective-sigmet-archiver` (7,518 rows on 2026-10-15; 8,661 on 2026-10-25) |
  | `nas_programs` | never pruned | deliberate |

~~Both 30-day windows are below the 90-day floor the 2026-09-05 decision set.~~
(corrected 2026-10-15: five windows are below the 90-day floor the 2026-09-05
decision set: `flight_events`, `surface_movement_events`, `train_events`,
`international_aviation_feed` and `osint_items`, all 30 days.)

## 7. Next choke point

CPU and thermal headroom on the Pi, not the database: every new parser adds
load that the ~~thermal~~ load guard sheds first (since 2026-10-13
`thermal-ingest-guard.py` sheds only at load1 ≥ 40; temperature no longer sheds).
Disk is the other limit now: the root volume is ~~83%~~ used (2026-10-15) (superseded 2026-10-25: 80%, 47G free), shared by the
Postgres volume and the local Borg repository.

---

---

## Superseded (kept for the record)

Text removed or replaced by the 2026-10-06 verification pass against the live system, kept in its original wording for the chronological record. It is **not** current. The evidence for each correction is in `docs/docs-refresh-2026-10-06/CHANGES-data.md`.


### (top of document)

**~~PostgreSQL migration — the dispatch write path~~** *(former heading)*


### PostgreSQL migration — the dispatch write path

~~**Status (updated 2026-09-20):** cut over. `DISPATCH_DB_BACKEND=postgres` is live in `config/dispatch.env`. The 65-table write path, the 11 reference tables (§2), the second-brain vault index (`pg_schema/0055`), and the two remaining live SQLite-backed app stores — `dispatch-chat.db` (`pg_schema/0056`) and `demo.db`/`demo_access.db` (`pg_schema/0057`) — are all on Postgres. `REFERENCE_TABLES` in `src/common/db_backend.py` is now an empty frozenset, kept only as live machinery for a genuinely future SQLite-only reference set, not because anything currently uses it. `DISPATCH_DB_BACKEND=sqlite` remains a supported code path (dev/rollback), but nothing in production runs it. One deliberate, separate exception: `src/demo/demo_api.py`'s sovereign scrubbed public-playback file (`demo-source.db`, populated by `scripts/scrub-demo-source.py`) stays SQLite — it is a distinct, physically-isolated derivative of `demo.db`, not the live archive itself, and its own migration is an explicit follow-up left for a separate operator decision. Phases 1–4 below are the plan as executed; §§3–6 are kept as the historical record of how each phase actually happened.~~

~~**Decision (operator, 2026-09-05):** everything that is *written at runtime* moves to PostgreSQL. SQLite keeps only bulk-loaded, read-mostly reference sets. New parity feeds (trains, drones, maritime) are Postgres-native from day one. Retention floor is **90 days** for every time-series table.~~

**~~1. Why~~** *(former heading)*


### PostgreSQL migration — the dispatch write path › 1. Why

~~Measured 2026-09-05 on the production box (Pi 5, 15 GB, btrfs on NVMe):~~

- ~~**~728 `database is locked` failures per day** (~30/hr), 672 of them the six SWIM ingest containers (tbfm 164, itws 136, tfms 121, stdds 113, fdps 102, notam 36) fighting each other for SQLite's single writer lock — each after a full 10 s busy-wait, each a dropped or delayed message.~~
- ~~The load is **hot-row updates, not volume**: ~50k new rows/day total, but 2,369 distinct `flight_events` rows updated per 15 min, and ~300 `tbfm_sequences` rows carrying ~8,200 upserts/hr — one transaction each.~~
- ~~The working set is small (tbfm 298 live of 41.7k; flight_events ~2.4k active of 938k). The 23 GB file is history. WAL was 840 MB and not checkpointing because long-lived readers pinned it.~~
- ~~14 containers share the one file. Trains/drones/maritime each add writers.~~

~~Postgres's MVCC removes the failure class structurally: writers don't block writers on different rows, readers never block anyone, and the number of concurrent writers stops mattering. That win does not depend on RAM — buffer size only affects cache hit rate, and the hot set is tiny.~~

~~Batching writes was rejected: it trades write latency for read freshness, and the platform's value is pickup fidelity.~~

**~~2. What moves, what stays~~** *(former heading)*


### PostgreSQL migration — the dispatch write path › 2. What moves, what stays

~~**Moves to Postgres (76 of 76 tables):** every table any service writes at runtime — all ingest tables (`flight_events`, `tbfm_sequences`, the STDDS/ TFMS/FDPS/ITWS/TDLS/D-ATIS sets, `acars_messages`, `local_aircraft`, …), poller/web/pusher state (`feed_state`, `watchlist_*`, `hot_alerts`, `nas_programs`, `notams`, `nws_*`, `metar_*`, `cps_scores`, `tfrs`, `runsheet`, `board_*`, `audit_log`, `auth_tokens`, `session_grants`, …), trains (`amtrak_status`, `train_events`, `ustrains_departures`), maritime (`vessel_events`), and — 2026-09-19, see below — the 11 tables this section originally called out as staying on SQLite forever.~~

~~**2026-09-19 update: the 11 reference tables moved too.** This section used to read "Stays on SQLite (11): bulk-loaded reference sets... they never contend and moving them buys nothing" — true when written (2026-09-05/06), and reversed under this same section's own stated exception below, not overridden: geometric reasoning's Phase 0 (`docs/GEOMETRIC_REASONING_DESIGN_2026-09-17.md`) JOINs `cifp_fixes`/ `cifp_procedure_legs` against `flight_events` for fix-proximity, and `faa_aircraft_registry`/`opensky_aircraft_registry` for airframe correlation — the JOIN-exception rule firing, not a policy override. `cifp_fixes`, `cifp_holds`, `cifp_procedure_legs`, `cifp_meta`, `faa_aircraft_registry`, `faa_aircraft_reference`, `faa_registry_meta`, `faa_ladd_aircraft`, `opensky_aircraft_registry`, `opensky_registry_meta`, `codeshare_map` are now in `PG_TABLES` (schema: `pg_schema/0052-0054`; migrated via `scripts/migrate-sqlite-to-pg.py --tables <11>`, ~1.1M rows, ~53s, row-count + spot-hash verified). `REFERENCE_TABLES` is now an empty frozenset, not removed — the `ref_conn()`/`_guard_cross_engine()` mechanism stays live for genuinely future SQLite-only reference sets.~~

~~**The one rule that keeps this scaling:** a reference table that a write-path query needs to *JOIN* gets copied into Postgres too. New modes follow the same split: positions/events/alerts → PG; GTFS static, UAS registry, MMSI registry → SQLite reference (or PG if hot-joined) — these three remain the named future reference-table candidates as of 2026-09-19.~~

~~**Also moved 2026-09-19, same reasoning, separate concern:** the second-brain vault index (`/var/lib/corporatetraveldc/second_brain_index.db`, previously a standalone SQLite file, never part of this table inventory) moved to the same corporatetraveldc-pgsql instance — `pg_schema/0055_second_brain_index.sql`, 15 tables incl. a `vault_notes_fulltext` table replacing SQLite's FTS5 (`vault_notes_fts`) with a generated `tsvector` column + GIN index. Same JOIN/concurrency trigger: geometric reasoning's Phase 0 backfill is a sustained writer against `semantic_note_derivations` while second-brain poller skills read/ write the same tables concurrently on their own timers — SQLite WAL only allows one writer at a time, which would have stalled those skills during the backfill. Not part of `PG_TABLES` (a distinct logical grouping, same instance) — see `tests/scripts/test_pg_migrate.py`'s `_SECOND_BRAIN_TABLES` for the explicit list.~~

~~**Also moved 2026-09-20, closing out the operator's "everything live should be on Postgres" directive:** the last two live, non-reference SQLite stores outside the write path and the vault index — `dispatch-chat.db` (single `chat_messages` table, `runner/main.py`'s Dispatch Drawer chat history, 0 rows at cutover) and `demo.db` (`snapshots`, the demo-archiver recorder's raw archive, 67,323 rows) plus `demo_access.db` (`profiles`, the public-demo password-gate store, 7 rows). Schema: `pg_schema/0056_dispatch_chat.sql` and `pg_schema/0057_demo.sql` (tables `chat_messages`, `demo_snapshots`, `demo_profiles` — the latter two prefixed `demo_*` rather than reusing the SQLite files' bare table names, since this instance is one shared namespace, unlike each SQLite file being its own isolated database). `chat_messages` was folded into `common/db.py`'s own `SCHEMA` and goes through the same `db.conn()` write path as everything else; `demo_snapshots`/`demo_profiles` go through dedicated accessors (`src/demo/db.py`, `src/demo/profiles.py`) on `db_backend.pg_conn()` directly. **Deliberately not moved, and not part of this directive's scope:** `src/demo/demo_api.py`'s sovereign scrubbed public-playback file (`demo-source.db`) — a physically separate, curated derivative of `demo.db` produced by `scripts/scrub-demo-source.py`, not the live archive itself. It stays SQLite pending a separate operator decision on that pipeline.~~

**~~3. Phase 0 — infrastructure (LIVE)~~** *(former heading)*


### PostgreSQL migration — the dispatch write path › 3. Phase 0 — infrastructure (LIVE)

| ~~Piece~~ | ~~Where~~ | ~~Notes~~ |
|---|---|---|
| ~~Server~~ | ~~`corporatetraveldc-pgsql` quadlet, `.config/containers/systemd/corporatetraveldc-pgsql.container`~~ | ~~postgres:16-alpine, `production.slice`, `Memory=1536m` + `--memory-swap=3072m`, `MemoryLow=512M`, `CPUQuota=200%`~~ |
| ~~Tuned config~~ | ~~`config/postgresql.conf` (bind-mounted `:ro`)~~ | ~~tracked + signed like code; see §3.2~~ |
| ~~Auth rules~~ | ~~`config/pg_hba.conf` (bind-mounted `:ro`)~~ | ~~scram-sha-256 on both paths; the image's initdb `trust` rules are never in force~~ |
| ~~Data~~ | ~~named volume `corporatetraveldc-pgsql-data`~~ | ~~`PGDATA=/var/lib/postgresql/data/pgdata`~~ |
| ~~Socket~~ | ~~named volume `corporatetraveldc-pgsql-sock` → `/var/run/postgresql`~~ | ~~**how app containers connect** — see §3.1~~ |
| ~~TCP~~ | ~~`PublishPort=127.0.0.1:5432:5432`~~ | ~~bare-host tools only; registered in `/etc/corporatetraveldc/PORTS.md`~~ |
| ~~Server secret~~ | ~~`/etc/corporatetraveldc/pgsql-secrets.env` (0600)~~ | ~~`POSTGRES_PASSWORD` only — dedicated file so this container never sees SWIM/NWWS/API secrets; template `pgsql-secrets.env.template`~~ |
| ~~App secret~~ | ~~`DISPATCH_PG_PASSWORD` in `/etc/corporatetraveldc/dispatch-secrets.env`~~ | ~~must equal the server value~~ |
| ~~App config~~ | ~~`DISPATCH_DB_BACKEND`, `DISPATCH_PG_HOST/PORT/DB/USER` in `config/dispatch.env` (+ live copy)~~ | ~~`postgres` since the 2026-09-20 cutover; `sqlite` remains the rollback switch~~ |
| ~~Driver~~ | ~~`psycopg[binary,pool]>=3.2` in `requirements.txt`~~ | ~~every image gets it on next rebuild; only `DISPATCH_DB_BACKEND` decides whether it is used~~ |
| ~~Overflow swap~~ | ~~`scripts/setup-disk-swap.sh` (root, btrfs-specific)~~ | ~~8 G NOCOW swapfile at `/var/swap/`, priority 10 under zram's 100 — see §3.3~~ |

**~~3.1 Connection path — unix socket, not TCP~~** *(former heading)*


### PostgreSQL migration — the dispatch write path › 3. Phase 0 — infrastructure (LIVE) › 3.1 Connection path — unix socket, not TCP

~~The obvious design (bind `127.0.0.1:5432`, reach it from containers as `host.containers.internal:5432` like ntfy) **does not work on this box** and was measured not to on 2026-09-06: podman 5.8 starts pasta with `--map-guest-addr 169.254.1.2`, so `host.containers.internal` maps to the host's *default-route interface address* (10.0.0.x on wld0), never to loopback. ntfy only works because it binds `0.0.0.0`. The alternatives were all worse: a LAN/tailnet publish exposes the DB and breaks on the wld0 ↔ enu1 failover the watchdog exists for.~~

~~So app containers use the **unix socket** in the shared `corporatetraveldc-pgsql-sock` volume, mounted at `/var/run/postgresql` in the server and in every app container. `DISPATCH_PG_HOST=/var/run/postgresql` — psycopg treats a path as a socket directory. Benefits beyond working at all: zero network exposure, independent of interface/failover, and no pasta per-packet userspace hop (real CPU on a Pi at 8k upserts/hr). The image ships the directory 3777 and the socket 0777, so any container user can reach it; authentication is still scram.~~

~~Bare-host tools (psql, migration scripts) use TCP `127.0.0.1:5432`. Two pasta artifacts to know: (a) a host-loopback connection arrives inside the container with source rewritten to the host's interface address, so the hba `host` rule must be `all` — reachability is enforced by the loopback bind, auth by scram; (b) LAN and tailnet addresses were verified unreachable.~~

~~**Each app quadlet needs one line** when it is switched over: `Volume=corporatetraveldc-pgsql-sock:/var/run/postgresql`.~~

**~~3.2 Sizing rationale (`config/postgresql.conf`)~~** *(former heading)*


### PostgreSQL migration — the dispatch write path › 3. Phase 0 — infrastructure (LIVE) › 3.2 Sizing rationale (`config/postgresql.conf`)

- ~~`max_connections=60`: 14 containers × ≤4 pooled connections = 56. Ingest containers are single-threaded and get a pool of 2, which leaves room for ~10 more containers as parity modes land. Past that: pgbouncer or raise it (each idle backend is ~5–10 MB inside the 1.5 G cap).~~
- ~~`shared_buffers=384MB` (25% of cap), `effective_cache_size=1GB`, `work_mem=8MB`, `maintenance_work_mem=128MB`.~~
- ~~`synchronous_commit=off`: telemetry, not ledgers — a crash loses at most the last ~200 ms of upserts that will be re-upserted by the next message. `fsync` stays on; there is no corruption risk, only that window.~~
- ~~Autovacuum tuned for hot-row churn: naptime 15 s, threshold 200, scale 0.05, cost_delay 2 ms, cost_limit 400. **Autovacuum never deletes user rows** — it reclaims dead tuple versions left by UPDATEs. Retention is our own job (§6). Hot tables also get `fillfactor=70` in their DDL so updates stay on-page (HOT updates).~~
- ~~`wal_compression=zstd`, `max_wal_size=1GB`, `checkpoint_timeout=15min`.~~
- ~~`random_page_cost=1.1`, `effective_io_concurrency=200` (NVMe).~~
- ~~`jit=off` (no benefit for OLTP on aarch64), `max_parallel_workers=2`.~~
- ~~Guard rails: `statement_timeout=60s`, `lock_timeout=10s`, `idle_in_transaction_session_timeout=60s`.~~
- ~~Observability: `pg_stat_statements` preloaded, `track_io_timing`, `log_min_duration_statement=500ms`, `log_lock_waits`, `log_checkpoints`.~~

~~**Config edits need `systemctl --user restart corporatetraveldc-pgsql`, not `pg_reload_conf()`.** The files are bind-mounted individually; an editor that replaces the file (new inode) leaves the container holding the old one.~~

**~~3.3 Memory~~** *(former heading)*


### PostgreSQL migration — the dispatch write path › 3. Phase 0 — infrastructure (LIVE) › 3.3 Memory

~~production.slice was 10.5 G of its 13.8 G cap with the two resident llama tiers holding 7.2 G. Postgres's cap is 1.5 G RAM + 1.5 G swap. The only swap was 8 G zram — compressed RAM, which cannot make room for anything, only buy ~2–3× on what is already there. `scripts/setup-disk-swap.sh` adds an 8 G NVMe swapfile at priority 10 (zram is 100): zram still absorbs first, the file only takes what zram cannot. A swapped-out Postgres is slow, not broken; the llama tiers keep their `MemoryLow` floors. btrfs requires the file be NOCOW/preallocated in its own subvolume — the script uses `btrfs filesystem mkswapfile` and refuses on any other filesystem.~~

~~Idle footprint measured: 36 MB RSS.~~

**~~3.4 Verification done 2026-09-06~~** *(former heading)*


### PostgreSQL migration — the dispatch write path › 3. Phase 0 — infrastructure (LIVE) › 3.4 Verification done 2026-09-06

- ~~`pg_isready` healthy; config values confirmed from `pg_settings`.~~
- ~~Socket from a container mounting the volume: wrong password → `password authentication failed`; `DISPATCH_PG_PASSWORD` → connected, `inet_client_addr() IS NULL`.~~
- ~~TCP loopback from the host: same two outcomes.~~
- ~~`pg_isready` against the wld0 and tailscale addresses: no response.~~
- ~~`scripts/check-env-quoting.sh`: OK.~~

**~~3.5 Rotating the password~~** *(former heading)*


### PostgreSQL migration — the dispatch write path › 3. Phase 0 — infrastructure (LIVE) › 3.5 Rotating the password

~~Change both files (`/etc/corporatetraveldc/pgsql-secrets.env` and `/etc/corporatetraveldc/dispatch-secrets.env`), then `ALTER ROLE dispatch PASSWORD '…'` — `POSTGRES_PASSWORD` is only read by initdb on first start. Never quote either value.~~

**~~4. Phase 1 — access layer (next)~~** *(former heading)*


### PostgreSQL migration — the dispatch write path › 4. Phase 1 — access layer (next)

~~`src/common/db_backend.py` (name provisional) behind the existing `conn()`:~~

- ~~`DISPATCH_DB_BACKEND=sqlite` → today's thread-local `sqlite3` connection, byte-for-byte unchanged behaviour. Tests keep running on this backend.~~
- ~~`DISPATCH_DB_BACKEND=postgres` → `psycopg_pool.ConnectionPool` per process (ingest 2, others ≤4), `row_factory=dict_row`, `autocommit` off with the same `with conn() as c:` commit-on-exit contract.~~
- ~~Placeholder translation `?` → `%s` in the shim (563 sites), so accessor bodies do not change in this phase. Sites already using `%` formatting must be escaped — the shim asserts on ambiguous statements at import.~~
- ~~`sqlite3.Row` → dict rows: `dict(row)` and `row["col"]` both keep working; positional `row[0]` access is audited (rare).~~
- ~~Bare-host processes: if `DISPATCH_PG_HOST` is a path that does not exist, connect to `127.0.0.1:DISPATCH_PG_PORT` instead.~~
- ~~`ref_conn()` — a separate, SQLite-only handle for `REFERENCE_TABLES` (2026-09-19: empty now that the original 11 moved to PG under §2's JOIN exception; the mechanism stays live for future SQLite-only reference sets). Any statement that names both a PG table and a reference table raises.~~
- ~~Consolidated PG schema (`src/common/pg_schema/…`, numbered migrations applied through a `schema_migrations` table) replacing the 19 `executescript` blocks and the duplicate-column swallowing. SQLite-isms rewritten there: `AUTOINCREMENT` → `GENERATED BY DEFAULT AS IDENTITY`, `INSERT OR IGNORE` → `ON CONFLICT DO NOTHING` (6, load-bearing dedupe), `INSERT OR REPLACE` (1) verified and rewritten, `unixepoch()` (34) → `extract(epoch from now())`, `json_extract` (2) → `->>`, `strftime`/ `date(x,'unixepoch')` (3) rewritten.~~
- ~~Timestamp conventions are **kept as they are** in Phase 1 (REAL epoch on legacy tables, TEXT ISO-8601 on SWIM tables) so accessor logic and the `feed_db_integrity_check` epoch/iso switch do not change. PG rejects text in numeric columns, so live data is audited before the copy. New parity tables use `TIMESTAMPTZ`.~~
- ~~`src/ingest/**` needs no changes (zero direct SQL, 54 accessor functions). The 17 raw `sqlite3.connect()` read sites in 9 files are routed through the layer.~~

~~Requires: sign (`scripts/sign-manifest.sh --agent`) + rebuild of all 8 images (psycopg), no service restarts yet.~~

**~~5. Phase 2 — copy, Phase 3 — cutover~~** *(former heading)*


### PostgreSQL migration — the dispatch write path › 5. Phase 2 — copy, Phase 3 — cutover

~~`scripts/migrate-sqlite-to-pg.py`: per-table copy with a 90-day window for time-series tables and full copy for state tables; batched `COPY`; row-count and spot-hash verification; **rehearsed repeatedly while every service stays on SQLite** (the copy is idempotent — truncate and reload).~~

~~**Two schema bugs the copy found live (2026-09-18)**, both the same class — a SQLite type *name* translated to the Postgres type of the same name, which means something narrower. `0050_widen_real_to_double_precision.sql`: SQLite's single float storage class is always an 8-byte double, so every `REAL` column holds double-precision values, but PG `REAL` is `float4` — epoch timestamps like `1789714804.6621852` were silently rounded to `1789714800.0`. Caught by the spot-hash check (which compares copied values, not COPY success) failing on `feed_state` and `flight_ooooi_times`. `0051_widen_feed_data_usage_bytes_in.sql`: `feed_data_usage.bytes_in` is a cumulative byte counter already past the 32-bit signed max (observed 16,445,361,964), so it becomes `BIGINT`; `records_in`/`records_accepted` were checked against live data and left `INTEGER`. Both are silent-narrowing, not rejection — the worse failure mode.~~

~~Cutover window (target < 15 min of ingest gap):~~

1. ~~**stop everything that touches the SQLite DB** — not just ingest/poller/ pusher. `web` must be stopped too (2026-09-18: it was found actively contending with the copy; it is *not* safe to leave up "read-only"), plus `amtrak-tracker` and every systemd timer/service whose script touches `config.db_path()`/`common.db` — the `src/poller/skills/*.py` oneshots (`ops_brief`, `weekly_summary`, `ep_advance*`, `tbfm_arrival_enrichment`, `feed_db_integrity_check`, `second_brain_daily`, `transport_pattern_digest`, `faa_cifp_parse`, `convective_sigmet_archiver`, `pull_path_verify`, `ingest_feed_watch`, `nms_v240_post_deploy_check`, …) and `scripts/failover-kickover-guardrail.py`. That is 20+ units, not 3. Mask the timers for the window — stopping a timer does not stop a run already in flight. Confirm with `lsof` on the DB file before starting the delta copy: on 2026-09-18 `ep_advance` was caught mid-write that way; an empty `lsof` is the gate, not the unit list;~~
2. ~~delta copy of rows changed since the rehearsal;~~
3. ~~flip `DISPATCH_DB_BACKEND=postgres` in the live `dispatch.env`, add the socket `Volume=` line to each quadlet, `daemon-reload`;~~
4. ~~staggered start: web → poller → pusher → ingest one feed at a time, then unmask the timers and amtrak-tracker;~~
5. ~~verify: zero `database is locked` in journal, `pg_stat_activity`, feed freshness, watchlist round-trip.~~

~~**Rollback** = flip the flag back and restart. SQLite is untouched during the window; anything written to PG in between is re-derived from the feeds.~~

**~~5.1 SWIM catch-up stress validation~~** *(former heading)*


### PostgreSQL migration — the dispatch write path › 5. Phase 2 — copy, Phase 3 — cutover › 5.1 SWIM catch-up stress validation

~~`scripts/pg-catchup-monitor.py` — a permanent, reusable tool, not a one-off. Polls `pg_stat_activity`/`pg_locks` on an interval and reports connection count against the `max_connections=60` ceiling, per-state breakdown, and real lock contention (`pg_locks` rows with `granted=false`). It answers the actual question a cutover needs answered under load: is Postgres holding up under concurrent write pressure, with evidence, not assumption.~~

~~It doubles as the platform's SWIM-backlog-catch-up stress test. A feed reconnecting after an outage longer than the default 2-hour staleness window (`SWIM_BACKLOG_STALE_SECONDS`/`SWIM_BACKLOG_RECENT_FRACTION` in `src/ingest/swim_client.py`) normally truncates to the newest 10% of the backlog's span; a deliberate one-off override to retain the full outage window turns the subsequent catch-up burst into a real, multi-feed concurrent-write load test. Run the monitor alongside that burst and its output is the evidence: connection headroom, lack (or presence) of blocked locks, and no runaway queries, produced by an actual production-scale event rather than a synthetic benchmark. First run: 2026-09-18 Postgres cutover, retaining the full outage window for longitudinal analysis (see `dispatch.env`'s temporary `SWIM_BACKLOG_STALE_SECONDS=28800`/`_RECENT_FRACTION=1.0` override, reverted once that catch-up was confirmed complete).~~

*Superseded block:*
```text superseded
python3 scripts/pg-catchup-monitor.py --interval 15 --duration-min 30
```

~~Reading results: connections should stay well under 60 (the platform's 7 ingest feeds + poller + pusher + web is nowhere near that even at full concurrency); `blocked_locks` should stay at 0 throughout a catch-up burst — any nonzero reading is real writer contention and worth investigating immediately, the same failure mode this migration exists to remove.~~

**~~6. Phase 4 — retention and partitioning~~** *(former heading)*


### PostgreSQL migration — the dispatch write path › 6. Phase 4 — retention and partitioning

~~Time-series tables (`flight_events`, `train_events`, `vessel_events`, `*_history`, `tbfm_sequences`, `surface_movement_events`, `acars_messages`, …) become **weekly range partitions** on their timestamp column, created a month ahead by a nightly job; retention is a **partition drop** of anything older than the table's floor (never below **90 days** — policy 2026-09-05; current SQLite code prunes `flight_events`/`train_events` at 30 and is brought up to 90 at cutover). Dropping a partition is instant and leaves no dead tuples, which is why autovacuum's job stays small. After cutover the SQLite main-DB dependency is removed from all writers; the 23 GB file is archived, not deleted, until the first 90-day cycle completes on PG.~~

**~~7. Where the next choke point is~~** *(former heading)*


### PostgreSQL migration — the dispatch write path › 7. Where the next choke point is

~~Postgres removes the database as the bottleneck. The next one is the Pi's CPU/thermal — the six SWIM parsers already trip the thermal guard, and every new mode adds a parser. That is a parsing-offload / second-box conversation, not a database one.~~

**~~Appendix A — migration inventory (measured 2026-09-05)~~** *(former heading)*


### PostgreSQL migration — the dispatch write path › Appendix A — migration inventory (measured 2026-09-05)

- ~~36 ingest-written tables (23 via `db.py`, 13 via `db_swim.py`); 13 have shared writers (poller/web/pusher), 13 are write-only.~~
- ~~`src/ingest/**`: zero direct SQL; 54 accessor writer functions; ~78 accessor reader sites in 34 files; 17 raw-SQL read sites in 9 files.~~
- ~~Cross-engine SQL joins: 0. Cross-engine transactions / app-level joins: 11 (worst: `get_protected_flight_ids()` spanning `watchlist_sessions` + `flight_events` in one transaction — resolved by moving both; the CIFP-side joins in `cifp_lookup.py`/`tbfm_arrival_enrichment.py` are Python-side and stay two-engine).~~
- ~~SQLite-isms in scope: 563 `?`, 203 `excluded.` (compatible), 25 `ON CONFLICT DO UPDATE` (compatible), 34 `unixepoch()`, 21 `AUTOINCREMENT`, 6 `INSERT OR IGNORE`, 1 `INSERT OR REPLACE`, 2 `executemany`, 19 `executescript`, 49 `ALTER TABLE` (idempotent by swallowing "duplicate column"), 4 `PRAGMA`, 1 global `sqlite3.Row`. Zero `rowid`/`lastrowid`/ `julianday`/`GROUP_CONCAT`/`ATTACH`.~~
- ~~Timestamp split: REAL epoch on `feed_state`, `nas_programs`, `hot_alerts`, `nws_alerts`, `amtrak_status`, `flight_events`, `feed_data_usage`, `wpc_discussions`, `train_events`, `flight_ooooi_times`; TEXT ISO-8601 (lexicographic compare) on every SWIM/STDDS table.~~
- ~~Demo/scrub pipeline: no direct exposure (`demo.db` is separate; `scrub-demo-source.py` touches only `snapshots`/`brief_archive`/ `faa_ladd_aircraft`). Indirect: 6 of 13 recorder endpoints read in-set tables through web accessors.~~
- ~~Per-table byte sizes are still unmeasured (`dbstat` on the 23 GB file timed out); the 90-day disk figure is derived at rehearsal time from the actual copy.~~
