#!/usr/bin/env python3
"""
thermal-ingest-guard.py -- automatic thermal/CPU-load fallback for SWIM
ingest containers.

Independent of, and does NOT touch, ollama_governor.py (Ollama's own
root-owned thermal SIGSTOP/SIGCONT mechanism at /usr/local/bin/). This
operates one level up, at the ingest-container level, reusing the same
stop/restart primitives as scripts/ingest-feed-ctl.sh (backlog fast-
forward triage included on restart, same as a manual restart would get).
Runs rootless as the corporatetraveldc user via a short-interval
systemd --user timer -- see
systemd/corporatetraveldc-thermal-ingest-guard.{service,timer}. No root
needed: /sys/class/thermal/thermal_zone0/temp is world-readable and
ingest containers are user-level Quadlets.

**CURRENT DESIGN, 2026-10-13 (operator directive): a LOAD guard.**
  - Shed: only load1 >= THERMAL_GUARD_LOAD_LOCKDOWN (40) -> LOCKDOWN (whole stack except web).
    2026-12-03 (operator): except web AND the watch authority chain, which stays up LIVE ONLY:
    the four authority SWIM feeds (fdps, stdds, tfms, tbfm), the poller (it binds queued
    watches) and the pusher (the watch alerts). LOCKDOWN sheds itws, notam, ingest-core and
    the runner. See LOCKDOWN_KEEP_* below.
    Temperature never sheds anything (the 74C tier-1 and 79C LOCKDOWN trips are retired).
  - Resume, after THERMAL_GUARD_RESUME_DWELL_S (300 s): held only while load1 >
    THERMAL_GUARD_HOLD_LOAD (30) or the CPU is above THERMAL_GUARD_HOLD_TEMP_C (75C).
    No lower temperature gate: the old "temp < 65C" resume bar is retired (this box idles
    at 65.0-65.6C with the stack shed, so the 2026-10-13 22:05Z load trip at 41.1 could not
    self-clear with load at 4). Hysteresis applies ONLY after the CPU has gone above 75C:
    the temperature hold then clears below 75 - THERMAL_GUARD_RESUME_TEMP_HYSTERESIS_C (1.0).
  - THERMAL_GUARD_TIER1_TEMP_C / TIER2_TEMP_C / RESUME_TEMP_C in dispatch.env are now ignored.
  - The rollout's own hold-before-restart gate (scripts/lib/load_gate.sh, floor 15) is separate.
  - 2026-12-07 (operator: tiered shedding with alerts). Below LOCKDOWN, a SOFT tier: load1 >= the soft bar
    (common/load_baseline.py: max(30, 24 h median + 10), never above 38 or LOCKDOWN - 2) on two cycles in a row
    sets soft_hold in this guard's state. Nothing is stopped; scripts/heavy-job-policy.py stops admitting and
    dispatching NEW heavy jobs while the flag is fresh (state written within 10 min). It clears once load1 <= the
    resume bar (median + 3 rule) for the resume dwell. Pushes: soft trip priority 4, soft clear 3, LOCKDOWN 4
    ("shedding has started"), and a DEGRADED alert at priority 5, once per episode, when load1 >=
    THERMAL_GUARD_LOAD_DEGRADED (48, absolute) on any cycle; the episode ends after load1 < 44 for the resume
    dwell. Every tier change is appended to GUARD_EVENTS for the weekly review (scripts/load-baseline-review.py).
The history below explains how the earlier thermal tiers came and went.

Added 2026-07-26 after a same-day incident: reseating the Pi into an
Argon ONE case ran hotter than the prior 40+ hours despite argononed's
fan confirmed pinned at its rated max RPM (5000) via a manually-pushed
aggressive fan curve, and manually stopping the five heaviest SWIM
containers (tfms/stdds/fdps/tbfm/itws -- ~68% combined CPU, tfms alone
was 39%) was the single most effective lever available remotely, more
effective than the CPU governor change (performance -> schedutil). This
makes that manual intervention a permanent, tunable, automatic safety
net regardless of what cooling hardware ends up in the case.

Threshold rationale: tier 1 trips at 74C, deliberately BELOW Ollama's
own governor pause point (75-76C, see ollama_governor.py) so ingest load
gets shed proactively and gives the box a chance to avoid an Ollama
pause entirely, rather than only reacting after Ollama has already
frozen. Tier 2 (79C) is the harder fallback if shedding tier 1 alone
isn't enough. Resume (65C, held 5 min) sits below Ollama's own 67.75C
resume point so restoration only happens once things are genuinely
settled, not right as Ollama itself is about to resume and add load
back.

Load-average trigger added 2026-08-11, REDESIGNED 2026-08-23 (operator
directive after a night of real data): the original load1 tiers (10/14,
resume 6.0) were sized against a baseline that turned out to already sit
inside the trip band -- CLAUDE.md's own documented finding is "normal
load with the full stack up is 5-7", i.e. the resume threshold (6.0) was
inside normal noise, not comfortably above it. Confirmed live 2026-08-23:
every real trip on record has been load-driven, never temperature-driven
(see the TEMPERATURE paragraph below), and the 6.0 resume bar made
restoration rare even under genuinely idle conditions, because load1 is
a 1-minute EWMA that lags real state and any ordinary blip re-armed the
full 300s dwell.

New model, load only (temperature is UNCHANGED -- see below): load is
now a single-stage INFORMATIONAL-vs-LOCKDOWN split, not a two-tier
escalation. 15-40 is logged only, never sheds anything (this covers the
entire normal-to-busy range this box actually operates in, including
heavy multi-agent work). >=40 -- roughly 10x a healthy 4-core baseline,
not a marginal reading -- jumps straight to LOCKDOWN.

**Resume bar re-measured 2026-10-03 (incident).** The 2026-08-23 resume
bar of 15 was itself set against a baseline that had since moved: the
thermal-sample CSV (5-min samples, 2026-09-21 -> 2026-10-03, every
ingest container up and healthy throughout) gives load1 p50 13.3 /
p75 16.6 / p90 18.8 / p95 20.4 / max 40.2 over 14 days, daytime p50 13.0,
and only 61% of samples below 15 -- the longest contiguous run below 15
on 2026-10-03 was 45 minutes. One sample >= 40 in 14 days (the trip).
That trip at 15:42 shed all six SWIM feeds, ingest-core, poller, pusher
and runner, load fell straight back into its normal 17-26 band, and the
guard could not restore because 15 is INSIDE healthy operation, not
above it. Resume is now relative to the trip: load1 <
LOCKDOWN * THERMAL_GUARD_RESUME_FRACTION (default 0.5 -> 20, which is
the healthy p95: 94% of all samples qualify), held for the dwell, unless
THERMAL_GUARD_RESUME_LOAD is set explicitly. "Clearly bad" (dwell reset)
stays resume + RESUME_LOAD_HYSTERESIS (23). SERIAL_BRINGUP_LOAD_MAX's
default moved 12 -> 18 (healthy p90) for the same reason: at 12 the
serialized restore sat at its 300 s per-unit cap for nearly every unit
at ordinary daytime load.

**LOCKDOWN, redefined 2026-08-23 (operator directive): "shed everything
in the stack, DDoS-lockdown style -- only localhost (web) survives."**
Not just the ingest feed groups anymore. When LOCKDOWN trips, this stops
ALL SIX real SWIM feeds (fdps/stdds/tfms/tbfm/itws/notam -- notam runs
the AIM/FNS feed, it is a real 6th SWIM feed, not a NOTAM-only
afterthought -- see docs/DATA_SOURCES.md), `ingest-core` (NWWS/Amtrak/
local airspace), `poller`, `pusher`, `runner`. `web` alone stays up, so
/healthz and the API remain observable through the whole event.

2026-08-27 Ollama -> llama.cpp cutover: this no longer stops/starts
ollama.service (see _lockdown_stop_stack()/_lockdown_start_stack() for
the full removal rationale -- Ollama is being fully retired, and this
guard restarting it during LOCKDOWN was silently undoing deliberate
operator shutdowns during migration testing).

This is deliberately more aggressive than the pre-2026-08-23
version, which only ever touched 5 of the 6 SWIM feeds and nothing else
-- the operator's own framing: an emergency this severe (roughly 10x
baseline load, or repeated genuine Ollama-contention fallbacks) calls
for shedding everything that could be contributing, not guessing at
which subset matters. See _lockdown_stop_stack()/_lockdown_start_stack()
below for the actual mechanics.

Ollama-fallback signal, added 2026-08-23, DEMOTED TO INFORMATIONAL-ONLY
2026-08-27 (operator directive, after one night produced ~15 LOCKDOWN
trips, every single one fallback-attributed, real load1 never once near
the 40 lockdown line -- peak_load1 in every trip's own state snapshot
was 4-9). common/llm.py still records an event to LOAD_FALLBACK_LOG
whenever a generate() call fails for a reason attributable to Ollama
being CONTENDED specifically (slot-lock busy, or a timeout talking to an
already-loaded model) -- see _record_load_fallback()'s docstring there
for the exact attribution rule. count_recent_load_fallbacks() still runs
every cycle and the count is still logged (see the main() print()) for
visibility. It no longer triggers LOCKDOWN and no longer blocks resume.
Two structural reasons, not just a bad threshold: (1) shedding the SWIM/
ingest stack does nothing to relieve Ollama contention -- SWIM feeds
never call Ollama at all -- so this was engaging the wrong remedy,
losing hours of real ingest data for zero benefit; (2) the old resume
gate required fallback_count to ALSO drop back under threshold and STAY
there for the full dwell, but a legitimately busy Ollama (real usage,
not a bug) can keep re-arming that dwell clock indefinitely -- exactly
the "stack dead for hours" failure this reversal exists to close. If
Ollama contention itself needs a remedy, the fix belongs on Ollama's own
side (see CPUWeight in systemd/ollama.service.d/20-resource-limits.conf,
raised the same day for the same reason), not on an unrelated ingest
stack that can't fix it.

TEMPERATURE is explicitly UNCHANGED in its own thresholds by this
redesign, but tier 2 (79C) now triggers the SAME full-stack LOCKDOWN
described above, not just a feed shed -- kept consistent with load/
fallback rather than carving out a narrower exception for temperature
specifically. Tier 1 (74C) remains the sole MILD stage, unchanged:
sheds only tier1_feeds (tfms,stdds). Confirmed live 2026-08-23 tier 2
has never once been the thing that actually tripped this guard in the
~6 days of journal history available (peak ever recorded: 71.05C,
comfortably under the 74C tier-1 line), and there's an independent,
auto-ramping PWM fan (see get_fan_rpm()) already providing real-time
thermal regulation underneath this script entirely on its own. Given
that margin, temperature keeps real teeth as the backstop for a
scenario that hasn't happened yet (fan degradation, ambient rise,
future workload growth) rather than being downgraded to informational
too -- unlike load, which this deployment's own data shows was
essentially always the actual, avoidable cause of feed downtime. A new
70-74C band is now logged as informational (approaching the real
trigger, not yet there) purely for visibility -- it changes no
behavior.

Original 2026-08-11 rationale, still why load matters at all: a real
test that day showed the box can be running cool (57-66C, tier=0,
nothing shed) while 1-min load climbs past 17 on 4 cores -- confirmed
via common/llm.py's own pre-flight load-gate comment ("at load ~15
every model, including 1.5B, timed out regardless of size", 2026-08-09)
and a live ollama.service log showing a cold model load losing the CPU
race entirely (6m54s stuck in "waiting for llama-server to become
available", never reaching generation) with temps nowhere near either
thermal tier. Heat and CPU contention are related but not the same
signal. Load values are raw 1-min /proc/loadavg (not normalized
per-core), matching the convention common/llm.py's own
OLLAMA_PREFLIGHT_LOAD_TARGET already uses on this same 4-core box.

Tunables (dispatch.env, all optional -- defaults shown are what's used
if the var is absent or unparsable):
  THERMAL_GUARD_ENABLED=true
  THERMAL_GUARD_TIER1_TEMP_C=74.0
  THERMAL_GUARD_TIER2_TEMP_C=79.0
  THERMAL_GUARD_TEMP_INFO_C=70.0
  THERMAL_GUARD_RESUME_TEMP_C=65.0
  THERMAL_GUARD_LOAD_INFO_MIN=15.0
  THERMAL_GUARD_LOAD_LOCKDOWN=40.0
  THERMAL_GUARD_RESUME_FRACTION=0.5     (resume bar = LOCKDOWN * this, 2026-10-03)
  THERMAL_GUARD_RESUME_LOAD=<unset>     (explicit absolute bar; overrides the fraction)
  THERMAL_GUARD_RESUME_DWELL_S=300
  THERMAL_GUARD_RESUME_TEMP_HYSTERESIS_C=1.0
  THERMAL_GUARD_RESUME_LOAD_HYSTERESIS=3.0
  THERMAL_GUARD_RESTORE_DORMANT_S=600
  THERMAL_GUARD_FALLBACK_TRIGGER_COUNT=2
  THERMAL_GUARD_FALLBACK_WINDOW_S=300

**Restore-aware dormancy (2026-09-06, operator directive).** Twice on
2026-09-06 the guard shed the stack ~2 minutes after it had come back up:
a cold start of all ten units is itself a load storm (SWIM durable-queue
backlog drain at ~30x steady rate, every poller job due at once) and on top
of the LLM baseline that burst crossed load_lockdown -- so the guard was
measuring the restart it had just caused and punishing it, growing the
backlog for the next attempt. Now: for THERMAL_GUARD_RESTORE_DORMANT_S
(default 600 s) after ANY restore -- the guard's own, or an external
`systemctl start` detected by the stale-tier reconcile -- the guard is
dormant: it logs readings and takes no action, neither shedding nor
restoring. Sole exception: temp >= tier2_temp (79C, the hardware backstop)
still trips; load never does while dormant.
  THERMAL_GUARD_TIER1_FEEDS=tfms,stdds
  THERMAL_GUARD_TIER2_FEEDS=fdps,tbfm,itws

**Serialized, load-gated restore (2026-09-06, operator directive,
work-order item 1).** A LOCKDOWN restore used to bring the whole stack back
through ingest-feed-ctl.sh's flat 15 s stagger plus three back-to-back
`systemctl start`s -- itself a restart storm (peak load 40.28 for a flat
restart of this stack that morning). The restore now runs the same
discipline scripts/serialized-rollout.sh proved live the same day (peak
9.61): scripts/lib/serial-bringup.sh brings ONE unit up at a time, in
boot order (SWIM feeds lightest-first, ingest-core, poller, pusher,
runner), samples load1 every 10 s and holds the next unit until that
unit's window has elapsed AND load1 < SERIAL_BRINGUP_LOAD_MAX, hard-capped
per unit at SERIAL_BRINGUP_MAX_WAIT_S. The bash library is called rather
than re-implemented here because the guard already treats bring-up as an
external shell primitive (feed_ctl -> ingest-feed-ctl.sh, _user_unit_ctl
-> systemctl) and one implementation of the gate must serve boot, the
feed CLI and this guard identically. The dormant window above counts
from the moment the LAST unit is up, not from when the restore began.
These knobs are read from dispatch.env and passed through to the library:
  SERIAL_BRINGUP_LOAD_MAX=18            (was 12; healthy p90, 2026-10-03)
  SERIAL_BRINGUP_MIN_WINDOW_S=60
  SERIAL_BRINGUP_MAX_WAIT_S=300
"""
import json
import os
import subprocess
import sys
import time
import urllib.request

