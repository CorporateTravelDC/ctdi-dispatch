"""ingest/census.py -- per-feed SWIM message-type census (2026-11-19, operator: "a sweep of what EVERY
subscription's message types are ... parse them all to enrich all our current data").

Why: every feed parser used to drop message types it did not know with a `log.debug` line, so whole
message families went unseen for months (FDPS HF/RH until 2026-08-17, HU until 08-30; on 2026-11-19
the FDPS handler still threw away AH/HU and never parsed NP/NU/DH/HV/HR). This module makes every
type visible, cheaply:

  - record(feed, msg_type, handled, sample=None): an in-memory counter bump (no I/O per message).
  - flush(): every FLUSH_INTERVAL_S the counters go to swim_message_census in ONE batched write
    (hour bucket x feed x type x handled), and once per UTC hour an INFO line per feed summarises it.
  - an unhandled type is warned ONCE per (feed, type) per hour -- never a silent drop.
  - a capped raw-sample store (SAMPLES_PER_TYPE_PER_DAY per type per UTC day) under SAMPLE_DIR, so the
    next parsers are built on real structure. Samples are written 0600, aircraft identifiers redacted
    (callsign, registration, ICAO address, beacon code: the structure stays, the identity goes), and
    aged out after SAMPLE_KEEP_DAYS.
  - a "dropped type" alert: an unhandled type above DROP_ALERT_PER_HOUR in one hour logs a WARNING and
    raises one ops alert per (feed, type) per UTC day.

Fail-soft everywhere: a census failure is logged and never stops message processing.
"""
from __future__ import annotations

import logging
import os
import re
import threading
import time

log = logging.getLogger(__name__)

FLUSH_INTERVAL_S = 300.0
SAMPLE_DIR = os.environ.get("SWIM_SAMPLE_DIR", "/var/lib/corporatetraveldc/swim-samples")
SAMPLES_PER_TYPE_PER_DAY = 5
SAMPLE_KEEP_DAYS = 14
SAMPLE_MAX_BYTES = 64 * 1024
# 2026-11-27 (docs/SWIM_PARSER_SPEC.md step 0, item 5): every fi/RAPT sample was cut at 64 KiB and none parsed.
# Types matching LARGE_SAMPLE_RE keep up to LARGE_SAMPLE_MAX_BYTES, but only LARGE_SAMPLES_PER_TYPE_PER_DAY a day
# (worst case 2 types x 2 x 1 MiB x 14 days = 56 MiB). A sample that is still cut ends with a marker comment, so
# a parser author knows the XML is incomplete instead of guessing.
# 2026-12-08: STDDSStatus (ISMC DS, ~124 KiB) was always cut at 64 KiB, so its log ring buffer was never seen.
LARGE_SAMPLE_RE = re.compile(os.environ.get("SWIM_CENSUS_LARGE_SAMPLE_RE", r"(^|[/_:])(RAPT|STDDSStatus)$"))
LARGE_SAMPLE_MAX_BYTES = 1024 * 1024
LARGE_SAMPLES_PER_TYPE_PER_DAY = 2
DROP_ALERT_PER_HOUR = int(os.environ.get("SWIM_CENSUS_DROP_ALERT_PER_HOUR", "100"))
# 2026-11-21 (NAS tripwire Phase 0): per-destination counts and sizes for the feeds whose next decoders
# key on the JMS destination (STDDS ISMC codes, TBFM kind + PER/RTM, SFDPS ERGMP). Rows go to the same
# table as feed "<feed>@dest" (messages) and "<feed>@dest-kib" (KiB), handled=1, so no schema change
# and no drop alerts. Bounded: at most DEST_KEYS_PER_FEED_HOUR distinct destinations per feed per hour,
# the rest fold into "~other".
DEST_FEEDS = frozenset(f.strip() for f in os.environ.get("SWIM_CENSUS_DEST_FEEDS", "tbfm,stdds,fdps").split(",")
                       if f.strip())
