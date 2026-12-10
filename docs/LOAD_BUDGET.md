# Load budget (2026-12-06)

Operator 2026-12-06: "a measured load budget, not October's guesses."

## Why

Every load gate on the box was sized in October: relay steps wait below 24, serial bring-up below 18, and the
thermal guard restores shed units below 20 (half its 40 lockdown line). Since then a local language model has become
resident, and the box's normal load1 is 25-29 on four cores (measured 12-06: 3.76 of 4 cores busy, llama 1.54).
On a normal day those gates either waited forever or timed out and went ahead anyway. On 2026-12-06 a 05:34Z
lockdown shed the panel and three ingest units, and two of them stayed down for half an hour because load never
fell below 20. The panel stayed down until it was restarted by hand.

## What changed

- **A measured baseline.** `scripts/load-baseline.py sample` runs every 5 minutes
  (`corporatetraveldc-load-baseline.timer`) and keeps 24 hours of load1 samples with their median and 90th
  percentile in `/var/lib/corporatetraveldc/load-baseline.json`.
- **Gates follow it.** Each gate is the larger of its old default and the baseline plus some headroom, and never
  above its cap. A missing, stale (over 2 h) or thin (under an hour of samples) baseline falls back to the old number.

  | gate | old | now | cap |
  |---|---|---|---|
  | relay steps (`relay-wait-load.sh`) | 24 | median + 6 | 34 |
  | serial bring-up (`lib/serial-bringup.sh`) | 18 | median + 4 | 34 |
  | guard resume (`thermal-ingest-guard.py`) | 20 | median + 3 | lockdown - hysteresis - 1 (36) |

  The lockdown line itself (40) is unchanged. Explicit settings (`RELAY_MAX_LOAD`, `SERIAL_BRINGUP_LOAD_MAX`,
  `THERMAL_GUARD_RESUME_LOAD`) still win.
- ~~**The model is capped at what it uses.** llama's `CPUQuota` goes from 200% to 150%: its measured steady use, so
  replies are not slowed and only bursts are clipped.~~ (corrected 2026-12-07: back to **200%**. The server runs
  `-t 2 -tb 2`, two threads in both phases; at 150% its cgroup was throttled in 63% of periods and prompt eval fell
  to about 2 tok/s, so each call ran longer and held the long lane and the load longer. The 1.54-core figure was
  the throttled use, not the need.)
- **Batch work yields.** `demo-source-refresh` gets `CPUWeight=10`. Its `Nice=19` only ranked threads inside its own
  cgroup; the weight ranks it against everything else.
- **A shed panel stops cleanly.** The runner gets 20 s to exit, and an exit by SIGKILL or SIGTERM during a stop counts
  as a stop (`SuccessExitStatus=137 143`), so a lockdown no longer leaves it "failed".
- **Drift knows what the guard shed.** `check-platform-drift.sh` does not count the runner, ingest-core, ingest-itws or
  ingest-notam as a crash loop while the guard is in lockdown or within 30 minutes of a restore (its own state file
  says which). Outside that window every failure is reported as before.

## Not changed here (a separate decision)

The CPU weights that rank live services against each other: llama 9000, ntfy 9000, SWIM ingest 7500, and the
runner, poller and pusher at 100. They were set on purpose (a waiting human or alert first), but they mean the panel
gets roughly 1/90th of llama's share under contention. Re-ranking them is an operator decision, not part of this patch.

## One baseline, every gate (2026-12-07)

Operator 2026-12-07: every load-aware stopgap on the box follows the measured baseline. Python gates call one helper,
`src/common/load_baseline.py` `baseline_bar(default, headroom, cap)`; shell gates call `scripts/load-baseline.py gate
DEFAULT HEADROOM CAP`, which runs the same function. The bar is `max(default, median_24h + headroom)`, never above
`max(cap, default)`. Each call site's old constant is its `default`: the floor, and the whole answer when the baseline
is missing, stale (over 2 h), thin (under 12 samples), corrupt or unreadable. Nothing is cached: every consumer reads
`/var/lib/corporatetraveldc/load-baseline.json` when it runs, so **a new baseline takes effect at each consumer's next
execution, with no restart.** `LOAD_BASELINE_DISABLE=1` pins every Python consumer to its default.

Rules: light background jobs and pre-flight model gates use the **relay rule** (headroom 6, cap 34); heavier work
(unit starts, rollouts, backfills, replays) the **bring-up rule** (headroom 4, cap 34); a "wait for quiet" check uses
headroom 0 (quiet means at or below normal load).