LOAD_FALLBACK_LOG = "/var/lib/corporatetraveldc/llm_load_fallback_events.jsonl"

DISPATCH_ENV = "/etc/corporatetraveldc/dispatch.env"
SECRETS_ENV = "/etc/corporatetraveldc/dispatch-secrets.env"
STATE_FILE = "/var/lib/corporatetraveldc/thermal_ingest_guard_state.json"
# 2026-12-07: append-only tier events (soft-trip, soft-clear, lockdown, restore, degraded-start, degraded-end), one
# JSON object per line, read by scripts/load-baseline-review.py. Trimmed to the newest GUARD_EVENTS_KEEP lines.
GUARD_EVENTS = os.environ.get("THERMAL_GUARD_EVENTS", "/var/lib/corporatetraveldc/thermal_ingest_guard_events.jsonl")
GUARD_EVENTS_KEEP = 5000
REPO_SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")
FEED_CTL = "/opt/corporatetraveldc/private/ctdi-dispatch-internal/scripts/ingest-feed-ctl.sh"
SERIAL_BRINGUP = "/opt/corporatetraveldc/private/ctdi-dispatch-internal/scripts/lib/serial-bringup.sh"
THERMAL_ZONE = "/sys/class/thermal/thermal_zone0/temp"
LOG_PREFIX = "thermal-ingest-guard:"

