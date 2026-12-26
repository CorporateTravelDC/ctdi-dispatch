"""common.feed_retention -- parse, log, then discard for the busy SWIM feeds (operator 2026-12-24).

Standing rule: every parser sees the whole NAS (common.airport_priority). The busy feeds are parsed for every
airport, but their raw rows do not stay for every airport:

  1. Parse every message, nationwide.
  2. Keep the derived rows for every airport: the existing event and state tables (surface_movement_events,
     itws_alerts, itws_runway_alerts, itws_wx_hourly, stdds_rvr, datis_snapshots), plus FEED_COUNTS_TABLE, the
     count of messages and records per feed, airport and UTC minute (count()).
  3. Keep the raw rows (RAW_FEEDS) only in a rolling window for a national airport (env knob per feed, default
     24 h). Tier 1-3 airports (common.airport_priority.ALERT_TIERS) and watched flights keep their current
     retention: this module never deletes them.
  4. MUST-SEND BEFORE DISCARD (operator 2026-12-24). spool(): each national raw hour that is older than the window
     is written to SPOOL_DIR/<feed>/<feed>-<YYYYMMDDTHH>Z.jsonl.gz (gzip JSONL: Python 3.13 has no zstd module and
     a new package would need a full repin). SPOOL_DIR is under /var/lib/corporatetraveldc, which every Borg
     archive of scripts/backup/ctdi-backup.sh includes; ctdi-backup.sh also hands the archive's new segments to
     proton_sync.py as must-send (uploaded first, not stopped by the time budget). Nothing is deleted here.
  5. release(): the rows of a spool file, and then the file, are deleted only when CONFIRM_FILE (written on the host
     by scripts/backup/feed_spool_confirm.py from the backup ledger) shows that file, with the same SHA-256, in a
     Borg archive AND in a later verified Proton upload. LOCAL ONLY, a held or failed sync, or no entry: the rows
     and the file stay. Deletes are paced: batches of PURGE_BATCH rows, a pause between batches, and a stop when
     load1 reaches the bar from common.load_baseline (relay rule, the old 24 as the fallback only).
  6. One reference row per (feed, airport, hour) in REFS_TABLE: first and last row time, row count, first and last
     row key, a SHA-256 over that airport's rows (canonical JSON, one line per row, sorted by key), the spool file
     and its SHA-256, and after the release the Borg archive name and the Proton upload record (ledger seq and
     entry hash). A later match against an outside archive, if one exists, can use it. The stored rows carry no
     JMS message id, so the key range is the table's own key, not a SWIM sequence number.
  7. hold_alerts(): an ops-health push when the held spool passes SPOOL_MAX_MB or SPOOL_MAX_AGE_H, or free space
     under SPOOL_DIR falls below SPOOL_MIN_FREE_GB (spool() also stops below that floor).

Where it runs: poller/skills/feed_raw_purge.py (poller job "feed-raw-purge", hourly). Postgres tables:
pg_schema/0110_feed_raw_window.sql; _ensure() is the SQLite twin (tests only). Never raises out of count().
"""
from __future__ import annotations

import gzip
import hashlib
import json
import logging
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

FEED_COUNTS_TABLE = "feed_minute_counts"
REFS_TABLE = "feed_discard_refs"
DEFAULT_WINDOW_HOURS = 24.0
PURGE_BATCH = int(os.environ.get("FEED_PURGE_BATCH", "500") or 500)
PURGE_PAUSE_S = float(os.environ.get("FEED_PURGE_PAUSE_S", "1.0") or 1.0)
PURGE_MAX_BATCHES = int(os.environ.get("FEED_PURGE_MAX_BATCHES", "200") or 200)
COUNT_KEEP_DAYS = int(os.environ.get("FEED_COUNT_RETENTION_DAYS", "14") or 14)
REF_KEEP_DAYS = int(os.environ.get("FEED_DISCARD_REF_RETENTION_DAYS", "400") or 400)
LOAD_FALLBACK = 24.0          # the old relay constant; the bar itself follows the measured baseline
SPOOL_DIR = Path(os.environ.get("FEED_SPOOL_DIR", "/var/lib/corporatetraveldc/feed-spool"))
CONFIRM_NAME = "CONFIRMED.json"          # written by scripts/backup/feed_spool_confirm.py on the host
SPOOL_MAX_MB = float(os.environ.get("FEED_SPOOL_MAX_MB", "2048") or 2048)
SPOOL_MAX_AGE_H = float(os.environ.get("FEED_SPOOL_MAX_AGE_H", "72") or 72)
SPOOL_MIN_FREE_GB = float(os.environ.get("FEED_SPOOL_MIN_FREE_GB", "5") or 5)
SPOOL_HOURS_PER_RUN = int(os.environ.get("FEED_SPOOL_HOURS_PER_RUN", "6") or 6)


