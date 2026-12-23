# Scheduled-task reconcile: the live registry and the end-of-run check (2026-12-23)

Operator, 2026-12-23: "make sure all scheduled tasks are reconciled, not just that one task". Two parts follow.
The vault masters and their promoter are in `docs/VAULT_MASTERS.md`.

## 1. The box timer registry, from live state

`scripts/box-timer-registry.py` builds the box's registry from what systemd has scheduled. It never reads repo files.

- **Sources:** `systemctl --user list-timers` (the operator's units, the website and blog units included) and
  `systemctl list-timers` (system timers, readable without root).
- **Each row:** scope, timer, schedule, next run in UTC and in ET (through zoneinfo), the service it runs, the
  service's description, its heavy-job tier, and whether it is likely a model job (from its description).
- **Stamping,** as for the LADD look-aside master:
  - each version is a canonical table with a sha256, a sequence number and the previous version's sha256;
  - each version is a row in a hash-chained ledger, `~/.local/state/ctdc/timer-registry/ledger.jsonl`;
  - each ledger row lists the timers added, removed and changed;
  - an unchanged table files nothing.
- **The guard** holds a version, and does not file it, when one run would:
  - remove more than max(3, 10%) of the timers, or change more than max(5, 25%) of them; or
  - remove a timer that drives a heavy-job member or a safety unit (guard, sentinel, watchdog, tripwire, backup,
    integrity, liveness, lockdown, health, canary, dead-man).

  A held version goes to `pending/<sha8>.json`, with a push and an email. Read it with `show`, then file it with
  `confirm <sha8>`.
- **Filing:** a filed version is written to `/srv/ctdc-handoff/box-timer-registry-from-dispatch/`, as a dated file
  and as `CURRENT.md`. The handoff mirror copies it into the vault (`Series/handoff/from-box/<date>/`).
  - A contribution must be signed with an agent's own key. The dispatch service identity has no contribute route.
  - So the mirror is the box's existing unattended path into the vault. No agent connector and no shared admin
    token is used.
- **Timer:** `corporatetraveldc-box-timer-registry.timer`, daily at 14:25 UTC.

```
python3 scripts/box-timer-registry.py show            # the live table now; writes nothing
python3 scripts/box-timer-registry.py confirm SHA8    # file a held version, after reading it
```

## 2. The end-of-run reconcile

`.config/systemd/user/service.d/90-run-reconcile.conf` gives every user service an `ExecStopPost=-` line. It runs
`scripts/run-reconcile.py hook %n` under `nice -n 19` after each run.

- **The hook is cheap, and it never fails the unit it rides on.** systemd ignores its exit code because of the
  leading `-`. It exits at once for a service that no timer drives. It uses no model and no network. It stops itself
  after 20 seconds, and it swallows every error.
- **Checks for each timer-driven service:**
  1. Its own timer, and each timer in `depends_on`, is active. A timer that has been inactive for more than 3 hours is
     a mismatch, so a relay's short heavy-job pause does not page, but a pause that outlives 3 hours does.
  2. Each path in `writes` exists and was modified during the run. This is checked only after a successful run,
     because `OnFailure=` already pages a failed one.
  3. Each master in `feeds` is current. The lag comes from the master sentinel's last run.
- **Cloud lanes.** Cowork's research lanes cannot run box code. After each handoff-mirror run (which brings cloud
  contributions into `research-intake/from-vault/`), the hook checks every enabled lane in Cowork's newest registry
  file that files to a vault task:
  - the lane must have filed within its cadence: daily 2 d, weekly 8 d, twice a month 17 d, monthly 33 d;
  - the masters it feeds must be current.
- **Declarations:** `config/run-manifest.json`. It is seeded from the registry and `config/vault-masters.json`. Add a
  unit's `writes`, `depends_on` and `feeds` in a signed change when they are known.
- **Alerts** (`common.reconcile_alert`):
  - a mismatch sends a push and an email, through the ntfy X-Email relay that `agent_lapse` uses;
  - one alert per mismatch per UTC day, and one resolved notice when it clears;
  - a notice that falls due between 21:00 and 22:00 or between 05:00 and 06:00 America/New_York is held, and the
    first run after the window sends it. A failed send is kept and retried. Nothing is dropped.

```
python3 scripts/run-reconcile.py check corporatetraveldc-handoff-mirror.service   # the checks, printed, no alert
python3 scripts/run-reconcile.py cloud                                            # the cloud lanes alone
```
