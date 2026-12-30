"""The daily circular sync: when it fires, and that it is the sidebar button's job."""

from contextlib import contextmanager
from datetime import datetime, time, timedelta, timezone
import json

import pytest

from sbpeye import main
from sbpeye.models import SyncStatus
from sbpeye.sync_schedule import PAKISTAN_TIME, circular_sync_time, next_circular_sync


def test_the_time_defaults_to_nine_and_is_configurable(monkeypatch):
    monkeypatch.delenv("SBPEYE_CIRCULAR_SYNC_TIME")
    assert circular_sync_time() == time(9, 0)
    for raw, expected in (("", time(9, 0)), ("18:30", time(18, 30)), ("OFF", None)):
        monkeypatch.setenv("SBPEYE_CIRCULAR_SYNC_TIME", raw)
        assert circular_sync_time() == expected
    # A typo falls back to the default rather than silently stopping the sync.
    for raw in ("9am", "25:00"):
        monkeypatch.setenv("SBPEYE_CIRCULAR_SYNC_TIME", raw)
        assert circular_sync_time() == time(9, 0)


@pytest.mark.parametrize("now, due", [
    # The container's clock is UTC: 09:00 in Karachi is 04:00 there.
    (datetime(2026, 1, 1, 3, 59, tzinfo=timezone.utc), datetime(2026, 1, 1, 4, 0, tzinfo=timezone.utc)),
    (datetime(2026, 1, 1, 4, 0, tzinfo=timezone.utc), datetime(2026, 1, 2, 4, 0, tzinfo=timezone.utc)),
    # 20:00 UTC is already tomorrow in Karachi.
    (datetime(2026, 1, 1, 20, 0, tzinfo=timezone.utc), datetime(2026, 1, 2, 4, 0, tzinfo=timezone.utc)),
])
def test_nine_oclock_is_pakistan_time(now, due):
    assert next_circular_sync(time(9, 0), now) == due


class _InlineThread:
    def __init__(self, target, args=(), **_):
        self.target, self.args = target, args

    def start(self):
        self.target(*self.args)


@pytest.fixture
def scrapes(db_factory, monkeypatch):
    """Run launched syncs inline against the test database, recording their options."""
    calls = []

    def scrape(db, run_id, **options):
        calls.append(options)
        return {"processed": 1, "skipped": 0, "errors": 0, "circular_ids": ["new"]}

    def no_llm(*args):
        raise AssertionError("A scheduled sync must not call the LLM")

    monkeypatch.setattr(main, "SessionLocal", db_factory)
    monkeypatch.setattr(main, "scrape_circulars", scrape)
    monkeypatch.setattr(main, "run_sync_generation", no_llm)
    monkeypatch.setattr(main.mirror_jobs, "preflight", lambda db: None)
    monkeypatch.setattr(main.threading, "Thread", _InlineThread)
    return calls


def test_a_scheduled_sync_is_the_button_press(db_factory, scrapes):
    with db_factory() as db:
        main.start_circular_sync({}, db)
    assert main._start_scheduled_circular_sync() is True

    pressed, scheduled = scrapes
    assert scheduled == pressed
    assert scheduled["skip_llm"] is True
    assert scheduled["include_attachments"] is True
    with db_factory() as db:
        rows = db.query(SyncStatus).order_by(SyncStatus.id).all()
        assert [row.status for row in rows] == ["success", "success"]
        assert [json.loads(row.parameters).get("trigger") for row in rows] == [None, "schedule"]
    assert not main._CIRCULAR_SYNC_LOCK.locked()


def test_a_busy_corpus_defers_the_sync(db_factory, scrapes, monkeypatch):
    assert main._CIRCULAR_SYNC_LOCK.acquire(blocking=False)
    try:
        assert main._start_scheduled_circular_sync() is False
    finally:
        main._CIRCULAR_SYNC_LOCK.release()

    @contextmanager
    def paused():
        yield False

    monkeypatch.setattr(main.maintenance, "background", paused)
    assert main._start_scheduled_circular_sync() is False
    assert scrapes == []
    with db_factory() as db:
        assert db.query(SyncStatus).count() == 0


class _Clock:
    """Stands in for the stop event: each wait advances the time instead of sleeping."""

    def __init__(self, now, until):
        self.now, self.until = now, until

    def wait(self, seconds):
        self.now += timedelta(seconds=seconds)
        return self.now >= self.until


def _run_loop(monkeypatch, start, *, days, attempt):
    clock = _Clock(start, start + timedelta(days=days))

    class FakeDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.now.astimezone(tz)

    monkeypatch.setattr(main, "_circular_schedule_stop", clock)
    monkeypatch.setattr(main, "datetime", FakeDatetime)
    monkeypatch.setattr("sbpeye.sync_schedule.datetime", FakeDatetime)
    monkeypatch.setattr(main, "_start_scheduled_circular_sync", lambda: attempt(clock.now))
    main._circular_schedule_loop()


def test_the_loop_fires_once_a_day_and_survives_a_failure(monkeypatch):
    monkeypatch.setenv("SBPEYE_CIRCULAR_SYNC_TIME", "09:00")
    fired = []

    def attempt(now):
        fired.append(now)
        if len(fired) == 1:
            raise RuntimeError("database is locked")
        return True

    # Booted after nine, so the first run is the next morning's.
    _run_loop(monkeypatch, datetime(2026, 1, 1, 15, 0, tzinfo=PAKISTAN_TIME), days=3, attempt=attempt)
    assert [(at.day, at.hour, at.minute) for at in fired] == [(2, 9, 0), (3, 9, 0), (4, 9, 0)]


def test_the_loop_retries_while_busy_then_waits_for_tomorrow(monkeypatch):
    monkeypatch.setenv("SBPEYE_CIRCULAR_SYNC_TIME", "09:00")
    tried = []

    def attempt(now):
        tried.append(now)
        return len(tried) == 3

    _run_loop(monkeypatch, datetime(2026, 1, 1, 8, 0, tzinfo=PAKISTAN_TIME), days=1, attempt=attempt)
    assert [(at.hour, at.minute) for at in tried] == [(9, 0), (9, 10), (9, 20)]


def test_off_disables_the_loop(monkeypatch):
    monkeypatch.setenv("SBPEYE_CIRCULAR_SYNC_TIME", "off")

    def attempt(now):
        raise AssertionError("disabled schedule must not sync")

    _run_loop(monkeypatch, datetime(2026, 1, 1, 8, 0, tzinfo=PAKISTAN_TIME), days=2, attempt=attempt)
