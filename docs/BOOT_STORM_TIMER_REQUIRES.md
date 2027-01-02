Verified against HEAD db64018 and live state on 2026-10-06 18:10Z / 14:10 ET.
Re-checked 2026-10-15 ~01:15Z against main 1491bf5a and the live box: no live `.timer` carries the banned line.

# Timer `[Unit] Requires=` boot storm — root cause and standing rule

**Standing rule: a `.timer` unit must never carry `Requires=` or `Wants=`
pointing at its own `.service` in the `[Unit]` section.** The timer→service
binding is implicit from the filename (`[Timer] Unit=` defaults to the
same basename with `.service`), so the line buys nothing and costs a boot
storm. `scripts/check-timer-requires.sh` enforces this. ~~**but see the
Findings section below: its coverage has a real gap, and two live root
timers still violate the rule today.**~~ (corrected 2026-10-15: there is no
Findings section; the coverage gap and the two root-timer violations were
closed on 2026-10-06, see "Enforcement" below. Re-checked live: no user or
system timer carries the line.)

## What it actually does

`Requires=`/`Wants=` in a timer's `[Unit]` section is an ordinary
dependency on that unit: **starting the timer starts the service.** It has
nothing to do with the schedule. So every such timer fires its service the
instant `timers.target` is reached — on every boot — and again on any
`systemctl --user restart <name>.timer`, regardless of `OnCalendar=` or
`Persistent=`.

Proven live 2026-09-05 18:33:16 EDT on `corporatetraveldc-thermal-sample`:
restarting **only** the timer ran the service immediately, while the
timer's own next scheduled fire was 18:35:00.

**Same mechanism, not covered by the guard: `.path` units (2026-10-15).** Two
enabled user path units carry `Requires=` on their own service, tracked and
live: `corporatetraveldc-knowledge-graph-compile.path` and
`corporatetraveldc-semantic-compile-daily.path`. Starting a path unit (at boot,
or on restart) therefore starts its service at once, exactly like the timers
above. `check-timer-requires.sh` scans `*.timer` only, so it does not see them.
Either drop the line (the `[Path] Unit=` line already binds the service) or
record a deliberate exemption.

## The incident (2026-09-05 reboot, ~17:47 EDT)

61 of 67 timers carried the line. At `timers.target` (17:48:10) all of them
pulled their services in simultaneously. 14 were LLM report-tier skills
(the LLM stack at the time still ran separate hot/chat/report-tier
`ollama`-era units — since replaced by the single `corporatetraveldc-llama.service`,
see `docs/PI5-BOOT-CONFIG.md`), so their quadlet `ExecStartPre` hooks also
started the on-demand report tier alongside the resident hot and chat
tiers. Three model servers held ~9.8 GB RSS of 15 GB, forcing hard swap
thrashing (~20k blocks/s, run queue 39–62). Load1 hit 43–58 while CPU
temperature stayed unremarkable at 65°C.

`thermal-ingest-guard.py` trips LOCKDOWN at load1 ≥ 40 and sheds
`poller`/`pusher`/`runner` plus all ingest feeds. It did exactly that at
17:57–17:59 — **tearing down the stack that the boot-stagger units had
just finished bringing up.** Recovery was impossible without intervention:
resume needed load1 < 15 *and* temp < 65°C held 300s, and the 14 LLM jobs
were grinding at ~1.8 tok/s against a 2-thread server. The platform sat
down for ~30 minutes: no alerts, no PWA, no ingest. (The guard's rules have
changed since: as of 2026-10-13 it is a load guard only. It sheds only at
load1 ≥ 40, and after a 300 s dwell resume is held only while load1 > 30 or
the CPU is above 75 °C; temperature never sheds and the 65 °C resume bar is
retired. See `scripts/thermal-ingest-guard.py`.)

## Why the boot-stagger units did not prevent it

They worked correctly and are not at fault. `corporatetraveldc-stack-boot-stagger`
(19 units) finished 17:56:05 and `corporatetraveldc-boot-stagger` (7 SWIM
ingest units, 20s apart) finished 17:58:16 — both clean.