| consumer | default | rule | read |
|---|---|---|---|
| `scripts/relay-wait-load.sh` (relay steps, demo refresh's ExecStartPre) | 24 | +6, cap 34 | each run |
| `scripts/lib/serial-bringup.sh` (stack boot, guard restore, ingest-feed-ctl) | 18 | +4, cap 34 | each sourcing |
| `scripts/lib/load_gate.sh` floor (serialized rollout hold-before-restart) | 15 | +4, cap 34 | each rollout |
| `scripts/lib/load_gate.sh` ceiling (past the hold, still a real overload) | 30 | +6, cap 36 | each rollout |
| `scripts/stack-refresh.sh` tripwire defer | 15 | +4, cap 34 | each hourly check |
| `src/common/llm.py` pre-flight model load gate (`OLLAMA_PREFLIGHT_LOAD_TARGET`) | 7 | +6, cap 34 | each `generate()` |
| `src/common/platform_sentinels.py` `load_ok` (`CTDC_SENTINEL_MAX_LOAD`) | 24 | +6, cap 34 | each run |
| `scripts/llama-council-responder.py` (`LLAMA_COUNCIL_LOAD_MAX`) | 12 | +6, cap 34 | each run |
| `scripts/handoff-mirror.py` (`HANDOFF_MIRROR_LOAD_MAX` overrides) | 24 | +6, cap 34 | each run |
| `src/ingest/swim_client.py` backlog replay pause (`SWIM_REPLAY_MAX_LOAD`; authority feeds never pause) | 30 | +4, cap 34 | each connection |
| `scripts/scrub-demo-source.py` (`DEMO_SCRUB_MAX_LOAD`) | 24 | +4, cap 34 | each page |
| `scripts/gate-backfill-tdes.py` (`GATE_BACKFILL_MAX_LOAD`) | 24 | +4, cap 34 | each page |
| `scripts/office-skeleton-ctl.py start-enabled` | 24 | +4, cap 34 | each run |
| `scripts/brain-priority-window.py` (both refusals) | 24 | +4, cap 34 | each check |
| blocklist merge hourly check (`LOAD_MAX` in merge.conf) | 20 | +6, cap 34 | each run |
| blocklist merge gravity after a build (`GRAVITY_LOAD_MAX`) | 12 | +4, cap 34 | each build |
| DNS latency guard quiet window (`QUIET_LOAD` in dnslat.conf) | 6 | +0, cap 34 | each window |
| `config/dnf-host/ctdc-dnf-host.py` busy gate | 24 | +6, cap 34 | each run |
| `scripts/thermal-ingest-guard.py` resume bar | 20 | +3, cap lockdown - hysteresis - 1 | each fire |
| `scripts/thermal-ingest-guard.py` soft tier (`THERMAL_GUARD_SOFT_LOAD`) | 30 | +10, cap 38 (and LOCKDOWN - 2) | each fire |

The blocklist merge, DNS latency guard and dnf-host engines are installed on their own under `/usr/local/libexec`
and cannot import the repo, so each carries a short inline copy of the same rule (the baseline file is
world-readable). The thermal guard keeps its own resume formula. Containers read the baseline through their
existing `Volume=/var/lib/corporatetraveldc` mount (ingest, poller and every skill container have it); one without
the mount gets its default.

**What stays absolute.** The LOCKDOWN line (40) and its confirm/immediate rules in the thermal guard never read the
baseline, and every cap above sits below it. `scripts/snapshot-db-manifest.py`'s per-table abort at load1 35 is a
safety bound above every cap and is not moved.

**Model circuit breaker.** `src/common/llm.py`: after `MODEL_CIRCUIT_TIMEOUTS` (2) consecutive timeouts from the
model server in one process, every later `generate()` in that process skips the model (no pre-flight waits, no
request) and the caller gets its deterministic fallback, or the Anthropic step exactly as `allow_anthropic` and
`ANTHROPIC_FALLBACK_ENABLED` already decide. It logs once, "model circuit open after 2 timeouts; remaining calls in
this run use the fallback". A model answer resets the count; a busy slot or connect failure is not a timeout.
`MODEL_CIRCUIT_TIMEOUTS=0` disables it.

## Load tiers and alerts (2026-12-07)

Operator 2026-12-07: tiered load shedding with alerts. The guard runs every 2 minutes; every push goes to its usual
topic through its own push helper. Each tier change is appended to `/var/lib/corporatetraveldc/thermal_ingest_guard_events.jsonl`
(`THERMAL_GUARD_EVENTS`) for the weekly review.

| tier | trips at | effect | clears | push |
|---|---|---|---|---|
| soft | load1 >= max(30, median + 10), cap 38 (never closer than 2 to LOCKDOWN), on 2 cycles in a row; tier 0 only | stops admitting **new** heavy jobs: `scripts/heavy-job-policy.py` queues admissions (`load-soft-tier`) and starts no queued work. Running jobs continue; nothing is stopped | load1 <= the resume bar (max(20, median + 3)) for the resume dwell (300 s) | trip priority 4, clear priority 3 |
| LOCKDOWN | load1 >= 40 on 2 cycles in a row | sheds itws, notam, ingest-core and the runner (authority feeds, poller, pusher, web stay up, live only); supersedes soft | resume rules as before | priority 4 ("shedding has started"); was 5 |
| immediate | one reading >= 52 | LOCKDOWN at once | as LOCKDOWN | priority 4 |
| degraded | any cycle with load1 >= 48 (`THERMAL_GUARD_LOAD_DEGRADED`, absolute) | alert only, naming the tier and what is shed or queued | episode ends after load1 < 44 for the resume dwell; the next crossing alerts again | priority 5, once per episode |

The soft flag lives in the guard's own state file with a `written_at` stamp. `heavy-job-policy.py` honours it only
if the guard wrote its state within 10 minutes, so a stopped guard can never hold the pool. Editing
`heavy-job-policy.py` changes its fingerprint: the pool must be drained before the new version is installed (its
own rule).

**The 40 line stays absolute.** The 2026-12-07 headroom finding, over 262 samples: median 23.3, p90 31.4, p99 40.0,
max 48.2. The box touches 40 about 1% of the time. The line is kept where it is because it protects responsiveness
on four cores (a waiting human, an alert, the authority feeds), not because it is a share of normal load. A bar
that moved with the baseline would let a rising normal erode exactly that margin.

## Weekly baseline review (2026-12-07)

- `scripts/load-baseline.py sample` appends each finished UTC day (median, p90, p99, max, sample count) to
  `/var/lib/corporatetraveldc/load-baseline-history.jsonl` (`LOAD_BASELINE_HISTORY`) on the first sample of the
  next day, keeping 180 days, written atomically.
- `scripts/load-baseline-review.py` runs Mondays 13:40 UTC (`corporatetraveldc-load-baseline-review.timer`,
  `Persistent=true`). It compares the last 7 finished days with the 7 before (median of daily medians, highest
  daily p99), counts the week's soft, LOCKDOWN and degraded episodes from the guard's event log, and pushes at
  priority 3, or 4 when any trigger fires: median moved by 3 or more; p99 within 5 of the LOCKDOWN line; more
  LOCKDOWNs than the week before; any degraded episode; the sampler stale (over 2 h) or under 7 days of history.
  The push lists the bars in force now (relay, bring-up, resume, soft). The same text goes to
  `/var/lib/corporatetraveldc/load-baseline-review.txt` (`LOAD_BASELINE_REVIEW_OUT`) for the EA mirror.
  `--dry-run` prints and writes nothing.

## Heavy-job tiers (operator 2026-12-10)

`config/heavy-job-policy.json` has a top-level `tiers` table and a per-member `tier` (absent = `standard`), the way
the slices carry CPU and memory weights:

| tier | `relay_hold` | `counts_toward_parallel` | `max_interval_s` | members |
|---|---|---|---|---|
| `frequent` | `"maintenance_window"`: a relay waits for the member only while `scripts/maintenance-window-guard.sh --check` passes (`--rolling` for a rolling-mode member); outside the window it never holds a relay | `false`: it takes none of the two heavy slots, so it may run beside the two heavy jobs and beside a relay ("trivial dual running") | 600 | the seven below |
| `standard` | `true`: a relay waits while it runs or is queued and dispatchable now | `true` | none | the other 18 |

- A member may override its tier's hold rule. `personal-notes-import` sets `"relay_hold": false`: it is a 2-minute
  poller and is never waited for, even inside a maintenance window. The guarded land still pauses it for its few
  seconds (`hj_pause`).
- Nothing else is relaxed for the frequent tier. Admission (`ExecCondition`), the 60% host swap budget, the soft load
  tier (queues new admissions), the LOCKDOWN shed and every load gate apply as before. `semantic-compile-daily`,
  `knowledge-graph-compile` and `second-brain-weekly` are much heavier than the pollers (model or compile work, 30 min
  to 2.5 h timeouts), so the soft tier still queues them when load is high. Frequent-tier jobs have their own first-come
  order; they never wait behind, or hold up, the two slot-counted jobs.
- Validation (`scripts/heavy-job-policy.py validate`, also run by `install-heavy-job-policy.py`): any member whose
  timer (OnUnitActiveSec, OnUnitInactiveSec or OnCalendar, drop-ins applied) repeats every 600 s or faster must be
  tiered `frequent`. The frequent tier may also hold slower members. An unknown tier or hold rule, or a `standard`
  tier that does not hold relays or count toward `max_parallel`, is refused when the policy loads.
- `scripts/heavy-job-policy.py relay-hold` prints the members a relay must wait for now, one per line (exit 0), checked
  live: `systemctl --user is-active`, plus the manager's durable queue (only entries dispatchable now: their own
  window open and the soft tier not holding). `status` includes each member's `tier` and `counted_active_jobs`.
  The status snapshot (`/srv/ctdc-handoff/status/status.json`, `heavy_jobs`) carries `tier` on each active job and
  `queued_tiers` for the queue.
