"""common.event_series -- events detected from the intel feeds, grouped by series across editions (2026-12-22).

Operator 2026-12-22: an Events page where each event is its own tile. The 19 fixed 2026 event scopes matched 4 items,
and osint_items keeps only 30 days, so an annual event had no history. This module:

  - finds event names in every OSINT item (all scope types), and adds the operator's own event scopes;
  - groups "X Summit 2026" and "X Summit 2027" into one series, with one edition for each year;
  - copies each mention (title, URL, outlet, time, score) into event_mentions, kept 400 days;
  - gives each mention a lifecycle stage (save the date ... post-event) and a highlight reason;
  - shapes the tiles for GET /api/v1/events: timeline, MoM / QoQ / YoY counts and cross-links.

Deterministic: string rules and SQL only, no model. Design and guesses: /srv/ctdc-ea/events-page-design-20261222.md.
Tables: pg_schema/0109_event_series.sql (SQLite twin db.init_db_v55).
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from datetime import datetime, timezone

log = logging.getLogger(__name__)

MENTION_KEEP_DAYS = 400          # one edition cycle plus a margin; osint_items itself keeps 30
PASS_LOOKBACK_S = 2 * 86400      # each pass reads the items ingested in the last 2 days (the first pass reads all)
RELATED_DAYS = 30
PUSH_THRESHOLD = 7               # osint_monitor pushes HIGH and above (score 7+)
ENTITY_STATE_PATH = "/var/lib/corporatetraveldc/rss_entity_tracker.json"
SNAPSHOT_PATH = "/var/lib/corporatetraveldc/events/es-snapshot.json"

_EVENT_WORDS = ("Summit", "Conference", "Forum", "Symposium", "Expo", "Dialogue", "Days", "Week", "Meeting", "Gala",
                "Awards", "Congress", "Convention", "Showcase", "Festival", "Marathon")
_CAP = r"(?:[A-Z][A-Za-z0-9&'.\-]*|of|on|for|the|and|in|&)"
# A run of capitalised words (small joining words allowed inside) that ends in an event word, with an optional
# year or ordinal around it: "Billington CyberSecurity Summit 2026", "105th Annual AAEI Conference".
_NAME_RE = re.compile(
    rf"(?:(?:19|20)\d\d\s+)?(?:\d{{1,3}}(?:st|nd|rd|th)\s+)?(?:[A-Z][A-Za-z0-9&'.\-]*\s+(?:{_CAP}\s+){{0,6}})?"
    rf"(?:{'|'.join(_EVENT_WORDS)})\b(?:\s+(?:19|20)\d\d)?")
_ACRONYM_RE = re.compile(r"\b([A-Z]{3,8})(\d\d)\b")                 # ACE26, COS26 (3+ letters: not FY26)
_YEAR_RE = re.compile(r"\b(20[2-3]\d)\b")
_ORDINAL_RE = re.compile(r"\b\d{1,3}(?:st|nd|rd|th)\b", re.I)
_LEADING_SMALL = {"the", "of", "on", "for", "and", "in", "&"}

# Lifecycle rules, tested in this order: the first match wins.
STAGE_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("post_event", ("recap", "highlights", "wrapped", "took place", "concluded", "thank you for attending")),
    ("date_change", ("postponed", "rescheduled", "new dates", "moved to", "cancelled", "canceled")),
    ("venue", ("venue", "will be held at", "hosted at", "takes place at")),
    ("speakers", ("speakers", "keynote", "lineup", "line-up", "will speak")),
    ("agenda", ("agenda", "programme", "program announced", "schedule released", "sessions announced")),
    ("registration_open", ("registration open", "registration is open", "register now", "early bird",
                           "tickets on sale", "call for papers", "call for proposals")),
    ("save_the_date", ("save the date", "announces dates", "will return", "returns in", "dates announced")),
)
STAGES = tuple(s for s, _ in STAGE_RULES) + ("mention",)
LOCAL_TERMS = ("washington", "d.c.", " dc ", " dc,", " dc.", "arlington", "alexandria", "bethesda",
               "national harbor", "tysons", "reston")
_STOP = {"the", "of", "on", "for", "and", "in", "annual", "summit", "conference", "forum", "symposium", "expo",
         "dialogue", "days", "week", "meeting", "gala", "awards", "congress", "convention", "showcase", "festival",
         "marathon", "global", "international", "national", "washington", "dc"}


# ── detection ────────────────────────────────────────────────────────────

def series_key(name: str) -> str:
    """The folded name that groups editions: lower case, no year, ordinal, "annual" or punctuation."""
    s = _YEAR_RE.sub(" ", name)
    s = _ACRONYM_RE.sub(lambda m: m.group(1), s)
    s = _ORDINAL_RE.sub(" ", s)
    s = re.sub(r"[^a-z0-9 ]+", " ", s.lower())
    words = [w for w in s.split() if w != "annual"]
    while words and words[0] in _LEADING_SMALL:
        words.pop(0)
    return " ".join(words)


def _clean_name(raw: str) -> str:
    words = raw.split()
    while words and words[0].lower() in _LEADING_SMALL:
        words.pop(0)
    return " ".join(words).strip(" .,'-")


def find_events(text: str) -> list[dict]:
    """Event names in a title or narrative -> [{name, key, year}] (year None when the text gives none)."""
    out, seen = [], set()
    for m in _NAME_RE.finditer(text or ""):
        name = _clean_name(m.group(0))
        if len(name.split()) < 2:                   # a bare "Summit" or "Week" names nothing
            continue
        key = series_key(name)
        if not key or key in seen or len([w for w in key.split() if w not in _STOP]) == 0:
            continue
        seen.add(key)
        y = _YEAR_RE.search(name)
        out.append({"name": name, "key": key, "year": int(y.group(1)) if y else None})
    for m in _ACRONYM_RE.finditer(text or ""):
        key = m.group(1).lower()
        if key in seen:
            continue
        seen.add(key)
        out.append({"name": m.group(0), "key": key, "year": 2000 + int(m.group(2))})
    return out


def stage_of(text: str) -> str:
    t = (text or "").lower()
    for stage, needles in STAGE_RULES:
        if any(n in t for n in needles):
            return stage
    return "mention"


def is_local(text: str) -> bool:
    t = f" {(text or '').lower()} "
    return any(term in t for term in LOCAL_TERMS)


def significant_words(name: str) -> set[str]:
    return {w for w in series_key(name).split() if w not in _STOP and len(w) > 2}


def _year_of(ts: float | None) -> int:
    return datetime.fromtimestamp(ts or time.time(), tz=timezone.utc).year


# ── highlight ────────────────────────────────────────────────────────────

def load_entity_signals(path: str = ENTITY_STATE_PATH, now: float | None = None) -> dict[str, str]:
    """Entity name (lower case) -> "first_mover" or "auto_promoted", from common.entity_tracking's state file.

    first_mover: status novel_pending, or a non-routine signal_type in the last 7 days. auto_promoted: a promotion
    event in the last 7 days. A missing or unreadable file gives {} (no entity highlight)."""
    try:
        with open(path) as f:
            state = json.load(f)
    except (OSError, ValueError):
        return {}
    now = now or time.time()
    cutoff = datetime.fromtimestamp(now - 7 * 86400, tz=timezone.utc).strftime("%Y-%m-%d")
    out: dict[str, str] = {}
    # entity_tracking.record_mentions: state[category][entity_key] = {display, status, mentions, promoted_at, ...}
    for cat in state.values() if isinstance(state, dict) else []:
        if not isinstance(cat, dict):
            continue
        for key, entry in cat.items():
            if not isinstance(entry, dict):
                continue
            name = str(entry.get("display") or key).strip().lower()
            if len(name) < 3:
                continue
            recent = [m for m in entry.get("mentions") or [] if str(m.get("date", "")) >= cutoff]
            if entry.get("status") == "novel_pending" or any(
                    m.get("signal_type") not in (None, "routine") for m in recent):
                out[name] = "first_mover"
            elif entry.get("promoted") and str(entry.get("promoted_at") or "")[:10] >= cutoff:
                out.setdefault(name, "auto_promoted")
    return out


def highlight_of(text: str, score: int, url: str, signals: dict[str, str], picks: set[str]) -> tuple[bool, str]:
    t = (text or "").lower()
    for name, kind in signals.items():
        if re.search(rf"\b{re.escape(name)}\b", t):
            return True, f"{kind}: {name}"
    if url and url in picks:
        return True, "newsdesk_pick"
    if (score or 0) >= PUSH_THRESHOLD:
        return True, f"push_threshold: score {score}"
    return False, ""


def load_snapshot(path: str = SNAPSHOT_PATH) -> dict:
    """The copied list from scripts/events/es-snapshot.py: {"articles": [...], "newsdesk": [...]}. {} when absent."""
    try:
        with open(path) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


# ── store ────────────────────────────────────────────────────────────────

def _db():
    from common import db
    return db


def _upsert_series(c, key: str, name: str, origin: str, scope_id: int | None, genre: str, now: float) -> int:
    row = c.execute("SELECT id, origin FROM event_series WHERE series_key=?", (key,)).fetchone()
    if row:
        sid = row["id"] if hasattr(row, "keys") else row[0]
        if origin == "operator":            # an operator scope always owns its series
            c.execute("UPDATE event_series SET origin='operator', scope_id=?, name=?, updated_at=? WHERE id=?",
                      (scope_id, name, now, sid))
        return sid
    cur = c.execute("INSERT INTO event_series (series_key, name, origin, scope_id, genre, status, created_at,"
                    " updated_at) VALUES (?,?,?,?,?,'active',?,?) RETURNING id",
                    (key, name, origin, scope_id, genre, now, now))
    r = cur.fetchone()
    return r["id"] if hasattr(r, "keys") else r[0]


def _upsert_edition(c, series_id: int, year: int, ts: float) -> int:
    row = c.execute("SELECT id FROM event_editions WHERE series_id=? AND edition_year=?", (series_id, year)).fetchone()
    if row:
        eid = row["id"] if hasattr(row, "keys") else row[0]
        c.execute("UPDATE event_editions SET first_seen=MIN(first_seen, ?), last_seen=MAX(last_seen, ?) WHERE id=?"
                  if _is_sqlite(c) else
                  "UPDATE event_editions SET first_seen=LEAST(first_seen, ?), last_seen=GREATEST(last_seen, ?)"
                  " WHERE id=?", (ts, ts, eid))
        return eid
    cur = c.execute("INSERT INTO event_editions (series_id, edition_year, first_seen, last_seen) VALUES (?,?,?,?)"
                    " RETURNING id", (series_id, year, ts, ts))
    r = cur.fetchone()
    return r["id"] if hasattr(r, "keys") else r[0]


def _is_sqlite(c) -> bool:
    return type(c).__module__.startswith("sqlite3")


def _insert_mention(c, edition_id: int, series_id: int, m: dict) -> bool:
    h = hashlib.sha256(f"{m['source_kind']}|{m['url']}|{m['title']}".encode()).hexdigest()
    if c.execute("SELECT 1 FROM event_mentions WHERE edition_id=? AND content_hash=?", (edition_id, h)).fetchone():
        return False
    c.execute("INSERT INTO event_mentions (edition_id, series_id, source_kind, source_ref, title, url, outlet,"
              " published_at, ingested_at, stage, score, local, highlight, highlight_reason, content_hash)"
              " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
              (edition_id, series_id, m["source_kind"], m.get("source_ref"), m["title"], m["url"], m.get("outlet"),
               m.get("published_at"), m["ingested_at"], m["stage"], m.get("score") or 0, 1 if m.get("local") else 0,
               1 if m.get("highlight") else 0, m.get("highlight_reason") or "", h))
    return True


def run_pass(now: float | None = None, entity_state_path: str = ENTITY_STATE_PATH,
             snapshot_path: str = SNAPSHOT_PATH) -> dict:
    """Detect events in recent OSINT items and News Desk picks; store series, editions and mentions; prune.

    Returns counts. Called at the end of each osint_monitor pass (a failure there is logged, never raised)."""
    db = _db()
    now = now or time.time()
    signals = load_entity_signals(entity_state_path, now)
    snap = load_snapshot(snapshot_path)
    picks = {str(p.get("link") or "") for p in snap.get("newsdesk") or [] if p.get("link")}
    counts = {"items": 0, "mentions": 0, "series": 0}
    with db.conn() as c:
        first = c.execute("SELECT COUNT(*) AS n FROM event_mentions").fetchone()
        first_run = (first["n"] if hasattr(first, "keys") else first[0]) == 0
        # 1. operator scopes own their series (and match on their own label)
        op_keys: dict[int, tuple[int, str]] = {}
        for s in c.execute("SELECT id, label, event_name, genre FROM osint_scopes WHERE scope_type='event'"
                           " AND enabled=1").fetchall():
            s = dict(s)
            name = (s.get("event_name") or s.get("label") or "").strip()
            key = series_key(name)
            if key:
                op_keys[s["id"]] = (_upsert_series(c, key, name, "operator", s["id"], s.get("genre") or "", now), name)
        before = c.execute("SELECT COUNT(*) AS n FROM event_series").fetchone()
        # 2. every OSINT item, all scope types
        since = 0 if first_run else now - PASS_LOOKBACK_S
        rows = c.execute("SELECT i.id, i.scope_id, i.title, i.url, i.source_name, i.published_at, i.ingested_at,"
                         " i.score, i.narrative, s.scope_type FROM osint_items i JOIN osint_scopes s"
                         " ON s.id=i.scope_id WHERE i.ingested_at>=? ORDER BY i.ingested_at",
                         (since,)).fetchall()
        for r in rows:
            r = dict(r)
            counts["items"] += 1
            text = f"{r.get('title') or ''}. {r.get('narrative') or ''}"
            found = find_events(r.get("title") or "") or find_events(r.get("narrative") or "")
            targets = [(e["key"], e["name"], e["year"]) for e in found]
            if r["scope_id"] in op_keys and not targets:
                sid_name = op_keys[r["scope_id"]]
                targets = [(series_key(sid_name[1]), sid_name[1], (_YEAR_RE.search(sid_name[1]) or [None])[0])]
            for key, name, year in targets:
                sid = _upsert_series(c, key, name, "detected", None, "", now)
                eid = _upsert_edition(c, sid, int(year) if year else _year_of(r.get("published_at")),
                                      r.get("published_at") or r["ingested_at"])
                hl, why = highlight_of(text, r.get("score") or 0, r.get("url") or "", signals, picks)
                if _insert_mention(c, eid, sid, {
                        "source_kind": "osint", "source_ref": str(r["id"]), "title": r.get("title") or "",
                        "url": r.get("url") or "", "outlet": r.get("source_name"), "score": r.get("score"),
                        "published_at": r.get("published_at"), "ingested_at": r["ingested_at"],
                        "stage": stage_of(text), "highlight": hl, "highlight_reason": why,
                        "local": r["scope_id"] in op_keys or is_local(text)}):
                    counts["mentions"] += 1
        # 3. News Desk picks (copied list)
        for p in snap.get("newsdesk") or []:
            line = str(p.get("line") or "")
            for e in find_events(line):
                ts = _date_ts(p.get("date")) or now
                sid = _upsert_series(c, e["key"], e["name"], "detected", None, "", now)
                eid = _upsert_edition(c, sid, e["year"] or _year_of(ts), ts)
                if _insert_mention(c, eid, sid, {
                        "source_kind": "newsdesk", "source_ref": None, "title": line, "url": str(p.get("link") or ""),
                        "outlet": p.get("source"), "score": 0, "published_at": ts, "ingested_at": now,
                        "stage": stage_of(line), "highlight": True, "highlight_reason": "newsdesk_pick",
                        "local": is_local(line)}):
                    counts["mentions"] += 1
        c.execute("DELETE FROM event_mentions WHERE ingested_at<?", (now - MENTION_KEEP_DAYS * 86400,))
        after = c.execute("SELECT COUNT(*) AS n FROM event_series").fetchone()
        counts["series"] = (after["n"] if hasattr(after, "keys") else after[0]) - \
                           (before["n"] if hasattr(before, "keys") else before[0])
    return counts


def _date_ts(v) -> float | None:
    try:
        return datetime.strptime(str(v)[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


# ── tiles for the API ────────────────────────────────────────────────────

def _period_counts(ts_list: list[float], now: float) -> dict:
    d = datetime.fromtimestamp(now, tz=timezone.utc)
    def month_idx(ts):
        x = datetime.fromtimestamp(ts, tz=timezone.utc)
        return x.year * 12 + x.month - 1
    cur_m = d.year * 12 + d.month - 1
    m = {"this": 0, "last": 0}
    q = {"this": 0, "last": 0}
    cur_q = cur_m // 3
    for ts in ts_list:
        mi = month_idx(ts)
        if mi == cur_m:
            m["this"] += 1
        elif mi == cur_m - 1:
            m["last"] += 1
        if mi // 3 == cur_q:
            q["this"] += 1
        elif mi // 3 == cur_q - 1:
            q["last"] += 1
    return {"mom": m, "qoq": q}


def build_tiles(rows: list[dict], series: list[dict], editions: list[dict], related: list[dict],
                articles: list[dict], now: float | None = None) -> list[dict]:
    """Shape the tiles. rows = event_mentions (dicts), series/editions = their tables, related = recent osint_items,
    articles = the copied article list. Pure: no database, so the tests drive it with synthetic rows."""
    now = now or time.time()
    by_series: dict[int, list[dict]] = {}
    for r in rows:
        by_series.setdefault(r["series_id"], []).append(r)
    eds: dict[int, list[dict]] = {}
    for e in editions:
        eds.setdefault(e["series_id"], []).append(e)
    tiles = []
    for s in series:
        ms = sorted(by_series.get(s["id"], []), key=lambda r: r.get("published_at") or r["ingested_at"])
        if not ms and s.get("origin") != "operator":
            continue
        ed_list = sorted(eds.get(s["id"], []), key=lambda e: e["edition_year"])
        ed_year = {e["id"]: e["edition_year"] for e in ed_list}
        timeline, seen = [], set()
        for r in ms:
            k = (ed_year.get(r["edition_id"]), r["stage"])
            if r["stage"] != "mention" and k not in seen:
                seen.add(k)
                timeline.append({"year": k[0], "stage": r["stage"], "at": r.get("published_at") or r["ingested_at"],
                                 "title": r["title"], "url": r["url"]})
        ts_all = [r.get("published_at") or r["ingested_at"] for r in ms]
        trends = _period_counts(ts_all, now)
        yoy = {"this": 0, "last": 0, "basis": "calendar months"}
        if len(ed_list) >= 1:
            cur = ed_list[-1]["edition_year"]
            this_n = sum(1 for r in ms if ed_year.get(r["edition_id"]) == cur)
            # the same calendar span of the previous edition: mentions up to this date, one year earlier
            cutoff = now - 365 * 86400
            last_n = sum(1 for r in ms if ed_year.get(r["edition_id"]) == cur - 1
                         and (r.get("published_at") or r["ingested_at"]) <= cutoff)
            yoy = {"this": this_n, "last": last_n, "basis": "same date one year earlier (guess: no start dates)"}
        trends["yoy"] = yoy
        words = significant_words(s["name"])
        rel = [{"title": i["title"], "url": i["url"], "outlet": i.get("source_name")} for i in related
               if len(words & significant_words(i.get("title") or "")) >= min(2, len(words))
               and i["url"] not in {r["url"] for r in ms}][:3] if words else []
        arts = []
        for a in articles:
            hay = f"{a.get('title', '')} {a.get('description', '')} {a.get('kicker', '')}".lower()
            hit = sorted(w for w in words if re.search(rf"\b{re.escape(w)}\b", hay))
            if hit:
                arts.append({"title": a.get("title"), "url": a.get("canonical_url") or a.get("url"),
                             "why": "shares: " + ", ".join(hit)})
        tiles.append({
            "id": s["id"], "name": s["name"], "origin": s.get("origin"), "genre": s.get("genre") or "",
            "local": any(r.get("local") for r in ms) or s.get("origin") == "operator",
            "editions": [{"year": e["edition_year"], "first_seen": e["first_seen"], "last_seen": e["last_seen"],
                          "start_date": e.get("start_date")} for e in ed_list],
            "mentions": len(ms), "last_at": ts_all[-1] if ts_all else None,
            "stage": timeline[-1]["stage"] if timeline else ("mention" if ms else None),
            "timeline": timeline, "trends": trends,
            "highlights": [{"title": r["title"], "url": r["url"], "why": r["highlight_reason"]}
                           for r in ms if r.get("highlight")][-3:],
            "rss_grabs": [{"title": r["title"], "url": r["url"], "outlet": r.get("outlet"),
                           "at": r.get("published_at") or r["ingested_at"], "stage": r["stage"]} for r in ms][-5:],
            "related": rel, "articles": arts[:3],
        })
    tiles.sort(key=lambda t: (not t["highlights"], not t["local"], -(t["last_at"] or 0)))
    return tiles


def tiles_from_db(local_only: bool = False, q: str = "", limit: int = 60, series_id: int | None = None,
                  now: float | None = None) -> list[dict]:
    db = _db()
    now = now or time.time()
    with db.conn() as c:
        where, args = [], []
        if series_id is not None:
            where.append("id=?")
            args.append(series_id)
        series = [dict(r) for r in c.execute(
            "SELECT * FROM event_series" + (" WHERE " + " AND ".join(where) if where else ""), tuple(args)).fetchall()]
        ids = [s["id"] for s in series]
        if not ids:
            return []
        marks = ",".join("?" * len(ids))
        rows = [dict(r) for r in c.execute(f"SELECT * FROM event_mentions WHERE series_id IN ({marks})",
                                           tuple(ids)).fetchall()]
        editions = [dict(r) for r in c.execute(f"SELECT * FROM event_editions WHERE series_id IN ({marks})",
                                               tuple(ids)).fetchall()]
        related = [dict(r) for r in c.execute(
            "SELECT title, url, source_name FROM osint_items WHERE ingested_at>=? ORDER BY ingested_at DESC LIMIT 500",
            (now - RELATED_DAYS * 86400,)).fetchall()]
    tiles = build_tiles(rows, series, editions, related, load_snapshot().get("articles") or [], now)
    if local_only:
        tiles = [t for t in tiles if t["local"]]
    if q:
        ql = q.lower()
        tiles = [t for t in tiles if ql in t["name"].lower()]
    return tiles[:limit]
