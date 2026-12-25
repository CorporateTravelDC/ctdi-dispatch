"""poller.skills.feed_raw_purge -- hourly must-send-before-discard pass for the busy SWIM feeds (operator 2026-12-24).

common.feed_retention.run_all(): for each raw feed (ASDE-X surface_tracks, TDES departure events, TDLS messages, ITWS
forecast accuracy, RVR history), release() first deletes the national rows of every spool file that
scripts/backup/feed_spool_confirm.py shows in a Borg archive AND a verified Proton upload, then spool() writes the
next national hours past the window (default 24 h) to the spool. Tier 1-3 airports and watched flights are never
touched. Paced and load-aware (common.load_baseline relay rule); a stop on load is resumed by the next run. Then the
hold alerts (ops-health) and the prune of the derived count and reference tables.

There was no retention path for these tables before (none of them is in retention_prune.py's _PRUNE_JOBS), so this
is a new job beside retention-prune, not an extension of an existing purge. No LLM call, so SR-1/SR-2 do not apply.
"""
from __future__ import annotations

import logging

from common import feed_retention

log = logging.getLogger(__name__)


def run() -> None:
    results = feed_retention.run_all()
    for r in results:
        log.info("feed_raw_purge: %s", " ".join(f"{k}={v}" for k, v in sorted(r.items())))


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    run()
