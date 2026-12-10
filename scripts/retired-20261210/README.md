# Retired 2026-12-10 -- the standing demo stack

Operator decision 2026-12-10: the demo is OFF by default. The whole standing demo stack is retired: removed
from the live code paths and from the box. The demo websites and portals are not wanted either. On request, a
one-off demo is built by running the existing scrubber by hand, so **the scrubber stays live**
(`scripts/scrub-demo-source.py`, with `src/demo/scrub_rules.py`, `src/demo/ladd_timing.py`, `src/demo/db.py`,
`src/demo/profiles.py`, `src/common/pg_schema_demo/` and `scripts/pg_migrate.py --instance demo`).

Nothing in this folder is installed or run. The tests here are renamed `retired_test_*.py` so pytest does not
collect them; they import from the old paths and pass only after a rebuild moves the files back.
The unit and container files are in `.config/containers/systemd/retired-20261210/` and
`.config/systemd/user/retired-20261210/` (each with its own README), kept as `*.retired` so nothing loads them.

| File | Original path | What it was | Why retired |
|---|---|---|---|
| `recorder.py` | `src/demo/recorder.py` | The recorder: polled the live API every 300 s and wrote compressed snapshots to production's `demo_snapshots` (ran in `corporatetraveldc-demo`) | Standing demo off; nothing feeds `demo_snapshots` any more |
| `demo_api.py` | `src/demo/demo_api.py` | Read-only playback API on :8004 over the demo Postgres instance (ran in `corporatetraveldc-demo-api`) | Same |
| `promoted_archive.py` | `src/demo/promoted_archive.py` | Read-only reader of promoted demo snapshots for the daily archiver | Its only user, the archiver, is retired |
| `second_brain_demo_archiver_daily.py` | `src/poller/skills/second_brain_demo_archiver_daily.py` | Daily rolling ingest of promoted demo windows into the second brain | Same |
| `demo_archive.py` | `scripts/backup/demo_archive.py` | 2026-12-08 off-box archive of `demo_snapshots` days to Proton Drive, then local shed | No recorder, nothing to archive; see `docs/BACKUP.md` for days already uploaded |
| `Containerfile.demo` | `Containerfile.demo` | Image `localhost/corporatetraveldc-demo:latest` (recorder + demo-api) | No unit runs it |
| `demo.allowlist` | `scripts/service-env/demo.allowlist` | Scoped secret names for the demo image (`/etc/corporatetraveldc/svc/demo.env`) | Image retired |
| `demo-archive.allowlist` | `scripts/service-env/demo-archive.allowlist` | `DEMO_PG_*` reader keys for the archiver (`/etc/corporatetraveldc/svc/demo-archive.env`) | Archiver retired; `generate.py` lost its special case |
| `demo-env.py` | `scripts/demo-env.py` | Edits `/etc/corporatetraveldc/demo.env` for demo-api/runner-demo (seed, `demo` role password) | Both containers retired. Not on the operator's list; retired with them because `demo.env` has no other reader |
| `demo-portal.sh`, `demo-portal-init.sh`, `demo-portal-nginx.conf.tmpl` | `scripts/`, `scripts/templates/` | The two persistent password-gated preview portals (:8088 client, :8087 personal) | Demo websites/portals not wanted |
| `new-client-demo.sh`, `client-demo-webdev-expire.sh` | `scripts/` | Per-client preview sites on the `client-demo@` template and their webdev-credential expiry | Same |
| `demo.env.example`, `demo-secrets.env.example` | `config/` | Env examples for demo-api/runner-demo | Containers retired |
| `pgsql-demo-secrets.env.example`, `postgresql-demo.conf`, `pg_hba-demo.conf` | `config/` | The demo Postgres instance's secrets example and server/hba config (bind-mounted by `corporatetraveldc-pgsql-demo` from the repo path) | Instance retired; needed again for a rebuild (see below) |
| `retired_test_demo_archive.py` | `tests/scripts/test_demo_archive.py` | Tests of `demo_archive.py` and the 12-08 readiness coupling | Retired with the script |
| `retired_test_demo_env.py` | `tests/scripts/test_demo_env.py` | Tests of `demo-env.py` (its RFC 7677 SCRAM vector now lives in `tests/scripts/test_office_skeletons.py`) | Same |
| `retired_test_demo_portals_boot.py` | `tests/scripts/test_demo_portals_boot.py` | Tests of `corporatetraveldc-demo-portals-boot.service` | Same |
| `retired_test_demo_quadlets_isolation.py` | `tests/scripts/test_demo_quadlets_isolation.py` | Tracked-file isolation checks on the demo Quadlets | Same; the live guard is `tests/scripts/test_demo_retired_20261210.py` plus `test_demo_isolation.py` |
| `retired_test_demo_api_source.py` | `tests/demo/test_demo_api_source.py` | Tests of `demo_api.py`'s Postgres source | Same |
| `retired_test_archive_window_summary.py` | `tests/demo/test_archive_window_summary.py` | Tests of `promoted_archive.py` | Same |