DEST_KEYS_PER_FEED_HOUR = int(os.environ.get("SWIM_CENSUS_DEST_KEYS", "300"))
DEST_MAX_CHARS = 160
# 2026-11-24 (NAS tripwire Phase 1): destinations always counted under their own key, never folded into
# "~other" by the cap. ERGMP (ERAM host status, ~15/day nationally) sat under "~other" on 11-22/23, so its
# arrival could not be confirmed; a bare upper-case substring test, cheap enough per message.
DEST_ALWAYS_KEYED = ("ERGMP",
                     # 2026-12-08 (spec v4 Phase 0): the 11-23 census folded 97.5 % of TBFM into "~other", so the
                     # interface (oth/int) and release-mode (con/scc) kinds, the ISMC service status and the SFDPS
                     # heartbeat could not be counted; they are keyed always now.
                     "/OTH/INT", "/CON/SCC", "/HB/", "/MIS/", "ISMC", "SERVICESTATUS", "STDDSSTATUS",
                     "ASSETMONITOR", "FDPS/STATUS")

_lock = threading.Lock()
_counts: dict[tuple[int, str, str, bool], int] = {}      # (hour, feed, type, handled) -> n
_hour_totals: dict[tuple[int, str, str, bool], int] = {}  # current hour, for summary/alerts
_warned: set[tuple[int, str, str]] = set()                # (hour, feed, type) already warned
_alerted: set[tuple[str, str, str]] = set()               # (day, feed, type) already alerted
_samples: dict[tuple[str, str, str], int] = {}            # (day, feed, type) -> samples written
_last_summary_hour: int | None = None
_samples_disabled = False
_dest_seen: dict[tuple[int, str], set[str]] = {}          # (hour, feed) -> destinations counted
_dest_bytes: dict[tuple[int, str, str], int] = {}         # (hour, feed, dest) -> bytes not yet flushed

# attribute / element names whose VALUES identify an aircraft; redacted in stored samples
# 2026-11-27 (SWIM_PARSER_SPEC step 0, item 3): TFMS qualifiedAircraftId/aircraftId and every gufi went through
# unredacted; igtd (the TFMS initial gate time of departure, keyed to one flight) and computerId/idNumber (an
# ERAM flight's computer id) identify a flight too.
_ID_ATTRS = ("aircraftIdentification", "acid", "callsign", "callSign", "registration",
             "aircraftRegistration", "aircraftAddress", "icao24", "modeSCode", "mode_s",
             "beaconCode", "squawk", "tailNumber", "flightIdentification",
             "aircraftId", "gufi", "igtd", "idNumber")
# 2026-12-08 (census survey): matching was exact and case-sensitive, so acAddress (ICAO address), TBFM aid
# (callsign), aircraftID, flightID, computerID, mode3ACode, reported/assignedBeaconCode, eramGufi, sfdpsGufi,
# cid, tmaId, ECID and sfpn went through in every sample. Names now match case-insensitively on their ENDING,
# with or without a namespace prefix: a new *Gufi or *BeaconCode is caught without a code change.
_ID_SUFFIXES = tuple(sorted({n.lower() for n in _ID_ATTRS} | {
    "acaddress", "aid", "aircraftid", "flightid", "computerid", "mode3acode", "beaconcode", "gufi", "cid",
    "tmaid", "ecid", "sfpn", "fltid", "acregistration"}, key=len, reverse=True))
_SUF = "|".join(re.escape(n) for n in _ID_SUFFIXES)
_ATTR_RE = re.compile(r'(?<![\w.:-])((?:[\w.-]+:)?[\w.-]*?(?:' + _SUF + r'))="[^"]*"', re.I)
_ELEM_RE = re.compile(r'<((?:[\w.-]+:)?[\w.-]*?(?:' + _SUF + r'))(\s[^>]*)?>[^<]*</\1>', re.I)
_SAFE = re.compile(r"[^A-Za-z0-9_.-]+")


def _hour(t: float) -> int:
    return int(t // 3600) * 3600


def _day(t: float) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(t))


def redact(text: str) -> str:
    """Replace aircraft-identifying values with REDACTED; keep tags and every other value."""
    text = _ATTR_RE.sub(lambda m: f'{m.group(1)}="REDACTED"', text)
    return _ELEM_RE.sub(lambda m: f"<{m.group(1)}{m.group(2) or ''}>REDACTED</{m.group(1)}>", text)


