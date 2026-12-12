-- 0102_stdds_ismc.sql -- 2026-12-12, NAS disruption tripwire spec v4 section 11.1 (STDDS ISMC: link state and
-- whether data is flowing), approved under the code freeze (operator 2026-12-08: all of spec v4).
-- common/stdds_ismc.py and ingest/parsers/ismc_parser.py; _ensure() in ismc_parser is the SQLite twin (tests only).
-- Tables: stdds_ismc_links, stdds_ds_meters, stdds_ds_meter_hours
--
-- stdds_ismc_links: one row per ISMC link (any *Link element: starsLink, rvrLink, asdexLink, tdlsLink, ...),
-- upserted, never appended: ~98% of service-status bodies repeat verbatim (peer), so a repeat only bumps
-- last_seen and seen_count (flushed at most every 5 min per link). content_hash covers the decoded link
-- (status, mode and every connection); a changed hash also writes its transitions to nas_status_transitions
-- (source 'stdds_link'). facility = the placement key (TRACON for STARS, airport ICAO for the others).
--
-- stdds_ds_meters: per DS site and DRS:messageFreq meter, the last published COUNT (never m1, which decays for
-- an hour after a stop) and the frozen/advancing run lengths the judge needs across restarts.
-- stdds_ds_meter_hours: per site, meter and UTC hour, how many publications were seen and how many advanced,
-- so each stream's role (dead / sporadic / traffic-following / steady) is learned and only streams that
-- normally move at this hour are judged.
--
-- Retention (sized, operator rule 12-08: keep every message's effect, alert on change only): all three are
-- bounded by the number of links / meters (x24 hours); nothing here grows with time. Transitions and the DS
-- ring-buffer log lines go to nas_status_transitions (0097; 90 days, prune in a later phase).
--
-- Idempotent: CREATE ... IF NOT EXISTS.

CREATE TABLE IF NOT EXISTS stdds_ismc_links (
    link            TEXT PRIMARY KEY,
    family          TEXT NOT NULL,
    facility        TEXT NOT NULL,
    service         TEXT NOT NULL,
    service_status  TEXT,
    link_status     TEXT,
    link_mode       TEXT,
    connections     TEXT,
    content_hash    TEXT NOT NULL,
    first_seen      DOUBLE PRECISION NOT NULL,
    last_seen       DOUBLE PRECISION NOT NULL,
    changed_at      DOUBLE PRECISION NOT NULL,
    seen_count      BIGINT NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_stdds_ismc_links_facility ON stdds_ismc_links(facility);

CREATE TABLE IF NOT EXISTS stdds_ds_meters (
    site            TEXT NOT NULL,
    meter           TEXT NOT NULL,
    count_value     DOUBLE PRECISION,
    flat_runs       INTEGER NOT NULL DEFAULT 0,
    advancing_runs  INTEGER NOT NULL DEFAULT 0,
    verdict         TEXT NOT NULL DEFAULT 'unknown',
    updated_at      DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (site, meter)
);

CREATE TABLE IF NOT EXISTS stdds_ds_meter_hours (
    site            TEXT NOT NULL,
    meter           TEXT NOT NULL,
    utc_hour        INTEGER NOT NULL,
    pubs            INTEGER NOT NULL DEFAULT 0,
    advancing       INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (site, meter, utc_hour)
);