The parts of `tests/scripts/test_demo_isolation.py` that checked the retired Quadlets, the demo instance's Quadlet
and configs, the refresh service and the env examples were removed from that file; git history at `9124fcc6`
holds them.

Still live on purpose: `scripts/demo-isolation-check.sh` (run by the 15-min integrity sweep; it guards the
PRODUCTION instance against a demo role or session, and checks a one-off demo while one runs), the
`/api/v1/demo/readiness` route (`src/web/main.py`, now counting local `demo_snapshots` days only), the runner's
`DEMO_MODE` code path (off unless a unit sets it), relay-lint's demo-quadlet rule, and every applied migration
(`0057_demo`, `0099_demo_archive_days`; never delete an applied migration).

## Rebuild spec (a one-off demo)

Run by the operator, by hand, as one reviewed relay. In order:

1. Move the needed files back to their original paths (table above) with `git mv`, dropping the `.retired`
   suffix on the unit files: at least `corporatetraveldc-pgsql-demo.container`, `postgresql-demo.conf`,
   `pg_hba-demo.conf` (the Quadlet bind-mounts both from `config/`), and for a public playback also
   `Containerfile.demo`, `demo_api.py`, `corporatetraveldc-demo-api.container`,
   `corporatetraveldc-runner-demo.container`, `demo-env.py`, the two env examples and `demo.allowlist`.
   Re-add their rows to `scripts/stack-boot-ctl.sh`, `scripts/serialized-rollout.sh` and the
   `build/policy.toml` consumers list only if the demo is meant to survive a reboot or a rollout; a one-off
   does not need them.
2. Install `/etc/corporatetraveldc/pgsql-demo-secrets.env` (its own `POSTGRES_PASSWORD`, never production's),
   start `corporatetraveldc-pgsql-demo`, then `scripts/pg_migrate.py --instance demo`.
3. Fill it with the live scrubber: `scripts/scrub-demo-source.py --backfill --days N` (and `--profiles` once).
   The scrubber reads production's `demo_snapshots` and `brief_archive`; with the recorder retired,
   `demo_snapshots` holds only what was recorded before 2026-12-10 (and what the 12-08 archive kept off-box), so
   a demo of recent days needs `recorder.py` (the `corporatetraveldc-demo` Quadlet) running first for those days.
4. For playback, build `localhost/corporatetraveldc-demo:latest` from `Containerfile.demo`, set up
   `/etc/corporatetraveldc/demo.env` and `demo-secrets.env` with `demo-env.py`, start demo-api then runner-demo.
   `scripts/demo-isolation-check.sh` must be clean before anything is exposed. Re-point the public demo hostname
   in `cloudflared/config.yml` at `http://127.0.0.1:80` (and restore its nginx vhost) only for the demo's
   duration.
5. When the demo is over: stop and remove the units, then **remove its database**: stop
   `corporatetraveldc-pgsql-demo`, `podman volume rm corporatetraveldc-pgsql-demo-data corporatetraveldc-pgsql-demo-sock`,
   delete `/var/lib/corporatetraveldc-demo` if runner-demo ran, put the hostname back to `http_status:404`, and
   move the files back here.
