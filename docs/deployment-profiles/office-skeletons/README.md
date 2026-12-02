# Office skeletons: CFO, Executive Assistant, Chief of Staff

> **Template, disabled until after the feature freeze.** Staged 2026-10-20 (UTC) on the operator's decisions of
> 2026-10-20. Nothing here is started at boot, by a timer, by the rollout or by `stack-boot-ctl.sh`. The relay
> fetches the images, creates the secrets files and the databases (unverified 2026-10-25: the office instance is
> stopped, so its databases cannot be listed; its data and socket volumes exist), and ~~installs the Nextcloud
> apps **disabled**~~ (corrected 2026-10-25: installs the Nextcloud apps; five are disabled, but `calendar` is
> enabled live, see Services below).
> Turning any of it on is a separate operator decision after the freeze.

The five other verticals (CMO, CPA, gig worker, content creator, independent journalist) are designed in
[`VERTICAL-SKELETONS.md`](VERTICAL-SKELETONS.md) (2026-11-27), on the same rules.

## What the three profiles are

The operator split the old combined `executive-assistant-chief-of-staff` profile on 2026-10-20: an Executive
Assistant and a Chief of Staff are separate executive-suite positions. There are now three profiles, each its own
JSON in the pack format (`../profiles/`):

| Profile | Page | Modules beyond `base` | Sources | Services ~~(all disabled)~~ (corrected 2026-10-25: all disabled except Nextcloud Calendar, enabled live) |
|---|---|---|---|---|
| `cfo` | [CFO.md](CFO.md) | budgeting, cash forecast, close checklist, board reporting, variance analysis, controls register | accounting ledger, bank statement import, ERP | Firefly III (ledger), Paperless-ngx (shared, receipts) |
| `executive-assistant` | [EXECUTIVE-ASSISTANT.md](EXECUTIVE-ASSISTANT.md) | calendar coordination, meeting preparation, travel coordination, follow-up, document intake | calendar, contacts, email, document repository | Nextcloud Calendar, Contacts, Tasks; Paperless-ngx (shared) |
| `chief-of-staff` | [CHIEF-OF-STAFF.md](CHIEF-OF-STAFF.md) | briefings, decision register, initiative tracking, OKR tracking, operating cadence, follow-up | document repository, task board, calendar | Nextcloud Deck, Collectives, Tables; Vikunja (optional) |

How they work together in the demo is in
[`../compositions/EXEC-OFFICE-CROSSOVER.md`](../compositions/EXEC-OFFICE-CROSSOVER.md). In short, the EA books
the travel, dispatch watches the flight, the CFO sees the cost line and the CoS sees the initiative.

Each profile gets its own glossary slice: `scripts/render-glossary.py --profile cfo` (or `executive-assistant`,
`chief-of-staff`). The 2026-10-20 glossary added the `finance`, `scheduling`, `governance` and `office` scopes and
~~mapped every module and source above to them~~ (corrected 2026-10-25: mapped every module and source above to them
except travel coordination, which keeps its existing `aviation`, `rail` and `weather` scopes) (`docs/glossary.yaml`
`profile_scopes`).

## Services

The research behind this choice (candidates, licences, PostgreSQL support, arm64 images, RAM) was done on
2026-10-19. The rule was the fewest new containers, PostgreSQL only and no SQLite anywhere. Four containers
plus one optional; everything else is a Nextcloud app on the existing instance.

| Unit (quadlet under `.config/containers/systemd/office-skeletons/`) | Image (pinned, arm64 checked 2026-10-20) | Memory cap | Network | Publish |
|---|---|---|---|---|
| `corporatetraveldc-pgsql-office` | `docker.io/library/postgres:16-alpine` (the production line) | 384m | office-db (internal) | none |
| `corporatetraveldc-valkey-office` | `docker.io/valkey/valkey:8.1.10-alpine` | 64m | office-db (internal) | none |
| `corporatetraveldc-firefly` | `docker.io/fireflyiii/core:version-6.7.9` | 384m | office-db + office-web | tailnet :8101 |
| `corporatetraveldc-paperless` | `docker.io/paperlessngx/paperless-ngx:3.3.3` | 1024m | office-db + office-web | tailnet :8102 |
| `corporatetraveldc-vikunja` (optional) | `docker.io/vikunja/vikunja:2.7.0` | 192m | office-db + office-web | tailnet :8103 |

