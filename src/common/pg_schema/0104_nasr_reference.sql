-- 0104_nasr_reference.sql -- 2026-12-13, NAS tripwire spec v4 section 8 placement + section 10.3 NASR cadence.
-- common/nasr.py ensure_tables() is the SQLite twin (test suite only).
-- Tables: nasr_cycles, nasr_airports, nasr_tracon_airports, nasr_artcc_boundaries
--
-- Reference data from the FAA NASR 28-day subscription (public download): airports with their approach-control
-- provider, TRACON membership (the airports whose approach provider a TRACON is, drawn as their convex hull) and the
-- ARTCC boundary rings. A cycle is loaded in ONE transaction, so a failed load keeps the previous cycle whole.
-- nasr_cycles: one row per loaded cycle (effective date, source URL, sha256 of the zip, counts, fetched_at).
CREATE TABLE IF NOT EXISTS nasr_cycles (
    effective_date  TEXT PRIMARY KEY,
    source_url      TEXT,
    sha256          TEXT NOT NULL,
    fetched_at      DOUBLE PRECISION NOT NULL,
    airports        INTEGER NOT NULL DEFAULT 0,
    tracons         INTEGER NOT NULL DEFAULT 0,
    boundaries      INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS nasr_airports (
    nasr_id           TEXT PRIMARY KEY,
    icao_id           TEXT,
    name              TEXT,
    lat               DOUBLE PRECISION,
    lon               DOUBLE PRECISION,
    artcc             TEXT,
    approach_provider TEXT,
    cycle             TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_nasr_airports_icao ON nasr_airports(icao_id);
CREATE TABLE IF NOT EXISTS nasr_tracon_airports (
    tracon          TEXT NOT NULL,
    nasr_id         TEXT NOT NULL,
    cycle           TEXT NOT NULL,
    PRIMARY KEY (tracon, nasr_id)
);
CREATE TABLE IF NOT EXISTS nasr_artcc_boundaries (
    artcc           TEXT NOT NULL,
    altitude        TEXT NOT NULL,
    point_seq       INTEGER NOT NULL,
    lat             DOUBLE PRECISION NOT NULL,
    lon             DOUBLE PRECISION NOT NULL,
    cycle           TEXT NOT NULL,
    PRIMARY KEY (artcc, altitude, point_seq)
);
