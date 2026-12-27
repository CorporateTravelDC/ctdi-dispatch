"""
ingest.swim_client — FAA SWIM NMS/SCDS subscriber via Solace PubSub+.

Replaces the legacy FNS/AMQP client (ingest/swim.py). Each NMS data feed
connects to its own Solace VPN with dedicated credentials and a
pre-provisioned durable exclusive queue.

Feeds and their REST fallback keys:
  fdps  → push:fdps  (flight events; no direct REST fallback)
  stdds → push:stdds (TFRs via tfr.py)
  tfms  → push:tfms  (NAS programs via nas.py)
  aim   → push:fns   (NOTAMs via notam.py — key kept as "fns" for compat)
  tbfm  → push:tbfm  (arrival sequencing; no REST fallback)
  itws  → push:itws  (terminal weather alerts; no REST fallback)
  tfdm  → push:tfdm  (TFDM Terminal Publication, 2026-11-18; opt-in per container
                      via SWIM_NMS_TFDM_ENABLED; departure stands + counts only)

Missing credentials → feeds log "pending_credentials" and idle; container
never crashes. The poller's REST fallback remains active whenever ingest is
not stamping heartbeats.

Heartbeat contract: mark_push_healthy(feed_name) is called every 30s while
connected. Stopping heartbeats (on disconnect) causes the poller to resume
REST polling automatically — no explicit coordination needed.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from ingest import census as _census
from ingest import failover
from ingest.config import NmsConfig, NmsFeedConfig
from common import db as _db

log = logging.getLogger("ingest.swim_client")

HEARTBEAT_INTERVAL = 30   # seconds between heartbeat stamps
_RECONNECT_BACKOFF = [15, 30, 60, 60, 60]  # successive retry delays, capped at 60s

# Backlog fast-forward triage (added 2026-07-26). After a genuinely long
# outage -- a soft bandwidth-priority pause or a hard container stop via
# scripts/ingest-feed-ctl.sh -- FAA's broker-side durable queue keeps
# queuing messages the whole time we're not draining it. That part is
# inherent to a durable queue and outside our control. What IS in our
# control is what we do with that backlog on reconnect: without this,
# every feed just calls receive_message() in a tight loop and
# processes/writes every backlogged message however old it is, as fast as
# possible -- fine for a short pause (a 10-15 minute Ollama-governor-scale
# gap never even reaches the threshold below, so this never engages and
# behavior is unchanged) but a real problem after a multi-hour+ outage
# (e.g. the 2-day case this was designed against, which would otherwise
# dump two days of stale flight events into the DB in one burst).
#
# Design: on the first message seen after a fresh connect, check its age.
# If it's already older than BACKLOG_STALE_SECONDS, we're behind -- a real
# backlog exists. From that point until we catch back up to "now", keep
# anything younger than BACKLOG_STALE_SECONDS OR within the most recent
# BACKLOG_RECENT_FRACTION of the backlog's total time span (so for a 2-day
# outage, the newest ~10% -- roughly 4.8h -- of the backlog still gets
# processed even though it's older than the flat floor). Everything
# older than both of those is dropped without ever reaching the per-feed
# parser -- not written to the DB, not counted as filter-accepted, no push.
# Messages that DO reach the parser still go through that feed's own
# existing significance filter exactly as before (e.g. NOTAM's geo/
# significance filter) -- this only gates whether a message is even
# offered to the parser, it doesn't change what the parser does with it.
#
# 2026-09-18: floor raised 2h -> 8h (operator directive, live-tested during
# the Postgres cutover's real ~7-8h SWIM outage). Standing SLA target as of
# tonight: a full working day's outage should fully recover -- no truncation
# -- on reconnect, not just the newest 10% of it. Beyond 8h, the
# BACKLOG_RECENT_FRACTION safety net still applies unchanged.
BACKLOG_STALE_SECONDS = int(os.getenv("SWIM_BACKLOG_STALE_SECONDS", "28800"))       # 8h
BACKLOG_RECENT_FRACTION = float(os.getenv("SWIM_BACKLOG_RECENT_FRACTION", "0.10"))  # last 10%

# Load-gated backlog replay (lean-out L2 / F15, 2026-10-19). The thermal-
# ingest-guard LOCKDOWN (load1 >= 40) stops all six SWIM feeds for ~30 min;
# on restore every feed replays its durable-queue backlog (up to the 8 h
# window above) as fast as it can, and that replay itself pushed load1 back
# toward 40 (10-17 19:25Z and 22:31Z; the guard's own notes record a
# cold-start peak of 40.28). Now, while a feed is REPLAYING (its last message
# was older than SWIM_REPLAY_LAG_SECONDS), it stops pulling from the queue
# whenever load1 >= SWIM_REPLAY_MAX_LOAD and resumes below that minus
# SWIM_REPLAY_RESUME_GAP. Nothing is lost: the broker keeps the messages; the
# 8 h triage above still decides what is kept. Live (caught-up) traffic is
# never gated. A feed pauses at most SWIM_REPLAY_MAX_PAUSE_SECONDS per
# connection, then replays ungated (feed-db-integrity alarms at 30 min of
# silence, so the cap stays well inside it). SWIM_REPLAY_MAX_LOAD=0 disables.
REPLAY_LAG_SECONDS = float(os.getenv("SWIM_REPLAY_LAG_SECONDS", "120"))
REPLAY_MAX_LOAD = float(os.getenv("SWIM_REPLAY_MAX_LOAD", "30"))
REPLAY_RESUME_GAP = float(os.getenv("SWIM_REPLAY_RESUME_GAP", "4"))
REPLAY_MAX_PAUSE_SECONDS = float(os.getenv("SWIM_REPLAY_MAX_PAUSE_SECONDS", "900"))
REPLAY_LOAD_CHECK_SECONDS = 2.0
REPLAY_PAUSE_STEP_SECONDS = 5.0

# Authority feeds (operator 2026-12-03). The SWIM feeds in the watch authority chain -- FDPS
# (plans, tails), TBFM (arrival times), TFMS (OOOI, schedule) and STDDS (TDES clearances, TDLS
# datalink) -- are never load-paused during a backlog replay and never held by the
# priority=weather tier, and the thermal guard keeps them running (live) through a LOCKDOWN.
# On 12-03 the guard locked down eight times; each restore's replay paused at load1 >= 30 and a
# queued watch's plan reached the database after its aircraft had departed (JIA5150 MHT-DCA:
# airborne ~17:44Z, plan stored 17:58Z). What keeps their replay light instead is
# STALE_TRACK_SECONDS: an FDPS position report (TH) older than that is not written unless the
# flight is watched (only the newest position matters, and the 12-03 replays were ~93% TH).
# Plans, amendments, cancellations and OOOI are always processed, whatever their age.
AUTHORITY_FEEDS = frozenset(
    f.strip() for f in os.getenv("SWIM_AUTHORITY_FEEDS", "fdps,tbfm,tfms,stdds").lower().split(",")
    if f.strip())
STALE_TRACK_SECONDS = float(os.getenv("SWIM_STALE_TRACK_SECONDS", "120"))

# Age (s) of the message the current handler call is processing, from its sender timestamp;
# None when the broker gave none. Per thread: each feed session runs its own receive thread.
_MSG_AGE = threading.local()


def current_message_age() -> float | None:
    return getattr(_MSG_AGE, "s", None)


def _read_load1(path: str = "/proc/loadavg") -> float | None:
    """Host load1 (the load average is not namespaced; containers see the host's)."""
    try:
        with open(path) as fh:
            return float(fh.read().split()[0])
    except Exception:
        return None


def replay_max_load() -> float:
    """The replay pause bar for a new connection (2026-12-07, operator: every load gate follows the measured
    baseline). The bring-up rule over the 24 h baseline (common/load_baseline.py: max(SWIM_REPLAY_MAX_LOAD,
    median_24h + 4), never above 34), read when each connection opens; SWIM_REPLAY_MAX_LOAD is the floor and the
    fallback, and 0 still disables. The ingest containers mount /var/lib/corporatetraveldc, where the baseline
    lives; without it this is SWIM_REPLAY_MAX_LOAD."""
    if REPLAY_MAX_LOAD <= 0:
        return REPLAY_MAX_LOAD
    try:
        from common.load_baseline import bringup_bar
        return bringup_bar(REPLAY_MAX_LOAD)
    except Exception:
        return REPLAY_MAX_LOAD


class _ReplayGate:
    """Per-connection pause decision for backlog replay (see REPLAY_* above).

    observe(age_s) after each message with a sender timestamp; should_pause()
    before each receive; paused(step) to account a pause. Pure apart from the
    injected load reader and clock, so it is unit-tested directly."""

    def __init__(self, max_load: float | None = None, resume_gap: float = REPLAY_RESUME_GAP,
                 lag_s: float = REPLAY_LAG_SECONDS, max_pause_s: float = REPLAY_MAX_PAUSE_SECONDS,
                 check_every_s: float = REPLAY_LOAD_CHECK_SECONDS, load_fn=_read_load1,
                 clock=time.monotonic):
        if max_load is None:
            max_load = replay_max_load()
        self.max_load = max_load
        self.resume_gap = resume_gap
        self.lag_s = lag_s
        self.max_pause_s = max_pause_s
        self.check_every_s = check_every_s
        self.load_fn = load_fn
        self.clock = clock
        self.behind = False
        self.is_paused = False
        self.paused_total = 0.0
        self.exhausted = max_load <= 0
        self._last_check = None
        self._last_load = None

    def observe(self, age_s: float) -> None:
        self.behind = age_s > self.lag_s
        if not self.behind:
            self.is_paused = False

    def should_pause(self) -> bool:
        if self.exhausted or not self.behind:
            self.is_paused = False
            return False
        now = self.clock()
        if self._last_check is None or now - self._last_check >= self.check_every_s:
            self._last_check = now
            self._last_load = self.load_fn()
        load = self._last_load
        if load is None:
            self.is_paused = False          # unknown load: never stall ingest on it
        elif self.is_paused:
            self.is_paused = load >= self.max_load - self.resume_gap
        else:
            self.is_paused = load >= self.max_load
        return self.is_paused

    def paused(self, step_s: float) -> None:
        self.paused_total += step_s
        if self.paused_total >= self.max_pause_s:
            self.exhausted = True
            self.is_paused = False

# Client-acknowledgement rollout (2026-08-05). Every feed until now built its
# receiver with .with_message_auto_acknowledgement() -- the SDK's default,
# which hands message disposal to the SDK's own internal delivery/ack thread.
# Under sustained high throughput on the two busiest feeds (stdds, tfms) that
# internal thread was freeing a native message buffer mid-process, producing
# the `Bad msg_p pointer` / SOLCLIENT_SUBCODE_PARAM_NULL_PTR crash that killed
# the container (~2 min lifespan, then start-limit -> dead). Crucially this is
# NOT app-level concurrency: each feed already runs one consumer thread in its
# own container/process, so there is nothing to serialize -- the unsafe thread
# is inside the SDK. Client-ack makes THIS code own the message lifecycle: the
# native buffer stays valid until we call receiver.ack(msg) after extracting
# the payload, so the SDK's internal thread can't recycle it out from under us.
#
# Rolled out to ALL SWIM feeds 2026-08-05 after stdds validated it (stdds ran
# crash-free on client-ack for 25+ min vs ~2 min to death on auto-ack, with
# zero ack failures). Default is now "all". Override per-container with
# SWIM_CLIENT_ACK_FEEDS (comma-list of feed names, e.g. "stdds,tfms"; or empty
# to force that feed back to auto-ack) -- no rebuild needed. Feed names are the
# session feed_names, not container names: the AIM/NOTAM feed is "fns".
_ALL_SWIM_ACK_FEEDS: frozenset[str] = frozenset(
    {"fdps", "stdds", "tfms", "fns", "tbfm", "itws", "tfdm"}
)
_client_ack_raw = os.getenv("SWIM_CLIENT_ACK_FEEDS", "all").strip().lower()
_CLIENT_ACK_FEEDS: frozenset[str] = (
    _ALL_SWIM_ACK_FEEDS
    if _client_ack_raw == "all"
    else frozenset(f.strip() for f in _client_ack_raw.split(",") if f.strip())
)

# Bad-message forensic capture, added 2026-08-05. The client-ack rollout
# above fixes the actual `Bad msg_p pointer` / SOLCLIENT_SUBCODE_PARAM_NULL_PTR
# crash (543 occurrences before the fix, zero since -- it was a use-after-free
# on the SDK's own internal ack thread, not something Python could have
# caught here even with a try/except). This hook is NOT a fix for that; it's
# armed evidence-gathering in case a similar decode/parse anomaly class ever
# recurs -- writes a small structured record to disk (header/timestamp/
# error-signature/decodable-fragment) so a future FAA report has something
# concrete to point at instead of a log line that already rotated out.
# Deliberately no ntfy push -- this is documentation, not operator alerting.
# Capped like every other debug-capture pattern in this ingest package so a
# genuine burst can't fill the disk.
_BAD_MSG_CAPTURE_DIR = "/var/lib/corporatetraveldc/swim_bad_message_captures"
_BAD_MSG_CAPTURE_MAX = 200
_BAD_MSG_FRAGMENT_BYTES = 2048
_bad_msg_capture_count = 0


def _capture_bad_message(feed_name: str, stage: str, error: Exception,
                          msg=None, raw_bytes: bytes | None = None) -> None:
    """Write one structured bad-message record to disk. Never raises -- a
    capture failure must not take down the receive loop it's protecting.

    stage: "receive_message" (receiver.receive_message() itself raised --
    the closest analog to where the original SDK-thread crash symptom would
    surface if it recurs as a catchable exception) or "handler" (payload
    extraction or parser/handler code raised on a specific message).
    """
    global _bad_msg_capture_count
    if _bad_msg_capture_count >= _BAD_MSG_CAPTURE_MAX:
        return
    try:
        header: dict = {}
        if msg is not None:
            for attr in ("get_application_message_id", "get_destination_name",
                         "get_sender_timestamp", "get_class_of_service"):
                try:
                    fn = getattr(msg, attr, None)
                    header[attr] = fn() if fn is not None else None
                except Exception:
                    pass

        fragment = None
        if raw_bytes:
            fragment = raw_bytes[:_BAD_MSG_FRAGMENT_BYTES].decode("utf-8", errors="replace")

        record = {
            "feed_name": feed_name,
            "stage": stage,
            "captured_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "error_type": type(error).__name__,
            "error_signature": str(error)[:500],
            "header": header,
            "fragment": fragment,
        }
        os.makedirs(_BAD_MSG_CAPTURE_DIR, exist_ok=True)
        path = f"{_BAD_MSG_CAPTURE_DIR}/{feed_name}_{_bad_msg_capture_count}.json"
        with open(path, "w") as f:
            json.dump(record, f, indent=2)
        _bad_msg_capture_count += 1
        log.info("swim_client %s: wrote bad-message capture %s (stage=%s)",
                  feed_name, path, stage)
    except Exception as capture_err:
        log.warning("swim_client %s: bad-message capture failed: %s",
                    feed_name, capture_err)

# _db_pool now only carries the low-frequency heartbeat/status calls
# (_stamp_healthy/_stamp_down -- every 30s per feed, plus connect/disconnect).
# It used to also carry record_feed_bytes on every single received message
# across all 6 feed threads (100+ calls/sec combined) -- each call opening a
# brand-new sqlite3.connect() (see common/db.py's conn()), with only 2
# worker threads to drain them. Fixed 2026-07-19: record_feed_bytes is now
# accumulated in-memory (see _accumulate_feed_bytes/_flush_feed_counters
# below) and flushed to the DB in one batched write every
# _COUNTER_FLUSH_INTERVAL seconds instead of once per message. This removes
# both the per-message connection churn AND a plausible unbounded-queue-growth
# risk if the 2 workers ever fell behind message arrival rate (submit() never
# blocks -- a lagging pool just piles up pending Future objects in memory).
_db_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="swim-db")

