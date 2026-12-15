-- 0107_flight_movements.sql -- 2026-12-14, actual takeoffs and landings for every flight TFMS carries (NAS tripwire
-- spec v4: the departure-collapse rule counts real departures). common/flight_movements.py _ensure() is the SQLite
-- twin (test suite only).
-- Tables: flight_movements
--
-- One row per (gufi, phase): phase 'dep' or 'arr', the actual time (TFMS departureInformation / arrivalInformation
-- with estimated="false"), origin and destination. No callsign, registration or address. Kept 14 days (pruned by
-- the NAS tripwire's 10-minute run). A new, small table: nothing here touches or locks flight_ooooi_times.
-- Idempotent: CREATE ... IF NOT EXISTS.

CREATE TABLE IF NOT EXISTS flight_movements (
    gufi        TEXT NOT NULL,
    phase       TEXT NOT NULL CHECK (phase IN ('dep', 'arr')),
    at          DOUBLE PRECISION NOT NULL,
    origin      TEXT,
    destination TEXT,
    recorded_at DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (gufi, phase)
);
CREATE INDEX IF NOT EXISTS idx_flight_movements_phase_at ON flight_movements (phase, at);
