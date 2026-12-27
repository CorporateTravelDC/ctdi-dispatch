"""
common.thinking_trial -- one-week A/B of Qwen3.5 thinking on the background jobs.

Operator 2026-12-27: "over the next week, let's interchange thinking versus not-thinking mode on the digest runs,
the AAMs, the transports, the weekly compiles, etc., and see if we get a better logic with that without a terrible
penalty on load or wait time."

How it works:
- Only the personas in TRIAL_PERSONAS take part. The operational briefs (ops-brief, ep-advance and their trend
  and venue calls), the hot and chat lanes, the OSINT monitor and the Claude weekly fallback never think.
- Inside the window [TRIAL_START, TRIAL_END) each trial persona alternates by UTC day: thinking on one day, off the
  next. The phase is offset per persona (crc32 of its name), so on any one day about half the jobs think. This
  spreads the extra load.
- A thinking call gets THINK_EXTRA_TOKENS more max_tokens and THINK_EXTRA_TIMEOUT_S more timeout. The server caps
  the thinking itself (--reasoning-budget in the llama unit). If a thinking call still returns no answer, the call
  runs once more with thinking off, in the same lane hold, so the job never loses its output. The ledger records it.
- The kill switch is the file <state dir>/OFF. If it exists, no call thinks. The operator can touch it at any time, and the
  relay writes it if its thinking probe fails. No restart is needed.
- Every trial call appends one JSON line to <state dir>/ledger/<UTC date>.jsonl: the mode, the lane wait, the wall time,
  token counts, the 1-minute load at start and end, and the request and the answer. The week-end review uses the
  requests to replay each one in the other mode, so every job gets a paired comparison on the same input.
  The ledger stays on this box (/var/lib/corporatetraveldc) and the review relay deletes it when it is done.

A failure in this module (bad clock, unwritable ledger) never breaks a call: the mode falls back to "off" and the
ledger write is skipped.
"""
from __future__ import annotations

import datetime as _dt
import json
import logging
import os
import zlib

log = logging.getLogger(__name__)

TRIAL_START = _dt.date(2026, 12, 28)
TRIAL_END = _dt.date(2027, 1, 4)          # exclusive: seven UTC days

TRIAL_PERSONAS = frozenset({
    "aam-daily-watch",
    "aam-weekly-watch",
    "aviation-daily-watch",
    "concierge-travel-daily-watch",
    "dispatch-desk-memo",
    "disruption-weather-digest",
    "executive-protection-daily-watch",
    "gig-economy-daily-watch",
    "secondbrain-daily",
    "secondbrain-weekly",
    "trains-yachts-daily-watch",
    "transport-digest",
    "weekly-summary",
})

# Keep in step with --reasoning-budget in .config/systemd/user/corporatetraveldc-llama.service.
THINK_BUDGET_TOKENS = 1024
THINK_EXTRA_TOKENS = THINK_BUDGET_TOKENS + 64
# The bench measured about 1.5 tokens/s on this box; 1.0 tokens/s leaves headroom.
THINK_EXTRA_TIMEOUT_S = float(THINK_BUDGET_TOKENS)

DEFAULT_STATE_DIR = "/var/lib/corporatetraveldc/thinking-trial"


def state_dir() -> str:
    """Read at each call, so tests (and a dry run) can point it elsewhere with CTDC_THINKING_TRIAL_DIR."""
    return os.getenv("CTDC_THINKING_TRIAL_DIR") or DEFAULT_STATE_DIR


def off_file() -> str:
    return os.path.join(state_dir(), "OFF")


def ledger_dir() -> str:
    return os.path.join(state_dir(), "ledger")


def _today_utc() -> _dt.date:
    return _dt.datetime.now(_dt.timezone.utc).date()


def mode_for(persona_key: str | None, today: _dt.date | None = None) -> str:
    """'think' or 'off' for one call. 'off' outside the window, for any persona not in the trial, and whenever the
    kill switch exists."""
    try:
        if not persona_key or persona_key not in TRIAL_PERSONAS:
            return "off"
        day = today or _today_utc()
        if not (TRIAL_START <= day < TRIAL_END):
            return "off"
        if os.path.exists(off_file()):
            return "off"
        phase = zlib.crc32(persona_key.encode()) & 1
        return "think" if (day.toordinal() + phase) % 2 == 0 else "off"
    except Exception as exc:  # never let the trial break a call
        log.warning("thinking-trial: mode check failed (%s); thinking off", exc)
        return "off"


def in_trial(persona_key: str | None, today: _dt.date | None = None) -> bool:
    """True when this persona's calls are recorded today (either mode)."""
    day = today or _today_utc()
    return bool(persona_key) and persona_key in TRIAL_PERSONAS and TRIAL_START <= day < TRIAL_END


def loadavg1() -> float | None:
    try:
        return round(os.getloadavg()[0], 2)
    except OSError:
        return None


def record(entry: dict) -> None:
    """Append one ledger line. Best effort: a failure is logged and ignored."""
    try:
        os.makedirs(ledger_dir(), exist_ok=True)
        path = os.path.join(ledger_dir(), f"{_today_utc().isoformat()}.jsonl")
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception as exc:
        log.warning("thinking-trial: ledger write failed (%s)", exc)