@dataclass(frozen=True)
class RawFeed:
    table: str
    time_col: str               # TEXT ISO-8601 UTC, "%Y-%m-%dT%H:%M:%SZ"
    keys: tuple                 # the row key (delete by key)
    callsign_col: str | None    # a watched flight's rows are kept
    dest_col: str | None        # a tier 1-3 destination keeps the row too
    env: str                    # window knob, hours
    default_hours: float = DEFAULT_WINDOW_HOURS   # the window when the knob is unset
    keep_major_hubs: bool = False   # also keep every major hub's rows (ops_plan R6 and its backtests read them)


RAW_FEEDS: dict[str, RawFeed] = {
    "asdex": RawFeed("surface_tracks", "last_seen", ("airport", "track_id"), "callsign", None,
                     "ASDEX_RAW_WINDOW_HOURS"),
    "tdes": RawFeed("tdes_departure_events", "last_seen", ("airport", "callsign", "event_time"), "callsign",
                    "destination_airport", "TDES_RAW_WINDOW_HOURS"),
    "tdls": RawFeed("tdls_messages", "received_at", ("id",), "callsign", "destination_airport",
                    "TDLS_RAW_WINDOW_HOURS"),
    "itws": RawFeed("itws_forecast_accuracy", "received_at", ("airport", "generation_time"), None, None,
                    "ITWS_RAW_WINDOW_HOURS"),
    "rvr": RawFeed("stdds_rvr_history", "recorded_at", ("id",), None, None, "RVR_RAW_WINDOW_HOURS"),
    # 2026-12-26: METAR, SPECI and TAF from NWWS, every station (ingest.nwws_wx, pg_schema/0111). A week stays on the
    # box so ops_plan R6 can check a stated cause against the METAR at the planned time; older national hours are
    # spooled to Borg before delete, like every raw feed. Tier 1-3 airports, watched airports and the major hubs
    # keep theirs.
    "nwws_wx": RawFeed("wx_reports", "issued_at", ("id",), None, None, "NWWS_WX_RAW_WINDOW_HOURS", 168.0, True),
}


def window_hours(feed: str) -> float:
    """The rolling window for a national airport's raw rows. A missing, bad or non-positive value gives the feed's
    default (24 h unless the feed sets one)."""
    spec = RAW_FEEDS[feed]
    try:
        v = float(os.environ.get(spec.env, "") or spec.default_hours)
    except ValueError:
        v = spec.default_hours
    return v if v > 0 else spec.default_hours