The staggers only own units they start themselves. Timer-triggered services
are a **separate, uncoordinated activation path** that fires at
`timers.target`, before and during the staggered sequences, and outside
their pacing entirely.

## Prior partial diagnosis

On 2026-08-30 this exact mechanism was found on **one** timer —
`corporatetraveldc-llama-restart.timer` was self-triggering an unplanned
restart the instant the timer unit activated. The fix applied was
`Requires=` → `Wants=`. **That fix was wrong and the finding was never
generalized at the time.** `Wants=` is a weaker dependency for *failure
propagation* only — it pulls the unit in at start exactly like `Requires=`.

## Not the cause: `Persistent=true`

`corporatetraveldc-aam-daily-watch.timer` sets `Persistent=false`
explicitly, yet still fired at 17:48:11, one second after `timers.target`.
Only the `Requires=` pull-in explains that. `Persistent=true` remains a
real but secondary concern (post-outage catch-up bunching) — see
~~`docs/NETWORK_FAILOVER.md` "Still open" for the related note.~~
[`docs/NETWORK_FAILOVER.md`](NETWORK_FAILOVER.md) "Findings for the operator", item 3 (corrected 2026-10-15: the
"Still open" section is superseded; ~~12 live platform timers now set `RandomizedDelaySec=` (8 user, 4 `corporatetraveldc-*` system)~~ (corrected 2026-10-25: 13 -- 9 user, 4 `corporatetraveldc-*` system; `grep -l ^RandomizedDelaySec=`) and ~~43~~ (corrected 2026-10-25: 45 at 2026-10-26 21:58Z, `grep -l ^Persistent=true ~/.config/systemd/user/*.timer`; 44 on 2026-10-25, superseded) live user timers set
`Persistent=true`).

## Correct timer shape

```ini
[Unit]
Description=...

[Timer]
OnCalendar=...
Persistent=false

[Install]
WantedBy=timers.target
```

## Enforcement: every timer, every level (2026-10-06)

Operator standing rule: the guard captures all timers regardless of level.
`scripts/check-timer-requires.sh` scans

- every tracked `*.timer` in the repo (`git ls-files`, `retired-*` dirs excluded):
  user timers under `.config/systemd/user/` and root timers under `systemd/`
  and `systemd/system/`;
- every live user timer (`~/.config/systemd/user/*.timer`);
- every live system timer (`/etc/systemd/system/*.timer`, world-readable, so
  no privilege is needed).

It runs in the signing pass and fails it on any hit (it is called from
`scripts/pre-commit`), and the 15-minute integrity sweep
(`scripts/scheduled-integrity-sweep.sh`) runs it too.
`tests/scripts/test_timer_requires_all_levels.py` holds the scan scope and
asserts that no tracked timer requires its own service.

Before 2026-10-06 the guard scanned user timers only, so two root timers
carried the banned line, tracked and live: `corporatetraveldc-watchdog.timer`
and `corporatetraveldc-tailscale-cert-renew.timer`. Both lines were removed in
the same change, and the installed copies are replaced by
`scripts/install-root-copies.sh`. Every other self-referential hit is inside a
`retired-*` directory, kept as history.


## Databases first, safeties green (operator 2027-01-02)

**Standing rule:** no quadlet starts before every database is ready and the boot safeties are green. The only
exception is a diagnostic pass that a human set for that one unit. A refusal is loud: the unit fails, and one
alert for each boot and reason goes to ops-health.

Operator, 2027-01-02: "all the databases have to be loaded before any quadlet ever starts moving, and the bootstrap
trigger safeties have to be green before something launches (unless a human in the loop has already set a
diagnostic run for this). Those things are going to blow up loudly." Also: "nothing in production lanes should
ever go that way" (systemd guessing the order).

### Why (the third path of the same mechanism)

The boot of 2027-01-01 06:51Z was uncommanded. The boot guard wrote the hold, and the operator cleared it at
07:47:56Z. In that window:

- `corporatetraveldc-faa-cifp-parse` started at 06:51:51Z and exited 1. Its quadlet had `[Install]
  WantedBy=default.target` in addition to its timer, so it started at login, before the stack was up.
