-- 0113_itws_detections.sql -- ITWS TRACON hazard map detections (2026-12-26, operator: "new SWIM feed message
-- types that we're not parsing, including tornadoes, gust fronts, and a few others").
-- Writer: ingest itws (itws_parser: Tornado Detections, Gust Front TRACON Map and Microburst TRACON Map products,
--   db.add_itws_detections). A row exists only when a map holds a detection; a quiet map writes nothing here.
-- Positions stay in the product's own frame (metres from the map origin, in fields_json); range_nm is the distance
--   from that origin, which does not depend on the map rotation.
-- Key: (site, product, generation_time, radar, det_key), insert-once. src/common/db.py _ITWS_PRODUCTS_DDL is the
--   SQLite twin (test suite only). New table and index only. Idempotent: IF NOT EXISTS throughout.

SET LOCAL lock_timeout = '10s';

CREATE TABLE IF NOT EXISTS itws_detections (
    site            TEXT NOT NULL,              -- ITWS site key (K + airport site, or the TRACON id as sent)
    product         TEXT NOT NULL,              -- tornado, gust_front or microburst
    generation_time TEXT NOT NULL,              -- UTC ISO, the product's own generation time
    radar           TEXT NOT NULL DEFAULT '',   -- radar id as sent ('' when the product names none)
    det_key         TEXT NOT NULL,              -- detection id within the radar
    kind            TEXT NOT NULL,              -- detection or prediction
    value_kt        DOUBLE PRECISION,           -- gust front wind shift hazard, or microburst velocity loss (kt)
    radius_m        DOUBLE PRECISION,           -- microburst radius (m)
    range_nm        DOUBLE PRECISION,           -- distance from the map origin (nm)
    forecasts       INTEGER,                    -- gust front forecast count
    fields_json     TEXT NOT NULL,              -- origin and raw offsets, or every leaf of a structure not yet typed
    received_at     TEXT NOT NULL,
    PRIMARY KEY (site, product, generation_time, radar, det_key)
);

CREATE INDEX IF NOT EXISTS idx_itws_detections_time ON itws_detections (generation_time);