# 2026-10-19 (lean-out L2, F9): 5 s -> 60 s. Six feeds x one write per 5 s
# (~224k updates on 6 rows / 59 h) for a usage page that shows running
# totals. Counters now lag up to 60 s; the stop path still does a final
# flush, so only a crash loses the last partial window.
_COUNTER_FLUSH_INTERVAL = 60.0  # seconds between batched feed_data_usage writes
_COUNTER_FLUSH_STOP_JOIN_S = 7.0  # the loop wakes at once on stop; bounded join
_counter_lock = threading.Lock()
_pending_counts: dict[str, list[int]] = {}  # feed_name -> [bytes_in, records_in, records_accepted]
_counter_flush_stop = threading.Event()
_counter_flush_thread: threading.Thread | None = None


def _accumulate_feed_bytes(feed_name: str, raw_bytes: int,
                            records_in: int, records_accepted: int) -> None:
    """In-memory counter bump -- no I/O, no new sqlite3 connection. Called
    on every received message; must stay cheap."""
    with _counter_lock:
        entry = _pending_counts.setdefault(feed_name, [0, 0, 0])
        entry[0] += raw_bytes
        entry[1] += records_in
        entry[2] += records_accepted


def _flush_feed_counters_once() -> None:
    with _counter_lock:
        if not _pending_counts:
            return
        snapshot = dict(_pending_counts)
        _pending_counts.clear()
    for feed_name, (b, r, a) in snapshot.items():
        try:
            _db.record_feed_bytes(feed_name, b, r, a)
        except Exception as e:
            log.warning("swim_client: counter flush failed for %s: %s", feed_name, e)


