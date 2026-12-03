-- 0096_ladd_relists.sql -- 2026-12-03 (operator): removed, then listed again.
--
-- Replaces the permanent-removal rule of 0063 for one case: a filter file dated in a LATER week than an
-- aircraft's latest removal lifts that removal (the faa_ladd_removals row is deleted, the aircraft is listed
-- again). Each such aircraft is tracked here until it has held for two separate import weeks:
--   status pending     listed again; the next import week has not been imported yet
--          confirmed   still listed in the next import week's filter files (confirmed_on = that file's date)
--          cautionary  not listed in the next import week, or a same-week removal + listing imported with
--                      --same-week protect: it STAYS protected, note 'Current status unknown. Protected on
--                      cautionary protocol.'
-- Only a removal file dated after relisted_on takes it off again (scripts/import-ladd-filter.py).
-- A removal and a listing in the same week stops the import by default (exit 3, nothing written).
-- Identifiers in the same shape as faa_ladd_aircraft / faa_ladd_removals (same exposure; docs/LADD_CUI_HANDLING.md);
-- kept on the box with the other LADD tables (scripts/backup/ LADD_TABLES). Dates are the FAA files' YYYYMMDD.

CREATE TABLE IF NOT EXISTS faa_ladd_relists (
    n_number      TEXT PRIMARY KEY,
    removed_on    TEXT NOT NULL,
    removal_file  TEXT,
    relisted_on   TEXT NOT NULL,
    confirmed_on  TEXT,
    status        TEXT NOT NULL,
    note          TEXT,
    updated_at    DOUBLE PRECISION NOT NULL
);
