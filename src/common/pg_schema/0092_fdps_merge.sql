-- Migration XXXX (number assigned when it lands, after the step-2/step-3 relays): FDPS field merge
-- (docs/SWIM_PARSER_SPEC.md FDPS section; sqlite twin SCHEMA_SWIM_FDPS_MERGE in src/common/db_swim.py).
-- Idempotent: ADD COLUMN IF NOT EXISTS, CREATE ... IF NOT EXISTS.

ALTER TABLE flight_events ADD COLUMN IF NOT EXISTS fdps_msg_at DOUBLE PRECISION;
ALTER TABLE flight_events ADD COLUMN IF NOT EXISTS actual_off_at DOUBLE PRECISION;
ALTER TABLE flight_events ADD COLUMN IF NOT EXISTS actual_on_at DOUBLE PRECISION;
ALTER TABLE flight_events ADD COLUMN IF NOT EXISTS controlled_departure_at DOUBLE PRECISION;
ALTER TABLE flight_events ADD COLUMN IF NOT EXISTS assigned_altitude_ft INTEGER;
ALTER TABLE flight_events ADD COLUMN IF NOT EXISTS sector TEXT;

CREATE TABLE IF NOT EXISTS fdps_holds (
    id           BIGSERIAL PRIMARY KEY,
    flight_id    TEXT NOT NULL,
    hold_fix     TEXT,
    efc_at       DOUBLE PRECISION,
    message_at   DOUBLE PRECISION,
    recorded_at  DOUBLE PRECISION NOT NULL,
    UNIQUE (flight_id, hold_fix, efc_at)
);
CREATE INDEX IF NOT EXISTS idx_fdps_holds_flight ON fdps_holds (flight_id, recorded_at);
