-- 0108_watch_milestone_sources.sql -- per-watch milestone source filter (2026-12-21, operator).
-- src/common/db.py init_db_v54 is the SQLite twin (test suite only).
-- Tables: watchlist_entries
--
-- watchlist_entries.milestone_sources: the source families whose milestone pushes a flight
-- watch takes (common.milestone_sources), stored as a comma list ("tbfm" or "tbfm,tfms") or
-- "all". NULL = every source, the behaviour before this column. Only the push is filtered: the
-- event is still written to watchlist_history, and the OOOI phase and the watch ETA are not
-- changed. A nullable column with no default: a catalogue-only change, no table rewrite.
-- lock_timeout 10 s so a long reader makes the migration fail fast (a rerun retries).
-- Idempotent: ADD COLUMN IF NOT EXISTS.

SET LOCAL lock_timeout = '10s';

ALTER TABLE watchlist_entries ADD COLUMN IF NOT EXISTS milestone_sources TEXT;