def _counter_flush_loop() -> None:
    # Waits _COUNTER_FLUSH_INTERVAL between flushes; wakes early and does one
    # final flush as soon as stop is signalled, so we don't lose the last
    # partial window on a clean shutdown/restart.
    while not _counter_flush_stop.wait(_COUNTER_FLUSH_INTERVAL):
        _flush_feed_counters_once()
    _flush_feed_counters_once()


def _start_counter_flush_thread() -> None:
    global _counter_flush_thread
    _counter_flush_stop.clear()
    _counter_flush_thread = threading.Thread(
        target=_counter_flush_loop, daemon=True, name="swim-counter-flush",
    )
    _counter_flush_thread.start()


def _stop_counter_flush_thread() -> None:
    _counter_flush_stop.set()
    if _counter_flush_thread is not None:
        _counter_flush_thread.join(timeout=_COUNTER_FLUSH_STOP_JOIN_S)


def _stamp_healthy(feed_name: str) -> None:
    try:
        failover.mark_push_healthy(feed_name)
    except Exception:
        pass


def _stamp_down(feed_name: str, error: str) -> None:
    try:
        failover.mark_push_down(feed_name, error)
    except Exception:
        pass


# ── Per-feed Solace session ───────────────────────────────────────────────────

# Backpressure tiers (added 2026-07-26). Ingest runs six concurrent Solace
# sessions plus fdps's own parse/write load on a single Pi 5 that also runs
# the poller, pusher, web, Nextcloud, ACARS stack, and Ollama -- see the
# 2026-07-26 finding that ingest alone was sustaining ~69% CPU with the Pi's
# load average over its 4-core budget (5.10), which was also implicated in
# the SWIM keep-alive churn and poller fetch-cadence drift found the same
# night. This is the "don't suck the line dry" backpressure valve: when
# priority=weather is active, the feeds least likely to change what a
# chauffeur dispatcher needs to act on right now (raw surface/terminal
# tracks, arrival sequencing, raw terminal weather codes, routine NOTAMs)
# stop draining their queue, freeing CPU/bandwidth for the two feeds that
# matter most during a weather event: FDPS (is my client's flight delayed,
# diverted, or cancelled) and TFMS (is there a ground stop/GDP at the
# destination). FIDS (dca_fids/iad_fids) isn't part of this -- those are
# separate REST fetchers in the poller container, not ingest, and aren't
# part of ingest's contention footprint.
_HIGH_PRIORITY_FEEDS: frozenset[str] = frozenset({"fdps", "tfms"})
# 2026-12-03 (operator): stdds and tbfm are authority feeds (AUTHORITY_FEEDS) and left this tier.
_LOW_PRIORITY_FEEDS: frozenset[str] = frozenset({"itws", "fns", "tfdm"}) - AUTHORITY_FEEDS


def _current_bandwidth_priority_label() -> str:
    """Best-effort current priority value for log messages only -- never
    raises, falls back to 'unknown' on a DB hiccup rather than blocking a
    log line on it."""
    try:
        return _db.get_bandwidth_priority().get("priority") or "unknown"
    except Exception:
        return "unknown"


def _bandwidth_priority_says_pause(feed_name: str) -> bool:
    """True if this feed should stay paused right now due to an operator-set
    or auto-computed bandwidth priority override (see /admin/bandwidth-priority,
    SCHEMA_V20 in common/db.py).

    Two independent modes, both read from the same singleton row:

      priority=nexrad  -- pauses fdps ONLY. Added 2026-07-21 for a future
          NEXRAD Level II puller that needs fdps to step back. Operator-set
          only (no auto-trigger exists for this side yet).

      priority=weather -- pauses the low-priority tier (_LOW_PRIORITY_FEEDS)
          so fdps/tfms (_HIGH_PRIORITY_FEEDS) keep full throughput. Set
          automatically by poller/fetchers/nws.py when a Severe/Extreme NWS
          alert is active for the DC region (see _maybe_set_weather_priority
          there), and clears itself back to auto when the alert lifts --
          but an operator can also set/clear it manually via the admin
          endpoint, and the auto-trigger is written to never stomp on a
          manually-set state (checks set_by before acting).

      priority=ollama -- REMOVED 2026-08-28. Existed 2026-08-11 through the
          llama.cpp cutover as the same low-priority pause, auto-triggered
          around an in-flight Ollama call to protect a cold model load from
          losing the CPU race on this 4-core Pi. No longer needed:
          llama.cpp's hot/chat tiers are permanent, always-resident
          processes with their own cgroup CPUWeight=9000 already giving
          continuous OS-level priority over ingest -- there's no cold load
          left to protect, and leaving this wired up post-migration just
          paused these feeds for no benefit. common/db.py's
          set_bandwidth_priority() no longer accepts 'ollama' at all.

    fdps and tfms are never paused by priority=weather even though fdps is
    the single largest bandwidth consumer -- those two feeds are exactly
    what this platform exists to surface, so backpressure has to come out
    of the other four, not out of the ones the user is most likely to be
    checking against. 2026-12-03 (operator): the same now holds for every
    authority feed (AUTHORITY_FEEDS: fdps, tbfm, tfms, stdds), so the weather
    tier pauses itws, fns and tfdm only.
    """
    try:
        state = _db.get_bandwidth_priority()
    except Exception:
        return False  # DB hiccup shouldn't pause anything -- fail open

    if not state.get("active", False):
        return False
    priority = state.get("priority")

    if priority == "nexrad":
        return feed_name == "fdps"
    if priority == "weather":
        return feed_name in _LOW_PRIORITY_FEEDS
    return False