- Relays: `scripts/lib/relay-gate.sh` `relay_gate`, the default `gate()` of `scripts/lib/guarded-land.sh`
  (`docs/DEV_RELAY.md` "Guarded land"). It replaces the box stopgap `/srv/ctdc-ea/lib/gate.sh`.

Why: on 2026-12-10 a relay held for 80+ minutes because `personal-notes-import` (OnUnitActiveSec=2min, timeout 300 s)
is almost always running, and the gate waited for every running member, read from a snapshot taken every 5 minutes.
Audit of the 25 members (2026-12-10, timers in `.config/systemd/user`; times ET):

| member | schedule | tier |
|---|---|---|
| personal-notes-import | every 2 min (OnUnitActiveSec=2min) | frequent, never holds |
| research-board-mirror | every 15 min (OnUnitActiveSec=15min) | frequent |
| second-brain-rss | every 2 h at :10 | frequent |
| semantic-compile-daily | 02:52, 06:02, 12:02, 18:02 | frequent |
| knowledge-graph-compile | 00:08, 06:08, 12:08, 18:08 | frequent |
| second-brain-index-scan | daily 04:00 | frequent |
| second-brain-weekly | Mon 04:30 (maintenance window, fixed) | frequent |
| claude-weekly-llama-fallback | 00:00, 06:00, 12:00, 18:00 (host time) | standard |
| entity-tracking-digest | 00:12, 06:12, 12:12, 18:12 | standard |
| retrofit-links | 00:05, 06:05, 12:05, 18:05 (held timer) | standard |
| second-brain-daily | daily 23:45 | standard |
| aam-weekly-watch | Mon 02:00 | standard |
| dispatch-desk-memo | Mon 03:00 | standard |
| weekly-summary | Mon 03:45 | standard |
| second-brain-weekly-dump | Sun 02:00 | standard |
| personal-export-watch | Sat 10:00 | standard |
| executive-protection-daily-watch, aam-daily-watch, aviation-daily-watch, concierge-travel-daily-watch, gig-economy-daily-watch, trains-yachts-daily-watch, disruption-weather-digest, transport-pattern-digest, ep-advance-venues | no timer of their own: `scripts/maintenance-dispatch.sh` (`corporatetraveldc-maintenance-dispatch.timer`, every 20 min at :00/:20/:40) starts each once per operational day, one at a time, inside the rolling quiet window, in `scripts/lib/maintenance-queue.txt` order; the first five can also be started by hand with `scripts/rss-watch-trigger.sh` | standard |

`counts_toward_parallel` is the knob for any later change to which jobs take a heavy slot.

## Relays pause the heavy jobs (2026-12-07, 2026-12-10)

- Operator 2026-12-07: a relay that changes model or load code stops the model-heavy and heavy-job timers at
  runtime, stops and records the running jobs, and restarts everything when it ends, whether it succeeds or fails,
  so the new code takes effect at the next run. A timer that does not catch up missed runs gets its job started
  once. SWIM, the watch chain, DNS and Tailscale are never paused.
- Operator 2026-12-10 (guarded land): every relay that lands code uses the same pause, but only for the moment the
  live checkout fast-forwards to the signed commit; building, testing, the drift check and signing run in a guard
  worktree first. `scripts/heavy-job-policy.py` verifies the manifest on every admit, so an unsigned live tree
  refuses every heavy job (2026-12-10: 1,806 manager restarts at 06:09Z, again at 12:20Z). The library is
  `scripts/lib/guarded-land.sh` (`hj_pause` / `hj_resume`, members from `config/heavy-job-policy.json`); the
  full rule is `docs/DEV_RELAY.md` "Guarded land".
