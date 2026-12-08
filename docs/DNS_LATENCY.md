# DNS latency under load

**The target (operator, 2026-11-28):** the worst cached lookup through Pi-hole stays within **10 ms of the quiet
baseline**, and never goes **above 20 ms** in total, however busy the box is.

**What it covers:** answers Pi-hole or Unbound can give from cache. That includes stale answers, which Unbound serves
straight away while it refreshes them (`serve-expired`, `prefetch`). **What it can't cover:**
- A name the box has never seen. That needs a real round trip to the internet's DNS servers, typically 15–35 ms here.
- The client's own path to the box. A phone on 5G over Tailscale adds about 100–400 ms before a lookup reaches Pi-hole,
  measured 2026-11-28.

## How it works

| Part | What it does |
|---|---|
| **`dns.slice`** | Pi-hole and Unbound run in their own slice at the root, `CPUWeight=1000` / `IOWeight=1000`, against `system.slice` and `user.slice` at 100. DNS needs little CPU, so when it does want some it gets it straight away. (`Nice` would not do this: it only ranks threads inside one cgroup.) |
| **The guard** (`ctdc-dnslat-guard.service`) | Every 15 s it times 20 cached lookups through Pi-hole. If the worst one is over `min(baseline + 10, 20)` ms in two windows in a row, it steps the model server's cgroup one rung down a ladder. After 20 healthy windows (about 5 minutes) it steps back up. |
| **The ladder** | 1: `cpu.weight` 100 (from 9000). 2: weight 10 and 1.5 cores. 3: weight 10 and 1 core. Rung 0 is the model server's own values, which are restored whenever the guard stops. It never stops anything. |
| **The baseline** | The median worst lookup of windows taken while load is below 6 or, if higher, the box's measured 24 h median load (2026-12-07, `docs/LOAD_BUDGET.md`; at 25-29 idle a fixed 6 never saw a quiet window). Until there is one, 3 ms. |
| **The notice** | If even rung 3 doesn't hold the target, a quiet push goes out, at most once an hour. |

The model server keeps its high weight (9000) the rest of the time, so it stays responsive when an alert is waiting on
it. The guard takes CPU from it only while DNS is over target.

## Commands

```
sudo config/dns-latency/apply.sh install --move-dns   # once; restarts Pi-hole and Unbound (about a second)
sudo config/dns-latency/apply.sh probe                # one timed window, printed
sudo config/dns-latency/apply.sh status               # slices, the guard, its last report and rung changes
sudo config/dns-latency/apply.sh set CAP_MS=20        # any key in /etc/ctdc-dnslat/dnslat.conf
sudo config/dns-latency/apply.sh remove               # the guard stops and restores the model server's values
```

Measured before the change (2026-11-28, 200 cached lookups at load 22): p50 0 ms, p95 3 ms, p99 7 ms. At load 30,
single lookups reached 19–35 ms. That is what this guards against.
