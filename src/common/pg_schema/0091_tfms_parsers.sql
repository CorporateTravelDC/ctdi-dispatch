-- 0091_tfms_parsers.sql -- 2026-11-27 (SWIM parser spec, TFMS build). Number assigned 2026-11-27 (it was a placeholder); renamed to the next
-- free number when the relay builds the commit (the pending step-2 PG_TABLES and step-3 ERAM part A relays land
-- first). Two write-on-change tables, no per-message writes. SQLite twins: db._TFMS_DEICING_DDL and
-- db._TFMS_RAPT_DDL. Idempotent. Register both in common.db_backend.PG_TABLES after step 2 lands.
CREATE TABLE IF NOT EXISTS tfms_deicing_status (
    airport          TEXT PRIMARY KEY,
    status           TEXT,
    facility         TEXT,
    event_time       TEXT,
    entry_time       TEXT,
    remarks          TEXT,
    source_facility  TEXT,
    changed_at       DOUBLE PRECISION,
    seen_at          DOUBLE PRECISION
);

CREATE TABLE IF NOT EXISTS tfms_rapt_route_status (
    metroplex        TEXT NOT NULL,
    route_name       TEXT NOT NULL,
    worst_status     TEXT,
    summary_json     TEXT,
    product_time     TEXT,
    changed_at       DOUBLE PRECISION,
    seen_at          DOUBLE PRECISION,
    PRIMARY KEY (metroplex, route_name)
);
