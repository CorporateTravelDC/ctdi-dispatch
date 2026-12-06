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
- **The model is capped at what it uses.** llama's `CPUQuota` goes from 200% to 150%: its measured steady use, so
  replies are not slowed and only bursts are clipped.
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
