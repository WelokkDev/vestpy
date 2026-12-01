"""Time: Eastern recording windows, milliseconds, timestamped logging."""

from __future__ import annotations

import time
from datetime import datetime, timedelta
from datetime import time as dtime
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")


def window(now: datetime, start: dtime, end: dtime) -> tuple[datetime, datetime] | None:
    """The daily start-end window (ET) `now` is in, or today's if it is still ahead.

    None once today's is over. An end at or before the start means the next day.
    """
    now = now.astimezone(ET)
    for day in (now.date() - timedelta(days=1), now.date()):
        closing_day = day if end > start else day + timedelta(days=1)
        closes = datetime.combine(closing_day, end, ET)
        if now < closes:
            return datetime.combine(day, start, ET), closes
    return None


def now_ms() -> int:
    return int(time.time() * 1000)


def log(text: str) -> None:
    print(f"{datetime.now(ET):%H:%M:%S} {text}", flush=True)


def sleep_until(target: datetime) -> None:
    while (left := (target - datetime.now(ET)).total_seconds()) > 0:
        time.sleep(min(30.0, left))
