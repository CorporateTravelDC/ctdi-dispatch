"""common.radio_license -- the operator's amateur licence, cross-validated against the FCC's own ULS data
(2026-11-27, operator: a radio-tx approval "needs the operator's call sign and a cross validation on QSL or FCC
secure download").

Source of truth: the FCC Universal Licensing System's complete amateur licence file, downloaded over HTTPS from
data.fcc.gov (ULS_URL). It is a zip of pipe-delimited .dat files, regenerated weekly (Sunday). Only two of them are
read:

  HD.dat (licence header)  5 call_sign  6 license_status (A active, E expired, C cancelled, T terminated)
                           7 radio_service_code (HA amateur, HV vanity)  9 expired_date  10 cancellation_date
  AM.dat (amateur)         5 call_sign  6 operator_class

Every other file and field -- names, addresses, FRNs, the certifier and demographic fields of HD.dat -- is never
read, kept or logged. Only the configured call signs are kept, as one row each in `radio_licenses` (pg_schema/0093;
SQLite twin below): call sign, status, service, expiry, cancellation, operator class, and where and when the data
came from (the file's Last-Modified, its sha256 and the fetch time).

The check fails closed: no row, a stale row (older than MAX_AGE_DAYS, i.e. two weekly files missed), a status other
than A, an expiry or cancellation on or before today, a non-amateur service code, an empty operator class, or any
error reading the store -> not valid. scripts/radio/uls-refresh.py writes the rows; governance.resolve_signed and
scripts/radio/radio_tx_gate.py read them.

Why not QRZ / QSL lookups: QRZ's XML service needs a subscription credential on the box, and third-party mirrors of
ULS (HamDB, callook) are copies of the same FCC data with no authority of their own. The FCC's License View API
(data.fcc.gov/api/license-view) answered 301 to www.fcc.gov without its query string on 2026-11-27, so it is not
used as a second source.
"""
from __future__ import annotations

import datetime as dt
import io
import re
import time
import zipfile

ULS_URL = "https://data.fcc.gov/download/pub/uls/complete/l_amat.zip"
MAX_AGE_DAYS = 14                 # the file is weekly; two missed refreshes and TX is refused
AMATEUR_SERVICES = {"HA", "HV"}
_CALL_RE = re.compile(r"^[A-Z0-9]{3,7}$")

DDL = """CREATE TABLE IF NOT EXISTS radio_licenses (
    call_sign TEXT PRIMARY KEY, license_status TEXT NOT NULL, radio_service TEXT, expired_date TEXT,
    cancellation_date TEXT, operator_class TEXT, source_url TEXT NOT NULL, file_last_modified TEXT,
    file_sha256 TEXT, fetched_at REAL NOT NULL)"""


class LicenseError(Exception):
    pass


def normalize_call(call: str) -> str:
    """Upper-case, SSID stripped ("CALL-10" -> "CALL"). Raises LicenseError on anything that is not a call sign."""
    c = (call or "").strip().upper().split("-", 1)[0]
    if not _CALL_RE.fullmatch(c):
        raise LicenseError("not a call sign")
    return c


def _date(s: str) -> dt.date | None:
    s = (s or "").strip()
    for fmt in ("%m/%d/%Y", "%Y-%m-%d"):
        try:
            return dt.datetime.strptime(s, fmt).date()
        except ValueError:
            pass
    return None