def record(feed: str, msg_type: str | None, handled: bool, sample: bytes | str | None = None,
           now: float | None = None) -> None:
    """Count one message (or one flight inside a batched document). Cheap: a dict bump."""
    try:
        t = time.time() if now is None else now
        h = _hour(t)
        mt = (msg_type or "?").strip()[:64] or "?"
        key = (h, feed, mt, bool(handled))
        warn = False
        with _lock:
            _counts[key] = _counts.get(key, 0) + 1
            _hour_totals[key] = _hour_totals.get(key, 0) + 1
            if not handled and (h, feed, mt) not in _warned:
                _warned.add((h, feed, mt))
                warn = True
        if warn:
            log.warning("census %s: unhandled message type %r (counted; sampled up to %d/day)",
                        feed, mt, SAMPLES_PER_TYPE_PER_DAY)
        if sample is not None and not handled:
            _maybe_sample(feed, mt, sample, t)
    except Exception as e:  # never let the census break ingest
        log.debug("census record failed: %s", e)


_DIGITS = re.compile(r"\d+")


_TBFM_SYNC = ("PER", "RTM")
_TBFM_CHANNELS = frozenset({"air", "con", "oth", "hb", "mis", "adp"})


def dest_kind(dest: str | None) -> str:
    """A destination with its run-varying numbers folded ("#"), trimmed to DEST_MAX_CHARS.
    2026-12-08: TBFM destinations fold to TBFM/All/<artcc>/<channel>/<kind>[/<PER|RTM>]: the airport pair in
    segments 5-6 made one key per pair, so the per-hour cap folded nearly all TBFM into "~other"."""
    d = (dest or "").strip()
    if not d:
        return "?"
    segs = d.split("/")
    if segs[0].upper() == "TBFM" and len(segs) >= 5:
        # the kind is the channel token (air, con, oth, hb, mis, adp) and the one after it, wherever it sits
        i = next((j for j in range(2, len(segs) - 1) if segs[j].lower() in _TBFM_CHANNELS), 3)
        sync = next((x for x in segs[i + 2:] if x.upper() in _TBFM_SYNC), None)
        segs = segs[:i + 2] + ([sync] if sync else [])
    return "/".join("#" if _DIGITS.fullmatch(seg) else seg for seg in segs)[:DEST_MAX_CHARS]


def tbfm_sample_kind(dest: str | None) -> str | None:
    """<channel>/<kind>[/<sync>] of a TBFM destination, for sampling one of each kind (not one per centre)."""
    segs = dest_kind(dest).split("/")
    if len(segs) >= 5 and segs[0].upper() == "TBFM":
        i = next((j for j in range(2, len(segs) - 1) if segs[j].lower() in _TBFM_CHANNELS), 3)
        return "/".join(segs[i:])
    return None


def record_destination(feed: str, dest: str | None, nbytes: int, now: float | None = None) -> None:
    """Count one message and its size under its JMS destination. Cheap; never raises."""
    if feed not in DEST_FEEDS:
        return
    try:
        t = time.time() if now is None else now
        h = _hour(t)
        k = dest_kind(dest)
        with _lock:
            seen = _dest_seen.setdefault((h, feed), set())
            if k not in seen:
                if len(seen) >= DEST_KEYS_PER_FEED_HOUR and not any(a in k.upper() for a in DEST_ALWAYS_KEYED):
                    k = "~other"
                seen.add(k)
            ck = (h, f"{feed}@dest", k, True)
            _counts[ck] = _counts.get(ck, 0) + 1
            bk = (h, feed, k)
            _dest_bytes[bk] = _dest_bytes.get(bk, 0) + max(0, int(nbytes))
    except Exception as e:  # never let the census break ingest
        log.debug("census record_destination failed: %s", e)


def _take_dest_kib(current_hour: int) -> dict[tuple[int, str, str, bool], int]:
    """Move whole KiB out of the byte buffer (caller holds _lock). Remainders stay for the next flush;
    an hour that has ended is rounded and dropped so the buffer can't grow."""
    out: dict[tuple[int, str, str, bool], int] = {}
    for (h, feed, k), b in list(_dest_bytes.items()):
        closed = h < current_hour
        kib = (b + 512) // 1024 if closed else b // 1024
        if kib:
            out[(h, f"{feed}@dest-kib", k, True)] = kib
        rest = b - kib * 1024
        if closed or rest <= 0:
            del _dest_bytes[(h, feed, k)]
        else:
            _dest_bytes[(h, feed, k)] = rest
    for hk in [hk for hk in _dest_seen if hk[0] < current_hour]:
        del _dest_seen[hk]
    return out