class _NmsFeedSession:
    """
    Manages a single Solace PubSub+ session for one NMS feed/VPN.
    Runs its connect/receive/reconnect loop in a daemon thread.
    """

    def __init__(self, feed_name: str, cfg: NmsFeedConfig,
                 message_handler, wants_headers: bool = False) -> None:
        self.feed_name = feed_name
        self.cfg = cfg
        self._handler = message_handler
        # 2026-11-18: TTP routes by its JMS headers (DATA_GROUP, MESSAGE_TYPE);
        # a feed that asks for them gets handler(payload, headers).
        self._wants_headers = wants_headers
        self._stop = threading.Event()

    def start(self, stop_event: threading.Event) -> threading.Thread:
        self._stop = stop_event
        t = threading.Thread(
            target=self._run_loop,
            daemon=True,
            name=f"swim-nms-{self.feed_name}",
        )
        t.start()
        return t

    def _run_loop(self) -> None:
        backoff_idx = 0
        was_paused = False
        while not self._stop.is_set():
            if _bandwidth_priority_says_pause(self.feed_name):
                if not was_paused:
                    active_priority = _current_bandwidth_priority_label()
                    log.warning(
                        "swim_client %s: pausing -- bandwidth priority override "
                        "set to '%s' (operator toggle or auto-trigger via "
                        "/admin/bandwidth-priority)",
                        self.feed_name, active_priority,
                    )
                    _db_pool.submit(_stamp_down, self.feed_name,
                                    f"paused: bandwidth_priority={active_priority}")
                    was_paused = True
                self._stop.wait(15)
                continue
            if was_paused:
                log.info("swim_client %s: resuming -- bandwidth priority override cleared", self.feed_name)
                was_paused = False
                backoff_idx = 0

            try:
                self._connect_and_receive()
                backoff_idx = 0
            except Exception as e:
                log.error("swim_client %s: session error: %s", self.feed_name, e)
                _db_pool.submit(_stamp_down, self.feed_name, f"swim_nms: {e}")

            if self._stop.is_set():
                break
            delay = _RECONNECT_BACKOFF[min(backoff_idx, len(_RECONNECT_BACKOFF) - 1)]
            backoff_idx += 1
            log.warning("swim_client %s: reconnecting in %ds", self.feed_name, delay)
            self._stop.wait(delay)

    def _connect_and_receive(self) -> None:
        # Import here so the module loads cleanly when solace-pubsubplus is absent
        # (container start with pending credentials skips this code path entirely).
        from solace.messaging.messaging_service import MessagingService
        from solace.messaging.resources.queue import Queue
        from solace.messaging.config.transport_security_strategy import TLS
        from solace.messaging.errors.pubsubplus_client_error import PubSubPlusClientError

        # Explicit timeouts prevent indefinite SDK hang on broker unreachable.
        # CORRECTED 2026-08-25 (confirmed real, live security issue found by
        # an independent blind audit): TLS validation was disabled entirely
        # here on the assumption that "FAA ems1/ems2 certs may not be in
        # container trust store" -- that assumption was never actually
        # checked against the real certificate and was wrong. Verified live
        # via `openssl s_client -connect ems{1,2}.swim.faa.gov:55443
        # -showcerts`: both hosts present a real cert issued by DigiCert
        # Global G2 TLS RSA SHA256 2020 CA1 (subject CN matches each host
        # exactly), and the default system trust store validates it cleanly
        # (`Verify return code: 0 (ok)`) with no special CA bundle needed.
        # Disabling validation here exposed six real FAA SWIM credential
        # sets (all six feeds share this connect path) to trivial MITM --
        # any on-path attacker could present ANY certificate and this code
        # would accept it and hand over real auth credentials. Restored to
        # real validation using the container's default trust store.
        #
        # FOLLOW-UP FIX 2026-08-26: the above fix alone silently broke every
        # SWIM push feed for 6+ hours (SOLCLIENT_SUBCODE_FAILED_LOADING_TRUSTSTORE
        # on every reconnect) from the moment this code first actually ran in
        # a rebuilt container -- with_certificate_validation() needs an
        # explicit solace.messaging.tls.trust-store-path; the native
        # solclient library does not share Python's own OpenSSL default-path
        # resolution, so leaving it unset means it never finds a trust store
        # at all, unlike the `openssl s_client`/Python-ssl checks that
        # "confirmed" this worked. Pointed explicitly at the same CA
        # directory Python's own ssl module resolves to.
        import ssl as _ssl
        _trust_store_path = _ssl.get_default_verify_paths().openssl_capath
        props = {
            "solace.messaging.transport.host": self.cfg.host,
            "solace.messaging.service.vpn-name": self.cfg.vpn,
            "solace.messaging.authentication.scheme.basic.username": self.cfg.username,
            "solace.messaging.authentication.scheme.basic.password": self.cfg.password,
            "solace.messaging.tls.trust-store-path": _trust_store_path,
            "SOLCLIENT_SESSION_PROP_CONNECT_TIMEOUT_MS": "15000",
            "SOLCLIENT_SESSION_PROP_CONNECT_RETRIES": "0",
            "SOLCLIENT_SESSION_PROP_RECONNECT_RETRIES": "0",
            # Keep-alive tuning (added 2026-07-26): SDK default is 3000ms
            # interval x 3 missed responses = ~9s tolerance before a session
            # is declared down. Found via journalctl that all 6 SWIM VPN
            # sessions (TFMS/TBFM/STDDS/ITWS/FDPS/AIM_FNS) were hitting
            # SOLCLIENT_SUBCODE_KEEP_ALIVE_FAILURE in tight simultaneous
            # bursts every 1-3 minutes -- consistent with this Pi's known
            # periodic WiFi/gateway congestion (same root cause diagnosed the
            # same night for Tailscale DERP latency and Nextcloud tunnel
            # timeouts: gateway RTT spiking to hundreds of ms - low seconds
            # under load). A ~9s tolerance is well inside that congestion
            # window, so a brief WiFi hiccup was tearing down and forcing a
            # full TLS+auth+queue-bind reconnect on all 6 sessions at once,
            # instead of just riding out a few seconds of no response.
            # Widened to 5000ms x 8 = 40s tolerance -- generous enough to
            # absorb the observed congestion bursts, still well short of the
            # app's own reconnect backoff ladder (15/30/60/60/60s in
            # _RECONNECT_BACKOFF above) if a session is genuinely dead.
            # Does NOT touch CONNECT_RETRIES/RECONNECT_RETRIES (left at 0
            # deliberately -- the app's own _run_loop backoff already owns
            # reconnection, these stay 0 to avoid the SDK racing its own
            # retry against that loop).
            "SOLCLIENT_SESSION_PROP_KEEP_ALIVE_INT_MS": "5000",
            "SOLCLIENT_SESSION_PROP_KEEP_ALIVE_LIMIT": "8",
        }
        tls = TLS.create().with_certificate_validation(
            ignore_expiration=False, validate_server_name=True
        )
        service = (
            MessagingService.builder()
            .from_properties(props)
            .with_transport_security_strategy(tls)
            .build()
        )
        try:
            service.connect()
        except PubSubPlusClientError as e:
            raise RuntimeError(f"connect failed: {e}") from e

        # Per-feed ack mode -- see _CLIENT_ACK_FEEDS above. stdds uses client
        # (manual) ack to work around the SDK's auto-ack use-after-free under
        # load; every other feed keeps the original auto-ack path unchanged
        # until stdds is validated.
        use_client_ack = self.feed_name in _CLIENT_ACK_FEEDS

        queue = Queue.durable_non_exclusive_queue(self.cfg.queue_name)
        try:
            _rx_builder = service.create_persistent_message_receiver_builder()
            if use_client_ack:
                _rx_builder = _rx_builder.with_message_client_acknowledgement()
            else:
                _rx_builder = _rx_builder.with_message_auto_acknowledgement()
            receiver = _rx_builder.build(queue)
            receiver.start()
        except Exception as e:
            service.disconnect()
            raise RuntimeError(
                f"queue bind failed for {self.cfg.queue_name!r}: {e}"
            ) from e

        log.info("swim_client %s: connected (VPN=%s queue=%s ack=%s)",
                 self.feed_name, self.cfg.vpn, self.cfg.queue_name,
                 "client" if use_client_ack else "auto")
        _db_pool.submit(_stamp_healthy, self.feed_name)

        feed_name = self.feed_name
        handler_fn = self._handler
        wants_headers = self._wants_headers
        stop_ev = self._stop
        # 2026-11-21: per-destination census (NAS tripwire Phase 0) for the feeds in census.DEST_FEEDS.
        census_dest = feed_name in _census.DEST_FEEDS

        # Polling receive loop — receive_message() is the correct API for this
        # SDK version; receive_callback() does not exist on _PersistentMessageReceiver.
        last_hb = time.monotonic()
        # Bandwidth-priority suspend state for this session. IMPORTANT
        # (2026-07-21, fixed after a live test hung the fdps thread): do NOT
        # call receiver.terminate()/service.disconnect() to react to a
        # priority flip while messages are actively flowing -- the Solace
        # SDK's clean-disconnect path hung indefinitely when triggered from
        # inside the polling loop rather than after a real network error,
        # and the thread never recovered (no reconnect, no further logs,
        # heartbeat went stale). Instead: while paused, simply stop calling
        # receive_message() and sleep. The connection/receiver stay fully
        # alive and untouched -- Solace's own flow control/prefetch window
        # stops pulling further data from the broker once we quit draining
        # it, which is what actually saves bandwidth, without touching the
        # session lifecycle at all.
        suspended = False

        # Backlog fast-forward triage state -- local to this connection, so
        # a fresh reconnect always starts clean rather than carrying state
        # from whatever outage preceded it. backlog_cutoff_ts_ms stays None
        # (gate disabled, process everything -- today's behavior) unless
        # the very first message we see is already stale, in which case it
        # gets set to a real cutoff and cleared again once we catch up.
        backlog_start_ts_ms: float | None = None
        backlog_cutoff_ts_ms: float | None = None
        backlog_dropped = 0
        backlog_kept = 0

        # Bandwidth-priority is checked on its own cheap ~5s cadence, NOT on
        # every loop iteration. fdps can receive many messages per second --
        # calling _bandwidth_priority_says_pause() (a fresh sqlite3.connect()
        # per call, see common/db.py's conn()) on every single message caused
        # per-message lock contention against the DB (1.2GB+ file, 5 other
        # feed threads writing concurrently) that looked exactly like a hang
        # in testing 2026-07-21 -- fdps went completely silent, no crash, no
        # log, heartbeat went stale, because every message was blocked queuing
        # for a SQLite connection/lock that a busy writer already held. Fixed
        # by gating the check behind its own timer, same pattern as the
        # existing heartbeat cadence below.
        last_priority_check = time.monotonic()
        PRIORITY_CHECK_INTERVAL = 5.0
        # 2026-12-03 (operator): an authority feed is never load-paused (max_load 0 = disabled).
        replay_gate = _ReplayGate(max_load=0.0) if feed_name in AUTHORITY_FEEDS else _ReplayGate()
        replay_pause_logged = False
        try:
            while not stop_ev.is_set():
                if not service.is_connected:
                    log.warning("swim_client %s: service disconnected", feed_name)
                    break

                # F15: load-gated backlog replay (see _ReplayGate).
                if not suspended and replay_gate.should_pause():
                    if not replay_pause_logged:
                        log.warning(
                            "swim_client %s: backlog replay paused -- load1 %.1f >= %.0f; "
                            "messages stay queued on the broker (max %.0fs of pauses per "
                            "connection)", feed_name, replay_gate._last_load or -1,
                            replay_gate.max_load, replay_gate.max_pause_s)
                        replay_pause_logged = True
                    stop_ev.wait(REPLAY_PAUSE_STEP_SECONDS)
                    replay_gate.paused(REPLAY_PAUSE_STEP_SECONDS)
                    if replay_gate.exhausted:
                        log.warning("swim_client %s: backlog replay pause budget used "
                                    "(%.0fs) -- replaying ungated for this connection",
                                    feed_name, replay_gate.paused_total)
                    if time.monotonic() - last_hb >= HEARTBEAT_INTERVAL:
                        _db_pool.submit(_stamp_healthy, feed_name)
                        last_hb = time.monotonic()
                    continue
                if replay_pause_logged and not replay_gate.is_paused:
                    log.info("swim_client %s: backlog replay resumed (paused %.0fs so far)",
                             feed_name, replay_gate.paused_total)
                    replay_pause_logged = False

                now_mono = time.monotonic()
                if now_mono - last_priority_check >= PRIORITY_CHECK_INTERVAL:
                    last_priority_check = now_mono
                    if _bandwidth_priority_says_pause(feed_name):
                        if not suspended:
                            active_priority = _current_bandwidth_priority_label()
                            log.warning(
                                "swim_client %s: suspending message consumption -- "
                                "bandwidth priority = '%s' (operator toggle or "
                                "auto-trigger via /admin/bandwidth-priority). "
                                "Connection stays open; not draining the queue is "
                                "what saves bandwidth.",
                                feed_name, active_priority,
                            )
                            _db_pool.submit(_stamp_down, feed_name,
                                            f"suspended: bandwidth_priority={active_priority}")
                            suspended = True
                    elif suspended:
                        log.info("swim_client %s: resuming message consumption -- "
                                 "bandwidth priority override cleared", feed_name)
                        suspended = False
                        _db_pool.submit(_stamp_healthy, feed_name)
                        last_hb = time.monotonic()

                if suspended:
                    stop_ev.wait(5)
                    continue

                try:
                    msg = receiver.receive_message(timeout=5000)
                    if msg is not None:
                        payload = b""
                        try:
                            payload = msg.get_payload_as_bytes() or b""
                            raw_bytes = len(payload)
                            # One destination read per message, shared by the census and the
                            # handler headers (2026-11-24, NAS tripwire Phase 1, spec 11.0).
                            dest = None
                            if census_dest or wants_headers:
                                try:
                                    dest = msg.get_destination_name()
                                except Exception:
                                    dest = None
                            if census_dest:
                                _census.record_destination(feed_name, dest, raw_bytes)

                            process_this = True
                            sender_ts_ms = None
                            _MSG_AGE.s = None
                            try:
                                sender_ts_ms = msg.get_sender_timestamp()
                            except Exception:
                                sender_ts_ms = None

                            if sender_ts_ms is not None:
                                now_ms = time.time() * 1000.0
                                age_seconds = (now_ms - sender_ts_ms) / 1000.0
                                replay_gate.observe(age_seconds)
                                _MSG_AGE.s = age_seconds

                                if backlog_start_ts_ms is None:
                                    # First message on this connection -- decide
                                    # whether we're actually behind at all.
                                    backlog_start_ts_ms = sender_ts_ms
                                    if age_seconds > BACKLOG_STALE_SECONDS:
                                        backlog_span_ms = now_ms - sender_ts_ms
                                        backlog_cutoff_ts_ms = (
                                            backlog_start_ts_ms
                                            + (1.0 - BACKLOG_RECENT_FRACTION) * backlog_span_ms
                                        )
                                        log.warning(
                                            "swim_client %s: backlog detected on reconnect -- "
                                            "oldest queued message is %.0fs (%.1fh) old. "
                                            "Fast-forward triage engaged: keeping anything "
                                            "under %ds old or in the most recent %.0f%% of "
                                            "the backlog window; everything else drops "
                                            "without being parsed or written.",
                                            feed_name, age_seconds, age_seconds / 3600.0,
                                            BACKLOG_STALE_SECONDS, BACKLOG_RECENT_FRACTION * 100,
                                        )

                                if backlog_cutoff_ts_ms is not None:
                                    if age_seconds <= BACKLOG_STALE_SECONDS:
                                        # Caught back up to "current" -- turn the
                                        # gate off for the rest of this connection.
                                        log.info(
                                            "swim_client %s: backlog triage caught up -- "
                                            "dropped=%d kept=%d, resuming normal processing",
                                            feed_name, backlog_dropped, backlog_kept,
                                        )
                                        backlog_cutoff_ts_ms = None
                                    elif sender_ts_ms < backlog_cutoff_ts_ms:
                                        process_this = False

                            if process_this:
                                if wants_headers:
                                    accepted = handler_fn(payload, _message_headers(
                                        msg, dest=dest, ttp=feed_name in _TTP_HEADER_FEEDS))
                                else:
                                    accepted = handler_fn(payload)  # True/1 = passed filter
                                if backlog_cutoff_ts_ms is not None:
                                    backlog_kept += 1
                            else:
                                accepted = False
                                backlog_dropped += 1
                                if backlog_dropped % 500 == 1:
                                    log.info(
                                        "swim_client %s: backlog triage progress -- "
                                        "dropped=%d kept=%d so far",
                                        feed_name, backlog_dropped, backlog_kept,
                                    )

                            _accumulate_feed_bytes(
                                feed_name, raw_bytes, 1,
                                0 if accepted is False else 1,
                            )
                        except Exception as ex:
                            log.error("swim_client %s handler error: %s", feed_name, ex)
                            _capture_bad_message(feed_name, "handler", ex,
                                                  msg=msg, raw_bytes=payload)
                        finally:
                            # Client-ack feeds (stdds during rollout) must ack
                            # every message they pulled -- once -- so the broker
                            # doesn't redeliver it and the SDK can release the
                            # native buffer now that we've copied out the
                            # payload. Auto-ack feeds skip this entirely (the
                            # SDK acks for them). An ack failure must never kill
                            # the loop -- log and move on; a genuinely dead
                            # session is caught by the receive_message() guard
                            # below on the next iteration.
                            if use_client_ack:
                                try:
                                    receiver.ack(msg)
                                except Exception as ack_err:
                                    log.warning("swim_client %s: client-ack failed: %s",
                                                feed_name, ack_err)
                except Exception as poll_err:
                    log.warning("swim_client %s: receive error: %s", feed_name, poll_err)
                    _capture_bad_message(feed_name, "receive_message", poll_err)
                    break

                if time.monotonic() - last_hb >= HEARTBEAT_INTERVAL:
                    _db_pool.submit(_stamp_healthy, feed_name)
                    last_hb = time.monotonic()
        finally:
            try:
                receiver.terminate()
            except Exception:
                pass
            try:
                service.disconnect()
            except Exception:
                pass
            _db_pool.submit(_stamp_down, feed_name, "swim_nms: disconnected")


