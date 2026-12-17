"""poller.skills.flight_events_cleanup -- 30-day retention + Nextcloud
archival for flight_events.

Retention policy (2026-07-27, replaces the original design):
  - Rows updated within the last 30 days: retained live.
  - Rows for any flight currently on the active watchlist: retained
    regardless of age (matched correctly via airline+flight_num -- see
    db.get_protected_flight_ids docstring for why the original comparison
    could never match).
  - Everything else: exported in bounded batches (oldest first) to
    gzipped JSONL tarballs, uploaded to the Nextcloud second-brain vault
    (WebDAV, corporatetraveldc/archives/flight_events/), then deleted from
    the live table one batch at a time -- but ONLY after that batch's
    upload has been confirmed to succeed. Batching keeps memory flat
    regardless of backlog size (see BATCH_SIZE comment below).

2026-07-27: this skill has never actually run before today. Two
independent, unrelated bugs, both present since the file was first
written:

  1. No `if __name__ == "__main__":` entry point. Every other skill in
     this directory has one (see e.g. freshness_audit.py). poller/main.py's
     SkillLoop runs each skill as a `python3 <script>.py` subprocess, so a
     script with no entry point imports cleanly, executes nothing, and
     exits 0. That's why "Skill flight-cleanup: ok (rc=0)" logged hourly
     since this file existed, while zero "purged N stale row(s)" lines
     ever appeared anywhere in the poller's log history -- rc=0 only ever
     meant "the interpreter didn't crash importing this file."

  2. Even if it had run, the old db.purge_old_flight_events()'s
     watchlist-protection clause compared flight_events.flight_id (a
     GUFI/UUID) against watchlist_entries.identifier (an ICAO callsign like
     "UAL2670") in a NOT IN clause -- the exact same class of mismatch as
     the _check_flight_fdps_cache bug fixed the same day (see
     fdps_fids_ooo_wiring memory). A GUFI is never in a set of callsigns,
     so the "keep watched flights" exclusion was always a silent no-op.

Together this explains flight_events reaching 219k+ rows / ~6.6GB despite
a "policy" that was supposedly deleting anything over an hour old for as
long as the file existed: it simply never executed.

2026-12-17 (operator: "offload before losing the data, and prune to 30 days"): 461,932 rows older than 35 days
(flight_events 7.45 GB). The skill ran with the poller's default 120 s skill timeout, unlike its siblings
(surface-cleanup, audit-log-archive: 900 s, maintenance window), so each daily run was killed after a few batches
while ingest added far more. Now:
  - it runs in the overnight maintenance window with a 3,600 s timeout, and stops cleanly at its own budget
    (FLIGHT_CLEANUP_BUDGET_S, default 3,000 s) between batches, before the hard kill;
  - OFFLOAD IS VERIFIED before any delete: each batch is written create-only (never over an existing archive),
    read back, and its SHA-256 compared with what was sent. Any upload, read-back or hash failure stops the run
    and deletes nothing from that batch;
  - a run logs rows archived, batches and whether the budget stopped it, so a backlog is visible in the log.
Retention stays 30 days, and watched flights stay live whatever their age.
"""
from __future__ import annotations

import gzip
import hashlib
import io
import json
import logging
import os
import tarfile
import time
from datetime import datetime, timezone

from common import db
from second_brain import webdav_client

log = logging.getLogger("poller.skills.flight_events_cleanup")

RETENTION_DAYS = 30
# 2026-07-27: a live test with cutoff_days=0 (deliberately matching the
# whole table) OOM-killed the poller container -- SELECT * over 220k+ rows
# of raw_json fully materialized into Python dicts blew past its 448m
# memory cap. Processing in bounded batches keeps memory flat regardless
# of how large a first-run backlog turns out to be (e.g. the very first
# time this runs 30 days from now, or after any gap where it didn't run).
BATCH_SIZE = 1000
# 2026-12-17: the run stops between batches once this many seconds have passed, well inside the poller's 3,600 s
# timeout for this skill, so a kill never lands mid-batch in normal running.
RUN_BUDGET_S = int(os.environ.get("FLIGHT_CLEANUP_BUDGET_S", "3000"))
ARCHIVE_WEBDAV_DIR = f"{webdav_client.BUSINESS_ROOT}/archives/flight_events"