# 2026-08-23 LOCKDOWN redesign -- fixed, not tunable via dispatch.env on
# purpose. "Web survives, nothing else does" was a deliberate operator
# decision, not a default that should be casually overridden the way the
# temp/load thresholds are. ALL_SWIM_FEEDS is the real 6-feed set
# ingest-feed-ctl.sh's "all" target already expands to (fdps, stdds,
# tfms, tbfm, itws, notam -- notam runs the AIM/FNS feed, a real 6th
# SWIM feed, not a NOTAM-only afterthought). LOCKDOWN_USER_UNITS are the
# --user scope containers stopped alongside the feeds; web is
# deliberately absent from this list.
ALL_SWIM_FEEDS = ["fdps", "stdds", "tfms", "tbfm", "itws", "notam"]
# 2026-12-03 (operator): LOCKDOWN keeps the watch authority chain up, live only. On 12-03 the
# guard locked down eight times (about five hours with no FDPS); each restore replayed the
# broker backlog, which pushed load back to 40, and queued watches' plans arrived after their
# aircraft had left. The kept feeds are never load-paused and write no stale unwatched position
# reports (swim_client AUTHORITY_FEEDS / STALE_TRACK_SECONDS), so they stay light; watch pushes
# that report something missing or late carry "possible false positive: SWIM catch-up in
# progress" until FDPS is within 5 min (common.swim_catchup).
LOCKDOWN_KEEP_FEEDS = ["fdps", "stdds", "tfms", "tbfm"]
LOCKDOWN_SHED_FEEDS = [f for f in ALL_SWIM_FEEDS if f not in LOCKDOWN_KEEP_FEEDS]
LOCKDOWN_KEEP_USER_UNITS = ["corporatetraveldc-poller", "corporatetraveldc-pusher"]
LOCKDOWN_USER_UNITS = ["corporatetraveldc-runner"]
# Restore order = boot order (stack-boot-ctl.sh ORDER / ingest-feed-ctl.sh
# LIGHT_ORDER): SWIM feeds lightest-first, ingest-core, then the user units.
# "unit:window" = that unit's minimum window, values from
# serialized-rollout.sh's live run.
LOCKDOWN_RESTORE_INGEST = [
    "corporatetraveldc-ingest-notam", "corporatetraveldc-ingest-itws",
    "corporatetraveldc-ingest-core:90",
]
LOCKDOWN_RESTORE_USER = ["corporatetraveldc-runner:90"]
# Kept units are started (never restarted) on restore, and only if one is down for another reason.
LOCKDOWN_RESTORE_KEPT = [
    "corporatetraveldc-ingest-tbfm", "corporatetraveldc-ingest-tfms",
    "corporatetraveldc-ingest-stdds", "corporatetraveldc-ingest-fdps:90",
    "corporatetraveldc-poller:180", "corporatetraveldc-pusher",
]


def _parse_env_file(path):
    out = {}
    try:
        with open(path) as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip()
    except FileNotFoundError:
        pass
    return out


LOAD_BASELINE_STATE = os.environ.get("LOAD_BASELINE_STATE", "/var/lib/corporatetraveldc/load-baseline.json")


def _baseline_resume(fraction_bar, load_lockdown, hysteresis, now=None):
    """The resume bar from the measured baseline (scripts/load-baseline.py): max(fraction bar, median_24h + 3),
    capped at lockdown - hysteresis - 1. Missing, stale (> 2 h) or thin (< 12 samples) baseline -> the fraction bar."""
    try:
        with open(LOAD_BASELINE_STATE) as f:
            st = json.load(f)
        med = st.get("median_24h")
        age = (now if now is not None else time.time()) - float(st.get("updated_at", 0))
        if med is None or age > 7200 or int(st.get("count", 0)) < 12:
            return fraction_bar
        return min(load_lockdown - hysteresis - 1.0, max(fraction_bar, float(med) + 3.0))
    except (OSError, ValueError, TypeError):
        return fraction_bar


def _cfg():
    env = {}
    env.update(_parse_env_file(DISPATCH_ENV))
    env.update(_parse_env_file(SECRETS_ENV))
    return env


def _bool(v, default):
    if v is None or v == "":
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


def _float(v, default):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def get_temp_c():
    with open(THERMAL_ZONE) as f:
        return float(f.read().strip()) / 1000.0


def get_load1():
    """Raw 1-min load average, or None (never raises) if unreadable."""
    try:
        with open("/proc/loadavg") as f:
            return float(f.read().split()[0])
    except (OSError, ValueError, IndexError):
        return None


def get_fan_rpm():
    """Reads the real cooling fan by hwmon NAME ("pwmfan"), not a fixed
    hwmonN path -- numbering shifts once the dead gpio-fan overlay (Argon
    ONE leftover, always-max-duty, no physical fan attached) is removed
    from /boot/config.txt and the box reboots. Returns None if unreadable."""
    try:
        for entry in os.listdir("/sys/class/hwmon"):
            hw = f"/sys/class/hwmon/{entry}"
            try:
                with open(f"{hw}/name") as f:
                    if f.read().strip() != "pwmfan":
                        continue
                with open(f"{hw}/fan1_input") as f:
                    return int(f.read().strip())
            except (FileNotFoundError, ValueError):
                continue
    except FileNotFoundError:
        pass
    return None


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {"tier": 0, "below_resume_since": None}


def save_state(state):
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    tmp = STATE_FILE + ".tmp"
    # 2026-12-07: written_at lets a reader (heavy-job-policy.py) ignore a stale soft hold.
    with open(tmp, "w") as f:
        json.dump({**state, "written_at": time.time()}, f)
    os.replace(tmp, STATE_FILE)


# Keys that survive the whole-dict state rewrites at a trip, a restore or an external reconcile: the degraded
# episode is independent of the tier (2026-12-07).
_CARRY_KEYS = ("degraded_active", "degraded_at", "degraded_below_since")


def _carry(state):
    return {k: state[k] for k in _CARRY_KEYS if k in state}


