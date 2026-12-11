-- 0100_notams_event_alias_index.sql (2026-12-11)
-- delete_notam_event_aliases() (src/common/db.py) runs on every FNS NOTAM and deletes "Event_..." copies by facility
-- plus two LIKE '%...%' matches on raw_json. With no index it scanned the whole notams table (65 MB on 12-11):
-- 51 runs in 20 minutes, 0.78 s average, 1.5 s peak, in the Postgres slow-query log. This partial index holds only
-- the Event-keyed rows, by facility, so the delete reads that small set instead of the table.
-- Plain CREATE INDEX (migrations run in a transaction): notams writes wait while it builds, a few seconds.
CREATE INDEX IF NOT EXISTS notams_event_alias_facility_idx ON notams (facility) WHERE notam_id LIKE 'Event%';