def _build_archive_tarball(rows: list[dict]) -> bytes:
    """Serialize rows to gzipped JSONL, wrap in a tar archive, return the
    tarball's raw bytes. One JSON object per line preserves each row's
    raw_json column intact rather than re-flattening it."""
    jsonl_buf = io.BytesIO()
    with gzip.GzipFile(fileobj=jsonl_buf, mode="wb") as gz:
        for row in rows:
            gz.write((json.dumps(row, default=str) + "\n").encode("utf-8"))
    jsonl_bytes = jsonl_buf.getvalue()

    tar_buf = io.BytesIO()
    jsonl_name = f"flight_events_{datetime.now(timezone.utc).strftime('%Y%m%d')}.jsonl.gz"
    with tarfile.open(fileobj=tar_buf, mode="w:gz") as tar:
        info = tarfile.TarInfo(name=jsonl_name)
        info.size = len(jsonl_bytes)
        info.mtime = int(datetime.now(timezone.utc).timestamp())
        tar.addfile(info, io.BytesIO(jsonl_bytes))
    return tar_buf.getvalue()


def _verified_offload(rel_path: str, tarball: bytes) -> None:
    """Write the batch create-only, read it back, compare SHA-256. Raises on any failure (nothing is deleted)."""
    webdav_client.put_create_only(rel_path, tarball, content_type="application/gzip")
    back = webdav_client.get(rel_path)
    if back is None:
        raise RuntimeError("archive not found on read-back")
    if hashlib.sha256(back).hexdigest() != hashlib.sha256(tarball).hexdigest():
        raise RuntimeError(f"archive read-back differs ({len(back)} of {len(tarball)} bytes)")


def run(budget_s: float | None = None) -> dict:
    budget_s = RUN_BUDGET_S if budget_s is None else budget_s
    started = time.monotonic()
    total_archived = 0
    total_bytes = 0
    batch_num = 0
    stopped_by_budget = False
    run_stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%SZ")

    while True:
        if time.monotonic() - started >= budget_s:
            stopped_by_budget = True
            log.info("flight_events_cleanup: budget of %ds reached after %d batch(es); the rest waits for the next run",
                     budget_s, batch_num)
            break
        rows = db.export_old_flight_events(cutoff_days=RETENTION_DAYS, limit=BATCH_SIZE)
        if not rows:
            break

        flight_ids = [r["flight_id"] for r in rows]
        tarball = _build_archive_tarball(rows)
        tar_name = f"flight_events_archive_{run_stamp}_batch{batch_num:04d}.tar.gz"
        rel_path = f"{ARCHIVE_WEBDAV_DIR}/{tar_name}"

        try:
            _verified_offload(rel_path, tarball)
        except Exception as e:
            # Upload failed -- do NOT delete anything from the live table.
            # Better to retry next run (rows just get re-exported, oldest
            # first) than to lose data that was never actually archived.
            log.error(
                "flight_events_cleanup: verified offload failed on batch %d (%s), "
                "stopping this run -- %d row(s) in this batch remain live, "
                "%d already archived+deleted earlier in this run",
                batch_num, e, len(rows), total_archived,
            )
            break

        deleted = db.delete_flight_events_by_id(flight_ids)
        total_archived += len(rows)
        total_bytes += len(tarball)
        log.info(
            "flight_events_cleanup: batch %d -- archived %d row(s) (%d bytes) to %s, deleted %d",
            batch_num, len(rows), len(tarball), rel_path, deleted,
        )
        batch_num += 1

        if len(rows) < BATCH_SIZE:
            # Short batch -- protected-set exclusion is applied in SQL
            # before the LIMIT (see db.export_old_flight_events), so this
            # reliably means there's nothing more eligible right now.
            break

    if total_archived:
        log.info(
            "flight_events_cleanup: run complete -- %d row(s) archived (%d bytes total) across %d batch(es)%s",
            total_archived, total_bytes, batch_num, " (budget reached; backlog remains)" if stopped_by_budget else "",
        )
    else:
        log.info("flight_events_cleanup: nothing older than %dd archived this run", RETENTION_DAYS)
    return {"archived": total_archived, "bytes": total_bytes, "batches": batch_num, "budget_stop": stopped_by_budget}


def run_lookaside_continuity() -> dict | None:
    """2026-10-20 (bellwether batch): the daily route-continuity relink of the
    public-number -> ATC-callsign links (common.callsign_lookaside), riding this
    existing daily flight_events job instead of a new unit. It reads only the
    last ~16 days of flight_events, far inside RETENTION_DAYS, and runs before
    the archive pass. A failure is logged and never stops the archive."""
    try:
        from common import callsign_lookaside
        stats = callsign_lookaside.relink_by_route_continuity()
        log.info("flight_events_cleanup: lookaside continuity -- %d link(s), %d relinked, %d pushed, %d error(s)",
                 stats["links"], stats["relinked"], stats["pushed"], stats["errors"])
        return stats
    except Exception as e:  # noqa: BLE001
        log.error("flight_events_cleanup: lookaside continuity failed (archive continues): %s", e)
        return None


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    run_lookaside_continuity()
    run()
