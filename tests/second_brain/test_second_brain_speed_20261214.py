"""2026-12-14: the index scan, the knowledge graph and the semantic compile's causal phase.

- index scan: one Depth: infinity listing (one request per folder took 7 min 48 s for ~27,000 files, past the unit's
  300 s limit); falls back to the folder walk only when the server refuses; one ETag read, writes only what changed,
  commits and reports progress every 1,000.
- knowledge graph: a semantic compile holding its tables defers the graph (previous output kept, exit 0) instead of
  failing the unit; any other database failure is still fatal.
- causal phase: rows are written in batches as they accumulate and the session is touched during long stretches, so
  the 10-min idle-in-transaction limit only fires on a session that has stopped; the output is unchanged.
"""
from __future__ import annotations

import importlib
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from unittest import mock

import pytest
import requests

os.environ.setdefault("NEXTCLOUD_ADMIN_USER", "corporatetraveldc")

from second_brain import index_db  # noqa: E402
from second_brain.semantic import compile as sc  # noqa: E402

USER = index_db.NEXTCLOUD_USER
BASE = f"http://host.containers.internal:80/remote.php/dav/files/{USER}"


def _multistatus(*entries):
    parts = []
    for href, is_dir, etag in entries:
        rt = "<d:collection/>" if is_dir else ""
        extra = "" if is_dir else f"<d:getcontentlength>12</d:getcontentlength><d:getetag>{etag}</d:getetag>"
        parts.append(f"<d:response><d:href>/remote.php/dav/files/{USER}/{href}</d:href><d:propstat><d:prop>"
                     f"<d:resourcetype>{rt}</d:resourcetype>{extra}</d:prop></d:propstat></d:response>")
    return ('<?xml version="1.0"?><d:multistatus xmlns:d="DAV:">' + "".join(parts) + "</d:multistatus>").encode()


def _resp(status, content=b""):
    r = requests.Response()
    r.status_code, r._content, r.url = status, content, "x"
    return r


# ── index scan ────────────────────────────────────────────────────────────────

def test_one_infinite_listing_for_the_whole_tree():
    body = _multistatus(("corporatetraveldc/", True, ""), ("corporatetraveldc/sub/", True, ""),
                        ("corporatetraveldc/a.md", False, '"1"'), ("corporatetraveldc/sub/b.md", False, '"2"'))
    with mock.patch.object(index_db.requests, "request", return_value=_resp(207, body)) as req:
        errors: list[str] = []
        files = index_db._list_webdav(BASE, ("u", "p"), "corporatetraveldc", errors)
    assert errors == []
    assert sorted(f["path"] for f in files) == ["corporatetraveldc/a.md", "corporatetraveldc/sub/b.md"]
    assert req.call_count == 1
    call = req.call_args
    assert call.kwargs["headers"]["Depth"] == "infinity"
    assert call.args[1].endswith("/corporatetraveldc/")
    assert call.kwargs["allow_redirects"] is False


@pytest.mark.parametrize("code", [400, 403, 501])
def test_refused_infinite_listing_falls_back_to_the_walk(code):
    walked = [{"path": "corporatetraveldc/a.md", "size": 1, "mtime": None, "etag": '"1"'}]
    with mock.patch.object(index_db.requests, "request", return_value=_resp(code)), \
            mock.patch.object(index_db, "_walk_webdav", return_value=walked) as walk:
        errors: list[str] = []
        assert index_db._list_webdav(BASE, ("u", "p"), "corporatetraveldc", errors) == walked
    assert errors == [] and walk.call_count == 1


@pytest.mark.parametrize("failure", [_resp(500), requests.exceptions.ConnectTimeout("synthetic")])
def test_other_listing_failures_are_errors_never_an_empty_vault(failure):
    kw = {"side_effect": failure} if isinstance(failure, Exception) else {"return_value": failure}
    with mock.patch.object(index_db.requests, "request", **kw):
        errors: list[str] = []
        assert index_db._list_webdav(BASE, ("u", "p"), "corporatetraveldc", errors) == []
    assert len(errors) == 1


