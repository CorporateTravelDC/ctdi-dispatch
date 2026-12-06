# Host package maintenance (2026-12-06)

Operator 2026-12-06: check for updates every 6 hours, make sure updates are applied at least every 6-7 days, keep
the kernels to current, previous and one rescue, and never let maintenance collide with a relay.

Installed with `sudo config/dnf-host/apply.sh install` (root). Root runs the helper from
`/usr/local/libexec/ctdc/ctdc-dnf-host.py`, never from the checkout. `apply.sh status` shows everything.

## Schedule

| timer | when | what |
|---|---|---|
| `ctdc-dnf-check` | every 6 h | downloads pending updates (no install) and counts them; security updates waiting more than 24 h -> p4, once a day |
| `ctdc-dnf-apply` | daily ~06:20Z | installs updates, unless held (below); a hold is a skipped run, not a failure; a failed install -> p4 |
| `ctdc-dnf-maintain` | daily ~07:50Z | 6-day watchdog, rescue-kernel retention, reboot notice |

The stock `dnf5-automatic.timer` is disabled; `ctdc-dnf-apply` replaces it. `/etc/dnf/automatic.conf` is the tracked
copy: install everything (`upgrade_type = default`), never reboot.

## The hold

The daily apply waits when a relay, rollout or stack refresh is running, when the thermal guard is in lockdown, or when
load1 is at or above the relay gate (the measured baseline + 6, `docs/LOAD_BUDGET.md`). Packages changing under a
running build or test is exactly what it avoids.

## The 6-day watchdog

If no apply has succeeded for 6 days, `maintain` applies now and says so (p4). Only an active relay or rollout holds
it then; load and lockdown do not. So updates land at least every 6-7 days whatever happens.

## Kernels: current, previous, one rescue

- `installonly_limit=2`: each kernel build keeps its newest two versions (the Pi 5 build: current and previous).
- The Pi 4 build is excluded from the kernel repo, so it never returns on a Pi 5.
- The generic kernel is the rescue kernel: the Pi's firmware falls back to its image if the Pi 5 image is missing.
  `maintain` keeps only its newest version and never removes the running kernel.

Why: on 2026-12-06 dnf held three versions of three builds (nine kernels), and the Fedora 45 upgrade was 114 MB short
on `/boot`. The release watcher (`docs/RELEASE_WATCH.md`) also checks `/boot` headroom before each upgrade.

## Reboots

`maintain` notices when updates need a reboot (kernel or core libraries) and says so once per boot (p3). Nothing
reboots on its own: stopping every service needs the operator.

## Other machines

The same pattern for a laptop is the stock `dnf5-automatic.timer` with `apply_updates = yes` and a
`dnf config-manager setopt installonly_limit=2`; the hold and the watchdog are specific to this box.
