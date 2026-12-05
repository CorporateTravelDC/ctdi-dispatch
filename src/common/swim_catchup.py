"""SWIM catch-up state: how far the FDPS feed is behind real time (operator 2026-12-03).

On 12-03 the thermal guard locked the stack down eight times; after each restore FDPS replayed
its broker backlog for up to an hour, and the plans of queued pre-departure watches arrived
after the aircraft had left (JIA5150 MHT-DCA: plan stored 17:58Z, airborne 17:44Z). Two things
key on the lag measured here:

  * the lag alarm (poller tick): one push when FDPS is LAG_ALARM_S (5 min) or more behind,
    one when it is back under;
  * escalatory watch pushes ("still awaiting tail", "no plan before departure", approach and
    overdue alerts) fired while catching up carry CATCHUP_NOTE and go one priority lower,
    because their evidence may simply not have arrived yet. A watch is never expired (deleted)
    for "no plan filed" while catching up; that waits until the feed is current.

The lag is the age of the newest FDPS message time written in the last WINDOW_S. No row in
that window counts as WINDOW_S behind (the feed is down or stalled). A failed read is
"unknown" (None): nothing is tagged or held on an unknown, the same fail-open as the feed
heartbeats.
"""
from __future__ import annotations

import logging
import os
import time

log = logging.getLogger(__name__)

LAG_ALARM_S = float(os.getenv("SWIM_LAG_ALARM_SECONDS", "300"))
WINDOW_S = 900.0
CACHE_S = 60.0
CATCHUP_NOTE = "possible false positive: SWIM catch-up in progress"

# Watch triggers whose message is "something did not happen / looks late". During a catch-up
# the missing evidence may still be in the replay queue. Real events (a cancellation, a filed
# plan, a diversion, OOOI from SWIM) are not on this list and go out unchanged.
ESCALATORY_TRIGGERS = frozenset({
    "identity_still_pending", "fdps_plan_missing_predeparture", "departure_overdue",
    "oooi_in_inferred", "fdps_th_approach", "fdps_th_meterfix_approach", "tfms_track_approach",
})

_cache: dict = {"at": 0.0, "lag": None}


def _read_lag(now: float) -> float | None:
    from common import db
    with db.conn() as c:
        r = c.execute(
            "SELECT max(fdps_msg_at) AS m FROM flight_events WHERE updated_at > ?",
            (now - WINDOW_S,)).fetchone()
    m = (r["m"] if hasattr(r, "keys") else r[0]) if r else None
    return WINDOW_S if m is None else max(0.0, now - float(m))


def fdps_lag_s(now: float | None = None, read=None) -> float | None:
    """Seconds FDPS is behind real time (cached CACHE_S), or None when it could not be read."""
    now = time.time() if now is None else float(now)
    if read is None and now - _cache["at"] < CACHE_S:
        return _cache["lag"]
    try:
        lag = (read or _read_lag)(now)
    except Exception as e:  # noqa: BLE001
        log.debug("swim_catchup: lag read failed: %s", e)
        lag = None
    if read is None:
        _cache.update(at=now, lag=lag)
    return lag


def catching_up(now: float | None = None, read=None) -> bool:
    lag = fdps_lag_s(now, read)
    return lag is not None and lag >= LAG_ALARM_S


def tag_escalatory(trigger: str | None, summary: str, priority: int,
                   now: float | None = None, read=None) -> tuple[str, int, bool]:
    """(summary, priority, tagged) for a watch push: an escalatory trigger fired while catching
    up gets CATCHUP_NOTE and one priority lower (never below 1)."""
    if trigger not in ESCALATORY_TRIGGERS or not catching_up(now, read):
        return summary, priority, False
    return f"{summary} ({CATCHUP_NOTE})", max(1, int(priority) - 1), True


_alarm: dict = {"on": False, "since": None}


def check_lag_alarm(now: float | None = None, read=None, push=None) -> str | None:
    """Poller tick: push once when FDPS goes LAG_ALARM_S behind and once when it is back
    under. Returns "alarm", "clear" or None (no change). Unknown lag changes nothing."""
    now = time.time() if now is None else float(now)
    lag = fdps_lag_s(now, read)
    if lag is None:
        return None
    if push is None:
        from common import ntfy_push
        push = lambda title, body, prio: ntfy_push.send(  # noqa: E731
            "ops-health", body, title=title, priority=prio, tags="hourglass")
    stamp = time.strftime("%H:%MZ", time.gmtime(now))
    if lag >= LAG_ALARM_S and not _alarm["on"]:
        _alarm.update(on=True, since=now)
        behind = "no FDPS message in 15 min" if lag >= WINDOW_S else f"{lag / 60:.0f} min behind"
        push("SWIM FDPS lagging", f"FDPS {behind} at {stamp}; watch alerts that report something "
             f"missing or late are marked as a possible false positive until it catches up", 4)
        log.warning("swim_catchup: FDPS lag alarm (%.0fs)", lag)
        return "alarm"
    if lag < LAG_ALARM_S and _alarm["on"]:
        mins = (now - (_alarm["since"] or now)) / 60
        _alarm.update(on=False, since=None)
        push("SWIM FDPS caught up", f"FDPS back within {LAG_ALARM_S / 60:.0f} min at {stamp} "
             f"(behind for {mins:.0f} min)", 3)
        log.info("swim_catchup: FDPS caught up")
        return "clear"
    return None