def _iso(epoch: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


_DDL = (
    f"""CREATE TABLE IF NOT EXISTS {FEED_COUNTS_TABLE} (
        feed TEXT NOT NULL, airport TEXT NOT NULL, minute TEXT NOT NULL,
        messages INTEGER NOT NULL, records INTEGER NOT NULL,
        PRIMARY KEY (feed, airport, minute))""",
    f"""CREATE TABLE IF NOT EXISTS {REFS_TABLE} (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        feed TEXT NOT NULL, airport TEXT NOT NULL, source_table TEXT NOT NULL,
        first_at TEXT, last_at TEXT, row_count INTEGER NOT NULL,
        key_first TEXT, key_last TEXT, sha256 TEXT NOT NULL,
        window_hours REAL NOT NULL, hour TEXT NOT NULL, spool_file TEXT NOT NULL, spool_sha256 TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'spooled', borg_archive TEXT, proton_upload TEXT,
        spooled_at TEXT NOT NULL, released_at TEXT)""",
    f"CREATE INDEX IF NOT EXISTS idx_feed_discard_refs_feed_airport ON {REFS_TABLE} (feed, airport, last_at)",
    f"CREATE INDEX IF NOT EXISTS idx_feed_discard_refs_spool ON {REFS_TABLE} (feed, hour, status)",
)


def _ensure(c) -> None:
    from common import db_backend
    if db_backend.backend() == "postgres":
        return                                   # pg_schema/0110_feed_raw_window.sql
    for stmt in _DDL:
        c.execute(stmt)


# -- per-minute counts (derived, every airport) --------------------------------------------------------------------
_COUNTS: dict[tuple, list] = {}
_COUNTS_LOCK = threading.Lock()
_LAST_FLUSH = {"at": 0.0}
FLUSH_EVERY_S = 60.0


def count(feed: str, airport: str | None, records: int = 1, *, now: float | None = None) -> None:
    """Count one message (and its records) for (feed, airport, UTC minute), in memory; flushed about once a
    minute. Never raises: this is on the ingest hot path."""
    try:
        if not airport:
            return
        t = time.time() if now is None else now
        key = (feed, str(airport).upper(), _iso(t - t % 60))
        with _COUNTS_LOCK:
            cell = _COUNTS.setdefault(key, [0, 0])
            cell[0] += 1
            cell[1] += int(records or 0)
            due = t - _LAST_FLUSH["at"] >= FLUSH_EVERY_S
        if due:
            flush(now=t)
    except Exception as e:   # noqa: BLE001
        log.debug("feed_retention: count failed (%s)", type(e).__name__)


def flush(*, now: float | None = None) -> int:
    """Write the pending counts (additive upsert). Returns rows written; on a write error the counts are kept for
    the next flush. Never raises."""
    t = time.time() if now is None else now
    with _COUNTS_LOCK:
        pending = dict(_COUNTS)
        _COUNTS.clear()
        _LAST_FLUSH["at"] = t
    if not pending:
        return 0
    try:
        from common import db
        with db.conn() as c:
            _ensure(c)
            for (feed, apt, minute), (msgs, recs) in pending.items():
                c.execute(f"""INSERT INTO {FEED_COUNTS_TABLE} (feed, airport, minute, messages, records)
                              VALUES (?, ?, ?, ?, ?)
                              ON CONFLICT (feed, airport, minute) DO UPDATE SET
                                  messages = {FEED_COUNTS_TABLE}.messages + excluded.messages,
                                  records = {FEED_COUNTS_TABLE}.records + excluded.records""",
                          (feed, apt, minute, msgs, recs))
        return len(pending)
    except Exception as e:   # noqa: BLE001
        log.warning("feed_retention: count flush failed (%s); kept for the next flush", type(e).__name__)
        with _COUNTS_LOCK:
            for k, (m, r) in pending.items():
                cell = _COUNTS.setdefault(k, [0, 0])
                cell[0] += m
                cell[1] += r
        return 0


# -- must-send before discard: spool, confirm, release -------------------------------------------------------------
def kept_airports() -> frozenset:
    """Both code forms of every tier 1-3 airport and every active watch's airport: their raw rows are never spooled
    or deleted here."""
    from common import airport_priority as ap
    return ap.forms(ap.priority_codes() | ap.watched()[0])


def kept_callsigns() -> frozenset:
    """Every callsign an active flight watch may use (identifier, ICAO form, operating identities). Never raises."""
    from common import airport_priority as ap
    out = set(ap.watched()[1])
    try:
        from common import db
        from shared import watchlist as wl
        for e in db.get_watchlist_entries(entry_type="flight") or []:
            ident = str(e.get("identifier") or "").strip().upper().replace(" ", "")
            if ident:
                out.update(c.upper() for c in wl._watch_callsigns(e, ident))
    except Exception as e:   # noqa: BLE001 -- the identifiers alone still protect the rows
        log.debug("feed_retention: watch callsign forms not read (%s)", type(e).__name__)
    return frozenset(out)


def load_bar() -> float:
    from common.load_baseline import relay_bar
    return relay_bar(LOAD_FALLBACK)


def _canonical(row: dict) -> str:
    return json.dumps(row, sort_keys=True, default=str, separators=(",", ":"))


def _key(spec: RawFeed, row: dict) -> str:
    return "|".join(str(row.get(k)) for k in spec.keys)


def batch_reference(feed: str, airport: str, rows: list[dict], window: float) -> dict:
    """The reference fields for one airport's rows in one spooled hour (module docstring, step 6)."""
    spec = RAW_FEEDS[feed]
    rows = sorted(rows, key=lambda r: _key(spec, r))
    h = hashlib.sha256()
    for r in rows:
        h.update(_canonical(r).encode())
        h.update(b"\n")
    times = sorted(str(r.get(spec.time_col)) for r in rows if r.get(spec.time_col))
    return {"feed": feed, "airport": airport, "source_table": spec.table,
            "first_at": times[0] if times else None, "last_at": times[-1] if times else None,
            "row_count": len(rows), "key_first": _key(spec, rows[0]) if rows else None,
            "key_last": _key(spec, rows[-1]) if rows else None, "sha256": h.hexdigest(), "window_hours": window}


def major_hub_forms() -> frozenset:
    """Every major hub (common.ops_plan_major_hubs.json) in its FAA, ICAO and station forms. {} when unreadable."""
    try:
        from common import ops_plan
        return frozenset(f for k, v in ops_plan.major_hubs().items() for f in (k, v["icao"]))
    except Exception:   # noqa: BLE001
        return frozenset()


def _exclusions(spec: RawFeed, keep_apts, keep_calls) -> tuple[str, list]:
    sql, args = "", []
    if spec.keep_major_hubs:
        keep_apts = frozenset(keep_apts or ()) | major_hub_forms()
    if keep_apts:
        marks = ",".join("?" * len(keep_apts))
        sql += f" AND airport NOT IN ({marks})"
        args += sorted(keep_apts)
        if spec.dest_col:
            sql += f" AND ({spec.dest_col} IS NULL OR {spec.dest_col} NOT IN ({marks}))"
            args += sorted(keep_apts)
    if spec.callsign_col and keep_calls:
        sql += (f" AND ({spec.callsign_col} IS NULL OR UPPER({spec.callsign_col}) NOT IN "
                f"({','.join('?' * len(keep_calls))}))")
        args += sorted(keep_calls)
    return sql, args


def _hour(epoch: float) -> str:
    return time.strftime("%Y%m%dT%HZ", time.gmtime(epoch - epoch % 3600))


def _hour_bounds(hour: str) -> tuple[str, str]:
    import calendar
    t0 = calendar.timegm(time.strptime(hour, "%Y%m%dT%HZ"))
    return _iso(t0), _iso(t0 + 3600)


def spool_path(feed: str, hour: str) -> Path:
    return SPOOL_DIR / feed / f"{feed}-{hour}.jsonl.gz"


def _sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def free_gb(path: Path | None = None) -> float:
    p = path or SPOOL_DIR
    while not p.exists() and p != p.parent:
        p = p.parent
    st = os.statvfs(p)
    return st.f_bavail * st.f_frsize / 1e9


def _spooled_hours(c, feed: str) -> set[str]:
    return {r["hour"] for r in (dict(x) for x in c.execute(
        f"SELECT DISTINCT hour FROM {REFS_TABLE} WHERE feed = ?", (feed,)).fetchall())}


def _oldest_row_time(c, spec: RawFeed, cutoff: str, excl: str, args: list) -> str | None:
    r = c.execute(f"SELECT MIN({spec.time_col}) AS t FROM {spec.table} WHERE {spec.time_col} < ?{excl}",
                  (cutoff, *args)).fetchone()
    return dict(r).get("t") if r is not None else None


def spool(feed: str, *, now: float | None = None, loadavg=os.getloadavg, max_hours: int | None = None) -> dict:
    """Write up to max_hours national raw hours older than the window to the spool (one gzip JSONL per feed and
    hour, written to a temporary name and renamed), plus their reference rows (status 'spooled'). Deletes nothing.
    Stops on load, below the disk-free floor, or on an error. Returns {"feed", "hours", "rows", "stopped"}."""
    import calendar
    from common import db
    spec = RAW_FEEDS[feed]
    t = time.time() if now is None else now
    window = window_hours(feed)
    cutoff_epoch = t - window * 3600
    cutoff = _iso(cutoff_epoch - cutoff_epoch % 3600)           # whole hours only
    out = {"feed": feed, "hours": 0, "rows": 0, "stopped": None}
    excl, args = _exclusions(spec, kept_airports(), kept_callsigns())
    limit = max_hours or SPOOL_HOURS_PER_RUN
    try:
        with db.conn() as c:
            _ensure(c)
            done = _spooled_hours(c, feed)
            oldest = _oldest_row_time(c, spec, cutoff, excl, args)
    except Exception as e:   # noqa: BLE001
        log.error("feed_retention: %s spool scan failed (%s)", feed, type(e).__name__)
        out["stopped"] = "error"
        return out
    if not oldest:
        return out
    h = calendar.timegm(time.strptime(oldest[:13], "%Y-%m-%dT%H"))
    end = calendar.timegm(time.strptime(cutoff, "%Y-%m-%dT%H:%M:%SZ"))
    while h < end and out["hours"] < limit:
        hour = _hour(h)
        h += 3600
        if hour in done:
            continue
        if free_gb() < SPOOL_MIN_FREE_GB:
            out["stopped"] = "disk"
            break
        if loadavg()[0] >= load_bar():
            out["stopped"] = "load"
            break
        lo, hi = _hour_bounds(hour)
        try:
            with db.conn() as c:
                rows = [dict(r) for r in c.execute(
                    f"SELECT * FROM {spec.table} WHERE {spec.time_col} >= ? AND {spec.time_col} < ?{excl} "
                    f"ORDER BY {spec.time_col}", (lo, hi, *args)).fetchall()]
                if not rows:
                    continue
                path = spool_path(feed, hour)
                path.parent.mkdir(parents=True, exist_ok=True)
                tmp = path.with_suffix(".gz.tmp")
                with gzip.open(tmp, "wt", encoding="utf-8") as f:
                    f.write(_canonical({"_spool": {"feed": feed, "hour": hour, "table": spec.table,
                                                   "rows": len(rows), "window_hours": window}}) + "\n")
                    for r in rows:
                        f.write(_canonical(r) + "\n")
                os.replace(tmp, path)
                digest = _sha256_file(path)
                rel = str(path.relative_to(SPOOL_DIR))
                by_apt: dict[str, list[dict]] = {}
                for r in rows:
                    by_apt.setdefault(str(r.get("airport") or ""), []).append(r)
                for apt, group in sorted(by_apt.items()):
                    ref = batch_reference(feed, apt, group, window)
                    c.execute(f"""INSERT INTO {REFS_TABLE} (feed, airport, source_table, first_at, last_at, row_count,
                                      key_first, key_last, sha256, window_hours, hour, spool_file, spool_sha256,
                                      status, spooled_at)
                                  VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'spooled', ?)""",
                              (ref["feed"], ref["airport"], ref["source_table"], ref["first_at"], ref["last_at"],
                               ref["row_count"], ref["key_first"], ref["key_last"], ref["sha256"],
                               ref["window_hours"], hour, rel, digest, _iso(t)))
            out["hours"] += 1
            out["rows"] += len(rows)
        except Exception as e:   # noqa: BLE001
            log.error("feed_retention: %s spool of %s failed (%s)", feed, hour, type(e).__name__)
            out["stopped"] = "error"
            break
    return out


def read_confirmations(path: Path | None = None) -> dict:
    """{spool file (relative): {"sha256", "borg_archive", "proton_upload"}} from CONFIRM_FILE; {} when it is missing
    or not valid (then nothing is released)."""
    p = path or (SPOOL_DIR / CONFIRM_NAME)
    try:
        raw = json.loads(p.read_text())
        files = raw.get("files") or {}
        return {k: v for k, v in files.items() if isinstance(v, dict) and v.get("sha256")
                and v.get("borg_archive") and v.get("proton_upload")}
    except (OSError, ValueError, AttributeError):
        return {}


def _spool_rows(path: Path):
    with gzip.open(path, "rt", encoding="utf-8") as f:
        for line in f:
            row = json.loads(line)
            if "_spool" not in row:
                yield row


def release(feed: str, *, now: float | None = None, loadavg=os.getloadavg, sleep=time.sleep,
            batch: int | None = None, max_batches: int | None = None) -> dict:
    """Delete the rows of each confirmed spool file (only while the row is unchanged since the spool), mark its
    reference rows 'released' with the Borg archive and the Proton upload record, then delete the file. A file that
    is not confirmed, or whose SHA-256 differs from the confirmation, is held. Returns
    {"feed", "files", "deleted", "held", "stopped"}."""
    from common import db
    spec = RAW_FEEDS[feed]
    t = time.time() if now is None else now
    size, limit = batch or PURGE_BATCH, max_batches or PURGE_MAX_BATCHES
    conf = read_confirmations()
    out = {"feed": feed, "files": 0, "deleted": 0, "held": 0, "stopped": None}
    try:
        with db.conn() as c:
            _ensure(c)
            pending = sorted({r["spool_file"]: r["spool_sha256"] for r in (dict(x) for x in c.execute(
                f"SELECT spool_file, spool_sha256 FROM {REFS_TABLE} WHERE feed = ? AND status = 'spooled'",
                (feed,)).fetchall())}.items())
    except Exception as e:   # noqa: BLE001
        log.error("feed_retention: %s release scan failed (%s)", feed, type(e).__name__)
        out["stopped"] = "error"
        return out
    batches = 0
    where = " AND ".join(f"{k} = ?" for k in spec.keys)
    for rel, digest in pending:
        ok = conf.get(rel)
        path = SPOOL_DIR / rel
        if not ok or ok.get("sha256") != digest or not path.is_file() or _sha256_file(path) != digest:
            out["held"] += 1
            continue
        rows = list(_spool_rows(path))
        try:
            for i in range(0, len(rows), size):
                if batches >= limit:
                    out["stopped"] = "max_batches"
                    return out
                if loadavg()[0] >= load_bar():
                    out["stopped"] = "load"
                    return out
                with db.conn() as c:
                    for r in rows[i:i + size]:
                        cur = c.execute(f"DELETE FROM {spec.table} WHERE {where} AND {spec.time_col} = ?",
                                        (*(r.get(k) for k in spec.keys), r.get(spec.time_col)))
                        out["deleted"] += max(0, cur.rowcount or 0)
                batches += 1
                sleep(PURGE_PAUSE_S)
            with db.conn() as c:
                c.execute(f"""UPDATE {REFS_TABLE} SET status = 'released', borg_archive = ?, proton_upload = ?,
                                  released_at = ? WHERE feed = ? AND spool_file = ? AND status = 'spooled'""",
                          (str(ok["borg_archive"]), str(ok["proton_upload"]), _iso(t), feed, rel))
            path.unlink(missing_ok=True)
            out["files"] += 1
        except Exception as e:   # noqa: BLE001
            log.error("feed_retention: %s release of %s failed (%s)", feed, rel, type(e).__name__)
            out["stopped"] = "error"
            return out
    return out


def held_state(now: float | None = None) -> dict:
    """Bytes, file count and oldest age (hours) of the spool files on disk, and the free space under SPOOL_DIR."""
    t = time.time() if now is None else now
    files = [p for p in SPOOL_DIR.glob("*/*.jsonl.gz") if p.is_file()] if SPOOL_DIR.is_dir() else []
    size = sum(p.stat().st_size for p in files)
    oldest = min((p.stat().st_mtime for p in files), default=None)
    return {"files": len(files), "bytes": size,
            "oldest_age_h": round((t - oldest) / 3600, 1) if oldest else 0.0,
            "free_gb": round(free_gb(), 1)}


_HOLD_DEDUP = None


def hold_alerts(now: float | None = None, send=None) -> list[str]:
    """One ops-health push per reason change (PushDedup) when the held spool passes a limit. Returns the reasons."""
    global _HOLD_DEDUP
    st = held_state(now)
    why = []
    if st["bytes"] > SPOOL_MAX_MB * 1e6:
        why.append(f"held spool {st['bytes'] / 1e6:.0f} MB > {SPOOL_MAX_MB:g} MB")
    if st["oldest_age_h"] > SPOOL_MAX_AGE_H:
        why.append(f"oldest spool file {st['oldest_age_h']:g} h > {SPOOL_MAX_AGE_H:g} h")
    if st["free_gb"] < SPOOL_MIN_FREE_GB:
        why.append(f"free space {st['free_gb']:g} GB < {SPOOL_MIN_FREE_GB:g} GB")
    if not why:
        return why
    try:
        from common.push_dedup import PushDedup, content_hash
        if _HOLD_DEDUP is None:
            _HOLD_DEDUP = PushDedup("feed_spool_hold", dedup_secs=6 * 3600)
        key = content_hash("|".join(w.split(" ")[0] + w.split(" ")[1] for w in why))
        if not _HOLD_DEDUP.should_push("feed-spool", key):
            return why
        if send is None:
            from common import ntfy_push
            send = ntfy_push.send
        send("ops-health", "; ".join(why) + f". {st['files']} file(s) wait for a Borg archive and a verified "
             "Proton upload; raw rows stay in the database until both are confirmed.",
             title="Feed spool held", priority=4, tags="floppy_disk")
        _HOLD_DEDUP.record("feed-spool", key)
    except Exception as e:   # noqa: BLE001
        log.error("feed_retention: hold alert failed (%s)", type(e).__name__)
    return why


def prune_derived(*, now: float | None = None) -> int:
    """Drop counts older than COUNT_KEEP_DAYS and released reference rows older than REF_KEEP_DAYS."""
    from common import db
    t = time.time() if now is None else now
    with db.conn() as c:
        _ensure(c)
        n = c.execute(f"DELETE FROM {FEED_COUNTS_TABLE} WHERE minute < ?",
                      (_iso(t - COUNT_KEEP_DAYS * 86400),)).rowcount or 0
        n += c.execute(f"DELETE FROM {REFS_TABLE} WHERE status = 'released' AND released_at < ?",
                       (_iso(t - REF_KEEP_DAYS * 86400),)).rowcount or 0
    return n


def run_all(**kw) -> list[dict]:
    """Every raw feed: release what is confirmed, then spool what is due. Then the hold alerts and the derived prune.
    Stops early on load (the next run continues)."""
    results = []
    for feed in RAW_FEEDS:
        r = release(feed, **{k: v for k, v in kw.items() if k in ("now", "loadavg", "sleep", "batch", "max_batches")})
        results.append(r)
        if r["stopped"] == "load":
            break
        r = spool(feed, **{k: v for k, v in kw.items() if k in ("now", "loadavg", "max_hours")})
        results.append(r)
        if r["stopped"] in ("load", "disk"):
            break
    try:
        hold_alerts(kw.get("now"))
    except Exception as e:   # noqa: BLE001
        log.error("feed_retention: hold check failed (%s)", type(e).__name__)
    try:
        prune_derived(now=kw.get("now"))
    except Exception as e:   # noqa: BLE001
        log.error("feed_retention: derived prune failed (%s)", type(e).__name__)
    return results
