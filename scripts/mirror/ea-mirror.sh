#!/usr/bin/env bash
# scripts/mirror/ea-mirror.sh -- the operator account's read mirror for the EA (operator 2026-11-26).
#
# Why: the EA account cannot read the operator's journals, the backup ledger, the Borg list, the SWIM census or its
# samples, and the operator kept running one-off relays just to show it. Standing rule (operator 11-26): anything the
# EA needs to read natively goes in here instead. Runs every 30 min (idle priority) from corporatetraveldc-ea-mirror.timer as the
# operator, and publishes into /srv/ctdc-ea/mirror/ (the operator + EA private folder; default ACLs give the EA read).
#
# Never a secret: everything is collected into a private working copy (~/.local/state/ea-mirror/work, 0700), then
# scripts/leak-guard/transcript_leak_scan.py REDACTS it (every live secret value, token shapes, LADD identifiers,
# receiver coordinates) and SCANS it again; only a clean copy is published. A scan that still finds anything, or a
# LADD/coords class that could not be checked, publishes nothing and fails the unit (OnFailure alerts).
#
# Contents (all text; .txt/.log so the scanner reads them):
#   journal/user/<unit>.log        corporatetraveldc-* user units, incremental (journal cursor), newest 3000 lines each
#   journal/system/                boots.txt, previous-boot-tail.log, kernel-warnings{,-previous-boot}.log
#   backup/                        ledger-tail.jsonl (400 lines), proton-sync.last.log, borg-archives.txt (hourly)
#   census/unparsed-7d.txt         SWIM types the census saw but no parser handled, per feed, last 7 days
#   census/feeds-24h.txt           per feed: handled / unhandled message counts, last 24 h
#   census/samples/<feed>/<day>/   the census's own (already redacted) samples, last 3 days, as .xml.txt
#   db/table-sizes.txt, db/vault-growth.txt, db/compile-history.txt, db/gate-baggage.txt (counts and minutes only)
#   vault/<folder>/<note>.md.txt   vault folders listed in scripts/mirror/vault-folders.conf (newest N each), read
#                                  through the web container's own vault client (2026-12-13)
#   UPDATED                        when this run published
set -euo pipefail
REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
HERE="${REPO_DIR}/scripts/mirror"
DEST="${EA_MIRROR_DIR:-/srv/ctdc-ea/mirror}"
PRIV="${HOME}/.local/state/ea-mirror"
W="${PRIV}/work"
SAMPLES="${SWIM_SAMPLE_DIR:-/var/lib/corporatetraveldc/swim-samples}"
BSTATE="${HOME}/.local/state/ctdc-backup"
ENV_FILE=/etc/corporatetraveldc/dispatch.env
log() { printf '[%s] [ea-mirror] %s\n' "$(date -u +%FT%TZ)" "$*"; }
envval() { grep -m1 "^$1=" "$ENV_FILE" 2>/dev/null | cut -d= -f2- || true; }   # parsed, never sourced
psql_q() {   # $1 = SQL file; tab-free " | " separated rows
  podman exec -i corporatetraveldc-pgsql sh -c 'PGPASSWORD="$POSTGRES_PASSWORD" psql -w -U "$POSTGRES_USER" -d "$POSTGRES_DB" -At -F " | " -v ON_ERROR_STOP=1' < "$1"
}

install -d -m 0700 "$PRIV" "$W" "$W/journal/user" "$W/journal/system" "$W/backup" "$W/census" "$W/db"
exec 7>"${PRIV}/.lock"; flock -n 7 || { log "another mirror run is active"; exit 0; }

# ---- journals (incremental through the journal cursor; each unit file keeps its newest lines) ----------------
# journalctl takes ONE of --since / --cursor-file (2026-11-26: both together failed every run). The first run reads
# the last 26 h and then records where the journal ends; every later run continues from that cursor.
JF=(-o json --output-fields=_SYSTEMD_USER_UNIT,MESSAGE --no-pager -q)
if [[ -s "${PRIV}/user.cursor" ]]; then
  journalctl --user --cursor-file="${PRIV}/user.cursor" "${JF[@]}" | python3 "${HERE}/ea_mirror_split.py" "$W/journal/user" 3000
else
  journalctl --user --since -26h "${JF[@]}" | python3 "${HERE}/ea_mirror_split.py" "$W/journal/user" 3000
  journalctl --user -n 1 --cursor-file="${PRIV}/user.cursor" -o cat --no-pager -q >/dev/null
