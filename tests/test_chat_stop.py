"""An answer runs to its end whoever is listening. Stop ends it, and keeps what was written."""

import threading
import time

import anyio
import pytest
from conftest import TEST_TESTER_ID, FakeAIClient, sign_in

from sbpeye.api import chat
from sbpeye.chat_runs import ChatRun, ChatRuns, TurnStopped, chat_runs
from sbpeye.models import ChatMessage, ChatSession

LONG = "A bank shall hold capital against this exposure. " * 5


def _until(condition, seconds=5):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.01)
    return False


class PausedClient(FakeAIClient):
    """Writes one passage, then waits for the test before it writes the rest."""

    def __init__(self, before=LONG, silent=False):
        super().__init__()
        self.before, self.silent = before, silent
        self.writing, self.go_on = threading.Event(), threading.Event()
        self.stop_requested = None

    def stream_chat(self, messages, db, **kwargs):
        yield {"phase": "tools", "tools": ["Searching"], "step_offset": 0}
        yield self.before
        self.writing.set()
        while not self.go_on.wait(0.01):
            if self.silent and self.stop_requested.is_set():
                raise TurnStopped
        yield "The end."


@pytest.fixture
def paused(client, monkeypatch):
    http, db_factory = client
    model = PausedClient()
    monkeypatch.setattr(chat, "get_ai_client_for_user", lambda user: model)
    yield http, db_factory, model
    model.go_on.set()
    chat_runs.stop_all()


def _ask(http, db_factory, message="hello", **body):
    """Ask from a page of its own. Returns the thread reading the answer, and the session."""
    got = []
    page = threading.Thread(target=lambda: got.append(
        http.post("/api/chat/stream", json={"message": message, **body}).text))
    page.start()
    return page, got


def _session_id(db_factory):
    with db_factory() as db:
        return db.query(ChatSession).one().id


def _answers(db_factory):
    with db_factory() as db:
        return [row.content for row in db.query(ChatMessage).filter_by(role="assistant")]


# ------------------------------------------------------------------ the run itself


def _events(*items, closed=None):
    def turn(run):
        try:
            yield from items
        finally:
            if closed is not None:
                closed.append(True)
    return turn


async def _read(run, stop_after=None):
    seen = []
    async for chunk in run.follow():
        seen.append(chunk)
        if len(seen) == stop_after:
            break
    return "".join(seen)


def test_a_reader_who_leaves_does_not_end_the_turn():
    runs, go_on, closed = ChatRuns(), threading.Event(), []

    def turn(run):
        try:
            yield "token", {"content": "one "}
            assert go_on.wait(5)
            yield "token", {"content": "two"}
        finally:
            closed.append(True)

    run = ChatRun("s")
    assert runs.start(run, turn)
    assert "one" in anyio.run(_read, run, 1)
    assert runs.get("s") is run and not closed
    go_on.set()
    assert run.done.wait(5) and closed == [True]
    assert runs.get("s") is None


def test_a_late_follower_gets_the_answer_so_far_without_the_narration():
    runs, run = ChatRuns(), ChatRun("s")
    runs.start(run, _events(
        ("meta", {"session_id": "s"}),
        ("token", {"content": "Let me search."}),
        ("status", {"phase": "tools", "tools": ["Searching"], "note": "Let me search."}),
        ("token", {"content": "The limit "}),
        ("token", {"content": "is 5%."}),
        ("done", {"session_id": "s"}),
    ))
    assert run.done.wait(5)
    seen = anyio.run(_read, run)
    assert [line for line in seen.splitlines() if line.startswith("event")] == [
        "event: meta", "event: status", "event: token", "event: done"]
    assert '{"content": "The limit is 5%."}' in seen


def test_only_one_answer_at_a_time_in_a_conversation():
    runs, go_on = ChatRuns(), threading.Event()

    def turn(run):
        yield "token", {"content": "x"}
        go_on.wait(5)

    first = ChatRun("s")
    assert runs.start(first, turn)
    assert not runs.start(ChatRun("s"), turn)
    assert runs.start(ChatRun("another"), _events())
    # Stopped but still on its way out: the next question may go ahead, and the first
    # may no longer save anything beneath it.
    assert runs.stop("s", wait=0) is False
    assert runs.get("s") is None
    second = ChatRun("s")
    assert runs.start(second, turn)
    assert first.discard.is_set() and not second.discard.is_set()
    go_on.set()
    assert first.done.wait(5) and second.done.wait(5)


