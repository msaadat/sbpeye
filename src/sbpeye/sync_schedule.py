"""When the daily circular sync runs, and what it does. `main.py` owns the running.

The time saved from the admin console wins over the environment variable, which wins over
the default: the same order the AI configuration resolves in.
"""

import logging
import os
import re
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone

# SBP publishes on Pakistan time and the container's clock is UTC, so the hour is pinned
# here rather than read off the host. A fixed offset because Pakistan has no daylight
# saving, which also spares the slim image a dependency on tzdata.
PAKISTAN_TIME = timezone(timedelta(hours=5), "PKT")
CIRCULAR_SYNC_TIME_ENV = "SBPEYE_CIRCULAR_SYNC_TIME"
CIRCULAR_SYNC_DEFAULT_TIME = time(9, 0)
TIME_SETTING = "circular_sync_time"
AI_SETTING = "circular_sync_ai"


@dataclass(frozen=True)
class Schedule:
    at: time | None
    run_ai: bool


def parse_time(raw: str) -> time | None:
    """`HH:MM` as a time, or None for `off`. Anything else is a ValueError."""
    value = raw.strip().lower()
    if value == "off":
        return None
    match = re.fullmatch(r"(\d{1,2}):(\d{2})", value)
    if not match:
        raise ValueError("The time must be HH:MM, or 'off'.")
    try:
        return time(int(match[1]), int(match[2]))
    except ValueError:
        raise ValueError("The time must be HH:MM, or 'off'.") from None


def format_time(at: time | None) -> str:
    return at.strftime("%H:%M") if at else "off"


def load_schedule(app_db) -> Schedule:
    """The schedule in force, from saved settings and then the environment."""
    from .models import Settings

    saved = dict(app_db.query(Settings.key, Settings.value).filter(
        Settings.key.in_((TIME_SETTING, AI_SETTING))))
    at = circular_sync_time()
    if saved.get(TIME_SETTING):
        try:
            at = parse_time(saved[TIME_SETTING])
        except ValueError:
            logging.warning("Ignoring the saved sync time %r.", saved[TIME_SETTING])
    return Schedule(at=at, run_ai=saved.get(AI_SETTING) == "1")


def save_schedule(app_db, schedule: Schedule) -> None:
    from .models import upsert_settings

    upsert_settings(app_db, {TIME_SETTING: format_time(schedule.at),
                             AI_SETTING: "1" if schedule.run_ai else "0"})


def circular_sync_time() -> time | None:
    """The environment's daily time (`HH:MM`, Pakistan time), or None when set to `off`."""
    raw = (os.getenv(CIRCULAR_SYNC_TIME_ENV) or "").strip().lower()
    if not raw:
        return CIRCULAR_SYNC_DEFAULT_TIME
    try:
        return parse_time(raw)
    except ValueError:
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