def guard_event(kind, **fields):
    """Append one tier event to GUARD_EVENTS. Best-effort, never raises."""
    try:
        os.makedirs(os.path.dirname(GUARD_EVENTS) or ".", exist_ok=True)
        with open(GUARD_EVENTS, "a") as f:
            f.write(json.dumps({"ts": round(time.time(), 1), "kind": kind, **fields}) + "\n")
        if os.path.getsize(GUARD_EVENTS) > 512 * 1024:
            with open(GUARD_EVENTS) as f:
                lines = f.readlines()[-GUARD_EVENTS_KEEP:]
            tmp = GUARD_EVENTS + ".tmp"
            with open(tmp, "w") as f:
                f.writelines(lines)
            os.replace(tmp, GUARD_EVENTS)
    except Exception:
        pass


def soft_bar(default, load_lockdown):
    """The soft-tier bar, read each cycle: max(default, 24 h median + 10), never above 38 and never closer than 2 to
    the LOCKDOWN line (common/load_baseline.py). Falls back to min(default, lockdown - 2); never raises."""
    cap = min(38.0, load_lockdown - 2.0)
    try:
        if REPO_SRC not in sys.path:
            sys.path.insert(0, REPO_SRC)
        from common.load_baseline import baseline_bar
        return min(cap, baseline_bar(default, 10.0, cap))
    except Exception:
        return min(cap, default)


def _serial_env(cfg):
    """Environment for a serial-bringup child: the SERIAL_BRINGUP_* knobs
    from dispatch.env (this process does not source it) on top of our own.

    Observe-only thermal monitor (operator decision 2026-09-06): while the
    serialized restore runs, this guard's timer cannot fire, so the library
    reads the CPU temp at every sample and logs a WARNING at/above our
    tier-2 threshold -- it never acts on it (that stays this guard's job,
    on its next fire). Forward tier-2 so both use the same number."""
    env = dict(os.environ)
    cfg = cfg or {}
    env.setdefault("SERIAL_BRINGUP_TEMP_WARN_C",
                   str(int(_float(cfg.get("THERMAL_GUARD_TIER2_TEMP_C"), 79.0))))
    env.update({k: v for k, v in cfg.items() if k.startswith("SERIAL_BRINGUP_")})
    return env


def _serial_budget(cfg, n_units):
    """Wall-clock budget for a serial bring-up of n units: per unit, the
    library's pre-start hold and post-start window are each capped at
    SERIAL_BRINGUP_MAX_WAIT_S, so 2*cap per unit is the true worst case."""
    cap = _float((cfg or {}).get("SERIAL_BRINGUP_MAX_WAIT_S"), 300)
    return int(n_units * 2 * cap + 60)


def feed_ctl(action, target, cfg=None):
    # Timeout must cover ingest-feed-ctl.sh's own staggered restart timing
    # (default 15s between each unit) plus real per-container start/stop
    # time, not just a flat guess. A flat 60s undercounted a 5-feed restart
    # (4 staggers alone = 60s) and caused the restart command to be killed
    # mid-batch on 2026-07-28, leaving itws down after an otherwise-clean
    # Tier 2 resume. Scale with target count instead.
    if target in ("all", "core"):
        n = 7 if target == "all" else 1
    else:
        n = len(target.split(","))
    budget = max(60, (n - 1) * 15 + n * 25)
    if action in ("start", "restart"):
        # 2026-09-06: start/restart are serialized + load-gated inside
        # ingest-feed-ctl.sh now (scripts/lib/serial-bringup.sh), so the
        # budget scales with the library's per-unit cap, and its per-unit
        # spike annotations go to our journal instead of being discarded.
        budget = max(budget, _serial_budget(cfg, n))
        sys.stdout.flush()  # keep our journal lines ordered before the child's
        try:
            subprocess.run(
                [FEED_CTL, action, target],
                check=False, text=True, timeout=budget, env=_serial_env(cfg),
            )
        except Exception as e:
            print(f"{LOG_PREFIX} feed_ctl {action} {target} did not finish cleanly: {e}")
        return
    subprocess.run(
        [FEED_CTL, action, target],
        check=False, capture_output=True, text=True, timeout=budget,
    )


def _serial_bringup(cfg, action, units):
    """Bring `units` (name[:window] specs, in order) up ONE at a time,
    load-gated, via scripts/lib/serial-bringup.sh -- output flows to the
    journal (that is the point: baseline/peak/end per unit). Best-effort,
    never raises; verification happens separately via
    _lockdown_stack_down_list(), same discipline as _user_unit_ctl()."""
    sys.stdout.flush()  # keep our journal lines ordered before the child's
    try:
        subprocess.run(
            [SERIAL_BRINGUP, action] + list(units),
            check=False, text=True, timeout=_serial_budget(cfg, len(units)),
            env=_serial_env(cfg),
        )
    except Exception as e:
        print(f"{LOG_PREFIX} serial bring-up ({action} {' '.join(units)}) did not finish cleanly: {e}")


def _feed_is_active(feed):
    """True if the given ingest feed's systemd --user unit is active."""
    try:
        r = subprocess.run(
            ["systemctl", "--user", "is-active", f"corporatetraveldc-ingest-{feed}.service"],
            check=False, capture_output=True, text=True, timeout=10,
        )
        return r.stdout.strip() == "active"
    except Exception:
        return False


def _user_unit_ctl(action, unit):
    """Stop/start/restart a --user scope systemd unit directly -- for the
    non-ingest members of LOCKDOWN_USER_UNITS (poller/pusher/runner).
    Best-effort, generous timeout, never raises -- matches feed_ctl()'s
    own fire-and-forget discipline (verification happens separately via
    _user_unit_is_active(), same pattern as _feed_is_active())."""
    try:
        subprocess.run(
            ["systemctl", "--user", action, f"{unit}.service"],
            check=False, capture_output=True, text=True, timeout=30,
        )
    except Exception:
        pass


def _user_unit_is_active(unit):
    try:
        r = subprocess.run(
            ["systemctl", "--user", "is-active", f"{unit}.service"],
            check=False, capture_output=True, text=True, timeout=10,
        )
        return r.stdout.strip() == "active"
    except Exception:
        return False


def _lockdown_stop_stack():
    """LOCKDOWN, 2026-08-23 redesign: shed the entire stack except web --
    all six real SWIM feeds, ingest-core, poller, pusher, runner (2026-12-03:
    except the LOCKDOWN_KEEP_* authority chain, which stays up). See the
    module docstring's LOCKDOWN paragraph for the "only localhost
    survives" rationale.

    2026-08-27 Ollama -> llama.cpp cutover: this no longer touches
    ollama.service at all (previously stopped/started it here via
    _ollama_ctl(), removed along with that function and _ollama_is_active()
    below). Ollama is being fully retired -- LOCKDOWN controlling it was
    silently undoing a deliberate `systemctl stop ollama.service` done for
    migration testing, since this guard has no way to distinguish
    "Ollama down because the operator wants it off" from "Ollama down
    because LOCKDOWN shed it." The corporatetraveldc-llama-hot/chat/
    report-* services are NOT included in LOCKDOWN_USER_UNITS either --
    they are permanent, always-resident, and (hot especially) must
    survive exactly the kind of event LOCKDOWN responds to, not be shed
    by it."""
    # 2026-12-03: the authority feeds, poller and pusher stay up (LOCKDOWN_KEEP_*).
    feed_ctl("stop", ",".join(LOCKDOWN_SHED_FEEDS))   # itws, notam
    feed_ctl("stop", "core")  # NWWS-OI / Amtrak / local airspace
    for unit in LOCKDOWN_USER_UNITS:
        _user_unit_ctl("stop", unit)


