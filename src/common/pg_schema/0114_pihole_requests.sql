-- 0114_pihole_requests.sql -- scoped Pi-hole actions for agents (2026-12-30, operator: "a scoped permission for
-- routine work for Pi-hole ... similar to the watchlist adds", with deny.add added).
-- Writer: dispatch-web src/web/routes/pihole_actions.py (one row per request, state pending), then the root applier
--   config/pihole-actions/applier.py (state applied, refused or failed, with its result). Nothing here changes
--   Pi-hole by itself: only the applier does, after its own checks.
-- src/common/pihole_requests.py _DDL is the SQLite twin (test suite only). New table and index only.
-- Idempotent: IF NOT EXISTS throughout.

SET LOCAL lock_timeout = '10s';

CREATE TABLE IF NOT EXISTS pihole_requests (
    id          TEXT PRIMARY KEY,                 -- phr_ + 16 hex
    created_at  TEXT NOT NULL,                    -- UTC ISO
    actor       TEXT NOT NULL,                    -- the token's account label
    action      TEXT NOT NULL,                    -- check, allow.add, deny.add, rule.remove, client.label, embargo.exclude.add
    domain      TEXT NOT NULL DEFAULT '',         -- lower-case name ('' for client.label)
    kind        TEXT NOT NULL DEFAULT 'exact',    -- exact or wild
    client      TEXT NOT NULL DEFAULT '',         -- client.label: the device address
    label       TEXT NOT NULL DEFAULT '',         -- client.label: the label
    reason      TEXT NOT NULL DEFAULT '',         -- the requester's reason, plain characters only
    state       TEXT NOT NULL DEFAULT 'pending',  -- pending, awaiting-approval (over cap), applied, refused or failed
    result      TEXT NOT NULL DEFAULT '',         -- the applier's one-line outcome
    detail_json TEXT NOT NULL DEFAULT '{}',       -- the applier's checks (counts only, never other devices' names)
    applied_at  TEXT,
    batch_id    TEXT NOT NULL DEFAULT ''          -- 2026-12-31: the over-cap batch (slice_batches.id), '' when within caps
);

CREATE INDEX IF NOT EXISTS idx_pihole_requests_state ON pihole_requests (state, created_at);
CREATE INDEX IF NOT EXISTS idx_pihole_requests_actor ON pihole_requests (actor, created_at);
CREATE INDEX IF NOT EXISTS idx_pihole_requests_batch ON pihole_requests (batch_id, state);
