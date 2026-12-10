-- 0099_demo_archive_days.sql (2026-12-08, operator: demo snapshots to Proton, then keep 48 h on the box)
-- One row per UTC day of demo_snapshots exported off the box by scripts/backup/demo_archive.py: the encrypted
-- object's size and hashes, when it was uploaded and verified remotely, and when its rows were shed locally.
-- A day is deleted from demo_snapshots only after verified_at is set. demo.db.seed_status counts verified days
-- as available history, so readiness does not drop when the box keeps only 48 h.
CREATE TABLE IF NOT EXISTS demo_archive_days (
    day          TEXT PRIMARY KEY,          -- YYYY-MM-DD (UTC)
    row_count    BIGINT NOT NULL,
    bytes        BIGINT NOT NULL,           -- ciphertext size
    sha256       TEXT   NOT NULL,           -- ciphertext
    sha1         TEXT   NOT NULL,
    remote       TEXT   NOT NULL,           -- rclone remote:path of the object
    uploaded_at  DOUBLE PRECISION NOT NULL,
    verified_at  DOUBLE PRECISION,          -- remote size (+ sha1 when the backend gives one) matched
    shed_at      DOUBLE PRECISION           -- local rows deleted
);