def _lockdown_start_stack(cfg):
    """2026-09-06: serialized, load-gated, in boot order (see the module
    docstring's "Serialized, load-gated restore" paragraph). Was
    feed_ctl("restart","all") + feed_ctl("restart","core") + three flat
    starts. Same actions as before per unit -- restart for the ingest
    units, start for poller/pusher/runner -- one unit at a time."""
    kept_down = [u for u in LOCKDOWN_RESTORE_KEPT if not _user_unit_is_active(u.split(":")[0])]
    if kept_down:
        _serial_bringup(cfg, "start", kept_down)
    _serial_bringup(cfg, "restart", LOCKDOWN_RESTORE_INGEST)
    _serial_bringup(cfg, "start", LOCKDOWN_RESTORE_USER)


def _lockdown_stack_down_list():
    """Everything in the LOCKDOWN scope that is NOT currently active --
    used both to verify a restart actually worked (empty list = clean)
    and by _reconcile_stale_tier's caller-adjacent checks. Named units,
    not booleans, so a RESTORE FAILED alert can say exactly what's still
    down instead of a generic failure."""
    down = [f"ingest-{f}" for f in ALL_SWIM_FEEDS if not _feed_is_active(f)]
    if not _feed_is_active("core"):
        down.append("ingest-core")
    down += [u for u in LOCKDOWN_KEEP_USER_UNITS + LOCKDOWN_USER_UNITS if not _user_unit_is_active(u)]
    return down


def _reconcile_stale_tier(tier, tier1_feeds, tier2_feeds):
    """Correct a stale persisted tier after a host reboot.

    A reboot brings every enabled Quadlet back up regardless of what tier
    this guard last recorded (podman/systemd don't know about our JSON
    state file). Confirmed live 2026-07-26: after the Argon->DIY case
    swap + reboot, all 7 ingest containers came back up normally, but
    thermal_ingest_guard_state.json still said tier=2 from before the
    reboot -- which then silently blocked BOTH the trip logic (tier<2/
    tier<1 checks skip because tier was already "2") AND the resume logic
    (temp wasn't below resume_temp yet), leaving the guard inert instead
    of either shedding or restoring correctly. If the feeds implied by the
    persisted tier are actually running, the tier is stale -- reset to 0
    so this run's trip/resume logic evaluates fresh against the real
    container state instead of trusting last-known bookkeeping blindly.
    """
    if tier <= 0:
        return tier
    check_feeds = [f.strip() for f in tier1_feeds.split(",") if f.strip()]
    if tier >= 2:
        # 2026-08-23: tier 2 is now LOCKDOWN (see module docstring) --
        # implies ALL six SWIM feeds plus ingest-core down, not just the
        # old tier1_feeds+tier2_feeds pair. Checking only the old pair
        # here would let a stale tier=2 with a real ingest-notam or
        # ingest-core sitting active go undetected.
        # 2026-12-03: only the SHED feeds -- the kept authority feeds run through a LOCKDOWN.
        check_feeds = list(LOCKDOWN_SHED_FEEDS) + ["core"]
    # Fixed 2026-07-27: was all(...) -- required EVERY tier-implicated feed
    # to be running before treating the tier as stale. That silently broke
    # in exactly the case this function exists for: an external intervention
    # (a manual `systemctl start` bypassing feed_ctl/this guard's own state
    # tracking -- e.g. a cooldown-restore script) brought most feeds back up
    # while one unrelated feed (itws) stayed down for its own separate
    # reason. all() then never matched, tier stayed stuck at 2 forever, and
    # since the trip logic only fires on tier<N transitions, the guard could
    # neither re-shed (tier already "2") nor resume (temp never held below
    # resume_temp long enough) -- fully inert in both directions while temps
    # climbed. any() is the correct invariant: if tier=N is accurate, NONE of
    # the N-implicated feeds should be running; if even one is up, the
    # record is stale regardless of what any other feed is doing.
    active_feeds = [f for f in check_feeds if _feed_is_active(f)]
    if active_feeds:
        print(f"{LOG_PREFIX} stale tier={tier} detected ({','.join(active_feeds)} actually running) -- resetting to 0")
        return 0
    return tier


def _host_ntfy_base(cfg):
    """NTFY_URL in dispatch.env is written for pasta:--map-gw CONTAINERS
    (host.containers.internal alias) -- this script runs directly on the
    host, where that alias doesn't resolve to anything. ntfy publishes on
    all interfaces (see ntfy.container PublishPort), so the host reaches
    it over loopback on the same port NTFY_URL specifies."""
    base = cfg.get("NTFY_URL", "http://host.containers.internal:2586")
    port = base.rsplit(":", 1)[-1]
    return f"http://127.0.0.1:{port}"


def ntfy_alert(cfg, message, title, priority=4):
    base = _host_ntfy_base(cfg)
    token = cfg.get("NTFY_TOKEN", "").split(":")[0]
    url = f"{base}/ops-health"
    req = urllib.request.Request(url, data=message.encode("utf-8"), method="POST")
    req.add_header("Content-Type", "text/plain; charset=utf-8")
    req.add_header("X-Priority", str(priority))
    req.add_header("X-Title", title)
    req.add_header("X-Tags", "thermometer,warning")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        urllib.request.urlopen(req, timeout=10)
    except Exception as e:
        print(f"{LOG_PREFIX} ntfy push failed (non-fatal): {e}")


# Retention for LOAD_FALLBACK_LOG -- generously wider than any real
# fallback_window_s so a rewritten/lowered tunable doesn't lose data it
# should still be able to see, but bounded so the file can't grow forever.
_FALLBACK_LOG_RETENTION_S = 3600.0


def count_recent_load_fallbacks(window_s):
    """Count load-attributed llm.py fallback events within the last
    window_s seconds, and prune anything older than
    _FALLBACK_LOG_RETENTION_S while we're already reading the file (same
    file, no separate cron needed). Never raises -- an unreadable/missing
    log just means zero events, not a crash of the whole guard cycle."""
    now = time.time()
    kept = []
    count = 0
    try:
        with open(LOAD_FALLBACK_LOG) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                    ts = float(ev["ts"])
                except (json.JSONDecodeError, KeyError, TypeError, ValueError):
                    continue
                if now - ts <= _FALLBACK_LOG_RETENTION_S:
                    kept.append(line)
                if now - ts <= window_s:
                    count += 1
    except FileNotFoundError:
        return 0

    try:
        tmp = LOAD_FALLBACK_LOG + ".tmp"
        with open(tmp, "w") as f:
            for line in kept:
                f.write(line + "\n")
        os.replace(tmp, LOAD_FALLBACK_LOG)
    except Exception:
        pass  # pruning is best-effort; the count above is already computed

    return count


_CYCLE = {}


def main():
    cfg = _cfg()
    if not _bool(cfg.get("THERMAL_GUARD_ENABLED"), True):
        return
    _CYCLE.clear()
    try:
        _cycle(cfg)
    finally:
        if "load1" in _CYCLE:
            degraded_step(cfg, _CYCLE["load1"], _CYCLE["resume_dwell"], tier1_feeds=_CYCLE.get("tier1_feeds", ""))


