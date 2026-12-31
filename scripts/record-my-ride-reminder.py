#!/usr/bin/env python3
"""Record My Ride reminder (operator 2026-12-31): a push at 09:00 and 21:00 ET to pull the app's recording list.

Why: to see, for the record, whether the list changes between pulls, and whether the app uses send-and-delete logic
(a recording that leaves the phone and is then gone from the list without the driver deleting it). App shape
(config/app-shape/) already alerts on a video-like upload; this reminder is the manual half: the driver pulls the
list and notes what changed.

Run by corporatetraveldc-record-my-ride-reminder.timer (user unit). Switch: RECORD_MY_RIDE_REMINDER_ENABLED in
dispatch.env (0 in the tracked code; the deployment turns it on). ntfy only, priority 4, no email.
"""
from __future__ import annotations

import datetime as dt
import importlib.util
import os
import sys
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
TITLE = "Record My Ride: pull the list"


def message(now: dt.datetime) -> str:
    et = now.astimezone(ZoneInfo("America/New_York"))
    return (f"{now:%H:%MZ} ({et:%H:%M} ET). Open Record My Ride and pull the recording list. Note:\n"
            "1. how many recordings there are, and the newest date and time;\n"
            "2. any recording that was there at the last pull and is gone now, that you did not delete;\n"
            "3. any new setting, prompt or wording.\n"
            "A recording that is gone without your delete is send-and-delete. Keep a screenshot of each pull.")


def _watch():
    spec = importlib.util.spec_from_file_location("dns_anomaly_watch", os.path.join(HERE, "dns-anomaly-watch.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def main(now: dt.datetime | None = None, watch=None) -> int:
    watch = watch or _watch()
    cfg = watch._cfg()
    if str(cfg.get("RECORD_MY_RIDE_REMINDER_ENABLED", "0")).strip().lower() not in ("1", "true", "yes", "on"):
        print("record-my-ride-reminder: disabled (RECORD_MY_RIDE_REMINDER_ENABLED is not 1)")
        return 0
    now = now or dt.datetime.now(dt.timezone.utc)
    watch.ntfy_alert(cfg, message(now), TITLE, priority=4, email=False)
    print(f"record-my-ride-reminder: sent at {now:%Y-%m-%d %H:%MZ}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
