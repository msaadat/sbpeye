"""When the daily circular sync runs. Pure time arithmetic; `main.py` owns the running."""

import logging
import os
import re
from datetime import datetime, time, timedelta, timezone

# SBP publishes on Pakistan time and the container's clock is UTC, so the hour is pinned
# here rather than read off the host. A fixed offset because Pakistan has no daylight
# saving, which also spares the slim image a dependency on tzdata.
PAKISTAN_TIME = timezone(timedelta(hours=5), "PKT")
CIRCULAR_SYNC_TIME_ENV = "SBPEYE_CIRCULAR_SYNC_TIME"
CIRCULAR_SYNC_DEFAULT_TIME = time(9, 0)


def circular_sync_time() -> time | None:
    """The configured daily time (`HH:MM`, Pakistan time), or None when set to `off`."""
    raw = (os.getenv(CIRCULAR_SYNC_TIME_ENV) or "").strip().lower()
    if not raw:
        return CIRCULAR_SYNC_DEFAULT_TIME
    if raw == "off":
        return None
    match = re.fullmatch(r"(\d{1,2}):(\d{2})", raw)
    if match:
        try:
            return time(int(match[1]), int(match[2]))
        except ValueError:
            pass
    logging.warning(
        "%s=%r is not HH:MM or 'off'; using the %s default.",
        CIRCULAR_SYNC_TIME_ENV, raw, CIRCULAR_SYNC_DEFAULT_TIME.strftime("%H:%M"),
    )
    return CIRCULAR_SYNC_DEFAULT_TIME


def next_circular_sync(at: time, now: datetime | None = None) -> datetime:
    """The first occurrence of `at`, Pakistan time, strictly after `now`."""
    local = (now or datetime.now(PAKISTAN_TIME)).astimezone(PAKISTAN_TIME)
    due = datetime.combine(local.date(), at, tzinfo=PAKISTAN_TIME)
    return due if due > local else due + timedelta(days=1)