class _Conn:
    """Minimal stand-in for the translating connection: records writes and commits."""

    def __init__(self, known):
        self.known, self.writes, self.commits, self.selects = dict(known), [], 0, 0

    def execute(self, sql, params=()):
        if sql.startswith("SELECT path, etag"):
            self.selects += 1
            rows = [{"path": p, "etag": e} for p, e in self.known.items()]
            return mock.Mock(fetchall=lambda: rows)
        if sql.startswith("SELECT"):
            raise AssertionError("one ETag read, never one SELECT per file")
        self.writes.append(sql.split()[0])
        return mock.Mock()

    def commit(self):
        self.commits += 1


def test_scan_writes_only_changes_and_commits_every_batch(monkeypatch, capsys):
    files = [{"path": f"corporatetraveldc/n{i}.md", "size": 1, "mtime": None, "etag": f'"{i}"'} for i in range(2500)]
    known = {f["path"]: f["etag"] for f in files[:2000]}
    known["corporatetraveldc/n5.md"] = '"old"'          # one changed file
    monkeypatch.setattr(index_db, "_load_password", lambda: "x")
    monkeypatch.setattr(index_db, "_list_webdav", lambda *a: files)
    conn = _Conn(known)
    result = index_db.scan_vault(conn)
    assert result == {"total_seen": 2500, "new": 500, "updated": 1, "unchanged": 1999, "errors": 0}
    assert conn.selects == 1
    assert conn.writes.count("INSERT") == 500 and conn.writes.count("UPDATE") == 1
    assert conn.commits >= 1
    err = capsys.readouterr().err
    assert "progress: 1000/2500" in err and "progress: 2000/2500" in err


def test_scan_commits_each_thousand_writes(monkeypatch):
    files = [{"path": f"corporatetraveldc/n{i}.md", "size": 1, "mtime": None, "etag": '"e"'} for i in range(2500)]
    monkeypatch.setattr(index_db, "_load_password", lambda: "x")
    monkeypatch.setattr(index_db, "_list_webdav", lambda *a: files)
    conn = _Conn({})
    index_db.scan_vault(conn)
    assert conn.commits == 3     # after 1,000, after 2,000, and the final commit


def test_listing_errors_still_fail_the_run(monkeypatch):
    def failing(base, auth, rel, errors):
        errors.append("corporatetraveldc: synthetic")
        return []
    monkeypatch.setattr(index_db, "_load_password", lambda: "x")
    monkeypatch.setattr(index_db, "_list_webdav", failing)
    assert index_db.scan_vault(_Conn({}))["errors"] == 1


# ── knowledge graph ───────────────────────────────────────────────────────────

@pytest.fixture
def bg(monkeypatch, tmp_path):
    monkeypatch.setenv("NEXTCLOUD_ADMIN_USER", "fixture")
    mod = importlib.import_module("second_brain.knowledge_graph.build_graph")
    monkeypatch.setattr(mod, "_session", lambda: object())
    monkeypatch.setattr(mod, "enumerate_vault", lambda s: ["a.md"])
    monkeypatch.setattr(mod, "fetch_all", lambda *args: {"a.md": ""})
    monkeypatch.setattr(mod, "save_fetch_cache", lambda *a, **k: 0)
    out = tmp_path / "served"
    out.mkdir()
    (out / "graph.json").write_text('{"prior":true}')
    monkeypatch.setattr(mod.sys, "argv", ["graph", "--out", str(out)])
    mod._test_out = out
    return mod


def test_graph_defers_while_the_compile_holds_the_semantic_tables(bg, monkeypatch):
    def locked(*a, **k):
        raise bg.psycopg.errors.LockNotAvailable("synthetic lock wait")
    monkeypatch.setattr(bg, "build", locked)
    monkeypatch.setattr(bg, "publish_graph", lambda *a, **k: pytest.fail("must not publish"))
    assert bg.main() == 0
    assert (bg._test_out / "graph.json").read_text() == '{"prior":true}'


def test_graph_other_database_failures_stay_fatal(bg, monkeypatch):
    def down(*a, **k):
        raise bg.psycopg.OperationalError("synthetic database failure")
    monkeypatch.setattr(bg, "build", down)
    with pytest.raises(bg.psycopg.OperationalError):
        bg.main()


# ── semantic compile: causal phase ────────────────────────────────────────────

A, B = "flight:QQQ123", "flight:UAL9999"


class _TouchConn(sqlite3.Connection):
    """Counts the keep-alive touches; a real sqlite3.Connection so the compile's own sqlite branches apply."""
    touches = 0

    def execute(self, sql, *a):
        if sql == "SELECT 1":
            type(self).touches += 1
        return super().execute(sql, *a)


