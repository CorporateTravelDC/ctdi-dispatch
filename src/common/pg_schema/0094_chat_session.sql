-- 0094_chat_session.sql -- 2026-11-29 (Ask rebuild P1): per-session Ask history. (0090-0093 are held by pending
-- batches: parsers-2/3/4 and radio-tx2; pg_migrate tracks files by name, so the order they land in does not matter.)
-- chat_messages (0056) held one history for every drawer, and DELETE /api/chat/history cleared it
-- for everyone. Each drawer now sends its own session id; '' is the shared pre-P1 history, so the
-- rows already stored stay readable by a client that sends none. SQLite twin: db.SCHEMA, and
-- src/runner/main.py _chat_db_init() adds the column to an older SQLite file. Idempotent.
ALTER TABLE chat_messages ADD COLUMN IF NOT EXISTS session TEXT NOT NULL DEFAULT '';
CREATE INDEX IF NOT EXISTS idx_chat_session_ts ON chat_messages(session, ts);