fi
find "$W/journal/user" -name '*.log' ! -name 'corporatetraveldc-*' -delete 2>/dev/null || true
journalctl --list-boots --no-pager > "$W/journal/system/boots.txt" 2>&1 || true
journalctl -b -1 -n 300 -o short-iso --no-pager -q > "$W/journal/system/previous-boot-tail.log" 2>&1 || true
journalctl -k -b 0 -p warning -o short-iso --no-pager -q 2>/dev/null | tail -n 500 > "$W/journal/system/kernel-warnings.log" || true
journalctl -k -b -1 -p warning -o short-iso --no-pager -q 2>/dev/null | tail -n 500 > "$W/journal/system/kernel-warnings-previous-boot.log" || true

# ---- backup state ---------------------------------------------------------------------------------------------
[[ -f "$BSTATE/ledger.jsonl" ]] && tail -n 400 "$BSTATE/ledger.jsonl" > "$W/backup/ledger-tail.jsonl"
[[ -f "$BSTATE/proton-sync.last.log" ]] && cp "$BSTATE/proton-sync.last.log" "$W/backup/proton-sync.last.log"
# borg list takes the repository lock; a `borg create` starting at that instant would fail. So: once a day, only
# 12:00-20:00Z (the nightly runs 03:40-03:50Z), and only while holding the backup's own lock (the hourly catch-up
# steps aside quietly when that lock is held).
hour=$(date -u +%H)
if (( 10#$hour >= 12 && 10#$hour < 20 )) && { [[ ! -f "$W/backup/borg-archives.txt" ]] || [[ -n "$(find "$W/backup/borg-archives.txt" -mmin +1380 2>/dev/null)" ]]; }; then
  R="$(envval BACKUP_REPO)"; R="${R:-$BSTATE/borg}"
  P="$(envval BACKUP_PASSPHRASE_FILE)"; P="${P:-/etc/corporatetraveldc/backup/borg-passphrase}"
  if out="$(flock -n "$BSTATE/.lock" podman unshare env BORG_PASSCOMMAND="cat $P" BORG_REPO="$R" borg list --lock-wait 5 --format '{time} {archive}{NL}' 2>/dev/null)"; then
    { echo "# borg list at $(date -u +%FT%TZ): $(grep -c . <<< "$out") archive(s)"; printf '%s\n' "$out"; } > "$W/backup/borg-archives.txt"
  fi                                   # a backup holds the lock: keep the previous list
fi

# ---- SWIM census + database sizes (SELECT only) --------------------------------------------------------------
Q="$(mktemp "${PRIV}/q.XXXX")"
cat > "$Q" <<'SQL'
SELECT feed, msg_type, sum(n) AS msgs,
       to_char(to_timestamp(min(hour_start)) AT TIME ZONE 'UTC', 'MM-DD HH24"Z"') AS first_seen,
       to_char(to_timestamp(max(hour_start)) AT TIME ZONE 'UTC', 'MM-DD HH24"Z"') AS last_seen
FROM swim_message_census
WHERE handled = 0 AND feed NOT LIKE '%@dest%' AND hour_start >= extract(epoch FROM now() - interval '7 days')
GROUP BY feed, msg_type ORDER BY feed, msgs DESC;
SQL
{ echo "# feed | msg_type | msgs | first_seen | last_seen   (unhandled, last 7 days, at $(date -u +%FT%TZ))"; psql_q "$Q"; } > "$W/census/unparsed-7d.txt" 2>&1 || true
cat > "$Q" <<'SQL'
SELECT feed, sum(n) FILTER (WHERE handled = 1) AS handled, sum(n) FILTER (WHERE handled = 0) AS unhandled
FROM swim_message_census WHERE feed NOT LIKE '%@dest%' AND hour_start >= extract(epoch FROM now() - interval '24 hours')
GROUP BY feed ORDER BY feed;
SQL
{ echo "# feed | handled | unhandled   (last 24 h)"; psql_q "$Q"; } > "$W/census/feeds-24h.txt" 2>&1 || true
cat > "$Q" <<'SQL'
SELECT relname, pg_total_relation_size(c.oid) AS bytes, pg_size_pretty(pg_total_relation_size(c.oid))
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind = 'r' AND n.nspname NOT IN ('pg_catalog', 'information_schema')
ORDER BY 2 DESC LIMIT 30;
SELECT 'database total', pg_database_size(current_database()), pg_size_pretty(pg_database_size(current_database()));
SQL
{ echo "# table | bytes | size   (dispatch database, at $(date -u +%FT%TZ))"; psql_q "$Q"; } > "$W/db/table-sizes.txt" 2>&1 || true
# 2026-12-10: db/demo-snapshots-age.txt dropped -- the demo recorder and its archive are retired.
# 2026-12-07 (operator: the longitudinal view of what the vault has learned): counts and dates only, no paths,
# titles or content. Documents by the day they were indexed and how they came in, plus every compile run.
cat > "$Q" <<'SQL'
SELECT 'sample', coalesce(mtime, ''), coalesce(indexed_at::text, '') FROM vault_documents ORDER BY id LIMIT 3;
-- 2026-12-07 (operator: "first created, last modified and last indexed, all three"). Counts per day for each.
--   created:  the note's own front matter (captured_at / created / created_at / submitted_at / date), else the
--             <YYYYMMDD>T<HHMMSS>Z stamp in a contribution's file name, else the file's mtime
--   modified: the file's mtime ('Tue, 11 Aug 2026 22:43:46 GMT'), else indexed_at
--   indexed:  indexed_at (moves on every bulk re-index: 08-18, 10-07)
WITH v AS (
  SELECT coalesce(d.ingest_method, '-') AS method,
         CASE WHEN d.mtime ~ '^[A-Z][a-z]{2}, [0-9]{2} [A-Z][a-z]{2} [0-9]{4} '
              THEN to_char(to_date(substr(d.mtime, 6, 11), 'DD Mon YYYY'), 'YYYY-MM-DD') END AS mday,
         substring(n.content from '\n(?:captured_at|created|created_at|submitted_at|date): *"?([0-9]{4}-[0-9]{2}-[0-9]{2})') AS fmday,
         substring(d.path from '/([0-9]{8})T[0-9]{6}Z') AS stamp,
         left(d.indexed_at::text, 10) AS iday
  FROM vault_documents d LEFT JOIN vault_notes_fulltext n ON n.path = d.path
), w AS (
  SELECT method, iday,
         coalesce(mday, iday) AS modified,
         coalesce(fmday, CASE WHEN stamp IS NOT NULL THEN to_char(to_date(stamp, 'YYYYMMDD'), 'YYYY-MM-DD') END, mday, iday) AS created,
         CASE WHEN fmday IS NOT NULL THEN 'frontmatter' WHEN stamp IS NOT NULL THEN 'filename' WHEN mday IS NOT NULL THEN 'mtime' ELSE 'indexed' END AS created_from
  FROM v
)
SELECT 'created', created, method, count(*) FROM w GROUP BY 2, 3
UNION ALL SELECT 'modified', modified, method, count(*) FROM w GROUP BY 2, 3
UNION ALL SELECT 'indexed', iday, method, count(*) FROM w GROUP BY 2, 3
UNION ALL SELECT 'created-from', created_from, '-', count(*) FROM w GROUP BY 2
ORDER BY 1, 2, 3;
SQL
{ echo "# kind | day | ingest method | documents   (vault_documents: first created / last modified / last indexed, per day; created-from rows say where each created date came from)"; psql_q "$Q"; } > "$W/db/vault-growth.txt" 2>&1 || true
cat > "$Q" <<'SQL'
SELECT to_char(started_at, 'YYYY-MM-DD') AS day, count(*) AS runs, count(*) FILTER (WHERE ok) AS ok, max(derivations), max(concepts), max(compile_seq)
FROM semantic_compile_runs GROUP BY 1 ORDER BY 1;
SQL
{ echo "# day | runs | ok | max derivations | max concepts | last compile_seq   (semantic_compile_runs by day)"; psql_q "$Q"; } > "$W/db/compile-history.txt" 2>&1 || true

# 2026-12-13 (operator: "did gate/baggage assignments lose fidelity, or just come later and less often?"): counts by
# day, feed and field, the resolved-value change history, the AeroAPI fallback calls, and (last, because the
# flight_events join may hit the statement timeout and psql stops at the first error) how early each arrival-side
# baggage/gate value first appeared before the leg's arrival. Counts and minutes only: no flight, value, airport or
# leg key leaves the database.
Q="$W/gb.sql"
cat > "$Q" <<'SQL'
SELECT 'obs', substr(observed_at, 1, 10), source, side, field, count(*), count(DISTINCT leg_key)
  FROM gate_baggage_observations WHERE observed_at >= to_char(now() - interval '21 days', 'YYYY-MM-DD')
  GROUP BY 2, 3, 4, 5 ORDER BY 2, 3, 4, 5;
SELECT 'changes', substr(resolved_at, 1, 10), side, field, coalesce(source, '-'), coalesce(new_status, '-'), count(*)
  FROM gate_baggage_assignment_history WHERE resolved_at >= to_char(now() - interval '21 days', 'YYYY-MM-DD')
  GROUP BY 2, 3, 4, 5, 6 ORDER BY 2, 3, 4, 5, 6;
SELECT 'aeroapi', call_day, purpose, coalesce(http_status::text, '-'), coalesce(outcome, '-'), count(*)
  FROM aeroapi_gate_calls WHERE call_day >= to_char(now() - interval '21 days', 'YYYY-MM-DD')
  GROUP BY 2, 3, 4, 5 ORDER BY 2, 3, 4, 5;
SELECT 'lead', d, field, count(*), round(percentile_cont(0.5) WITHIN GROUP (ORDER BY lead_min)::numeric, 0),
       round(percentile_cont(0.1) WITHIN GROUP (ORDER BY lead_min)::numeric, 0)
  FROM (SELECT o.field, substr(min(o.observed_at), 1, 10) AS d,
               extract(epoch FROM (max(fe.on_ts) - min(o.observed_at)::timestamptz)) / 60.0 AS lead_min
          FROM gate_baggage_observations o
          -- 2026-12-13: flight_events.arrival_time is mostly NULL (the first run returned no rows); the landing time
          -- is the OOOI ON time, matched by carrier and number, nearest within a day (airport codes differ in form).
          JOIN LATERAL (SELECT f.airline_on_time::timestamptz AS on_ts FROM flight_ooooi_times f
                         WHERE f.airline = o.carrier AND f.flight_num = o.flight_num
                           AND f.airline_on_time ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}'
                           AND abs(extract(epoch FROM f.airline_on_time::timestamptz)
                                   - extract(epoch FROM o.observed_at::timestamptz)) < 86400
                         ORDER BY abs(extract(epoch FROM f.airline_on_time::timestamptz)
                                      - extract(epoch FROM o.observed_at::timestamptz)) LIMIT 1) fe ON true
         WHERE o.side = 'arrival' AND o.field IN ('baggage', 'gate')
           AND o.observed_at >= to_char(now() - interval '21 days', 'YYYY-MM-DD')
         GROUP BY o.leg_key, o.field) x
 GROUP BY 2, 3 ORDER BY 2, 3;
SQL
{ echo "# kind | day | ... | count   (gate/baggage. obs: origin-feed side field n legs; changes: side field origin-feed new_status n;"
  echo "#  aeroapi: purpose http outcome n; lead: day field legs median_min p10_min, first arrival-side value before arrival)"
  psql_q "$Q"; } > "$W/db/gate-baggage.txt" 2>&1 || true
rm -f "$Q"

# ---- census samples (the census already redacts them when it writes them) ------------------------------------
rm -rf "$W/census/samples"; mkdir -p "$W/census/samples"
if [[ -d "$SAMPLES" ]]; then
  for feed in "$SAMPLES"/*/; do
    f="$(basename "$feed")"
    for day in $(ls "$feed" 2>/dev/null | sort | tail -n 3); do
      [[ -d "$feed/$day" ]] || continue
      mkdir -p "$W/census/samples/$f/$day"
      for s in $(ls "$feed/$day" | awk '{t=$0; sub(/-[0-9]+\.xml$/, "", t); if (++c[t] <= 3) print}'); do
        cp "$feed/$day/$s" "$W/census/samples/$f/$day/${s}.txt"
      done
    done
  done
fi

# ---- vault folders the EA's research route cannot reach (2026-12-13) -----------------------------------------
# Read inside the web container with its own vault client (its credentials never pass through this shell); the
# container prints JSON lines and this side writes them. A folder that fails is noted in vault/INDEX.txt and the
# rest of the mirror still publishes. Everything below is redacted and scanned like the rest before it is published.
rm -rf "$W/vault"; mkdir -p "$W/vault"
VCONF="${HERE}/vault-folders.conf"
if [[ -f "$VCONF" ]]; then
  mapfile -t VDIRS < <(grep -vE '^[[:space:]]*(#|$)' "$VCONF")
  podman exec -i "${GOV_WEB_CONTAINER:-systemd-corporatetraveldc-web}" python3 - "${VDIRS[@]}" \
      < "${HERE}/vault_fetch.py" 2>/dev/null \
    | python3 "${HERE}/vault_write.py" "$W/vault" \
    || log "vault folders: fetch failed; see vault/INDEX.txt"
fi

# ---- redact, verify, publish ---------------------------------------------------------------------------------
SCAN=("${REPO_DIR}/scripts/with-dispatch-env.sh" python3 "${REPO_DIR}/scripts/leak-guard/transcript_leak_scan.py")
"${SCAN[@]}" redact --root "$W" --include-live --require-ladd --require-coords </dev/null >/dev/null
if ! "${SCAN[@]}" scan --root "$W" --require-ladd --require-coords </dev/null >/dev/null; then
  log "the leak scan still finds something (or could not check LADD / coordinates) after redaction: NOT publishing"
  exit 1
fi
date -u +%FT%TZ > "$W/UPDATED"
install -d -m 0750 "$DEST"
rsync -a --delete --chmod=D0750,F0640 "$W"/ "$DEST"/
# 2026-11-26: the copied files did not inherit the EA's read entry from the folder's default ACL (the census hand-off
# samples were unreadable to it), so it is set explicitly on every publish.
setfacl -R -m "u:${EA_MIRROR_READER:-ctdc-agent-anthropic-claude-ea}:rX" "$DEST"
log "published to ${DEST} ($(find "$DEST" -type f | wc -l) files, $(du -sh "$DEST" | cut -f1))"