# ── Message dispatch ──────────────────────────────────────────────────────────

# TTP's JMS header names (NASA ATD-2 "TTP Flight Data Messages"). Read one by one,
# each in its own guard: a missing property or an SDK quirk yields no header,
# never an exception into the receive loop.
_TTP_HEADER_NAMES = ("DATA_GROUP", "MESSAGE_TYPE", "SYNC", "AERODROME", "SCHEMA_VERSION")
# Feeds whose publisher sets the TTP properties above. The others (fdps, tbfm, stdds) get the JMS
# destination only: five extra SDK property reads per message on the FDPS stream would buy nothing.
_TTP_HEADER_FEEDS: frozenset[str] = frozenset({"tfdm"})
# 2026-11-24 (NAS tripwire Phase 1, spec 11.0): feeds whose handler receives (payload, headers).
# The destination decoders key on the JMS destination (SFDPS ERGMP, TBFM kind + PER/RTM, ISMC codes).
_HEADER_FEEDS: frozenset[str] = frozenset({"tfdm", "fdps", "tbfm", "stdds"})
# Key under which the JMS destination name is passed (absent when the SDK gives none).
DEST_HEADER = "destination"


def _message_headers(msg, dest: str | None = None, ttp: bool = True) -> dict:
    """Headers for a wants_headers handler: the JMS destination (when known) under DEST_HEADER, plus
    the TTP properties when `ttp`. Never raises; a missing value is simply absent."""
    out: dict = {}
    if dest is not None and str(dest).strip():
        out[DEST_HEADER] = str(dest).strip()
    if not ttp:
        return out
    getter = getattr(msg, "get_property", None)
    if getter is None:
        return out
    for name in _TTP_HEADER_NAMES:
        try:
            v = getter(name)
        except Exception:
            v = None
        if v is not None and str(v).strip():
            out[name] = str(v).strip()
    return out