Nextcloud apps (on the existing `nextcloud-app`, its own database): `calendar`, `contacts`, `tasks`, `deck`,
`collectives`, `tables`. ~~They are installed with `occ app:install --keep-disabled` and stay off until the operator
runs `occ app:enable` after the freeze.~~ (corrected 2026-10-25: all six are installed. `contacts`, `tasks`, `deck`,
`collectives` and `tables` are disabled, but `calendar` is **enabled** -- `occ config:app:get calendar enabled` =
`yes`, installed version 6.6.2, 2026-10-26 04:27Z. The five disabled apps stay off until the operator runs
`occ app:enable` after the freeze.)

### Rules every skeleton unit follows (held by `tests/scripts/test_office_skeletons.py`)

- **No `[Install]` section at all.** The units are not in `scripts/stack-boot-ctl.sh`, `scripts/serialized-rollout.sh`,
  `scripts/stack-refresh.sh`, `scripts/restart-stack.sh`, `scripts/lockdown.sh` or `scripts/watchdog.sh`, and no
  timer names them. They are installed only in the live `office-skeletons/` subdirectory. Quadlet reads
  subdirectories, but the drift check and `stack-refresh.sh` read only the top level, so a weekly image refresh
  never touches these pins.
- **Pinned tags.** No `:latest` and no `AutoUpdate=`. A dormant template never changes underneath.
- **Own secrets file each**, `/etc/corporatetraveldc/<svc>-secrets.env` (examples in `config/*-secrets.env.example`),
  never `dispatch.env` or `dispatch-secrets.env` (also `tests/scripts/test_third_party_env_scope.py`).
- **Non-secret settings are `Environment=` lines in the tracked quadlet.** Podman applies `--env` after
  `--env-file`, so a secrets file cannot override them (unverified 2026-10-25: podman's precedence was not tested
  here), and the check tool refuses an engine or connection name in a secrets file.
- **No SQLite.** Paperless-ngx and Vikunja default to SQLite and Firefly III to MySQL, so the quadlets pin the
  engine: `PAPERLESS_DBENGINE=postgresql`, `VIKUNJA_DATABASE_TYPE=postgres` and `DB_CONNECTION=pgsql`. Valkey
  persists nothing.
- `Slice=production.slice`, `NoNewPrivileges=true`, a memory cap and a CPU quota on every unit; Paperless runs at
  `Nice=10` (OCR is the one real CPU risk).
- **Networks.** `office-db.network` is `Internal=true`: the database and the broker have no egress and no
  publish. The apps also join `office-web.network` for their tailnet-only port. No dispatch unit joins either
  network.

### Database: a third instance

`corporatetraveldc-pgsql-office` is modelled on the demo instance: its own data volume, socket volume, config
(`config/postgresql-office.conf`) and hba (`config/pg_hba-office.conf`). Each app role may reach only its own
database, with scram. The platform roles are rejected by name, and so is everything else. Production
`config/pg_hba.conf` rejects the office roles and databases by name. The init SQL is
`src/common/pg_schema_office/0001_office_roles.sql`, one role and one database per service: `firefly`,
`paperless` and `vikunja`. The apps migrate their own schemas. Why a separate instance and not more databases on
production: [docs/POSTGRES_MIGRATION.md](../../POSTGRES_MIGRATION.md) §3.7.

Backup: the nightly backup does **not** dump this instance yet. While the units stay disabled it holds empty
databases only. Activation must add it to the Borg dump list, with a restore test, because the CFO profile
sets `security.backup.restore_test_required` ([docs/BACKUP.md](../../BACKUP.md)).

## Tooling

`scripts/office-skeleton-ctl.py`. No subcommand prints a value or puts one on a command line.

