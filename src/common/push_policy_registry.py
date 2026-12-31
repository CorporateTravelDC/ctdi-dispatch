"""Push parity lock: the registry (2026-11-04, operator directive).

Every push that reaches ntfy, in every vertical, current and future, is
decided by common.push_policy against this registry: priority 4, priority 3,
or suppressed (kept in history, no push). Aviation is the benchmark; every
other vertical runs at aviation parity unless its row below says otherwise.

  VERTICALS   one row per vertical: parity = "benchmark" (aviation only) |
              "at-parity" | "defined-break" (needs `reason`) |
              "target-parity" (needs `target_date`). A vertical missing from
              this table is treated as at-parity.
  THRESHOLDS  the aviation benchmark values. A vertical may override one by
              name in its own `thresholds`; anything it does not override is
              aviation's.
  KINDS       (vertical, kind) -> Rule. A kind may also be a family prefix
              ending in "*" (oooi_*, acars_*, inbound_*, *_tail_change).

Classes (see push_policy.decide for the exact algorithm):
  milestone   p4 the first time its identity is seen; unchanged -> suppressed
  change      first sighting at `first`; a declared time moving by at least
              its threshold, or an identity field changing -> p4 (or
              `on_threshold`); a smaller move that changes the 5-minute bucket
              -> `below_threshold` (p3); unchanged -> suppressed
  status      `first` (p3) the first time its identity is seen; unchanged ->
              suppressed
  ops         p4 on a state change; unchanged -> suppressed, except a declared
              still-active heartbeat (p3) once per `heartbeat_min`
  approval    always sent, never suppressed, priority at least 4
A requested priority of 5 (VIP/POTUS) always passes through unchanged.
"""
from __future__ import annotations

from dataclasses import dataclass, field

POLICY_VERSION = "2026-11-04.1"

PARITY_VALUES = ("benchmark", "at-parity", "defined-break", "target-parity")
CLASSES = ("milestone", "change", "status", "ops", "approval")

# Aviation benchmark (operator-approved 2026-11-04).
THRESHOLDS: dict[str, float] = {
    "eta_move_min": 10.0,        # runway ETA move that is news (p4)
    "edct_move_min": 10.0,       # EDCT / release-time move (p4)
    "time_move_min": 10.0,       # any other declared time (airline OOOI, train delay)
    "time_bucket_min": 5.0,      # smaller moves count only when they change this bucket
    "mit_tighten": 5.0,          # miles-in-trail tightened by at least this (p4)
    "past_grace_min": 5.0,       # an ETA this far in the past while not airborne is stale
    "heartbeat_min": 60.0,       # ops still-active reminder period
    # 2026-12-24 (operator): nationwide flow alerts (common.flow_alerts) -- a program change worth a push, the EDCT
    # count/delay steps per control element, the per-element gap, staleness, and the digest size
    "program_end_move_min": 15.0,   # a GS/GDP end time moved by at least this
    "program_delay_step_min": 15.0, # a GDP average delay moved by at least this
    "edct_count_step": 15.0,        # EDCT flights at an element rose by at least this since its last push
    "edct_avg_step_min": 15.0,      # average EDCT delay rose by at least this
    "edct_max_step_min": 30.0,      # maximum EDCT delay rose by at least this
    "edct_min_gap_min": 30.0,       # at most one rising push per element in this period
    "edct_stale_min": 180.0,        # statistics older than this = no current EDCTs at the element
    "flow_digest_over": 6.0,        # more notices than this due at once -> one digest push
}

VERTICALS: dict[str, dict] = {
    "aviation": {"parity": "benchmark", "entry_type": "flight",
                 "topics": ("flight-alerts", "dispatch", "bellwether-alerts", "dispatch-ops",
                            "dispatch-debriefs", "flight-debriefs")},
    "rail": {"parity": "at-parity", "entry_type": "train", "topics": ("train-alerts",)},
    "maritime": {"parity": "at-parity", "entry_type": "vessel", "topics": ("vessel-alerts",)},
    "uas": {"parity": "at-parity", "entry_type": "drone", "topics": ("drone-alerts",)},
    "weather": {"parity": "at-parity", "topics": ("weather", "wx-alerts", "itws", "nws")},
    "nas": {"parity": "at-parity", "topics": ("cps", "nas", "tfms", "tbfm", "nasinfra-alerts", "tfms-alerts")},
    "vip_tfr": {"parity": "at-parity", "topics": ("tfr-alert", "vip-tfr")},
    "platform_ops": {"parity": "at-parity", "topics": ("ops-health", "ops", "integrity")},
    "approvals": {"parity": "defined-break", "topics": ("approval-gate",),
                  "reason": "a human must see every approval or security request: never "
                            "suppressed, never below priority 4"},
    "agents": {"parity": "at-parity", "topics": ("board", "agents", "second-brain")},
}

