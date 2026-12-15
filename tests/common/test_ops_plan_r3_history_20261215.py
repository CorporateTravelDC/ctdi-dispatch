"""Spec v4 R3 (volume program off pattern), fixed from the 12-13/12-14 backtest (operator 2026-12-15).

- The history comes from the advisory archive (nas_advisories: each program advisory at the time it was issued),
  not from nas_programs (one row per program at its LAST fetch time, which is not a start).
- No pattern (None, so R3 never fires) until the archive spans the whole 28-day window.
- A cancellation advisory is not a program. Only advisories that name the airport (with or without K) count.
- R3 judges airports only: "NATIONWIDE", "ALL" and other non-airport places never fire.
Synthetic places only: QA7/QA8 placeholder airports, QZZ a placeholder centre."""
from __future__ import annotations

import datetime as dt

from common import db
from common import nas_infra
from common import ops_plan as op

NOW = dt.datetime(2026, 12, 15, 15, 30, tzinfo=dt.timezone.utc).timestamp()     # a Tuesday
DAY = 86400


def _reset():
    db.init_db_all() if hasattr(db, "init_db_all") else db.init_db()
    with db.conn() as c:
        nas_infra._ensure(c)
        c.execute("DELETE FROM nas_advisories")


def _adv(n: int, title: str, facilities: str, at: float):
    assert nas_infra.store_advisory(f"{n:03d}", facilities, title, "body", at)


def _prior():
    with db.conn() as c:
        return nas_infra.prior_programs_fn(c, NOW)


def test_no_pattern_until_the_archive_spans_28_days():
    _reset()
    _adv(1, "ATCSCC ADVZY 001 QA7/QZZ CDM GROUND DELAY PROGRAM", "QA7/QZZ", NOW - 10 * DAY)
    how = dt.datetime.fromtimestamp(NOW, dt.timezone.utc)
    assert _prior()("QA7", how.weekday() * 24 + how.hour, op.PATTERN_DAYS) is None


def test_counts_program_starts_at_this_hour_of_week_only():
    _reset()
    _adv(1, "ATCSCC ADVZY 001 QA8 CDM GROUND STOP", "QA8", NOW - 30 * DAY)          # opens the 28-day span
    for wk, n in ((1, 2), (2, 3)):                                                   # same hour, 1 and 2 weeks ago
        _adv(n, "ATCSCC ADVZY QA7/QZZ CDM GROUND DELAY PROGRAM", "QA7/QZZ", NOW - wk * 7 * DAY)
    _adv(4, "ATCSCC ADVZY QA7/QZZ CDM GROUND DELAY PROGRAM", "QA7/QZZ", NOW - 7 * DAY - 5 * 3600)   # other hour
    _adv(5, "ATCSCC ADVZY QA7/QZZ CDM GROUND DELAY PROGRAM CNX", "QA7/QZZ", NOW - 3 * 7 * DAY)      # a cancellation
    _adv(6, "ATCSCC ADVZY KQA7 CDM GROUND STOP", "", NOW - 3 * 7 * DAY + 1800)                     # K prefix, in title
    _adv(7, "ATCSCC ADVZY QZZ REROUTES", "QA7", NOW - 7 * DAY + 60)                                 # not a program
    how = dt.datetime.fromtimestamp(NOW, dt.timezone.utc)
    prior = _prior()
    assert prior("QA7", how.weekday() * 24 + how.hour, op.PATTERN_DAYS) == 3
    assert prior("QA9", how.weekday() * 24 + how.hour, op.PATTERN_DAYS) == 0


def test_r3_never_judges_a_non_airport_place():
    active = "UNTIL 0359\t-NATIONWIDE GROUND STOP\nUNTIL 0359\t-ALL GROUND DELAY PROGRAM\nUNTIL 0359\t-QA7 GROUND DELAY PROGRAM"
    text = f"""EVENT TIME: 13/1500 - AND LATER
____

____

STAFFING TRIGGER(S):
NONE

TERMINAL CONSTRAINTS:
QA7 - VOLUME

TERMINAL ACTIVE:
{active}

TERMINAL PLANNED:
NONE

EN ROUTE CONSTRAINTS:
"""
    p = op.parse(text)
    hits = op.volume_off_pattern(p, prior_programs=lambda a, h, d: 0, at=NOW)
    assert [h.key for h in hits] == ["volume|QA7"]
