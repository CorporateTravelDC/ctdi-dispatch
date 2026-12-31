"""scripts/record-my-ride-reminder.py (operator 2026-12-31): a push at 09:00 and 21:00 ET, off unless switched on."""
from __future__ import annotations

import datetime as dt
import importlib.util
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]


def load_mod():
    spec = importlib.util.spec_from_file_location("rmr_reminder", REPO / "scripts/record-my-ride-reminder.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


class Watch:
    def __init__(self, cfg):
        self.cfg, self.sent = cfg, []

    def _cfg(self):
        return self.cfg

    def ntfy_alert(self, cfg, message, title, priority=4, email=False):
        self.sent.append((message, title, priority, email))


def test_off_by_default_sends_nothing():
    m = load_mod()
    w = Watch({})
    assert m.main(dt.datetime(2027, 1, 1, 14, 0, tzinfo=dt.timezone.utc), watch=w) == 0 and w.sent == []


def test_on_sends_one_push_at_p4_without_email_with_utc_and_et():
    m = load_mod()
    w = Watch({"RECORD_MY_RIDE_REMINDER_ENABLED": "1"})
    m.main(dt.datetime(2027, 1, 1, 14, 0, tzinfo=dt.timezone.utc), watch=w)
    (msg, title, prio, email), = w.sent
    assert prio == 4 and email is False and title.startswith("Record My Ride")
    assert "14:00Z (09:00 ET)" in msg and "send-and-delete" in msg


def test_the_timer_fires_at_nine_and_twenty_one_new_york_time():
    t = (REPO / ".config/systemd/user/corporatetraveldc-record-my-ride-reminder.timer").read_text()
    assert "OnCalendar=*-*-* 09:00:00 America/New_York" in t and "OnCalendar=*-*-* 21:00:00 America/New_York" in t