ENTRY_TYPE_VERTICAL = {v["entry_type"]: k for k, v in VERTICALS.items() if v.get("entry_type")}


@dataclass(frozen=True)
class Rule:
    cls: str
    identity: tuple = ()            # detail keys whose value is the event's identity
    sub: tuple = ()                 # detail keys naming an independent slot (first non-empty wins)
    times: tuple = ()               # detail keys holding times compared by threshold
    threshold: str = "time_move_min"
    first: int | None = None        # priority on first sighting (class default when None)
    on_threshold: int = 4
    below_threshold: int | None = 3
    extractor: str | None = None    # named value extractor in push_policy (e.g. "tbfm_runway_eta")
    require_time: bool = False      # no usable time -> never fires (keeps the last value)
    past_while_ground: bool = False # time already in the past while not airborne -> suppressed
    downgrade_if: tuple = ()        # truthy detail key -> priority 3 instead of 4
    heartbeat: bool = False         # ops: still-active reminder allowed
    generic_identity: bool = False  # status: identity = the whole normalized detail
    note: str = ""


_M = lambda **kw: Rule("milestone", **kw)          # noqa: E731
_S = lambda **kw: Rule("status", **{"first": 3, **kw})    # noqa: E731
_SG = lambda **kw: Rule("status", **{"first": 3, "generic_identity": True, **kw})  # noqa: E731