def degraded_step(cfg, load1, resume_dwell, now=None, tier1_feeds=""):
    """2026-12-07: one priority-5 push per episode when load1 >= THERMAL_GUARD_LOAD_DEGRADED (48, absolute) on any
    cycle, sent after this cycle's shed decision so it can say what is shed or queued. The episode ends after
    load1 < THERMAL_GUARD_LOAD_DEGRADED_CLEAR (44) for the resume dwell; the next crossing alerts again."""
    if load1 is None:
        return
    now = time.time() if now is None else now
    bar = _float(cfg.get("THERMAL_GUARD_LOAD_DEGRADED"), 48.0)
    clear = _float(cfg.get("THERMAL_GUARD_LOAD_DEGRADED_CLEAR"), 44.0)
    state = load_state()
    if not state.get("degraded_active"):
        if load1 < bar:
            return
        tier = int(state.get("tier") or 0)
        shed = ("itws, notam, ingest-core and the runner (authority feeds, poller, pusher and web stay up)"
                if tier >= 2 else (tier1_feeds or "the tier 1 feeds") if tier == 1 else "nothing yet")
        queued = "new heavy jobs (soft tier)" if state.get("soft_hold") else "nothing"
        state.update(degraded_active=True, degraded_at=now, degraded_below_since=None)
        save_state(state)
        guard_event("degraded-start", load1=load1, tier=tier)
        ntfy_alert(cfg, f"The system is entering a load-induced degraded state: load {load1:.1f} (bar {bar:.0f}), "
                        f"tier {tier}. Shed: {shed}. Queued: {queued}.",
                   "Load Guard -- DEGRADED", priority=5)
        print(f"{LOG_PREFIX} DEGRADED: load1 {load1:.2f} >= {bar:.0f} (tier {tier})")
        return
    if load1 < clear:
        since = state.get("degraded_below_since") or now
        state["degraded_below_since"] = since
        if now - float(since) >= resume_dwell:
            state.update(degraded_active=False, degraded_below_since=None)
            guard_event("degraded-end", load1=load1)
            print(f"{LOG_PREFIX} degraded episode over: load1 {load1:.2f} < {clear:.0f} for {resume_dwell:.0f}s")
    else:
        state["degraded_below_since"] = None
    save_state(state)


def soft_step(cfg, state, load1, load_lockdown, resume_load, resume_dwell, now):
    """2026-12-07: the soft tier, tier 0 only. Trips (soft_hold) on two cycles in a row at or above soft_bar();
    stops nothing -- heavy-job-policy.py queues new heavy jobs while the flag is fresh. Clears after load1 <=
    resume_load for resume_dwell. Saves the state every cycle so its written_at stays fresh while held."""
    bar = soft_bar(_float(cfg.get("THERMAL_GUARD_SOFT_LOAD"), 30.0), load_lockdown)
    if not state.get("soft_hold"):
        if load1 is not None and load1 >= bar:
            first = state.get("soft_over_since")
            if first is None or now - float(first) > 2.5 * 120:
                state["soft_over_since"] = now
                print(f"{LOG_PREFIX} load1 {load1:.2f} >= soft bar {bar:.1f} once -- soft tier if the next cycle agrees")
            else:
                state.update(soft_hold=True, soft_since=now, soft_bar=bar, soft_below_since=None,
                             soft_over_since=None)
                guard_event("soft-trip", load1=load1, bar=bar)
                ntfy_alert(cfg, f"Soft load tier: new heavy jobs are queued, nothing stopped. load {load1:.1f}, "
                                f"bar {bar:.1f}. Clears after load1 <= {resume_load:.1f} for {resume_dwell:.0f}s.",
                           "Load Guard -- soft tier", priority=4)
                print(f"{LOG_PREFIX} SOFT tier: load1 {load1:.2f} >= {bar:.1f} twice -- new heavy jobs queued")
        else:
            state["soft_over_since"] = None
    elif load1 is None or load1 <= resume_load:
        since = state.get("soft_below_since") or now
        state["soft_below_since"] = since
        if now - float(since) >= resume_dwell:
            held_s = now - float(state.get("soft_since") or now)
            for k in ("soft_hold", "soft_since", "soft_bar", "soft_below_since", "soft_over_since"):
                state.pop(k, None)
            guard_event("soft-clear", load1=load1)
            load_txt = "n/a" if load1 is None else f"{load1:.1f}"
            ntfy_alert(cfg, f"Soft load tier cleared: load {load_txt} held at or below {resume_load:.1f} for "
                            f"{resume_dwell:.0f}s; heavy jobs are admitted again (held {held_s / 60:.0f} min).",
                       "Load Guard -- soft tier cleared", priority=3)
            print(f"{LOG_PREFIX} soft tier cleared at load1 {load_txt}")
    else:
        state["soft_below_since"] = None
    save_state(state)