# ------------------------------------------------------------------ through the routes


def test_a_page_that_comes_back_follows_the_same_answer(paused):
    http, db_factory, model = paused
    page, got = _ask(http, db_factory)
    assert model.writing.wait(5)
    session_id = _session_id(db_factory)

    assert [row["running"] for row in http.get("/api/chat/sessions").json()
            if row["id"] == session_id] == [True]
    assert http.get(f"/api/chat/sessions/{session_id}").json()["running"] is True

    again = []
    follower = threading.Thread(target=lambda: again.append(
        http.get(f"/api/chat/sessions/{session_id}/stream").text))
    follower.start()
    time.sleep(0.1)
    model.go_on.set()
    for thread in (page, follower):
        thread.join(5)
    assert LONG.strip() in again[0] and "The end." in again[0]
    assert "event: done" in got[0] and "event: done" in again[0]
    assert _answers(db_factory) == [LONG + "The end."]
    assert http.get(f"/api/chat/sessions/{session_id}").json()["running"] is False
    assert http.get(f"/api/chat/sessions/{session_id}/stream").status_code == 204


@pytest.mark.parametrize("silent", [False, True])
def test_stop_saves_what_was_written(paused, silent):
    http, db_factory, model = paused
    model.silent = silent
    page, _ = _ask(http, db_factory)
    assert model.writing.wait(5)
    session_id = _session_id(db_factory)
    if not silent:  # The turn sees Stop at its next word.
        threading.Timer(0.1, model.go_on.set).start()
    assert http.post(f"/api/chat/sessions/{session_id}/stop").json() == {"saved": True}
    page.join(5)
    saved = _answers(db_factory)
    assert len(saved) == 1 and saved[0].startswith(LONG.strip()[:40])
    assert http.post(f"/api/chat/sessions/{session_id}/stop").json() == {"saved": True}


def test_stop_does_not_save_a_line_of_narration(paused):
    http, db_factory, model = paused
    model.before, model.silent = "Let me look.", True
    page, _ = _ask(http, db_factory)
    assert model.writing.wait(5)
    http.post(f"/api/chat/sessions/{_session_id(db_factory)}/stop")
    page.join(5)
    assert _answers(db_factory) == []


def test_a_second_question_waits_for_the_first_answer(paused):
    http, db_factory, model = paused
    page, _ = _ask(http, db_factory)
    assert model.writing.wait(5)
    session_id = _session_id(db_factory)
    refused = http.post("/api/chat/stream", json={"message": "another", "session_id": session_id})
    assert refused.status_code == 409 and "still being written" in refused.json()["error"]
    with db_factory() as db:
        assert db.query(ChatMessage).filter_by(role="user").count() == 1
    model.go_on.set()
    page.join(5)


def test_deleting_the_conversation_ends_its_answer_and_saves_nothing(paused):
    http, db_factory, model = paused
    model.silent = True
    page, _ = _ask(http, db_factory)
    assert model.writing.wait(5)
    session_id = _session_id(db_factory)
    assert http.delete(f"/api/chat/sessions/{session_id}").status_code == 200
    page.join(5)
    assert _until(lambda: chat_runs.get(session_id) is None)
    with db_factory() as db:
        assert db.query(ChatMessage).count() == 0


def test_another_account_can_neither_follow_nor_stop_it(paused):
    http, db_factory, model = paused
    page, _ = _ask(http, db_factory)
    assert model.writing.wait(5)
    session_id = _session_id(db_factory)
    sign_in(http, db_factory, user_id=TEST_TESTER_ID, email="tester@example.test")
    assert http.get(f"/api/chat/sessions/{session_id}/stream").status_code == 404
    assert http.post(f"/api/chat/sessions/{session_id}/stop").status_code == 404
    assert chat_runs.get(session_id) is not None
    model.go_on.set()
    page.join(5)