- `corporatetraveldc-office-enabled` ran at 07:11Z (its timer is `OnBootSec=20min`) and exited 1.

The timer rule above closed the `Requires=` path. The 2026-07-28 and 2026-09-06 changes closed `WantedBy=` on the
long-running units. Neither check looked at a timer-started quadlet that also had `WantedBy=`, and the bring-up
waited a fixed 30 s after Postgres without a check that it accepted connections. Only 7 of 87 tracked quadlets
named the database they need.

### What enforces it

| Part | What it does |
|---|---|
| `.config/containers/systemd/container.d/10-stack-ready.conf` | One quadlet drop-in for every `.container` unit: `ExecStartPre=... scripts/stack-ready.py gate %N`. |
| `scripts/stack-ready.py gate UNIT` | A database unit starts once the safeties are green. Any other unit starts once the ready mark for this boot exists, no uncommanded-reboot hold exists, and every required database is running and healthy. It waits up to 30 min, then refuses. |
| `scripts/stack-ready.py mark` | The bring-up calls it after the databases. It waits for the safeties and for each database health check, then writes the ready mark for this boot (`$XDG_RUNTIME_DIR/ctdc-stack-ready/ready.json`). |
| `scripts/stack-boot-ctl.sh start` | Safeties, then every database, then the mark, then the usual order, then the enabled extras. If a step fails, nothing after it starts. |
| `scripts/check-timer-requires.sh` | The signing pass and the 15-minute sweep fail on any tracked or live quadlet with `WantedBy=`, `RequiredBy=` or `UpheldBy=`, and on a missing gate drop-in. |
| `scripts/stack-ready.py diag UNIT [--minutes N]` | A diagnostic pass for one unit (default 60 min, at most 1440), in the operator's runtime directory (mode 0700), which no agent account can write. |

Boot safeties: `/run/ctdc-boot-guard/verified` exists, `/var/lib/ctdc-lockdown/uncommanded-reboot-hold` does not
exist, `/var/lib/ctdc-lockdown/lockdown-active` does not exist, and the signed manifest verifies the gate files. A
lockdown that starts later in a session does not refuse starts at the gate: `lockdown.sh` keeps its own behaviour.

Required databases: `corporatetraveldc-pgsql`, `nextcloud-db`, `corporatetraveldc-pgsql-office` when
`corporatetraveldc-office-enabled.timer` is enabled, and `es-postgres` when its quadlet is installed.

### Enabled extras (operator 2027-01-02)

"A trigger that adds them to the lists ... if they are enabled": `stack-ready.py members --late`, at each boot.

- Office: when `corporatetraveldc-office-enabled.timer` is enabled, the office database joins the databases, and
  the other `ENABLED_UNITS` of `scripts/office-skeleton-ctl.py` join the end of the bring-up. The office timer
  stays as a safety net. It finds the units active.
- Radio: `RADIO_AT_BOOT` (aprs-igate, direwolf, pat, rigctld) lost `[Install]`. Each joins the end of the
  bring-up when every `ConditionPathExists=` path of its quadlet exists. ardopcf and fldigi stay on demand. No
  stack script names a radio or office unit.
- `corporatetraveldc-execstandard-verifier` lost its `[Install]` and joined the order after web.
- Blog: The Executive Standard's stack (executivestandard-website) lost `[Install]` in that repository. The first
  rehearsal of this change found it: the live-quadlet check refused es-postgres, es-artalk and es-newsletter, and
  on 2027-01-01 es-postgres and es-newsletter had started at 06:51:34Z and 06:51:36Z, inside the reboot hold. When
  its quadlet is installed in `~/.config/containers/systemd`, es-postgres joins the databases, and es-artalk, then
  es-newsletter, join the end of the bring-up.

Tests: `tests/scripts/test_stack_ready_gate_20270102.py`, `tests/scripts/test_serial_bringup.py`,
`tests/scripts/test_emcomm_radio.py`, `tests/scripts/test_timer_quadlets_no_boot_start_20270102.py`.