- `check` reports names, modes and states only.
- `fill` generates every placeholder in place and derives `PAPERLESS_REDIS` from the broker password.
- `init-db` sends the init SQL to psql on stdin.
- `set-passwords` applies a SCRAM verifier per role from that role's own secrets file and checks the login.
- `status` shows the container, roles and databases, by name.

## Relay steps (operator)

The relay installs the files and pulls the images. It runs `sudo install` for the five secrets files, `fill`,
starts `corporatetraveldc-pgsql-office` once for `init-db` and `set-passwords`, then stops it. It runs
`occ app:install --keep-disabled` for the six Nextcloud apps. It never enables a unit and never starts an app
(unverified 2026-10-25: the relay block is not in the repo; live, no office unit is enabled, and `calendar` is the
one office app that is enabled). The batch's relay notes hold the exact block.

## Activation, after the freeze (not now)

1. Operator decision to lift the freeze for these units.
2. Add `corporatetraveldc-pgsql-office` to the Borg dump list and run a restore test.
3. Add the units to `stack-boot-ctl.sh` ORDER, after `pgsql-office`; ~~that is the only place that starts long-running units.~~ (corrected 2026-10-25: it is the main boot starter but not the only one -- `corporatetraveldc-boot-stagger.service` runs `scripts/ingest-feed-ctl.sh start all`, `corporatetraveldc-demo-portals-boot.service` starts the two demo portals, the `corporatetraveldc-ccw-demo`, `-ccw-preview1` and `-execstandard-verifier` quadlets carry `WantedBy=default.target`, and the `corporatetraveldc-llama` and `cloudflared` user units are enabled with `WantedBy=default.target`.)
4. Create the first human logins: Firefly registration, `manage.py createsuperuser` for Paperless, and a Vikunja user created from the command line, since self-registration is off. Single sign-on through Nextcloud as OIDC provider is not deployed.
5. `occ app:enable` for the Nextcloud apps the demo needs.
6. Seed synthetic data only (the crossover story).

## Vertical skeleton units and the first enabled office units (operator 2026-11-27)

The design for the five other verticals is in `VERTICAL-SKELETONS.md`. Its units sit in the same live
`office-skeletons/` directory and follow every rule above.

| Unit | State | Port | Cap |
|---|---|---|---|
| `corporatetraveldc-pgsql-office` | **enabled** (FreshRSS's database) | none | 384m |
| `corporatetraveldc-freshrss` | **enabled** | 8106 | 192m |
| `corporatetraveldc-whisper` | **enabled** (no database, no secrets file, office-web only) | 8107 | 768m |
| `corporatetraveldc-umami` | template, disabled | 8104 | 256m |
| `corporatetraveldc-firefly-importer` | template, disabled (its token is made by hand in Firefly III) | 8105 | 192m |
| `corporatetraveldc-twenty` + `-twenty-worker` | template, disabled | 8108 | 896m + 384m |

**What "enabled" means here.** The enabled units still have **no `[Install]` section** and are in no stack script.
They are started after boot by `corporatetraveldc-office-enabled.timer`:
- the timer fires 20 minutes after boot, after the stack stagger;
- it runs `scripts/office-skeleton-ctl.py start-enabled`;
- that waits for a one-minute load under 24, the relay line;
- then it starts the database, waits for it to report healthy, and starts FreshRSS and whisper.cpp;
- `ENABLED_UNITS` in the script is the only list, and the tests hold it.

**Why not the usual mechanisms:**
- **`stack-boot-ctl.sh` ORDER:** the serialized rollout walks it too, which would pull these pinned images into the
  refresh path.
- **`WantedBy=default.target`:** on a long-running unit it is the boot-storm pattern that the stagger exists to
  stop.

**Database changes:**
- The office instance gained the `freshrss`, `umami` and `twenty` roles and databases
  (`0001_office_roles.sql`, still idempotent).
- `max_connections` went from 40 to 64: the role limits sum to 52, plus 3 reserved.
- Umami's `DATABASE_URL` and Twenty's `PG_DATABASE_URL` / `REDIS_URL` are derived by `fill`, and `check` refuses
  any other scheme or host.