def _handle_tfdm_message(payload: bytes, headers: dict | None = None) -> bool:
    from ingest.parsers.tfdm_parser import handle
    return handle(payload, headers)


# 2026-11-19: AH (Flight Amendment Information) and HU (Flight Plan Update Information) carry FH's
# fields and structure (SFDPS Data Consumer Reference Manual v2.1.4) and were parsed then thrown away
# here; an amended or re-filed plan whose FH we missed never became a row. Every other parsed type is
# counted by the census (ingest/census.py), so nothing is dropped silently.
_FDPS_WRITE_SOURCES = frozenset({"FH", "AH", "HU", "TH", "CL", "HP", "OH"})
# 2026-11-27 (docs/SWIM_PARSER_SPEC.md FDPS section): the rest of the record codes now have a handling
# mode (fdps_parser.FDPS_HANDLING): full-plan-if-newer, field merge, watched-only merge, heartbeat, or
# handled-no-write. The census counts a code as handled once it has a mode other than 'unwritten'.
# These had no real samples when their mapping was written, so the census keeps sampling them
# (capped per type per day) until the operator confirms the structure.
FDPS_SAMPLE_SOURCES = frozenset({"AH", "HU", "HX", "HZ", "LH", "HF", "RH", "BA"})


def _census_wrap(feed: str, fn):
    """Doc-level census for feeds whose parsers have no per-type hook: count and sample every document
    type (root element, plus msgType when present). Counts only; never marks a type dropped."""
    def wrapper(payload: bytes, *args, **kwargs):
        try:
            hdr = args[0] if args and isinstance(args[0], dict) else None
            if hdr and (hdr.get("DATA_GROUP") or hdr.get("MESSAGE_TYPE")):
                dt = f"ttp:{hdr.get('DATA_GROUP') or '?'}/{hdr.get('MESSAGE_TYPE') or '?'}"
            else:
                dt = "doc:" + _census.doc_type(payload)
            _census.record(feed, dt, True)
            # 2026-12-08: every TBFM document is <env>, so "doc:env" sampled 5 air/eta messages a day and never an
            # interface, release-mode, heartbeat or STA message; sample one of each TBFM kind instead.
            kind = _census.tbfm_sample_kind(hdr.get(DEST_HEADER) if hdr else None) if feed == "tbfm" else None
            _census.sample(feed, f"{dt}@{kind}" if kind else dt, payload)
        except Exception:
            pass
        return fn(payload, *args, **kwargs)
    wrapper.__wrapped__ = fn
    return wrapper


