"""common/tbfm_infra.py -- TBFM interface status and departure release mode (2026-12-12, NAS disruption tripwire;
spec v4 sections 3, 4 and 11.2, approved under the freeze).

Two TBFM kinds the flight parser (ingest/parsers/tbfm_parser.py) never read, routed here by the JMS destination
(TBFM/All/<artcc>/<channel>/<kind>/.../<PER|RTM>, spec 11.0) or, without one, by a cheap byte sniff:

Interface status (kind oth/int: <int><ifn/><ift/><ifs/><ifm/></int>, one interface per message)
  - Key (artcc, ift, ifn). ift is ERAM (own host and neighbours), STAR (TRACONs), TFMS or WXIF.
  - A reported DN is judged DN only after it has held a full PER cycle (HOLD_S, 15 min): ~99% of DN episodes are
    restart blips (peer). The held DN is the episode; shorter DNs only raise the key's blip counter.
  - VANISHED: no report for VANISH_S (~2 cycles) while the same centre's other interfaces still report. Its own
    state, never DN.
  - NOT_OBSERVED: the whole centre stopped reporting. Never down.
  - ifm is carried (stored), never judged (DN on most UP ERAM links; meaning unknown).
  - Judged-state changes go to nas_status_transitions (common/nas_status.py, source 'tbfm_iface', facility =
    centre, system = ift, field = '<ift>:<ifn>'); a held DN carries detail episode='open' and the change that
    ends it episode='close'. (nas_infra_errors, the episode table, comes with pg_schema/0103; until then the
    episode marker in nas_status_transitions is the record.) Current state per key: tbfm_interface_state.

Release mode (kind con/scc: scc(@sccType) -> tra, tim -> sscs/ssc(ssn, sscname, @sscType) ->
ccs/cc(apt, apt_icao, apreq, sch, @ccType); apreq OFF/AUTO/SEMI/MANUAL, sch ACCEPT/FREEZE)
  - Only sccType=NOW is in force. CHG/DEL (plans, usually with a future tim) are stored apart in
    tbfm_release_plans and never touch current state.
  - Parse cost first (~5.8M cc elements a day, ~99.8% PER restatements, peer): each <ssc> body is hashed per
    (artcc, tra, ssn) on the raw bytes, with the NEW/AMD type attributes ignored so a PER restatement of the same
    content hashes the same as the RTM that set it; an unchanged body is never parsed. PER bodies are compared
    exactly like RTM (~5% of real changes appeared only in a resync, peer).
  - A row is written to tbfm_release_changes only when (apreq, sch) changes for (artcc, tra, ssn, airport), with
    the previous values, change kind (initial / added / change / deleted) and the PER/RTM label. ssc sscType=DEL
    emits deleted for every airport it held; cc ccType=DEL for that airport.
  - Restart-safe: current state is seeded from tbfm_release_state, so nothing is re-emitted after a restart.
    A body older than the stored state for its (artcc, tra, ssn) is a replay and is ignored. A failed write drops
    the memory state; the next message re-seeds it.

Signal (pure, no push wiring; alerts come with pg_schema/0103): manual_surge() -- 4 or more centres switching a
release to MANUAL within 15 min (spec section 4). The peer saw it lead a national ground-stop advisory by ~15 min;
to be validated on ours.

Fail-soft throughout: nothing here raises into the ingest loop.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

log = logging.getLogger(__name__)

IFACE_SOURCE = "tbfm_iface"
HOLD_S = 900.0                   # a DN counts after holding one full PER cycle
VANISH_S = 1800.0                # ~2 PER cycles with no report
SWEEP_EVERY_S = 60.0
PERSIST_REPORT_EVERY_S = 300.0   # last_report_at is refreshed in the table at most this often per key

APREQ_VALUES = ("OFF", "AUTO", "SEMI", "MANUAL")
MANUAL_WINDOW_S = 900.0
MANUAL_MIN_CENTRES = 4

UP, DN_PENDING, DN, VANISHED, NOT_OBSERVED = "UP", "DN_PENDING", "DN", "VANISHED", "NOT_OBSERVED"

_lock = threading.Lock()

# ---------------------------------------------------------------- classification


def _kind_from_dest(dest: str | None) -> tuple[str | None, str | None, str | None]:
    """(artcc, '<channel>/<kind>', sync) from TBFM/All/<artcc>/<x>/<channel>/<kind>/.../<PER|RTM>."""
    if not dest:
        return None, None, None
    segs = dest.strip().split("/")
    if len(segs) < 5 or segs[0].upper() != "TBFM":
        return None, None, None
    artcc = segs[2].upper() if len(segs) > 2 and re.fullmatch(r"Z[A-Z]{2}", segs[2].upper()) else None
    i = next((j for j in range(2, len(segs) - 1) if segs[j].lower() in ("air", "con", "oth", "hb", "mis", "adp")),
             None)
    kind = f"{segs[i].lower()}/{segs[i + 1].lower()}" if i is not None else None
    sync = next((s.upper() for s in reversed(segs) if s.upper() in ("PER", "RTM")), None)
    return artcc, kind, sync


def classify(dest: str | None, payload: bytes) -> str | None:
    """'int', 'scc' or None. The destination decides when present; else a byte sniff of the first 1 KB."""
    _a, kind, _s = _kind_from_dest(dest)
    if kind == "oth/int":
        return "int"
    if kind == "con/scc":
        return "scc"
    if kind is not None:
        return None
    head = payload[:1024]
    if b"<oth><int>" in head or b"<int><ifn>" in head:
        return "int"
    if b"<con><scc" in head:
        return "scc"
    return None


def _local(tag) -> str:
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _epoch(v: str | None) -> float | None:
    if not v:
        return None
    try:
        return datetime.fromisoformat(v.strip().replace("Z", "+00:00")).astimezone(timezone.utc).timestamp()
    except ValueError:
        return None


_ENV_SRCE_RE = re.compile(rb'envSrce="TMA\.(Z[A-Z]{2})\.')
_MSG_TIME_RE = re.compile(rb'msgTime="([^"]+)"')


def _artcc(dest: str | None, payload: bytes) -> str | None:
    a, _k, _s = _kind_from_dest(dest)
    if a:
        return a
    m = _ENV_SRCE_RE.search(payload[:1024])
    return m.group(1).decode() if m else None


def _msg_time(payload: bytes) -> float | None:
    m = _MSG_TIME_RE.search(payload[:1024])
    return _epoch(m.group(1).decode("ascii", "replace")) if m else None


def _sync(dest: str | None) -> str | None:
    return _kind_from_dest(dest)[2]

# ---------------------------------------------------------------- storage


def _ensure(c) -> None:
    from common import db_backend
    if db_backend.backend() == "postgres":
        return                                                     # pg_schema/0101_tbfm_infra.sql
    c.execute("""CREATE TABLE IF NOT EXISTS tbfm_interface_state (
        artcc TEXT NOT NULL, ift TEXT NOT NULL, ifn TEXT NOT NULL, ifs TEXT, ifm TEXT, state TEXT NOT NULL,
        dn_since REAL, blips INTEGER NOT NULL DEFAULT 0, last_report_at REAL, last_sync TEXT,
        updated_at REAL NOT NULL, PRIMARY KEY (artcc, ift, ifn))""")
    c.execute("""CREATE TABLE IF NOT EXISTS tbfm_release_state (
        artcc TEXT NOT NULL, tra TEXT NOT NULL, ssn TEXT NOT NULL, airport TEXT NOT NULL, sscname TEXT,
        apreq TEXT, sch TEXT, source_time REAL, sync TEXT, body_hash TEXT, updated_at REAL NOT NULL,
        PRIMARY KEY (artcc, tra, ssn, airport))""")
    c.execute("""CREATE TABLE IF NOT EXISTS tbfm_release_changes (
        id INTEGER PRIMARY KEY AUTOINCREMENT, artcc TEXT NOT NULL, tra TEXT NOT NULL, ssn TEXT NOT NULL,
        airport TEXT NOT NULL, sscname TEXT, prev_apreq TEXT, new_apreq TEXT, prev_sch TEXT, new_sch TEXT,
        change_kind TEXT NOT NULL, sync TEXT, source_time REAL, received_at REAL NOT NULL,
        change_key TEXT NOT NULL UNIQUE)""")
    c.execute("""CREATE TABLE IF NOT EXISTS tbfm_release_plans (
        id INTEGER PRIMARY KEY AUTOINCREMENT, artcc TEXT NOT NULL, tra TEXT, scc_type TEXT NOT NULL,
        effective_at REAL, sync TEXT, source_time REAL, received_at REAL NOT NULL, body_hash TEXT NOT NULL,
        detail TEXT, plan_key TEXT NOT NULL UNIQUE)""")

# ---------------------------------------------------------------- interface status

# (artcc, ift, ifn) -> dict(ifs, ifm, state, dn_since, blips, last_report_at, persisted_report_at, last_sync)
_ifaces: dict[tuple[str, str, str], dict] = {}
_ifaces_seeded = False
_last_sweep = 0.0


def _seed_ifaces() -> None:
    global _ifaces_seeded
    from common import db
    with db.conn() as c:
        _ensure(c)
        rows = c.execute("SELECT artcc, ift, ifn, ifs, ifm, state, dn_since, blips, last_report_at, last_sync "
                         "FROM tbfm_interface_state").fetchall()
    for r in rows:
        r = dict(r)
        _ifaces[(r["artcc"], r["ift"], r["ifn"])] = {
            "ifs": r["ifs"], "ifm": r["ifm"], "state": r["state"], "dn_since": r["dn_since"],
            "blips": r["blips"] or 0, "last_report_at": r["last_report_at"],
            "persisted_report_at": r["last_report_at"], "last_sync": r["last_sync"]}
    _ifaces_seeded = True


def decode_int(payload: bytes) -> list[dict]:
    """Every <int> element: {ifn, ift, ifs, ifm}. Empty on a parse error."""
    try:
        root = ET.fromstring(payload)
    except ET.ParseError:
        return []
    out = []
    for el in root.iter():
        if _local(el.tag) != "int":
            continue
        f = {_local(ch.tag): (ch.text or "").strip() for ch in el}
        if f.get("ifn") and f.get("ift"):
            out.append({"ifn": f["ifn"].upper(), "ift": f["ift"].upper(),
                        "ifs": (f.get("ifs") or "").upper() or None, "ifm": (f.get("ifm") or "").upper() or None})
    return out


def _judge(st: dict, now: float) -> str:
    """The judged state from the reported ifs and how long a DN has held."""
    if st.get("ifs") == "DN":
        since = st.get("dn_since")
        return DN if since is not None and now - since >= HOLD_S else DN_PENDING
    return UP


def _persist_iface(c, key: tuple[str, str, str], st: dict, now: float) -> None:
    artcc, ift, ifn = key
    c.execute("""INSERT INTO tbfm_interface_state
        (artcc, ift, ifn, ifs, ifm, state, dn_since, blips, last_report_at, last_sync, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (artcc, ift, ifn) DO UPDATE SET ifs = excluded.ifs, ifm = excluded.ifm, state = excluded.state,
          dn_since = excluded.dn_since, blips = excluded.blips, last_report_at = excluded.last_report_at,
          last_sync = excluded.last_sync, updated_at = excluded.updated_at""",
              (artcc, ift, ifn, st.get("ifs"), st.get("ifm"), st["state"], st.get("dn_since"), st.get("blips", 0),
               st.get("last_report_at"), st.get("last_sync"), now))
    st["persisted_report_at"] = st.get("last_report_at")


def _transition(key: tuple[str, str, str], prev: str | None, new: str, at: float, sync: str | None,
                st: dict) -> None:
    """Record a judged-state change in nas_status_transitions; DN_PENDING is never recorded."""
    from common import nas_status
    artcc, ift, ifn = key
    episode = "open" if new == DN else ("close" if prev == DN else None)
    detail = {"ifs": st.get("ifs"), "ifm": st.get("ifm"), "dn_since": st.get("dn_since"), "prev": prev}
    if episode:
        detail["episode"] = episode
    nas_status.record_transitions(IFACE_SOURCE, artcc, ift, {f"{ift}:{ifn}": new}, source_time=at,
                                  received_at=at, msg_kind=sync, detail=detail)


def _apply_judgement(c, key, st, now, sync, changed: bool) -> list[tuple]:
    """Re-judge one key; return [(key, prev, new)] when the recorded state changes. Persists as needed."""
    out = []
    prev = st.get("state")
    new = _judge(st, now)
    recorded_prev = prev if prev != DN_PENDING else st.get("pre_pending", UP)
    if new == DN_PENDING:
        if prev != DN_PENDING:
            st["pre_pending"] = prev if prev not in (None, DN_PENDING) else UP
        st["state"] = DN_PENDING
        changed = changed or prev != DN_PENDING
    else:
        if prev == DN_PENDING and new == UP:
            st["blips"] = st.get("blips", 0) + 1                   # DN that never held a full cycle
        st["state"] = new
        if new != recorded_prev:
            out.append((key, recorded_prev, new))
        changed = changed or prev != new
    if changed or (st.get("last_report_at") or 0) - (st.get("persisted_report_at") or 0) >= PERSIST_REPORT_EVERY_S:
        _persist_iface(c, key, st, now)
    return out


def handle_int(payload: bytes, dest: str | None = None, received_at: float | None = None) -> bool:
    """Decode and store one oth/int message. True when it was an interface message (handled), else False."""
    now = time.time() if received_at is None else received_at
    artcc = _artcc(dest, payload)
    recs = decode_int(payload)
    if not artcc or not recs:
        return False
    sync = _sync(dest)
    msg_t = _msg_time(payload) or now
    global _ifaces_seeded
    with _lock:
        try:
            if not _ifaces_seeded:
                _seed_ifaces()
            from common import db
            transitions = []
            with db.conn() as c:
                _ensure(c)
                for r in recs:
                    key = (artcc, r["ift"], r["ifn"])
                    st = _ifaces.get(key)
                    if st is not None and st.get("last_report_at") and msg_t < st["last_report_at"]:
                        continue                                   # replay of an older body
                    if st is None:
                        st = {"state": None, "blips": 0, "dn_since": None}
                        _ifaces[key] = st
                    changed = st.get("ifs") != r["ifs"] or st.get("ifm") != r["ifm"]
                    if r["ifs"] == "DN" and st.get("ifs") != "DN":
                        st["dn_since"] = msg_t
                    elif r["ifs"] != "DN":
                        st["dn_since"] = None
                    st.update(ifs=r["ifs"], ifm=r["ifm"], last_report_at=msg_t, last_sync=sync)
                    if st.get("state") in (VANISHED, NOT_OBSERVED):
                        changed = True                             # reporting again: re-judged below
                    transitions += _apply_judgement(c, key, st, msg_t, sync, changed)
            for key, prev, new in transitions:
                _transition(key, prev, new, msg_t, sync, _ifaces[key])
        except Exception as e:                                     # noqa: BLE001 -- never into the ingest loop
            _ifaces.clear()
            _ifaces_seeded = False
            log.warning("tbfm_infra: interface status for %s not stored: %s", artcc, e)
    maybe_sweep(now)
    return True


def maybe_sweep(now: float | None = None) -> None:
    global _last_sweep
    now = time.time() if now is None else now
    if now - _last_sweep >= SWEEP_EVERY_S:
        _last_sweep = now
        sweep(now)


def sweep(now: float | None = None) -> list[tuple]:
    """Time-driven judgements: a DN that has now held HOLD_S, VANISHED and NOT_OBSERVED keys. Returns the
    recorded changes [(key, prev, new)]. Never raises."""
    now = time.time() if now is None else now
    global _ifaces_seeded
    changes: list[tuple] = []
    with _lock:
        try:
            if not _ifaces_seeded:
                _seed_ifaces()
            latest: dict[str, float] = {}
            for (artcc, _ift, _ifn), st in _ifaces.items():
                t = st.get("last_report_at") or 0
                latest[artcc] = max(latest.get(artcc, 0), t)
            from common import db
            with db.conn() as c:
                _ensure(c)
                for key, st in _ifaces.items():
                    t = st.get("last_report_at") or 0
                    silent = now - t >= VANISH_S
                    if silent:
                        new = VANISHED if now - latest.get(key[0], 0) < VANISH_S else NOT_OBSERVED
                        if st.get("state") != new:
                            prev = st.get("state")
                            prev = st.get("pre_pending", UP) if prev == DN_PENDING else prev
                            st["state"] = new
                            _persist_iface(c, key, st, now)
                            changes.append((key, prev, new))
                        continue
                    changes += _apply_judgement(c, key, st, now, st.get("last_sync"), False)
            for key, prev, new in changes:
                _transition(key, prev, new, now, _ifaces[key].get("last_sync"), _ifaces[key])
        except Exception as e:                                     # noqa: BLE001
            _ifaces.clear()
            _ifaces_seeded = False
            log.warning("tbfm_infra: interface sweep failed: %s", e)
            return []
    return changes


def wxif_down(artcc: str) -> list[dict]:
    """Held-DN WXIF interfaces at a centre (for the watch annotation, spec 7/11.2): [{ifn, dn_since}]."""
    with _lock:
        return [{"ifn": k[2], "dn_since": st.get("dn_since")} for k, st in _ifaces.items()
                if k[0] == artcc.upper() and k[1] == "WXIF" and st.get("state") == DN]

# ---------------------------------------------------------------- release mode

# (artcc, tra, ssn) -> {"hash": str, "t": float, "airports": {airport: (apreq, sch, sscname)}}
_rel: dict[tuple[str, str, str], dict] = {}
_rel_seeded_artcc: set[str] = set()

_SCC_HEAD_RE = re.compile(rb'<scc\b[^>]*?sccType="([A-Z]+)"')
_TRA_RE = re.compile(rb"<tra>([^<]*)</tra>")
_TIM_RE = re.compile(rb"<tim>([^<]*)</tim>")
_SSC_RE = re.compile(rb"<ssc\b[^>]*>.*?</ssc>", re.S)
_SSN_RE = re.compile(rb"<ssn>([^<]*)</ssn>")
_SSC_TYPE_RE = re.compile(rb'<ssc\b[^>]*?sscType="([A-Z]+)"')
_TYPE_ATTR_RE = re.compile(rb'\s(?:ssc|cc|scl)Type="[A-Z]+"')


def _body_hash(chunk: bytes) -> str:
    return hashlib.sha256(_TYPE_ATTR_RE.sub(b"", chunk)).hexdigest()[:32]


def _seed_rel(artcc: str) -> None:
    from common import db
    with db.conn() as c:
        _ensure(c)
        rows = c.execute("SELECT tra, ssn, airport, sscname, apreq, sch, source_time, body_hash "
                         "FROM tbfm_release_state WHERE artcc = ?", (artcc,)).fetchall()
    for r in rows:
        r = dict(r)
        e = _rel.setdefault((artcc, r["tra"], r["ssn"]), {"hash": r["body_hash"], "t": r["source_time"] or 0,
                                                          "airports": {}})
        if r["airport"]:                                            # "" only keeps an empty ssc's body hash
            e["airports"][r["airport"]] = (r["apreq"], r["sch"], r["sscname"])
        if (r["source_time"] or 0) > (e["t"] or 0):
            e["t"], e["hash"] = r["source_time"], r["body_hash"]
    _rel_seeded_artcc.add(artcc)


def _parse_ssc(chunk: bytes) -> dict:
    el = ET.fromstring(chunk)
    out = {"ssn": None, "sscname": None, "ssc_type": el.get("sscType"), "ccs": []}
    for ch in el:
        t = _local(ch.tag)
        if t == "ssn":
            out["ssn"] = (ch.text or "").strip()
        elif t == "sscname":
            out["sscname"] = (ch.text or "").strip()
        elif t == "ccs":
            for cc in ch:
                if _local(cc.tag) != "cc":
                    continue
                f = {_local(x.tag): (x.text or "").strip() for x in cc}
                apt = (f.get("apt_icao") or f.get("apt") or "").upper()
                if apt:
                    out["ccs"].append({"airport": apt, "apreq": (f.get("apreq") or "").upper() or None,
                                       "sch": (f.get("sch") or "").upper() or None, "cc_type": cc.get("ccType")})
    return out


def _change_row(artcc, tra, ssn, airport, sscname, prev, new, kind, sync, t, now) -> dict:
    pa, ps = (prev[0], prev[1]) if prev else (None, None)
    na, ns = (new[0], new[1]) if new else (None, None)
    key = f"{artcc}|{tra}|{ssn}|{airport}|{t:.3f}|{kind}|{na}|{ns}"[:500]
    return {"artcc": artcc, "tra": tra, "ssn": ssn, "airport": airport, "sscname": sscname, "prev_apreq": pa,
            "new_apreq": na, "prev_sch": ps, "new_sch": ns, "change_kind": kind, "sync": sync,
            "source_time": t, "received_at": now, "change_key": key}


def handle_scc(payload: bytes, dest: str | None = None, received_at: float | None = None) -> list[dict]:
    """Decode one con/scc message; store release-mode changes (or a plan). Returns the change rows written."""
    now = time.time() if received_at is None else received_at
    artcc = _artcc(dest, payload)
    if not artcc:
        return []
    head = _SCC_HEAD_RE.search(payload)
    scc_type = head.group(1).decode() if head else "NOW"
    tra_m = _TRA_RE.search(payload)
    tra = tra_m.group(1).decode("ascii", "replace").strip() if tra_m else ""
    tim_m = _TIM_RE.search(payload)
    tim = _epoch(tim_m.group(1).decode("ascii", "replace")) if tim_m else None
    msg_t = _msg_time(payload) or now
    sync = _sync(dest)
    if scc_type != "NOW":
        return _store_plan(artcc, tra, scc_type, tim, sync, msg_t, now, payload)
    rows: list[dict] = []
    with _lock:
        try:
            if artcc not in _rel_seeded_artcc:
                _seed_rel(artcc)
            first_for_centre = not any(k[0] == artcc for k in _rel)
            pending: list[tuple] = []                     # (key, new entry) applied after the write commits
            for m in _SSC_RE.finditer(payload):
                chunk = m.group(0)
                ssn_m = _SSN_RE.search(chunk)
                if not ssn_m:
                    continue
                ssn = ssn_m.group(1).decode("ascii", "replace").strip()
                key = (artcc, tra, ssn)
                cur = _rel.get(key)
                if cur and cur.get("t") and msg_t < cur["t"]:
                    continue                                       # replay of an older body
                h = _body_hash(chunk)
                st_m = _SSC_TYPE_RE.search(chunk)
                ssc_type = st_m.group(1).decode() if st_m else None
                if cur and cur.get("hash") == h and ssc_type != "DEL":
                    continue                                       # unchanged body: never parsed
                ssc = _parse_ssc(chunk)
                held = dict(cur["airports"]) if cur else {}
                new_air = dict(held)
                if ssc_type == "DEL":
                    for apt, prev in held.items():
                        rows.append(_change_row(artcc, tra, ssn, apt, prev[2], prev, None, "deleted", sync,
                                                msg_t, now))
                    new_air = {}
                else:
                    if not ssc["ccs"]:
                        pending.append((key, {"hash": h, "t": msg_t, "airports": held}))
                        continue                                   # amendment with no airport content
                    for cc in ssc["ccs"]:
                        apt = cc["airport"]
                        prev = held.get(apt)
                        name = ssc["sscname"] or (prev[2] if prev else None)
                        if cc["cc_type"] == "DEL":
                            if prev:
                                rows.append(_change_row(artcc, tra, ssn, apt, name, prev, None, "deleted", sync,
                                                        msg_t, now))
                                new_air.pop(apt, None)
                            continue
                        new = (cc["apreq"], cc["sch"], name)
                        if prev and (prev[0], prev[1]) == (new[0], new[1]):
                            new_air[apt] = new
                            continue
                        kind = "change" if prev else ("initial" if first_for_centre else "added")
                        rows.append(_change_row(artcc, tra, ssn, apt, name, prev, new, kind, sync, msg_t, now))
                        new_air[apt] = new
                pending.append((key, {"hash": h, "t": msg_t, "airports": new_air}))
            if pending or rows:
                _write_release(artcc, sync, now, rows, pending)
            for key, entry in pending:
                _rel[key] = entry
        except Exception as e:                                     # noqa: BLE001 -- rolled back: re-seed
            for k in [k for k in _rel if k[0] == artcc]:
                del _rel[k]
            _rel_seeded_artcc.discard(artcc)
            log.warning("tbfm_infra: release mode for %s not stored: %s", artcc, e)
            return []
    return rows


def _write_release(artcc: str, sync: str | None, now: float, rows: list[dict], pending: list[tuple]) -> None:
    from common import db
    with db.conn() as c:
        _ensure(c)
        for r in rows:
            c.execute("""INSERT INTO tbfm_release_changes (artcc, tra, ssn, airport, sscname, prev_apreq, new_apreq,
                prev_sch, new_sch, change_kind, sync, source_time, received_at, change_key)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (change_key) DO NOTHING""",
                      (r["artcc"], r["tra"], r["ssn"], r["airport"], r["sscname"], r["prev_apreq"], r["new_apreq"],
                       r["prev_sch"], r["new_sch"], r["change_kind"], r["sync"], r["source_time"],
                       r["received_at"], r["change_key"]))
        for (a, tra, ssn), entry in pending:
            c.execute("DELETE FROM tbfm_release_state WHERE artcc = ? AND tra = ? AND ssn = ?", (a, tra, ssn))
            airports = entry["airports"] or {"": (None, None, None)}         # keeps the body hash for an empty ssc
            for apt, (apreq, sch, name) in airports.items():
                c.execute("""INSERT INTO tbfm_release_state (artcc, tra, ssn, airport, sscname, apreq, sch,
                    source_time, sync, body_hash, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                          (a, tra, ssn, apt, name, apreq, sch, entry["t"], sync, entry["hash"], now))


def _store_plan(artcc, tra, scc_type, tim, sync, msg_t, now, payload: bytes) -> list[dict]:
    h = hashlib.sha256(payload).hexdigest()[:32]
    detail = None
    try:
        sscs = [_parse_ssc(m.group(0)) for m in _SSC_RE.finditer(payload)]
        detail = json.dumps({"sscs": sscs}, sort_keys=True)[:8000]
    except ET.ParseError:
        pass
    try:
        from common import db
        with db.conn() as c:
            _ensure(c)
            c.execute("""INSERT INTO tbfm_release_plans (artcc, tra, scc_type, effective_at, sync, source_time,
                received_at, body_hash, detail, plan_key) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (plan_key) DO NOTHING""",
                      (artcc, tra, scc_type, tim, sync, msg_t, now, h, detail,
                       f"{artcc}|{tra}|{scc_type}|{tim}|{h}"[:500]))
    except Exception as e:                                         # noqa: BLE001
        log.warning("tbfm_infra: release plan for %s not stored: %s", artcc, e)
    return []


def handle(payload: bytes, dest: str | None = None, received_at: float | None = None) -> bool:
    """Entry point for the TBFM handler: True when the message was an interface or release-mode message (it
    carries no flight data, so the flight parser is skipped)."""
    kind = classify(dest, payload)
    if kind == "int":
        return handle_int(payload, dest, received_at)
    if kind == "scc":
        handle_scc(payload, dest, received_at)
        return True
    return False

# ---------------------------------------------------------------- signals (pure)


def manual_surge(changes: list[dict], now: float, window_s: float = MANUAL_WINDOW_S,
                 min_centres: int = MANUAL_MIN_CENTRES) -> dict | None:
    """Spec section 4: MIN_CENTRES or more centres switching any release to MANUAL within WINDOW_S of `now`.
    `changes` are tbfm_release_changes rows (artcc, prev_apreq, new_apreq, source_time or received_at).
    Returns {centres, count, first_at, last_at} or None."""
    hits: dict[str, float] = {}
    for r in changes:
        t = r.get("source_time") or r.get("received_at")
        if t is None or not (now - window_s <= t <= now):
            continue
        if r.get("new_apreq") == "MANUAL" and r.get("prev_apreq") != "MANUAL":
            a = r.get("artcc")
            if a:
                hits[a] = min(hits.get(a, t), t)
    if len(hits) < min_centres:
        return None
    return {"centres": sorted(hits), "count": len(hits), "first_at": min(hits.values()),
            "last_at": max(hits.values())}


def recent_changes(since: float, limit: int = 5000) -> list[dict]:
    """Read helper: release-mode changes received at or after `since`."""
    from common import db
    with db.conn() as c:
        _ensure(c)
        return [dict(r) for r in c.execute(
            "SELECT artcc, tra, ssn, airport, prev_apreq, new_apreq, prev_sch, new_sch, change_kind, sync, "
            "source_time, received_at FROM tbfm_release_changes WHERE received_at >= ? "
            "ORDER BY received_at DESC, id DESC LIMIT ?", (since, max(1, min(int(limit), 20000)))).fetchall()]


def release_mode(airport: str) -> list[dict]:
    """Current in-force release mode for a departure airport (ICAO or 3-letter): [{artcc, tra, ssn, sscname,
    apreq, sch}]. Context for a held departure, never an OOOI or time."""
    a = (airport or "").upper()
    keys = {a, a[1:] if len(a) == 4 and a.startswith("K") else "K" + a}
    with _lock:
        return [{"artcc": k[0], "tra": k[1], "ssn": k[2], "sscname": v[2], "apreq": v[0], "sch": v[1]}
                for k, e in _rel.items() for apt, v in e["airports"].items() if apt in keys]


def _reset_for_tests() -> None:
    global _ifaces_seeded, _last_sweep
    with _lock:
        _ifaces.clear()
        _ifaces_seeded = False
        _last_sweep = 0.0
        _rel.clear()
        _rel_seeded_artcc.clear()
