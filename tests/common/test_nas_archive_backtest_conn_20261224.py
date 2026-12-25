"""2026-12-24: the 40-day backtest failed three times with "connection socket closed".

nas_infra.prior_programs_fn returns a closure that reads the database lazily. nas_archive.replay must call
replay_rows (which calls that closure) while the connection is still open, not after it goes back to the pool.
"""
import contextlib

from common import nas_archive


def test_replay_uses_prior_programs_while_the_connection_is_open(monkeypatch):
    from common import db, nas_infra
    state = {"open": False, "calls": 0}

    @contextlib.contextmanager
    def fake_conn():
        state["open"] = True
        try:
            yield object()
        finally:
            state["open"] = False

    def fake_prior_fn(c, t1):
        def prior(airport, how, days):
            assert state["open"], "prior() ran after the connection was returned"
            state["calls"] += 1
            return 0
        return prior

    def fake_replay_rows(rows, facility_of, prior_programs):
        prior_programs("QAA", 0, 28)
        return {"plans": 0, "advisories": 0, "timeline": [], "first": {}}

    monkeypatch.setattr(db, "conn", fake_conn)
    monkeypatch.setattr(nas_infra, "prior_programs_fn", fake_prior_fn)
    monkeypatch.setattr(nas_infra, "tracon_map", lambda c: {})
    monkeypatch.setattr(nas_archive, "_advisories", lambda c, t0, t1: [])
    monkeypatch.setattr(nas_archive, "replay_rows", fake_replay_rows)
    out = nas_archive.replay("2026-11-13")
    assert state["calls"] == 1 and out["day"] == "2026-11-13"