---

---

## Superseded (kept for the record)

Text removed or replaced by the 2026-10-06 verification pass against the live system, kept in its original wording for the chronological record. It is **not** current. The evidence for each correction is in `docs/docs-refresh-2026-10-06/CHANGES-ops.md`.


### Timer `[Unit] Requires=` boot storm — root cause and standing rule

~~**Standing rule: a `.timer` unit must never carry `Requires=` or `Wants=` pointing at its own `.service` in the `[Unit]` section.** The timer→service binding is implicit from the filename (`[Timer] Unit=` defaults to the same basename with `.service`), so the line buys nothing and costs a boot storm. `scripts/check-timer-requires.sh` enforces this.~~


### Timer `[Unit] Requires=` boot storm — root cause and standing rule › The incident (2026-09-05 reboot, ~17:47 EDT)

~~61 of 67 timers carried the line. At `timers.target` (17:48:10) all of them pulled their services in simultaneously. 14 were LLM report-tier skills, so their quadlet `ExecStartPre` hooks also started `corporatetraveldc-llama-report-1` — the deliberately-`disabled`, on-demand report tier — alongside the resident hot and chat tiers. Three llama-servers held ~9.8 GB RSS of 15 GB, forcing hard swap thrashing (~20k blocks/s, run queue 39–62). Load1 hit 43–58 while CPU temperature stayed unremarkable at 65 °C.~~

~~`thermal-ingest-guard.py` trips LOCKDOWN at load1 ≥ 40 and sheds `poller`/`pusher`/`runner` plus all ingest feeds. It did exactly that at 17:57–17:59 — **tearing down the stack that the boot-stagger units had just finished bringing up.** Recovery was impossible without intervention: resume needs load1 < 15 *and* temp < 65 °C held 300 s, and the 14 LLM jobs were grinding at ~1.8 tok/s against a 2-thread server. The platform sat down for ~30 minutes: no alerts, no PWA, no ingest.~~


### Timer `[Unit] Requires=` boot storm — root cause and standing rule › Why the boot-stagger units did not prevent it

~~They worked correctly and are not at fault. `corporatetraveldc-stack-boot-stagger` (19 units) finished 17:56:05 and `corporatetraveldc-boot-stagger` (7 SWIM ingest units, 20 s apart) finished 17:58:16 — both clean.~~

~~The staggers only own units they start themselves. Timer-triggered services are a **separate, uncoordinated activation path** that fires at `timers.target`, *before and during* the staggered sequences, and outside their pacing entirely. The stagger then had its output shed out from under it by the guard. Staggering more of the same set would not have helped; the unstaggered path had to be closed.~~


### Timer `[Unit] Requires=` boot storm — root cause and standing rule › Prior partial diagnosis

~~On 2026-08-30 this exact mechanism was found on **one** timer — `corporatetraveldc-llama-restart.timer` was "self-triggering an unplanned restart the instant the timer unit activated, not just at scheduled fire" (confirmed live; it killed an in-flight `aviation-daily-watch` run). The fix applied was `Requires=` → `Wants=`.~~

~~**That fix was wrong and the finding was never generalized.** `Wants=` is a weaker dependency for *failure propagation* only — it pulls the unit in at start exactly like `Requires=`. `llama-restart.timer` therefore kept firing at every boot, and the other 60 timers were never examined.~~


### Timer `[Unit] Requires=` boot storm — root cause and standing rule › Not the cause: `Persistent=true`

~~The obvious suspect is post-boot catch-up (37 tracked timers set `Persistent=true`). It is not what happened here. `corporatetraveldc-aam-daily-watch.timer` sets `Persistent=false` — explicitly, with a 2026-08-06 comment about avoiding exactly this boot race — yet still fired at 17:48:11, one second after `timers.target`. Only the `Requires=` pull-in explains that.~~

~~`Persistent=true` remains a real but secondary concern: it can still bunch catch-up runs after a long outage. That is worth a separate look, and only `cowork-coord-24h`/`cowork-coord-7d` currently set `RandomizedDelaySec=`.~~
