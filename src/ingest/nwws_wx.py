"""ingest.nwws_wx -- METAR, SPECI and TAF reports from NWWS-OI, every station in the country (operator 2026-12-26).

NWWS-OI already delivers every METAR and TAF that the NWS sends. Until now ingest.nwws dropped them: it kept only
alert and WPC products, and only from the regional offices. Standing rule (operator 2026-12-24 and 2026-12-26):
every parser defaults to nationwide; a DC-only run is a test stage, never the shipped scope.

  kind_of(awips, ttaaii)        -> "METAR" | "TAF" | None   (which products this module takes)
  parse_reports(kind, body, now) -> [{airport, kind, issued_at, valid_from, valid_to, raw}]   (pure)
  handle(kind, body)            -> rows stored (insert-once on (airport, kind, issued_at)); never raises
  store(rows, now)              -> the insert-once write, shared with the national cache fetcher (poller.fetchers.wx_awc)

A collective holds many reports, each ended by "=". A METAR collective can also mark single reports SPECI. Day
and time come as DDHHMMZ with no month: the month is taken from `now`, and a day later than tomorrow is read as
last month. Table: wx_reports (pg_schema/0111; _ensure() is the SQLite twin for tests). Retention:
common.feed_retention feed "nwws_wx". Each stored report is counted per station (feed_retention.count).
"""
from __future__ import annotations

import datetime as dt
import logging
import re
import time

log = logging.getLogger(__name__)

TABLE = "wx_reports"
_STATION_RX = re.compile(r"^[A-Z][A-Z0-9]{3}$")
_TIME_RX = re.compile(r"^(\d{2})(\d{2})(\d{2})Z$")
_VALID_RX = re.compile(r"^(\d{2})(\d{2})/(\d{2})(\d{2})$")
_LEADERS = {"METAR", "SPECI", "TAF", "AMD", "COR", "RTD"}

_DDL = (
    f"""CREATE TABLE IF NOT EXISTS {TABLE} (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        airport TEXT NOT NULL, kind TEXT NOT NULL, issued_at TEXT NOT NULL,
        valid_from TEXT, valid_to TEXT, raw TEXT NOT NULL, received_at TEXT NOT NULL,
        UNIQUE (airport, kind, issued_at))""",
    f"CREATE INDEX IF NOT EXISTS idx_wx_reports_airport_time ON {TABLE} (airport, kind, issued_at)",
    f"CREATE INDEX IF NOT EXISTS idx_wx_reports_issued ON {TABLE} (issued_at)",
)


def kind_of(awips: str | None, ttaaii: str | None) -> str | None:
    """METAR/SPECI collectives: AWIPS MTRxxx or WMO SAxx/SPxx. TAFs: AWIPS TAFxxx or WMO FTxx/FCxx."""
    a, t = (awips or "").upper(), (ttaaii or "").upper()
    if a.startswith("MTR") or t.startswith(("SA", "SP")):
        return "METAR"
    if a.startswith("TAF") or t.startswith(("FT", "FC")):
        return "TAF"
    return None


def _iso(d: dt.datetime) -> str:
    return d.strftime("%Y-%m-%dT%H:%M:%SZ")


def _day_time(day: int, hour: int, minute: int, now: dt.datetime) -> dt.datetime | None:
    """A DDHHMM stamp with no month, read against `now` (UTC). Hour 24 is the end of that day."""
    try:
        base = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        if day > now.day + 1:                                     # last month
            base = (base - dt.timedelta(days=1)).replace(day=1)
        return base + dt.timedelta(days=day - 1, hours=hour, minutes=minute)
    except (ValueError, OverflowError):
        return None


def parse_reports(kind: str, body: str, now: float | None = None) -> list[dict]:
    """Pure. Every report in one collective. Reports without a station and a DDHHMMZ time are skipped."""
    ref = dt.datetime.fromtimestamp(time.time() if now is None else now, tz=dt.timezone.utc)
    out: list[dict] = []
    # 2026-12-26: a product can carry SOH/ETX framing (0x01/0x03) and no "=" after a report; ETX then ends the report,
    # and every other control character is a space, so two reports never join into one row.
    text = re.sub(r"[\x00-\x1f\x7f]", " ", (body or "").replace("\x03", "="))
    text = re.sub(r"\s+", " ", text)
    for chunk in text.split("="):
        toks = chunk.strip().split(" ")
        report_kind = kind
        i = 0
        # Skip the WMO header lines (TTAAii CCCC DDHHMM, AWIPS id) and the report leaders.
        while i < len(toks) and not (_STATION_RX.match(toks[i]) and i + 1 < len(toks) and _TIME_RX.match(toks[i + 1])):
            if toks[i] == "SPECI":
                report_kind = "SPECI"
            elif toks[i] == "METAR":
                report_kind = "METAR"
            i += 1
        if i + 1 >= len(toks):
            continue
        station, stamp = toks[i], _TIME_RX.match(toks[i + 1])
        if station in _LEADERS:
            continue
        issued = _day_time(int(stamp.group(1)), int(stamp.group(2)), int(stamp.group(3)), ref)
        if issued is None:
            continue
        row = {"airport": station, "kind": report_kind, "issued_at": _iso(issued), "valid_from": None,
               "valid_to": None, "raw": " ".join(toks[i:]).strip()}
        if kind == "TAF" and i + 2 < len(toks):
            v = _VALID_RX.match(toks[i + 2])
            if v:
                a = _day_time(int(v.group(1)), int(v.group(2)), 0, issued)
                b = _day_time(int(v.group(3)), int(v.group(4)), 0, issued)
                if a and b:
                    if b < a:                                           # validity runs into next month
                        b = _day_time(int(v.group(3)), int(v.group(4)), 0, a + dt.timedelta(days=3))
                    row["valid_from"], row["valid_to"] = _iso(a), (_iso(b) if b else None)
        out.append(row)
    return out


def _ensure(c) -> None:
    from common import db_backend
    if db_backend.backend() == "postgres":
        return                                   # pg_schema/0111_wx_reports.sql
    for stmt in _DDL:
        c.execute(stmt)


def handle(kind: str, body: str, now: float | None = None) -> int:
    """Store every report in one collective, insert-once. Returns rows stored. Never raises (ingest hot path)."""
    try:
        rows = parse_reports(kind, body, now)
        return store(rows, now) if rows else 0
    except Exception as e:   # noqa: BLE001 -- a weather report never stops the feed
        log.error("nwws_wx: store failed (%s)", type(e).__name__)
        return 0


def store(rows: list[dict], now: float | None = None) -> int:
    """Insert-once on (airport, kind, issued_at): the same report from NWWS and from the national cache is one row.
    Raises on a database error (handle() and the fetcher catch it). Returns rows newly stored."""
    from common import db, feed_retention
    got = _iso(dt.datetime.fromtimestamp(time.time() if now is None else now, tz=dt.timezone.utc))
    stored = 0
    with db.conn() as c:
        _ensure(c)
        for r in rows:
            cur = c.execute(f"""INSERT INTO {TABLE} (airport, kind, issued_at, valid_from, valid_to, raw, received_at)
                                VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (airport, kind, issued_at) DO NOTHING""",
                            (r["airport"], r["kind"], r["issued_at"], r.get("valid_from"), r.get("valid_to"),
                             r["raw"], got))
            stored += max(0, getattr(cur, "rowcount", 0) or 0)
    for r in rows:
        feed_retention.count("nwws_wx", r["airport"], 1, now=now)
    return stored