def sample(feed: str, msg_type: str, payload: bytes | str, now: float | None = None) -> None:
    """Store a capped sample of a HANDLED type too (e.g. AH/HU while their mapping is new)."""
    try:
        _maybe_sample(feed, (msg_type or "?")[:64], payload, time.time() if now is None else now)
    except Exception as e:
        log.debug("census sample failed: %s", e)


def sample(feed: str, msg_type: str | None, payload: bytes | str, per_day: int = 1,
           now: float | None = None) -> None:
    """2026-12-27: keep up to per_day samples of a type the census counts as handled. For a feed whose product
    families are still being measured (NWWS): record() samples only unhandled types. Cheap after the cap; never raises."""
    try:
        t = time.time() if now is None else now
        mt = (msg_type or "?").strip()[:64] or "?"
        _maybe_sample(feed, mt, payload, t, per_day=per_day)
    except Exception as e:  # never let the census break ingest
        log.debug("census sample failed: %s", e)


def _maybe_sample(feed: str, mt: str, payload: bytes | str, t: float, per_day: int | None = None) -> None:
    global _samples_disabled
    if _samples_disabled:
        return
    day = _day(t)
    k = (day, feed, mt)
    with _lock:
        large = bool(LARGE_SAMPLE_RE.search(mt))
        n = _samples.get(k, 0)
        cap = LARGE_SAMPLES_PER_TYPE_PER_DAY if large else SAMPLES_PER_TYPE_PER_DAY
        if n >= (cap if per_day is None else min(per_day, cap)):
            return
        _samples[k] = n + 1
    # 2026-11-20: the TFDM consumer hands over a bytearray; str() of it wrote "bytearray(b'...')"
    # (Python repr, escaped) instead of the XML, so no TFDM sample parsed as XML.
    text = (bytes(payload).decode("utf-8", "replace") if isinstance(payload, (bytes, bytearray, memoryview))
            else str(payload))
    text = _cap(text, LARGE_SAMPLE_MAX_BYTES if large else SAMPLE_MAX_BYTES)
    d = os.path.join(SAMPLE_DIR, _SAFE.sub("_", feed), day)
    try:
        os.makedirs(d, mode=0o700, exist_ok=True)
        path = os.path.join(d, f"{_SAFE.sub('_', mt)}-{n + 1}.xml")
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
    except OSError as e:
        _samples_disabled = True
        log.warning("census: sample store %s not writable (%s); samples disabled, counts continue", SAMPLE_DIR, e)


def _cap(text: str, max_chars: int) -> str:
    """Redact, cutting at max_chars first; a cut sample ends with a marker naming its full length."""
    if len(text) <= max_chars:
        return redact(text)
    return redact(text[:max_chars]) + f"\n<!-- census: truncated at {max_chars} of {len(text)} characters -->\n"


def write_private_capture(directory: str, name: str, payload: bytes | str,
                          max_chars: int = SAMPLE_MAX_BYTES) -> str | None:
    """2026-11-27 (SWIM_PARSER_SPEC step 0, item 4): the one way a parser's debug capture reaches disk.

    The directory is created (or tightened) to 0700 and the file written 0600, identifiers redacted with the
    census rules, the text capped at max_chars. Returns the path, or None on failure (logged, never raised),
    so a capture can never stop ingest. `name` is reduced to safe characters."""
    try:
        text = (bytes(payload).decode("utf-8", "replace") if isinstance(payload, (bytes, bytearray, memoryview))
                else str(payload))
        os.makedirs(directory, mode=0o700, exist_ok=True)
        os.chmod(directory, 0o700)
        path = os.path.join(directory, _SAFE.sub("_", name) or "empty")
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(_cap(text, max_chars))
        return path
    except OSError as e:
        log.warning("debug capture to %s failed: %s", directory, e)
        return None


def _age_out(now: float) -> None:
    cutoff = _day(now - SAMPLE_KEEP_DAYS * 86400)
    try:
        for feed in os.listdir(SAMPLE_DIR):
            fd = os.path.join(SAMPLE_DIR, feed)
            if not os.path.isdir(fd):
                continue
            for day in os.listdir(fd):
                if re.fullmatch(r"\d{4}-\d{2}-\d{2}", day) and day < cutoff:
                    dd = os.path.join(fd, day)
                    for name in os.listdir(dd):
                        os.unlink(os.path.join(dd, name))
                    os.rmdir(dd)
    except FileNotFoundError:
        pass
    except OSError as e:
        log.debug("census age-out: %s", e)


