-- 0095_ladd_lookaside.sql -- 2026-12-01 (operator): LADD look-aside versions, hashes only.
--
-- faa_ladd_aircraft is the ONE master list; an import only adds and removes, never rebuilds. Each import
-- keeps a look-aside version of itself here so the master can be checked against it after the fact
-- (scripts/ladd_lookaside.py): role master_before / filter / remove / master_after, one row per identifier.
-- h = HMAC-SHA-256 under the operator's look-aside key of the identifier's canonical form; no identifier is
-- stored. Still kept on the box with the other LADD tables (scripts/backup/ctdi-backup-direct.sh LADD_TABLES).

CREATE TABLE IF NOT EXISTS faa_ladd_lookaside (
    import_seq  INTEGER NOT NULL,
    role        TEXT NOT NULL,
    h           TEXT NOT NULL,
    PRIMARY KEY (import_seq, role, h)
);