_stale_skip = {"n": 0, "since": time.monotonic()}


def _note_stale_track_skipped() -> None:
    _stale_skip["n"] += 1
    now = time.monotonic()
    if now - _stale_skip["since"] >= 300:
        log.info("fdps: skipped %d stale position report(s) (older than %.0fs, flight not watched) "
                 "in the last %.0fs", _stale_skip["n"], STALE_TRACK_SECONDS, now - _stale_skip["since"])
        _stale_skip.update(n=0, since=now)


def _fdps_watched(parsed: dict) -> bool:
    """True when this FDPS record is about a flight on an active watch (the same cached lookup
    and matcher as check_fdps_watchlist). An unreadable watchlist counts as watched: never drop
    a record on an unknown."""
    callsign = (parsed.get("callsign") or "").upper().strip()
    if not callsign:
        return False
    try:
        from shared.watchlist import get_active_entries
        from common.flight_instance import match_watch_entry
        entries = get_active_entries(entry_type="flight", cached=True)
        return match_watch_entry(entries, callsign, origin=parsed.get("origin"),
                                 destination=parsed.get("destination"),
                                 diversion_without_sched=True) is not None
    except Exception:  # noqa: BLE001
        return True


def _handle_fdps_message(payload: bytes, headers: dict | None = None) -> bool:
    # 2026-08-30 (SWIM audit): switched from parse_fdps_message() (first
    # message only) to the batch-aware parse_fdps_messages() -- real FIXM
    # 3.0 MessageCollection documents batch up to 100 flights per document
    # and everything past message[0] was being silently dropped before any
    # filter, Marine One check, or watchlist check ran. See
    # parse_fdps_messages' docstring for the full evidence trail.
    from ingest.parsers.fdps_parser import (
        parse_fdps_messages, write_flight_event, write_flight_event_merge,
        write_flight_event_if_newer, fdps_handling,
        check_marine_one, check_fdps_watchlist,
    )
    # 2026-12-05 (NAS tripwire Phase 1 part B, spec v4 11.3): ERAM host status (topic ERGMP) has no <flight>, so
    # parse_fdps_messages() found nothing and the census counted it as noparse. Decode it first, by the JMS
    # destination (spec 11.0, DEST_HEADER) or the document root, and store its transitions (common.nas_status).
    from ingest.parsers import eram_status_parser as _eram
    dest = (headers or {}).get(DEST_HEADER)
    if _eram.is_ergmp(dest, payload) and _eram.handle(payload, dest):
        return True
    accepted = False
    n_parsed = 0
    age = current_message_age()
    stale = age is not None and age > STALE_TRACK_SECONDS
    for parsed in parse_fdps_messages(payload):
        n_parsed += 1
        source = parsed.get("source", "")
        mode = "full" if source in _FDPS_WRITE_SOURCES else fdps_handling(source)
        _census.record("fdps", source, mode != "unwritten")
        if source in FDPS_SAMPLE_SOURCES:
            _census.sample("fdps", source, payload)   # mapping not yet confirmed on real traffic
        if age is not None:
            parsed["_msg_age_s"] = age
        if stale and source == "TH" and not _fdps_watched(parsed):
            _note_stale_track_skipped()     # 2026-12-03: an old position of an unwatched flight
            continue
        if mode == "full":
            if write_flight_event(parsed):
                accepted = True
        elif mode == "full_if_newer":
            if write_flight_event_if_newer(parsed):
                accepted = True
        elif mode in ("merge", "heartbeat"):
            if write_flight_event_merge(parsed):
                accepted = True
        # merge_watched: check_fdps_watchlist merges it for a watched flight only.
        # no_write / unwritten: counted above, nothing stored.
        check_marine_one(parsed)
        check_fdps_watchlist(parsed)
    if not n_parsed:
        # A document that yielded no flight (STATUS heartbeat family, anything new) was invisible to the
        # census; count it by root so the next census shows it. handled=True: counts only, no alert.
        _census.record("fdps", "noparse:" + _census.doc_type(payload), True)
        # 2026-12-08: and sample it (the STATUS heartbeat and SH_AIXM had counts but no sample to decode from)
        _census.sample("fdps", "noparse:" + _census.doc_type(payload), payload)
    return accepted


def _handle_stdds_message(payload: bytes, headers: dict | None = None) -> bool:
    # 2026-12-12 (NAS tripwire spec v4 11.1): the ISMC shapes (*ServiceStatus, STDDSStatus, AssetMessage,
    # AssetMonitorMessage, TAStatus) were dropped here; they are classified on the root name (first bytes) and
    # stored first (ingest/parsers/ismc_parser.py), keyed by the JMS destination from spec 11.0 for the DS site.
    from common import stdds_ismc as _ismc
    if _ismc.is_ismc(payload):
        from ingest.parsers import ismc_parser as _ismc_store
        return _ismc_store.handle(payload, (headers or {}).get(DEST_HEADER))
    from ingest.parsers.smes_parser import (
        parse_smes_message, write_surface_tracks,
        parse_tais_message, write_terminal_tracks,
        check_stdds_alerts, check_surface_alerts,
        parse_safety_logic_message, write_safety_status, check_incursion_alert,
        parse_surface_movement_event_message, write_surface_movement_event,
        check_taxi_alerts, check_smes_watchlist_oooi,
    )
    smes_tracks = parse_smes_message(payload)
    if smes_tracks:
        n = write_surface_tracks(smes_tracks)
        log.info("stdds: wrote %d surface track(s)", n)
        check_surface_alerts(smes_tracks)
        return n > 0

    tais_tracks = parse_tais_message(payload)
    if tais_tracks:
        n = write_terminal_tracks(tais_tracks)
        log.info("stdds: wrote %d terminal track(s)", n)
        check_stdds_alerts(tais_tracks)
        return n > 0

    safety_record = parse_safety_logic_message(payload)
    if safety_record:
        previous_bitmask = write_safety_status(safety_record)
        log.info("stdds: wrote safety-logic status for %s", safety_record["airport"])
        check_incursion_alert(safety_record, previous_bitmask)
        return True

    taxi_record = parse_surface_movement_event_message(payload)
    if taxi_record:
        ok = write_surface_movement_event(taxi_record)
        if ok:
            log.info(
                "stdds: wrote surface movement event %s %s at %s (event=%s status=%s)",
                taxi_record.get("callsign"), taxi_record["track_id"],
                taxi_record["airport"], taxi_record.get("event"), taxi_record.get("status"),
            )
            check_taxi_alerts(taxi_record)
            check_smes_watchlist_oooi(taxi_record)
        return ok

    # 2026-08-30 (SWIM audit): the four TDES/APDS shapes this queue also
    # carries -- RVR, D-ATIS, TDLS clearances, tower departure events (gate
    # numbers) -- previously fell through to `return False` here and were
    # dropped despite real captured samples of all four sitting in
    # smes_debug/ since the 2026-08-03 tag-keyed capture rework. See
    # smes_parser.parse_tdes_apds_message's section comment.
    from ingest.parsers.smes_parser import (
        parse_tdes_apds_message, handle_tdes_apds_record,
    )
    apds_record = parse_tdes_apds_message(payload)
    if apds_record:
        return handle_tdes_apds_record(apds_record)

    return False