KINDS: dict[tuple[str, str], Rule] = {
    # ── aviation: OOOI milestones ────────────────────────────────────────────
    ("aviation", "oooi_*"): _M(identity=("phase",)),
    ("aviation", "oooi_in_inferred"): _S(note="inferred, never asserted"),
    ("aviation", "oooi_seeded_at_add"): _S(identity=("phase",)),
    ("aviation", "smes_oooi"): _M(identity=("phase", "event")),
    ("aviation", "tdes_departure"): _M(),
    ("aviation", "tfms_departure"): _M(downgrade_if=("estimated",)),
    ("aviation", "tfms_arrival"): _M(downgrade_if=("estimated",)),
    # 2026-11-27: FDPS actual OFF/ON (DH, HV, NU, IH merge records), only after the OOOI authority gate accepts them
    ("aviation", "fdps_off"): _M(),
    ("aviation", "fdps_on"): _M(),
    ("aviation", "acars_out"): _M(),
    ("aviation", "acars_off"): _M(),
    ("aviation", "acars_on"): _M(),
    ("aviation", "acars_in"): _M(),
    ("aviation", "acars_diversion"): _M(),
    ("aviation", "acars_tfr_area"): _S(first=4, generic_identity=True),
    ("aviation", "acars_*"): _SG(),
    # ── aviation: cancellations, diversions, tails ───────────────────────────
    ("aviation", "fdps_cancelled"): _M(),
    # 2026-12-06 (operator): a TFMS cancel for a leg FDPS shows flying is held to p3 (held_flying); a
    # later cancel without that evidence is a new identity and still pages p4.
    ("aviation", "tfms_flight_plan_cancellation"): _M(identity=("held_flying",), downgrade_if=("held_flying",)),
    ("aviation", "diversion"): _M(identity=("destination", "new_destination", "alternate")),
    ("aviation", "fdps_destination_change"): _M(identity=("destination", "new_destination")),
    ("aviation", "*_tail_change"): _M(identity=("new_hex",)),
    ("aviation", "fdps_tail_change"): _M(identity=("new_hex",)),
    ("aviation", "*_tail_change_rejected"): _S(identity=("candidate_hex",)),
    ("aviation", "fdps_tail_change_rejected"): _S(identity=("candidate_hex",)),
    ("aviation", "identity_resolved"): _S(identity=("hex_id",)),
    # 2026-11-18 (operator, UA4006 SAV-IAD): a watch added before the day's plan exists is
    # QUEUED for tail confirmation (shared.pending_identity). One push per state per watch
    # (the entry id carries the ET date, so the slot is callsign + date + state).
    ("aviation", "identity_queued"): _S(identity=("state", "occurrence")),
    ("aviation", "identity_still_pending"): _S(first=4, identity=("state", "occurrence")),
    # 2026-11-21 (operator): this leg's plan was listed after the watch was queued; the tail is still
    # queued. One push per watch and occurrence, carrying the proposed departure.
    ("aviation", "identity_plan_filed"): _S(identity=("state", "occurrence")),
    ("aviation", "identity_expired_no_plan"): _S(identity=("state", "occurrence")),
    # 2026-12-03 (operator): a second SWIM feed for every watched aircraft -- TFMS says this queued
    # leg has departed while its tail is still queued. Awareness, once per watch and occurrence.
    ("aviation", "identity_tracked_swim"): _S(identity=("state", "occurrence")),
    ("aviation", "identity_mismatch"): _SG(),
    ("aviation", "identity_mismatch_reg"): _SG(),
    ("aviation", "atc_callsign_relink"): _SG(),
    # ── aviation: inbound aircraft (where's my inbound) ──────────────────────
    ("aviation", "inbound_late_beyond_turn"): _M(identity=("inbound",)),
    ("aviation", "inbound_diverted"): _M(identity=("inbound",)),
    ("aviation", "inbound_cancelled"): _M(identity=("inbound",)),
    ("aviation", "inbound_*"): _S(identity=("inbound",)),
    ("aviation", "departure_overdue"): _S(first=4, identity=("scheduled_departure",)),
    # 2026-11-18 (ASH4006): no same-day FDPS plan by departure / airborne without one.
    # p4 once per state; identity = the state, so the airborne step fires once more.
    ("aviation", "fdps_plan_missing_predeparture"): _S(first=4, identity=("state",)),
    # 2026-11-18 ground-stop tripwire: a GS/GDP in effect at a watched leg's airport, once per program
    ("aviation", "ground_stop_watched_leg"): _S(first=4, identity=("program_id",)),
    # ── aviation: ETA, release times, restrictions ───────────────────────────
    ("aviation", "tbfm_sequenced"): Rule("change", extractor="tbfm_runway_eta", threshold="eta_move_min",
                                         first=4, require_time=True, past_while_ground=True,
                                         note="semantic key = runway ETA bucketed, never wording; "
                                              "first usable ETA -> p4"),
    ("aviation", "tfms_edct"): Rule("change", identity=("cancelled",), times=("edct",),
                                    threshold="edct_move_min", first=4),
    ("aviation", "tdls_clearance"): Rule("change", identity=("clearance_type",), times=("edct",),
                                         threshold="edct_move_min", first=3),
    # 2026-11-19 (operator: TFDM precedes SFDPS before departure; common.tfdm_authority). The
    # TFDM path also sends fdps_plan_missing_predeparture with the same state, so the poller
    # guard and TFDM share one slot. EDCT stays tfms_edct (TTP documents carry no EDCT).
    ("aviation", "tfdm_awaiting_clearance"): _S(first=4, identity=("state",)),
    ("aviation", "tfdm_tmi"): _S(first=4, identity=("tmi",)),
    ("aviation", "tfdm_apreq_release"): _S(first=4, identity=("release",)),
    # 2026-12-14 (operator): TFDM predictedGateConflict on a watched arrival; predicted p4, cleared p3.
    ("aviation", "tfdm_gate_conflict"): _S(first=4, identity=("state",)),
    ("aviation", "tfms_tmi"): _S(identity=("fca_id", "fca_name"), sub=("fca_id", "fca_name"),
                                 note="first assignment p3; re-sends suppressed"),
    ("aviation", "tfms_tmi_update"): _SG(sub=("tmi_id", "tmiId", "fca_id")),
    ("aviation", "tfms_reroute"): _SG(),
    ("aviation", "tfms_amendment"): _SG(),
    ("aviation", "tfms_flight_route"): _SG(),
    # 2026-12-09: an airborne/unknown TFMS diversion (tfms_parser) is a p4 milestone, once per new destination.
    ("aviation", "tfms_diversion"): _M(identity=("diversion_kind", "destination", "star_name", "arrival_fix")),
    # 2026-11-27 (SWIM parser spec): flightPlanInformation fires only when the filed SID/STAR/transitions or
    # arrival fix change for the leg; the ETA goes to flight_ooooi_times, not to a push.
    ("aviation", "tfms_flight_plan_info"): _S(identity=("gufi", "sid_name", "dp_transition_fix", "star_name",
                                                        "star_transition_fix", "arrival_fix"),
                                              note="filed route change; diversions page via tfms_flight_route"),
    ("aviation", "tfms_flight_create"): _SG(),
    ("aviation", "tfms_flight_schedule_activate"): _SG(),
    ("aviation", "tfms_oceanic_report"): _SG(),
    ("aviation", "tfms_ooooi"): Rule("change", times=("airlineOutTime", "airlineOffTime",
                                                      "airlineOnTime", "airlineInTime"),
                                     threshold="time_move_min", first=3, on_threshold=3,
                                     below_threshold=None,
                                     note="airline estimates: informative, never p4"),
    ("aviation", "fdps_status"): _S(identity=("status",)),
    ("aviation", "fdps_fh"): _SG(),
    ("aviation", "fdps_cl"): _SG(),
    ("aviation", "gate_assignment"): _SG(sub=("slot",)),
    # ── aviation: approach / track notes ─────────────────────────────────────
    # 2026-12-09 (operator): the TFMS inbound check (fires once per leg, normally 10-25 min out) is p4 on
    # its own; the FDPS/meter-fix approach notes stay p3.
    ("aviation", "tfms_track_approach"): _S(first=4),
    ("aviation", "fdps_th_approach"): _S(),
    ("aviation", "fdps_th_meterfix_approach"): _S(identity=("meter_fix",)),
    ("aviation", "watchlist_proximity"): _S(),
    # ── rail ─────────────────────────────────────────────────────────────────
    ("rail", "train_sweep"): Rule("change", identity=("state",), times=("delay_min",),
                                  threshold="time_move_min", first=4,
                                  note="delay_min is minutes, compared like a time"),
    # ── maritime ─────────────────────────────────────────────────────────────
    ("maritime", "vessel_position"): _S(note="position only, like ADS-B: never a milestone"),
    # ── NAS programs (wired in P2: ntfy_push callers pass kind=) ─────────────
    ("nas", "program_new"): _M(identity=("program_id",), note="new GS/GDP at a watched origin or destination "
                                                              "(common.flow_alerts)"),
    ("nas", "program_mit"): Rule("change", identity=("program_id",), times=(),
                                 extractor="mit_value", threshold="mit_tighten", first=3),
    ("nas", "program_status"): _SG(sub=("program_id",)),
    # 2026-12-24 (operator): nationwide flow alerts (common.flow_alerts) on tfms-alerts. program_new = a watched
    # airport's new GS/GDP; program_status = every change and end, and the nationwide tier's start (p3). EDCTs are
    # counted per control element, never per flight: a start, each rise past its step, the end.
    # The airport's tier (common.airport_priority) picks the kind: dc_metro / learned use the *_high kinds (p4).
    ("nas", "program_status_high"): _SG(first=4, sub=("program_id",)),
    ("nas", "edct_element_high"): _S(first=4, identity=("element", "episode", "step")),
    ("nas", "edct_element"): _S(first=3, identity=("element", "episode", "step")),
    ("nas", "edct_element_end"): _S(first=2, identity=("element", "episode")),
    ("nas", "flow_digest"): _S(first=3, identity=("digest",)),
    # a ground delay program blanket ("CDM DELAY ADJUSTMENT", common.tmi_adjust), sent through common.reconcile_alert
    # on the same topic: one per advisory, quiet windows held, and its end
    ("nas", "tmi_delay_adjustment"): _S(first=3, identity=("state", "key", "day")),
    ("nas", "tmi_delay_adjustment_high"): _S(first=4, identity=("state", "key", "day")),
    ("nas", "tmi_delay_adjustment_end"): _S(first=2, identity=("state", "key", "day")),
    # ── approvals / security (defined break) ─────────────────────────────────
    ("approvals", "*"): Rule("approval"),
    # ── platform ops ─────────────────────────────────────────────────────────
    ("platform_ops", "state"): Rule("ops", identity=("state",), heartbeat=True),
    # 2026-11-18 platform-side sentinels (common/platform_sentinels.py): they run on the box so they
    # keep working through an agent-side lapse. One push per state; a new day / episode re-arms.
    ("platform_ops", "plan_coverage_step"): _S(first=4, identity=("state", "day")),
    ("platform_ops", "artcc_first_drop"): _S(first=4, identity=("state", "day")),
    ("platform_ops", "ground_stop_wide"): Rule("ops", identity=("state",),
                                               note="wide on / cleared; hysteresis in ground_stop_tripwire"),
    # 2026-12-08: equipment-coded stops at several facilities (watch p3 at 2, cluster p4 at 3), once per
    # level per episode; the 11-13 national stop's lead signal
    ("platform_ops", "equipment_watch"): _S(first=3, identity=("level", "episode")),
    ("platform_ops", "equipment_cluster"): _S(first=4, identity=("level", "episode")),
    # agent-lapse escalation: nudge (p2) at 6 h, email (p3) at 12 h, escalate (p4) at 24 h -- once each
    # per silence episode (the episode is the account's last-activity time)
    ("platform_ops", "agent_lapse_nudge"): _S(first=2, identity=("stage", "episode")),
    ("platform_ops", "agent_lapse_email"): _S(first=3, identity=("stage", "episode")),
    ("platform_ops", "agent_lapse_escalate"): _S(first=4, identity=("stage", "episode")),
    # a device's release key locked by scripts/device-release-gate.py (no response, or a refused signature), and the
    # firewall's notices (re-login hold, device gone, lockdown). 2026-12-30: identity = host AND event; with host alone
    # every notice after the first one ever was suppressed as unchanged (a re-login hold went to the board only).
    ("platform_ops", "device_release_locked"): _S(first=1, identity=("host", "event")),
    # 2026-12-30 (operator): an agent asked to exclude a name, now from the sanctions feed (2026-12-31,
    # pihole.sanctions.exclude.add); p4 and emailed, once per request
    ("platform_ops", "pihole_sanctions_exception"): _S(first=4, identity=("request",)),
    # 2026-12-31 (operator): agent slice changes over the caps wait for a human's GPG-signed approval; one push and
    # email per batch (common/slice_overcap.notify_new).
    ("platform_ops", "slice_overcap"): _S(first=4, identity=("batch",)),
    # 2026-12-22 (operator): the LADD intake watcher (scripts/ladd-intake-watch.sh), counts only; one push per run
    ("platform_ops", "ladd_intake_ok"): _S(first=3, identity=("state", "run")),
    ("platform_ops", "ladd_intake_fail"): _S(first=4, identity=("state", "run")),
    ("platform_ops", "ladd_intake_wait"): _S(first=3, identity=("state", "run")),
    # 2026-12-23 (operator): the off-box backup sync held for a signature (scripts/backup/sync_gate.py push_if_due):
    # p4, one per 12 h slot of the hold (the slot is the identity, so each slot pushes once); p5 after 24 h passes
    # as hot. And the heads-up about 24 h before a signature lapses, once per signature.
    ("platform_ops", "backup_sync_held"): _S(first=4, identity=("state", "since", "slot")),
    ("platform_ops", "backup_sync_lapsing"): _S(first=4, identity=("state", "part", "id")),
    # vault master sentinel (scripts/vault-master-promote.py sentinel, 2026-12-23): a master or the box's scheduled-
    # task registry is behind its filed contributions by more than 7 days; once a day, outside the quiet windows
    ("platform_ops", "vault_master_lag"): _S(first=3, identity=("state", "day")),
    # a ledger-promote request waits for a signature (scripts/vault-master-promote.py, 2026-12-23): once per batch per
    # day through common.reconcile_alert (push + email, quiet windows held), and its resolved notice
    ("platform_ops", "ledger_promote_request"): _S(first=3, identity=("state", "key", "day")),
    # an operator-approved spec change went live, or one waits (scripts/vault-master-promote.py spec, 2026-12-25)
    ("platform_ops", "spec_promoted"): _S(first=3, identity=("state", "key", "day")),
    # end-of-run reconcile (common.reconcile_alert, scripts/run-reconcile.py) and the stamped box timer registry
    # (scripts/box-timer-registry.py): one per mismatch per day, a resolved notice, a held registry change
    ("platform_ops", "run_reconcile_mismatch"): _S(first=3, identity=("state", "key", "day")),
    ("platform_ops", "run_reconcile_resolved"): _S(first=2, identity=("state", "key", "day")),
    ("platform_ops", "timer_registry_held"): _S(first=4, identity=("state", "key", "day")),
    # cloud-agent link keeper (common.gateway_hold): once per target (hold end, grant end, week, quiet episode)
    ("platform_ops", "gateway_hold_ending"): _S(first=3, identity=("slug", "key")),
    ("platform_ops", "gateway_relink_due"): _S(first=4, identity=("slug", "key")),
    ("platform_ops", "gateway_hold_missing"): _S(first=2, identity=("slug", "key")),
    ("platform_ops", "gateway_link_quiet"): _S(first=3, identity=("slug", "key")),
    # 2026-12-13 every enabled connector's newest session (common.connector_quiet): unlinked / revoked / dormant / quiet,
    # once per connector, state and UTC day
    ("platform_ops", "connector_quiet"): _S(first=4, identity=("slug", "key")),
    # 2026-12-13 (operator): the operator side of the same check -- presence nearing the gateway dead-man (p4), past
    # it (p5) or a signed presence lock active (p5, daily); p5 passes the gate as hot
    ("platform_ops", "operator_presence"): _S(first=4, identity=("slug", "key")),
    # 2026-12-06 (operator): a SWIM message carrying a watch's own identity rejected on airports, or
    # FDPS/TFMS/TBFM disagreeing on the destination (common.flight_mismatch). Once per watch and occurrence.
    ("platform_ops", "flight_match_mismatch"): _S(first=3, identity=("state", "occurrence")),
    # 2026-12-12 NAS disruption tripwire (spec v4 section 7, common/nas_infra.py): the nasinfra family. Episodes
    # once per episode key (non-escalating tier); an event opening once per event and level; recovery once per event.
    ("nas", "nasinfra_episode"): _S(first=3, identity=("episode_key",)),
    ("nas", "nasinfra_watch_open"): _S(first=4, identity=("event_id", "level")),
    ("nas", "nasinfra_national_open"): _S(first=4, identity=("event_id", "level")),
    ("nas", "nasinfra_escalation"): _S(first=4, identity=("event_id", "level")),
    ("nas", "nasinfra_recovery"): _S(first=3, identity=("event_id",)),
    # 2026-12-13 (spec v4 section 10.3): a growing count of map items NASR could not place; once per UTC day, info.
    ("nas", "nasinfra_unplaced"): _S(first=2, identity=("day",)),
}


def vertical_row(vertical: str) -> dict:
    return VERTICALS.get(vertical) or {"parity": "at-parity", "undeclared": True}


def threshold(vertical: str, name: str) -> float:
    own = (vertical_row(vertical).get("thresholds") or {})
    return float(own.get(name, THRESHOLDS[name]))


def resolve(vertical: str, kind: str) -> Rule | None:
    """Exact (vertical, kind), then the longest matching family pattern."""
    rule = KINDS.get((vertical, kind))
    if rule:
        return rule
    best, best_len = None, -1
    for (v, pat), r in KINDS.items():
        if v != vertical or "*" not in pat:
            continue
        if pat == "*":
            ok, n = True, 0
        elif pat.endswith("*"):
            ok, n = kind.startswith(pat[:-1]), len(pat) - 1
        elif pat.startswith("*"):
            ok, n = kind.endswith(pat[1:]), len(pat) - 1
        else:
            ok, n = False, 0
        if ok and n > best_len:
            best, best_len = r, n
    return best


def vertical_for_topic(topic: str | None) -> str | None:
    for v, row in VERTICALS.items():
        if topic and topic in row.get("topics", ()):
            return v
    return None