def parse_uls_zip(data: bytes | str, calls: set[str]) -> dict[str, dict]:
    """The HD and AM rows for `calls` only, from the ULS amateur zip (bytes, or a path). When a call sign has
    several HD rows (history), an active one wins, then the latest expiry."""
    calls = {normalize_call(c) for c in calls}
    zf = zipfile.ZipFile(io.BytesIO(data) if isinstance(data, (bytes, bytearray)) else data)
    names = {n.upper(): n for n in zf.namelist()}
    if "HD.DAT" not in names or "AM.DAT" not in names:
        raise LicenseError("ULS zip has no HD.dat / AM.dat")
    hd: dict[str, dict] = {}
    with zf.open(names["HD.DAT"]) as f:
        for raw in f:
            parts = raw.decode("latin-1").rstrip("\r\n").split("|")
            if len(parts) < 10 or parts[0] != "HD" or parts[4].upper() not in calls:
                continue
            rec = {"call_sign": parts[4].upper(), "license_status": parts[5], "radio_service": parts[6],
                   "expired_date": parts[8], "cancellation_date": parts[9]}
            cur = hd.get(rec["call_sign"])
            def rank(r):
                d = _date(r["expired_date"]) or dt.date.min
                return (r["license_status"] == "A", d)
            if cur is None or rank(rec) > rank(cur):
                hd[rec["call_sign"]] = rec
    with zf.open(names["AM.DAT"]) as f:
        for raw in f:
            parts = raw.decode("latin-1").rstrip("\r\n").split("|")
            if len(parts) < 6 or parts[0] != "AM" or parts[4].upper() not in hd:
                continue
            hd[parts[4].upper()]["operator_class"] = parts[5]
    for r in hd.values():
        r.setdefault("operator_class", "")
    return hd


def ensure(c) -> None:
    from common import db_backend
    if db_backend.backend() == "postgres":
        return
    c.execute(DDL)


def store(records: dict[str, dict], *, source_url: str, file_last_modified: str | None, file_sha256: str | None,
          fetched_at: float | None = None) -> None:
    from common import db
    now = time.time() if fetched_at is None else fetched_at
    with db.conn() as c:
        ensure(c)
        for r in records.values():
            c.execute("DELETE FROM radio_licenses WHERE call_sign = ?", (r["call_sign"],))
            c.execute("INSERT INTO radio_licenses (call_sign, license_status, radio_service, expired_date, "
                      "cancellation_date, operator_class, source_url, file_last_modified, file_sha256, fetched_at) "
                      "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                      (r["call_sign"], r["license_status"], r.get("radio_service"), r.get("expired_date"),
                       r.get("cancellation_date"), r.get("operator_class"), source_url, file_last_modified,
                       file_sha256, now))


def forget(call: str) -> None:
    """Remove a call sign that the latest file no longer lists (so its old row cannot keep validating)."""
    from common import db
    with db.conn() as c:
        ensure(c)
        c.execute("DELETE FROM radio_licenses WHERE call_sign = ?", (normalize_call(call),))


def get(call: str) -> dict | None:
    from common import db
    with db.conn() as c:
        ensure(c)
        r = c.execute("SELECT * FROM radio_licenses WHERE call_sign = ?", (normalize_call(call),)).fetchone()
    return dict(r) if r else None


def validate(call: str, *, now: float | None = None, max_age_days: float = MAX_AGE_DAYS) -> tuple[bool, str]:
    """(True, "active <class> until <date>") only for a currently valid amateur licence; else (False, reason).
    Never raises: every error is a refusal."""
    now = time.time() if now is None else now
    try:
        c = normalize_call(call)
        r = get(c)
    except LicenseError as e:
        return False, str(e)
    except Exception:  # noqa: BLE001 -- the store being unreadable is a refusal, not a crash
        return False, "licence store unreadable"
    if not r:
        return False, f"{c}: not in the FCC ULS cache (run scripts/radio/uls-refresh.py)"
    age_d = (now - float(r["fetched_at"] or 0)) / 86400
    if age_d > max_age_days:
        return False, f"{c}: FCC ULS data is {age_d:.0f} days old (max {max_age_days:g}); refresh it"
    if age_d < -0.01:
        return False, f"{c}: FCC ULS data is dated in the future"
    if r["license_status"] != "A":
        return False, f"{c}: licence status {r['license_status']!r}, not active"
    if (r.get("radio_service") or "") not in AMATEUR_SERVICES:
        return False, f"{c}: not an amateur licence (service {r.get('radio_service')!r})"
    today = dt.datetime.fromtimestamp(now, dt.timezone.utc).date()
    exp = _date(r.get("expired_date") or "")
    if exp is None or exp <= today:
        return False, f"{c}: licence expired or has no expiry date"
    can = _date(r.get("cancellation_date") or "")
    if can is not None and can <= today:
        return False, f"{c}: licence cancelled"
    if not (r.get("operator_class") or "").strip():
        return False, f"{c}: no operator class on record"
    return True, f"{c}: active, class {r['operator_class']}, expires {exp.isoformat()}"
