-- 0115_slice_batches.sql -- over-cap batches of agent slice changes (2026-12-31, operator: "anything over 50 or
-- anything more than 10 an hour must be signed by a GPG-signed approval ... from a human account").
-- Writer: common/slice_overcap.py (dispatch-web opens a batch; scripts/slice-approve.sh seals it, attaches the
--   human's GPG signature and the approval resolves it). Read by the slice's applier through its pending route.
-- common/slice_overcap.py _DDL is the SQLite twin (test suite only). New table and index only.
-- Idempotent: IF NOT EXISTS throughout.

SET LOCAL lock_timeout = '10s';

CREATE TABLE IF NOT EXISTS slice_batches (
    id              TEXT PRIMARY KEY,               -- spb_ + 16 hex
    slice           TEXT NOT NULL,                  -- pihole, ...
    actor           TEXT NOT NULL,                  -- the account whose changes wait
    created_at      TEXT NOT NULL,                  -- UTC ISO
    state           TEXT NOT NULL DEFAULT 'open',   -- open, sealed, approved or refused
    approval_id     TEXT NOT NULL DEFAULT '',       -- approval_requests.id, kind slice-overcap
    command         TEXT NOT NULL DEFAULT '',       -- the exact text signed (one line per change, then its sha256)
    gpg_signature   TEXT NOT NULL DEFAULT '',       -- the human's detached, armoured signature over command
    gpg_fpr         TEXT NOT NULL DEFAULT '',       -- the verified key fingerprint
    gpg_account     TEXT NOT NULL DEFAULT '',       -- owner, or the human account in security/slice-approvers.conf
    gpg_verified_at TEXT,
    sealed_at       TEXT,
    resolved_at     TEXT
);

CREATE INDEX IF NOT EXISTS idx_slice_batches_state ON slice_batches (slice, state, created_at);
