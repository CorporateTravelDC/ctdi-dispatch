-- 0090_itws_products.sql -- 2026-11-27 (docs/SWIM_PARSER_SPEC.md, "ITWS"). Number assigned 2026-11-27 (it was a placeholder); the relay
-- renames this to the next free number after the pending step 2 (PG_TABLES) and step 3 (ERAM part A) relays.
-- Tables for the four ITWS products that were dropped on every arrival. SQLite twin: db._ITWS_PRODUCTS_DDL.
-- Small tables, no index beyond the primary keys; no grid or raster is ever stored. Idempotent.

-- Forecast Accuracy: the eight 30/60-minute scores, one row per (airport, generation time), insert-once.
CREATE TABLE IF NOT EXISTS itws_forecast_accuracy (
    airport          TEXT NOT NULL,
    generation_time  TEXT NOT NULL,
    sa30 DOUBLE PRECISION, sa60 DOUBLE PRECISION, sr30 DOUBLE PRECISION, sr60 DOUBLE PRECISION,
    wa30 DOUBLE PRECISION, wa60 DOUBLE PRECISION, wr30 DOUBLE PRECISION, wr60 DOUBLE PRECISION,
    received_at      TEXT NOT NULL,
    PRIMARY KEY (airport, generation_time)
);

-- Configured Alerts: latest state per (airport, alert region), written on change plus a heartbeat.
CREATE TABLE IF NOT EXISTS itws_runway_alerts (
    airport          TEXT NOT NULL,
    region_id        TEXT NOT NULL,
    rwy_config       TEXT,
    alert_type       TEXT,              -- NULL = no alert in this region
    value_kt         DOUBLE PRECISION,
    first_loc        TEXT,
    last_loc         TEXT,
    llwas_dir        DOUBLE PRECISION,
    llwas_kt         DOUBLE PRECISION,
    radar_impaired   INTEGER,
    llwas_impaired   INTEGER,
    wind_dir         DOUBLE PRECISION,
    wind_kt          DOUBLE PRECISION,
    gust_kt          DOUBLE PRECISION,
    alert_time       TEXT,
    valid_until      TEXT,
    changed_at       TEXT NOT NULL,
    last_seen        TEXT NOT NULL,
    PRIMARY KEY (airport, region_id)
);

-- Precipitation 5nm: hourly maxima per airport from the in-memory decode of the grid.
CREATE TABLE IF NOT EXISTS itws_wx_hourly (
    airport          TEXT NOT NULL,
    hour_start       TEXT NOT NULL,     -- UTC, YYYY-MM-DDTHH:00:00Z
    max_level        INTEGER NOT NULL,  -- NWS level 0-6 anywhere in the 5 nm grid
    near_max_level   INTEGER NOT NULL,  -- within 2.5 nm of the grid centre
    max_heavy_cells  INTEGER NOT NULL,  -- most cells at level 3 or above in one generation
    samples          INTEGER NOT NULL,
    last_generation  TEXT NOT NULL,
    updated_at       TEXT NOT NULL,
    PRIMARY KEY (airport, hour_start)
);

-- Wind Profile: latest profile per (airport, location), written on change plus a heartbeat.
CREATE TABLE IF NOT EXISTS itws_wind_profiles (
    airport          TEXT NOT NULL,
    location         TEXT NOT NULL,
    generation_time  TEXT NOT NULL,
    grid_row         INTEGER,
    grid_col         INTEGER,
    levels_json      TEXT NOT NULL,     -- [{alt_ft, dir_deg, kt, quality}, ...]
    changed_at       TEXT NOT NULL,
    last_seen        TEXT NOT NULL,
    PRIMARY KEY (airport, location)
);
