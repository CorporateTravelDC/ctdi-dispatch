-- 0093_radio_licenses.sql -- 2026-11-27 (operator: a radio-tx approval needs the operator's call sign, cross-validated
-- against the FCC's own data). One row per configured call sign, from the FCC ULS complete amateur file (HD.dat and
-- AM.dat only; no names, addresses or other ULS fields). Written by scripts/radio/uls-refresh.py, read by
-- common.radio_license.validate. SQLite twin: radio_license.DDL. Idempotent.
CREATE TABLE IF NOT EXISTS radio_licenses (
    call_sign           TEXT PRIMARY KEY,
    license_status      TEXT NOT NULL,
    radio_service       TEXT,
    expired_date        TEXT,
    cancellation_date   TEXT,
    operator_class      TEXT,
    source_url          TEXT NOT NULL,
    file_last_modified  TEXT,
    file_sha256         TEXT,
    fetched_at          DOUBLE PRECISION NOT NULL
);
