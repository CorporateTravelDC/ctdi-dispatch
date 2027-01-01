-- 0116_es_plan_invites.sql -- paid-plan reader invites (2027-01-01, operator: "a paid subscription will come with an
-- invite at the monthly or annual limit, depending on subscription"; the members-era readers are invalidated; the
-- automation works from a hand-validated batch first, later from Stripe through common/es_invites.apply_plan_event).
-- Logic + SQLite twin: src/common/es_invites.py (ensure()). Additive only: two nullable columns on es_grants, one
-- source row, three new tables. The gate (verifier, _grant_live) is unchanged: a plan grant's expires_at is
-- paid_until + PLAN_GRACE_DAYS. Idempotent: IF NOT EXISTS / ON CONFLICT throughout.

SET LOCAL lock_timeout = '10s';

ALTER TABLE es_grants ADD COLUMN IF NOT EXISTS plan TEXT;                      -- monthly | annual | NULL (not a plan)
ALTER TABLE es_grants ADD COLUMN IF NOT EXISTS paid_until DOUBLE PRECISION;    -- end of the paid period, before grace

INSERT INTO exec_standard_sources (source, enabled, cap, label, notes) VALUES
  ('paid', true, NULL, 'Paid subscription', 'Plan invites: monthly or annual, issued by a reviewed batch or a plan event')
ON CONFLICT (source) DO NOTHING;

-- a staged list of readers and plans; nothing is issued until the operator approves it
CREATE TABLE IF NOT EXISTS es_plan_batches (
    id          TEXT PRIMARY KEY,                    -- pb_ + 10 hex
    created_at  DOUBLE PRECISION NOT NULL,
    created_by  TEXT,
    state       TEXT NOT NULL DEFAULT 'staged',      -- staged | approving | approved | refused
    total       INTEGER NOT NULL DEFAULT 0,
    problems    INTEGER NOT NULL DEFAULT 0,
    decided_at  DOUBLE PRECISION,
    decided_by  TEXT,
    reason      TEXT
);

CREATE TABLE IF NOT EXISTS es_plan_rows (
    batch_id  TEXT NOT NULL,
    line      INTEGER NOT NULL,
    email     TEXT,
    name      TEXT,
    plan      TEXT,
    source    TEXT,
    problem   TEXT,                                  -- NULL = the line is good
    grant_id  TEXT,
    result    TEXT,                                  -- issued | extended (after approval)
    PRIMARY KEY (batch_id, line)
);

-- one row per external event (ext_ref = the provider's event id): replays never extend twice
CREATE TABLE IF NOT EXISTS es_plan_events (
    ext_ref     TEXT PRIMARY KEY,
    ts          DOUBLE PRECISION NOT NULL,
    actor       TEXT,
    email_hash  TEXT NOT NULL,                       -- sha256 of the lower-case email; never the email
    plan        TEXT,
    kind        TEXT NOT NULL,                       -- paid | renewed | cancelled | refunded
    grant_id    TEXT,
    result      TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_es_grants_plan ON es_grants (email, plan);