def _cycle(cfg):

    tier1_temp = _float(cfg.get("THERMAL_GUARD_TIER1_TEMP_C"), 74.0)
    tier2_temp = _float(cfg.get("THERMAL_GUARD_TIER2_TEMP_C"), 79.0)
    temp_info_c = _float(cfg.get("THERMAL_GUARD_TEMP_INFO_C"), 70.0)
    resume_temp = _float(cfg.get("THERMAL_GUARD_RESUME_TEMP_C"), 65.0)
    load_info_min = _float(cfg.get("THERMAL_GUARD_LOAD_INFO_MIN"), 15.0)
    load_lockdown = _float(cfg.get("THERMAL_GUARD_LOAD_LOCKDOWN"), 40.0)
    # 2026-10-03: resume is RELATIVE to the trip by default -- half the
    # LOCKDOWN bar (20 at the default 40) -- and only an explicit
    # THERMAL_GUARD_RESUME_LOAD in dispatch.env overrides it. The old fixed
    # 15 sat below the median of healthy operation (see the threshold
    # rationale in the module docstring), so a trip could not self-clear.
    resume_fraction = _float(cfg.get("THERMAL_GUARD_RESUME_FRACTION"), 0.5)
    # 2026-12-06 (load budget): the fraction alone (0.5 x 40 = 20) sat below this box's normal load (25-29 with the
    # local model resident), so a lockdown's shed units waited for a quiet that never came. The default is now
    # max(fraction bar, 24 h median + 3), never closer than hysteresis + 1 below the lockdown line.
    resume_load_hysteresis_cfg = _float(cfg.get("THERMAL_GUARD_RESUME_LOAD_HYSTERESIS"), 3.0)
    resume_load = _float(cfg.get("THERMAL_GUARD_RESUME_LOAD"),
                         _baseline_resume(load_lockdown * resume_fraction, load_lockdown, resume_load_hysteresis_cfg))
    resume_dwell = _float(cfg.get("THERMAL_GUARD_RESUME_DWELL_S"), 300)
    # 2026-10-13: the only resume holds (see the module docstring's CURRENT DESIGN).
    hold_load = _float(cfg.get("THERMAL_GUARD_HOLD_LOAD"), 30.0)
    hold_temp = _float(cfg.get("THERMAL_GUARD_HOLD_TEMP_C"), 75.0)
    resume_temp_hysteresis = _float(cfg.get("THERMAL_GUARD_RESUME_TEMP_HYSTERESIS_C"), 1.0)
    resume_load_hysteresis = _float(cfg.get("THERMAL_GUARD_RESUME_LOAD_HYSTERESIS"), 3.0)
    fallback_trigger_count = int(_float(cfg.get("THERMAL_GUARD_FALLBACK_TRIGGER_COUNT"), 2))
    fallback_window_s = _float(cfg.get("THERMAL_GUARD_FALLBACK_WINDOW_S"), 300)
    restore_dormant_s = _float(cfg.get("THERMAL_GUARD_RESTORE_DORMANT_S"), 600)
    tier1_feeds = cfg.get("THERMAL_GUARD_TIER1_FEEDS", "tfms,stdds")
    tier2_feeds = cfg.get("THERMAL_GUARD_TIER2_FEEDS", "fdps,tbfm,itws")

    temp = get_temp_c()
    load1 = get_load1()
    _CYCLE.update(load1=load1, resume_dwell=resume_dwell, tier1_feeds=tier1_feeds)
    load_str = f"{load1:.2f}" if load1 is not None else "n/a"
    fan_rpm = get_fan_rpm()
    fan_str = f"{fan_rpm}rpm" if fan_rpm is not None else "n/a"
    fallback_count = count_recent_load_fallbacks(fallback_window_s)
    state = load_state()
    now = time.time()
    tier = state.get("tier", 0)
    tier = _reconcile_stale_tier(tier, tier1_feeds, tier2_feeds)
    if tier != state.get("tier", 0):
        # 2026-09-06: an external restart (operator `systemctl start`, a
        # cooldown script, a reboot) IS a restore for dormancy purposes --
        # the cold-start burst is identical whoever issued the start. Stamp
        # restored_at here so the dormant window below covers it; before
        # this the reconcile dropped the field and the guard re-shed the
        # stack two minutes after a manual restart (2026-09-06 11:23 EDT).
        state = {**_carry(state), "tier": tier, "below_resume_since": None,
                 "restored_at": now, "restored_via": "external"}
        save_state(state)

    print(f"{LOG_PREFIX} temp={temp:.2f}C load1={load_str} tier={tier} fan={fan_str} "
          f"fallbacks={fallback_count}/{fallback_window_s:.0f}s")

    # Restore-aware dormancy (2026-09-06, operator directive; see module
    # docstring): within restore_dormant_s of ANY restore, observe only.
    # The hardware backstop (temp >= tier2_temp) is the single exception.
    restored_at = state.get("restored_at")
    if restored_at and 0 <= now - restored_at < restore_dormant_s and temp < tier2_temp:
        print(f"{LOG_PREFIX} DORMANT: restored {now - restored_at:.0f}s ago "
              f"(via {state.get('restored_via', 'guard')}, window {restore_dormant_s:.0f}s) "
              f"-- observing only, no shed/restore evaluated this cycle")
        return

    # 2026-08-23 redesign: temperature keeps its original two-stage real
    # trigger (see the module docstring for why -- it's never actually
    # been the cause of a trip in this box's history, but keeps real
    # teeth as an unattended-hardware backstop). Load collapses to a
    # single real trigger (lockdown, >= load_lockdown).
    #
    # 2026-08-27 (operator directive, REVERSAL of the 2026-08-23
    # fallback-count trigger): demoted to informational-only after a
    # single night produced ~15 LOCKDOWN trips, every one of them
    # fallback-attributed -- confirmed live, every state snapshot's
    # peak_load1 at shed time was 4-9, nowhere near load_lockdown (40).
    # Two structural problems, not just a bad threshold: (1) shedding the
    # SWIM/ingest stack does nothing to relieve Ollama contention -- SWIM
    # feeds never call Ollama -- so this trigger was engaging the wrong
    # remedy for a problem it structurally cannot fix, taking down hours
    # of real ingest data as collateral damage for zero benefit; (2) the
    # resume gate required fallback_count to ALSO drop back under
    # threshold and STAY there for the full dwell, but a legitimately busy
    # Ollama (real usage, not a bug) can keep re-arming that dwell clock
    # indefinitely, which is exactly the "stack dead for hours" failure
    # mode this reversal exists to close. fallback_count is still computed
    # and logged every cycle for visibility -- see the print() below --
    # it just no longer shreds the ingest stack or blocks recovery.
    # 2026-10-13 (operator directive): temperature never sheds. It only holds a resume
    # while the CPU is above hold_temp (see the resume branch below).
    temp2_trip = False
    temp1_trip = False
    load_lockdown_trip = load1 is not None and load1 >= load_lockdown
    # 2026-12-03 (operator: root-cause the lockdowns): a LOCKDOWN on load needs load1 >= 40 on two
    # cycles in a row (this timer runs every 120 s), or one reading at THERMAL_GUARD_LOAD_IMMEDIATE
    # (52) or more. Five of the eight 12-03 trips came from a single reading after a sub-32 one
    # (04:37Z 27 -> 45, 08:12Z 28 -> 46, 13:12Z 31 -> 40, 15:03Z 26 -> 42, 16:12Z 26 -> 40): one
    # top-of-hour burst, then a ~45 min outage and a replay that set off the next trip.
    load_immediate = _float(cfg.get("THERMAL_GUARD_LOAD_IMMEDIATE"), 52.0)
    if tier < 2 and load_lockdown_trip and load1 < load_immediate:
        first = state.get("load_over_since")
        if first is None or now - float(first) > 2.5 * 120:
            state["load_over_since"] = now
            save_state(state)
            print(f"{LOG_PREFIX} load1 {load_str} >= {load_lockdown:.0f} once -- LOCKDOWN only if the next "
                  f"cycle reads it again (or {load_immediate:.0f}+ now)")
            load_lockdown_trip = False
    elif state.get("load_over_since") is not None and not load_lockdown_trip:
        state["load_over_since"] = None
        save_state(state)

    # Informational-only bands -- log for visibility, never shed anything.
    # Deliberately no ntfy push here: these bands cover this box's entire
    # normal-to-busy operating range (confirmed 2026-08-23 against real
    # history), so an alert on every 2-minute cycle spent in them would
    # just be noise, unlike the real trip/restore events below.
    if tier == 0:
        if temp >= hold_temp:
            print(f"{LOG_PREFIX} INFO: temp {temp:.1f}C above {hold_temp:.0f}C -- logged only "
                  f"(temperature never sheds; it holds a LOCKDOWN resume)")
        if load1 is not None and load_info_min <= load1 < load_lockdown:
            print(f"{LOG_PREFIX} INFO: load1 {load_str} in watch band "
                  f"[{load_info_min:.0f}-{load_lockdown:.0f}) -- normal-to-busy range, no action")

    if tier < 2 and (temp2_trip or load_lockdown_trip):
        # 2026-08-23: LOCKDOWN sheds the whole stack (see module docstring
        # and _lockdown_stop_stack()) -- not just the feed groups anymore.
        _lockdown_stop_stack()
        reason = " and ".join(
            r for r, hit in (
                (f"{temp:.1f}C", temp2_trip),
                (f"load {load_str}", load_lockdown_trip),
            ) if hit
        )
        # 2026-08-16: operator directive -- every real trip tonight has
        # been load, not temperature (box stayed well under trip temp the
        # whole time), but every alert said "Thermal Guard" regardless,
        # making it impossible to tell a genuine "I'm cooking" thermal
        # event (the actual prior incident this guard exists for) apart
        # from ordinary load-driven shedding at a glance. Title now
        # reflects what ACTUALLY tripped it, not a fixed "Thermal" label.
        # 2026-08-27: "Ollama-contention" removed as a possible cause here
        # -- fallback_count no longer triggers LOCKDOWN, see the trigger
        # comment above.
        causes = [c for c, hit in (("Thermal", temp2_trip), ("Load", load_lockdown_trip)) if hit]
        guard_label = "+".join(causes) + " Guard"
        save_state({**_carry(state), "tier": 2, "below_resume_since": None, "shed_at": now,
                     "peak_temp": temp, "peak_load1": load1, "peak_fan_rpm": fan_rpm,
                     "guard_label": guard_label})
        ntfy_alert(
            cfg,
            f"LOCKDOWN: shedding has started -- {reason} (fan {fan_str}). Stopped itws, notam, ingest-core and "
            f"the runner; "
            f"FDPS, TBFM, TFMS, STDDS, the poller and the pusher stay up (live only) with web. "
            f"Resumes after {resume_dwell:.0f}s with load1 <= {hold_load:.0f} "
            f"(held while the CPU is above {hold_temp:.0f}C).",
            f"{guard_label} -- LOCKDOWN shed", priority=4,   # 2026-12-07: 5 is the degraded alert
        )
        guard_event("lockdown", load1=load1, reason=reason)
        print(f"{LOG_PREFIX} tripped LOCKDOWN ({reason}) fan={fan_str}")
        return

    if tier < 1 and temp1_trip:
        # Load no longer participates here -- see module docstring. A
        # sub-lockdown load reading (15-40) is informational only; load
        # only ever causes a shed via the full lockdown branch above.
        feed_ctl("stop", tier1_feeds)
        guard_label = "Thermal Guard"
        save_state({**_carry(state), "tier": 1, "below_resume_since": None, "shed_at": now,
                     "peak_temp": temp, "peak_load1": load1, "peak_fan_rpm": fan_rpm,
                     "guard_label": guard_label})
        ntfy_alert(
            cfg,
            f"TIER 1: {temp:.1f}C (fan {fan_str}) -- stopped {tier1_feeds} to cut CPU load.",
            f"{guard_label} -- TIER 1 shed", priority=4,
        )
        print(f"{LOG_PREFIX} tripped tier 1 ({temp:.1f}C) fan={fan_str}")
        return

    if tier == 0:
        soft_step(cfg, state, load1, load_lockdown, resume_load, resume_dwell, now)
        return

    if tier > 0:
        # Resume requires temp and load to have recovered -- a cool box
        # still under heavy load, or a loaded-down box still hot, should
        # not restore feeds just because the other signal cleared.
        #
        # 2026-08-27 (operator directive, REVERSAL): fallback_ok removed
        # from this gate -- see the trigger-side comment above for the
        # full rationale. A legitimately busy Ollama could keep
        # fallback_count re-arming indefinitely, holding the whole ingest
        # stack down for hours after temp/load had already recovered.
        # fallback_count no longer blocks recovery, only load and temp do.
        # 2026-10-13 (operator directive): no lower temperature gate. The temperature hold
        # engages only above hold_temp and, once engaged, clears below hold_temp minus the
        # hysteresis; load holds above hold_load.
        if temp > hold_temp:
            state["temp_hold"] = True
        elif state.get("temp_hold") and temp < hold_temp - resume_temp_hysteresis:
            state["temp_hold"] = False
        temp_ok = not state.get("temp_hold")
        load_ok = load1 is None or load1 <= hold_load
        if temp_ok and load_ok:
            below_since = state.get("below_resume_since") or now
            state["below_resume_since"] = below_since
            if now - below_since >= resume_dwell:
                # 2026-08-21: verify the restart actually worked before
                # declaring victory, rather than trusting feed_ctl()'s
                # discarded exit code. Root-caused 2026-08-21: a real
                # ~4h08m clean window produced zero fresh flight_events
                # writes because a restart call had silently failed and
                # nothing downstream ever checked. Give podman a moment
                # to actually start things, then verify for real.
                # 2026-08-23: tier 1 (mild, temp-only) still just restores
                # tier1_feeds the original way; tier 2 is now LOCKDOWN and
                # restores the WHOLE stack via _lockdown_start_stack(),
                # verified via _lockdown_stack_down_list().
                # 2026-09-06: both restores are serialized + load-gated
                # (scripts/lib/serial-bringup.sh) and can take many
                # minutes; `now` is stale by the time they return.
                if tier == 1:
                    restored_desc = tier1_feeds
                    feed_ctl("restart", tier1_feeds, cfg)
                    time.sleep(5)
                    restored_feeds = [f.strip() for f in tier1_feeds.split(",") if f.strip()]
                    failed = [f for f in restored_feeds if not _feed_is_active(f)]
                else:
                    restored_desc = "the shed units (itws, notam, ingest-core, runner; the authority feeds, poller and pusher stayed up)"
                    _lockdown_start_stack(cfg)
                    time.sleep(5)
                    failed = _lockdown_stack_down_list()
                restore_done = time.time()
                guard_label = state.get("guard_label", "Thermal/Load Guard")
                if failed:
                    ntfy_alert(
                        cfg,
                        f"Restart command ran but {','.join(failed)} did NOT come back "
                        f"up (verified via systemctl is-active). Conditions are fine "
                        f"({temp:.1f}C / load {load_str}) -- this is a real failure, not a "
                        f"thermal/load condition. Will retry restart next cycle.",
                        f"{guard_label} -- RESTORE FAILED", priority=5,
                    )
                    print(f"{LOG_PREFIX} restore FAILED for {failed} at {temp:.2f}C load={load_str}")
                    # Don't reset tier/below_resume_since -- conditions are
                    # still fine, so the next cycle retries the restart
                    # immediately rather than silently sitting shed.
                else:
                    # 2026-08-16: match the trip alert's label (temp vs load
                    # vs both), not a hardcoded "Thermal" -- see the
                    # trip-side comment above. Falls back to the generic
                    # label only for a state file written before this field
                    # existed.
                    ntfy_alert(
                        cfg,
                        f"{temp:.1f}C / load {load_str} held at load1 <= {hold_load:.0f} "
                        f"(CPU not above {hold_temp:.0f}C) for {resume_dwell:.0f}s -- restored {restored_desc} "
                        f"(verified active).",
                        f"{guard_label} -- restored", priority=3,
                    )
                    print(f"{LOG_PREFIX} restored ({restored_desc}) at {temp:.2f}C load={load_str}")
                    # restored_at (2026-08-27): lets scheduled-ingest-restart.sh
                    # (an independent memory-threshold watchdog on the same
                    # ingest containers) skip its own restart checks for a
                    # short grace period right after a guard-triggered
                    # restore -- a fresh restart's own reconnect/backlog
                    # burst can spike memory% briefly, and without this that
                    # watchdog can't tell "just restarted by the other
                    # guard" from "genuinely leaking," triggering a second,
                    # compounding restart on top of the first. See that
                    # script's own GUARD_GRACE_SECS check.
                    # 2026-09-06: stamped when the LAST unit is up, not when
                    # the restore began -- the serialized bring-up can run
                    # for many minutes, and the dormant window
                    # (THERMAL_GUARD_RESTORE_DORMANT_S) must cover the
                    # settle-in of the final unit, not expire mid-sequence.
                    state = {**_carry(state), "tier": 0, "below_resume_since": None,
                             "restored_at": restore_done, "restored_via": "guard"}
                    guard_event("restore", load1=load1)
            save_state(state)
        elif state.get("below_resume_since") is not None:
            # 2026-09-04 (operator directive, real incident): only reset
            # the dwell clock on a CLEARLY bad reading, not a boundary-
            # touch blip. Confirmed live: temp oscillated 63.90 -> 64.45
            # -> 65.00 -> 64.45C across four consecutive 2-min cycles: the
            # single 65.00C reading (== resume_temp, failing the strict
            # `< resume_temp` check by sensor noise, not a real reheat)
            # wiped out 8 minutes of already-accumulated dwell time,
            # extending a real outage to 26+ minutes with load genuinely
            # fine (9-14) almost the entire time. A blip that's close to
            # the threshold now freezes the dwell clock (doesn't advance,
            # doesn't reset) instead of zeroing it -- only a reading
            # clearly past resume_temp/resume_load (+ hysteresis margin)
            # counts as a genuine reheat/reload and resets progress.
            # 2026-10-13: a temperature hold (CPU went above hold_temp) resets the dwell;
            # load resets it only when clearly past hold_load + its hysteresis.
            temp_clearly_bad = bool(state.get("temp_hold"))
            load_clearly_bad = load1 is not None and load1 >= hold_load + resume_load_hysteresis
            if temp_clearly_bad or load_clearly_bad:
                state["below_resume_since"] = None
            save_state(state)
        else:
            save_state(state)


if __name__ == "__main__":
    main()