def _handle_tfms_message(payload: bytes) -> bool:
    from ingest.parsers.tfms_parser import parse_tfms_message, write_tfms_programs
    programs = parse_tfms_message(payload)
    if programs:
        n = write_tfms_programs(programs)
        log.info("tfms: wrote %d NAS program(s)", n)
        return n > 0
    return False


def _handle_aim_message(payload: bytes) -> bool:
    from ingest.parsers.aim_parser import parse_aim_message, write_aim_notams
    notams = parse_aim_message(payload)
    if notams:
        n = write_aim_notams(notams)
        log.info("aim: wrote %d NOTAM(s)", n)
        return n > 0
    return False


def _handle_tbfm_message(payload: bytes, headers: dict | None = None) -> bool:
    # 2026-12-12 (NAS tripwire spec v4 11.2): interface status (oth/int) and departure release mode (con/scc)
    # carry no flight data; classify them by the JMS destination (spec 11.0) or a byte sniff, decode and store
    # them (common.tbfm_infra), and skip the flight parser for them.
    from common import tbfm_infra as _tbfm_infra
    if _tbfm_infra.handle(payload, (headers or {}).get(DEST_HEADER)):
        return True
    from ingest.parsers.tbfm_parser import parse_tbfm_message, write_tbfm_sequences
    sequences = parse_tbfm_message(payload)
    if sequences:
        n = write_tbfm_sequences(sequences)
        log.info("tbfm: wrote %d sequence(s)", n)
        return n > 0
    return False


def _handle_itws_message(payload: bytes) -> bool:
    from ingest.parsers.itws_parser import (
        parse_itws_message, write_itws_alerts, check_itws_alerts,
    )
    alerts = parse_itws_message(payload)
    if alerts:
        n = write_itws_alerts(alerts)
        check_itws_alerts(alerts)
        # 2026-11-27: debug, not info. One line per message (~1,100/h) reached the journal at error priority
        # through stderr and dominated journal_errors_60m without being an error.
        log.debug("itws: processed %d alert(s)", len(alerts))
        return n > 0
    return False


# ── Supervisor (async entry point) ────────────────────────────────────────────

def tfdm_unconfigured(cfg: NmsConfig) -> bool:
    """True when this container enables TFDM but holds no TFDM credentials or
    queue. ingest.main then exits 0 ('not configured') instead of idling, and the
    unit's Restart=on-failure leaves it stopped -- no restart loop."""
    t = cfg.tfdm
    return bool(cfg.tfdm_enabled) and not (t.username and t.password and t.queue_name)


async def run(cfg: NmsConfig, stop: asyncio.Event) -> None:
    """
    Launch Solace NMS sessions for all configured feeds.
    Called by ingest.main — runs until stop is set.
    """
    thread_stop = threading.Event()
    _start_counter_flush_thread()
    _census.ensure_flush_thread()

    feed_sessions: list[tuple[str, _NmsFeedSession]] = []

    # feed_name key = heartbeat name stamped in feed_state (must match poller push_feed refs)
    # aim uses "fns" key to match the existing push:fns reference in notam REST fetcher
    _FEED_HANDLERS = {
        "fdps":  (cfg.fdps,  _handle_fdps_message),            # per-flight census inside
        "stdds": (cfg.stdds, _census_wrap("stdds", _handle_stdds_message)),
        "tfms":  (cfg.tfms,  _census_wrap("tfms", _handle_tfms_message)),
        "fns":   (cfg.aim,   _census_wrap("fns", _handle_aim_message)),   # AIM creds, fns heartbeat key
        "tbfm":  (cfg.tbfm,  _census_wrap("tbfm", _handle_tbfm_message)),
        "itws":  (cfg.itws,  _census_wrap("itws", _handle_itws_message)),
        "tfdm":  (cfg.tfdm,  _census_wrap("tfdm", _handle_tfdm_message)),
    }

    # Map heartbeat key → env var name for credential warnings
    _ENV_KEY = {
        "fdps": "FDPS", "stdds": "STDDS", "tfms": "TFMS",
        "fns": "AIM", "tbfm": "TBFM", "itws": "ITWS", "tfdm": "TFDM",
    }

    # SWIM_NMS_SKIP_FEEDS: comma-sep feed names to skip even if credentialed.
    # Disables high-bandwidth feeds (FDPS, STDDS) without removing credentials.
    _skip_raw = os.getenv("SWIM_NMS_SKIP_FEEDS", "")
    _skip_feeds = {f.strip().lower() for f in _skip_raw.split(",") if f.strip()}

    for feed_name, (feed_cfg, handler) in _FEED_HANDLERS.items():
        if feed_name == "tfdm" and not cfg.tfdm_enabled:
            # Opt-in (see NmsConfig.tfdm_enabled): not this container's feed.
            # Log only; never write shared state for a feed it does not own.
            log.debug("swim_client tfdm: not enabled in this container")
            continue
        if feed_name.lower() in _skip_feeds:
            # BUG FIXED 2026-08-23: this used to call
            # _db.upsert_feed_skip(f"push:{feed_name}", ..., "disabled: ...")
            # here -- correct back when one container ran every SWIM feed and
            # a skip meant "genuinely disabled platform-wide". In the current
            # per-feed-container split, EVERY container's SWIM_NMS_SKIP_FEEDS
            # correctly lists the five feeds it does NOT own -- skipping is
            # the normal, expected case for 5 of 6 feeds in every container,
            # not a real "this feed is off" signal. feed_state is a single
            # table shared across all 7 containers, keyed only by feed name
            # with no notion of which container is authoritative for it, so
            # this write silently clobbered the real owning container's
            # genuine health status the moment any sibling container
            # (re)started -- confirmed live: push:itws showed "disabled:
            # SWIM_NMS_SKIP_FEEDS" while the itws container was actively
            # connected and processing real severe-weather alerts. Log only;
            # never write shared state for a feed this container doesn't own.
            log.info("swim_client %s: skipped via SWIM_NMS_SKIP_FEEDS (not this container's feed)",
                      feed_name)
            continue

        if not feed_cfg.username:
            env_key = _ENV_KEY.get(feed_name, feed_name.upper())
            log.warning(
                "swim_client %s: credentials not configured — "
                "set SWIM_NMS_USER_%s in dispatch-secrets.env to enable",
                feed_name, env_key,
            )
            _db.upsert_feed_skip(
                f"push:{feed_name}",
                time.time(),
                "pending_credentials: NMS credentials not yet provisioned",
            )
            continue

        _db.init_feed_usage(feed_name)
        session = _NmsFeedSession(feed_name, feed_cfg, handler,
                                  wants_headers=(feed_name in _HEADER_FEEDS))
        session.start(thread_stop)
        feed_sessions.append((feed_name, session))
        log.info("swim_client: started feed session for %s", feed_name)

    if not feed_sessions:
        log.warning("swim_client: no NMS feeds active (all pending credentials); "
                    "idling until credentials are provided")

    # Wait for the asyncio stop event, then signal threads.
    await stop.wait()
    thread_stop.set()
    _stop_counter_flush_thread()  # final flush so the last partial window isn't lost
    _census.stop_flush_thread()
    log.info("swim_client: stop signalled to all feed threads")