def _causal_db():
    conn = sqlite3.connect(":memory:", factory=_TouchConn)
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE semantic_note_instance_refs (path TEXT, instance_type TEXT, identifier TEXT, note_ts TEXT);
        CREATE TABLE semantic_note_derivations (path TEXT, relation TEXT, target TEXT, evidence TEXT, kind TEXT,
                                                PRIMARY KEY (path, relation, target, evidence));
        CREATE TABLE flight_ooooi_times (airline TEXT, flight_num TEXT, airline_out_time TEXT,
                                         airline_off_time TEXT, airline_on_time TEXT, airline_in_time TEXT,
                                         updated_at REAL);
        CREATE TABLE flight_events (airline TEXT, flight_num TEXT, departure_time REAL, arrival_time REAL);
        CREATE TABLE fdps_diversion_continuations (callsign TEXT, diversion_detected_at TEXT);
        CREATE TABLE train_events (train_number TEXT, scheduled_time TEXT, estimated_time TEXT, fetched_at REAL);
    """)
    now = datetime.now(timezone.utc)
    notes = [f"corporatetraveldc/04-Syntheses/daily/n{i}.md" for i in range(8)]
    for i, p in enumerate(notes):
        ts = (now - timedelta(days=8 - i)).isoformat()
        for ent in (A, B):
            kind, ident = ent.split(":")
            conn.execute("INSERT INTO semantic_note_instance_refs VALUES (?,?,?,?)", (p, kind, ident, ts))
    for i in range(len(notes) - 1):
        pa, pb = notes[i], notes[i + 1]
        for x, y, s, t in ((pa, pb, A, B), (pb, pa, B, A)):
            ev = f"self={s};target={t};distance_km=1.0;time_delta_min=5;method=haversine;matched=fixture"
            conn.execute("INSERT INTO semantic_note_derivations VALUES (?,?,?,?,?)",
                         (x, "proximate_to", y, ev, "geometric"))
        conn.execute("INSERT INTO semantic_note_derivations VALUES (?,?,?,?,?)",
                     (pa, "preceded_by", pb, "fixture", "chronological"))
    for d in range(1, 7):
        t = now - timedelta(days=d)
        conn.execute("INSERT INTO flight_ooooi_times VALUES (?,?,?,?,?,?,NULL)",
                     ("QQQ", "123", t.isoformat(), None, None, None))
        conn.execute("INSERT INTO flight_ooooi_times VALUES (?,?,?,?,?,?,NULL)",
                     ("UAL", "9999", (t + timedelta(minutes=30)).isoformat(), None, None, None))
    conn.commit()
    return conn


def _causal_rows(conn):
    return sorted(tuple(r) for r in conn.execute(
        "SELECT path, relation, target, evidence, kind FROM semantic_note_derivations WHERE kind='causal'"))


def test_causal_output_is_unchanged_by_batched_writes_and_touches(monkeypatch, capsys):
    ref = _causal_db()
    n_ref = sc.assign_causal_associations(ref)
    expected = _causal_rows(ref)
    assert n_ref == 2 and len(expected) == 2
    assert any("event_direction=a_leads_b" in r[3] for r in expected)

    conn = _causal_db()
    _TouchConn.touches = 0
    monkeypatch.setattr(sc, "_COMPILE_BATCH_ROWS", 1)
    monkeypatch.setattr(sc, "_CAUSAL_PROGRESS_EVERY", 1)
    monkeypatch.setattr(sc, "_CAUSAL_TOUCH_S", 0)
    assert sc.assign_causal_associations(conn) == n_ref
    assert _causal_rows(conn) == expected
    assert _TouchConn.touches >= 1
    err = capsys.readouterr().err
    assert "causal: 1/1 pairs" in err and f"causal: done, {n_ref} rows" in err


def test_event_lead_lag_with_prebuilt_times_matches():
    ev_a = [(100.0, "out"), (5000.0, "out")]
    ev_b = [(400.0, "out"), (5300.0, "out")]
    assert sc._event_lead_lag(ev_a, ev_b) == sc._event_lead_lag(ev_a, ev_b, [t for t, _ in ev_b])
    assert sc._event_lead_lag(ev_a, ev_b)[0] == "a_leads_b"
