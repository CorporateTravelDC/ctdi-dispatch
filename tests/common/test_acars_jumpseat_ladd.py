"""Parity audit 2026-10-15: the Jumpseat phase lookup sent a registration to ACARS Drama with no
LADD check. A LADD-listed (or unverifiable) registration must never leave the box.
2026-12-01: the recent-messages lookup (diversion and OOOI alert context) had the same gap; held here too."""
from __future__ import annotations

import types

from common import acars


def _setup(monkeypatch, ladd):
    calls = []
    monkeypatch.setattr(acars, "_JUMPSEAT_TOKEN", "placeholder-not-a-token")
    monkeypatch.setattr(acars.requests, "get", lambda *a, **k: calls.append(k) or types.SimpleNamespace(status_code=404))
    import common.db as db
    if isinstance(ladd, Exception):
        def boom(_r):
            raise ladd
        monkeypatch.setattr(db, "faa_is_ladd", boom)
    else:
        monkeypatch.setattr(db, "faa_is_ladd", lambda _r: ladd)
    return calls


def test_ladd_listed_registration_is_never_sent(monkeypatch):
    calls = _setup(monkeypatch, True)
    assert acars._query_jumpseat_phase("N00000", 0) is None and calls == []


def test_lookup_failure_fails_closed(monkeypatch):
    calls = _setup(monkeypatch, RuntimeError("db down"))
    assert acars._query_jumpseat_phase("N00000", 0) is None and calls == []


def test_unlisted_registration_is_queried(monkeypatch):
    calls = _setup(monkeypatch, False)
    acars._query_jumpseat_phase("N00000", 0)
    assert len(calls) == 1


def _reg_sent(calls, reg):
    return any(reg in str((k.get("params") or {}).values()) for k in calls)


def test_recent_messages_never_send_a_ladd_registration(monkeypatch):
    calls = _setup(monkeypatch, True)
    monkeypatch.setattr(acars, "_open_db", lambda: (_ for _ in ()).throw(OSError("no local db")))
    acars.get_recent_message_texts("TST0001", registration="N00000")
    assert not _reg_sent(calls, "N00000")


def test_recent_messages_fail_closed_when_the_ladd_check_fails(monkeypatch):
    calls = _setup(monkeypatch, RuntimeError("db down"))
    monkeypatch.setattr(acars, "_open_db", lambda: (_ for _ in ()).throw(OSError("no local db")))
    acars.get_recent_message_texts("TST0001", registration="N00000")
    assert not _reg_sent(calls, "N00000")


def test_recent_messages_query_an_unlisted_registration(monkeypatch):
    calls = _setup(monkeypatch, False)
    monkeypatch.setattr(acars, "_open_db", lambda: (_ for _ in ()).throw(OSError("no local db")))
    acars.get_recent_message_texts("TST0001", registration="N00000")
    assert _reg_sent(calls, "N00000")