def _alert(feed: str, mt: str, n: int) -> None:
    msg = (f"SWIM census: {feed} is dropping message type {mt!r} ({n} in the last hour). "
           f"Samples: {SAMPLE_DIR}/{feed}/. Parser needed.")
    log.warning(msg)
    try:
        from common import ntfy_push
        ntfy_push.send(topic="ops-health", title="SWIM: unparsed message type", message=msg[:200], priority=3)
    except Exception as e:
        log.debug("census alert push failed: %s", e)


def flush(now: float | None = None, db=None) -> int:
    """Write the pending counts (one batched write), the hourly summary and the drop alerts."""
    global _last_summary_hour
    t = time.time() if now is None else now
    with _lock:
        snap = dict(_counts)
        _counts.clear()
        for k, v in _take_dest_kib(_hour(t)).items():
            snap[k] = snap.get(k, 0) + v
    if snap:
        try:
            if db is None:
                from common import db as _db
                db = _db
            db.add_swim_message_census([(h, f, m, int(hd), n) for (h, f, m, hd), n in snap.items()])
        except Exception as e:
            log.warning("census flush failed (%d rows kept for the next flush): %s", len(snap), e)
            with _lock:
                for k, v in snap.items():
                    _counts[k] = _counts.get(k, 0) + v
    h = _hour(t)
    if _last_summary_hour is None:
        _last_summary_hour = h
    if h > _last_summary_hour:
        _summarise(_last_summary_hour, t)
        _last_summary_hour = h
        _age_out(t)
    return len(snap)


def _summarise(hour: int, now: float) -> None:
    with _lock:
        rows = {k: v for k, v in _hour_totals.items() if k[0] == hour}
        for k in rows:
            del _hour_totals[k]
        for w in [w for w in _warned if w[0] <= hour]:
            _warned.discard(w)
    by_feed: dict[str, list[str]] = {}
    for (_, feed, mt, handled), n in sorted(rows.items(), key=lambda kv: -kv[1]):
        by_feed.setdefault(feed, []).append(f"{mt}{'' if handled else '(DROPPED)'}={n}")
        if not handled and n >= DROP_ALERT_PER_HOUR:
            k = (_day(now), feed, mt)
            if k not in _alerted:
                _alerted.add(k)
                _alert(feed, mt, n)
    hh = time.strftime("%H:00Z", time.gmtime(hour))
    for feed, parts in by_feed.items():
        log.info("census %s %s: %s", feed, hh, " ".join(parts[:40]))


_flush_stop = threading.Event()


def start_flush_thread() -> threading.Thread:
    def loop():
        while not _flush_stop.wait(FLUSH_INTERVAL_S):
            flush()
        flush()
    th = threading.Thread(target=loop, daemon=True, name="swim-census-flush")
    th.start()
    return th


_flush_thread: threading.Thread | None = None
_flush_thread_lock = threading.Lock()


def ensure_flush_thread() -> threading.Thread:
    """2026-12-26: start the flush thread once per process. ingest-core runs NWWS with no SWIM session, so
    swim_client never starts the thread there; nwws calls this, and a process with both keeps one thread."""
    global _flush_thread
    with _flush_thread_lock:
        if _flush_thread is None or not _flush_thread.is_alive():
            _flush_thread = start_flush_thread()
        return _flush_thread


def stop_flush_thread() -> None:
    _flush_stop.set()


_ROOT_RE = re.compile(rb"<(?![?!])(?:[\w.-]+:)?([\w.-]+)")
_MSGTYPE_RE = re.compile(rb'\bmsgType="([^"]{1,64})"')


def doc_type(payload: bytes) -> str:
    """Cheap document type: the root element's local name, plus msgType="..." when present (TFMS)."""
    head = payload[:4096]
    m = _ROOT_RE.search(head)
    root = m.group(1).decode("ascii", "replace") if m else "?"
    mt = _MSGTYPE_RE.search(head)
    return f"{root}/{mt.group(1).decode('ascii', 'replace')}" if mt else root


def _reset_for_tests() -> None:
    global _last_summary_hour, _samples_disabled
    with _lock:
        _counts.clear(); _hour_totals.clear(); _warned.clear(); _alerted.clear(); _samples.clear()
        _dest_seen.clear(); _dest_bytes.clear()
    _last_summary_hour = None
    _samples_disabled = False
