"""Chat answers being written, each on a thread of its own rather than on a connection.

An answer used to be produced by the response that streamed it, so a reload, a closed tab or
a phone that slept ended it, usually with nothing saved. Here the turn runs to its end
whoever is listening. A page follows it, leaves, and can follow it again from the start; only
Stop, or deleting the conversation, ends it early.

Held in memory, which is enough because a deployment runs one web process
(`maintenance.web_process_lease`). A restart ends the answers in progress.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from collections.abc import AsyncIterator, Callable, Iterator

from .maintenance import maintenance

Event = tuple[str, dict]

# How long Stop waits for what was written to be saved. A turn inside a tool call, or waiting
# for a provider's first word, takes longer; it then ends by itself, and saves late.
STOP_WAIT_SECONDS = 3.0
# A comment line this often keeps a proxy from closing a stream while a model thinks.
KEEP_ALIVE_SECONDS = 15.0


class TurnStopped(Exception):
    """Raised inside a turn that has been stopped, where it would otherwise wait on."""

    trace_status = "cancelled"  # The reader's choice, not a failure (`llm_debug`).


def sse(event: str, payload: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(payload)}\n\n"


class ChatRun:
    """One answer in progress."""

    def __init__(self, session_id: str) -> None:
        self.session_id = session_id
        self.started = time.time()
        # Set by Stop. The turn sees it between events, and the client while a model is silent.
        self.stop = threading.Event()
        # Set when nothing may be saved: the conversation was deleted or has moved on.
        self.discard = threading.Event()
        # The answer is saved and its last event sent. What is left is closing down.
        self.ended = False
        self.done = threading.Event()
        self._lock = threading.Lock()
        self._history: list[Event] = []
        self._followers: list[tuple[asyncio.AbstractEventLoop, asyncio.Queue]] = []

    def publish(self, event: str, payload: dict) -> None:
        with self._lock:
            # First, so a page told the answer is done can ask its next question at once.
            self.ended = self.ended or event in ("done", "error")
            self._remember(event, payload)
            self._send((event, payload))

    def _remember(self, event: str, payload: dict) -> None:
        """Keep what a late follower needs: every step, and the text since the last one."""
        last = self._history[-1] if self._history else None
        if event == "token" and last and last[0] == "token":
            self._history[-1] = ("token", {"content": last[1]["content"] + payload["content"]})
            return
        if event == "status" and payload.get("phase") == "tools":
            # The text so far was narration, and it travels with the step as its note.
            self._history = [item for item in self._history if item[0] != "token"]
        self._history.append((event, payload))

    def _send(self, item: Event | None) -> None:
        for loop, queue in self._followers:
            try:
                loop.call_soon_threadsafe(queue.put_nowait, item)
            except RuntimeError:  # Its event loop has closed; the follower is gone.
                pass

    def finish(self) -> None:
        with self._lock:
            self.done.set()
            self._send(None)

    async def follow(self) -> AsyncIterator[str]:
        """Everything so far, then the rest as it comes. Leaving does not end the turn."""
        queue: asyncio.Queue = asyncio.Queue()
        follower = (asyncio.get_running_loop(), queue)
        with self._lock:
            earlier = list(self._history)
            finished = self.done.is_set()
            if not finished:
                self._followers.append(follower)
        try:
            for event, payload in earlier:
                yield sse(event, payload)
            while not finished:
                try:
                    item = await asyncio.wait_for(queue.get(), KEEP_ALIVE_SECONDS)
                except TimeoutError:
                    yield ": waiting\n\n"
                    continue
                if item is None:
                    return
                yield sse(*item)
        finally:
            with self._lock:
                if follower in self._followers:
                    self._followers.remove(follower)


class ChatRuns:
    """The answers in progress, at most one for each conversation."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._runs: dict[str, ChatRun] = {}

    def get(self, session_id: str | None) -> ChatRun | None:
        """The answer being written in a conversation. One told to stop is no longer that."""
        with self._lock:
            run = self._runs.get(session_id or "")
        return run if run and not (run.stop.is_set() or run.ended or run.done.is_set()) else None

    def active(self) -> bool:
        with self._lock:
            return bool(self._runs)

    def start(self, run: ChatRun, events: Callable[[ChatRun], Iterator[Event]]) -> bool:
        """Run a turn to its end on its own thread. False while another is being written."""
        with self._lock:
            current = self._runs.get(run.session_id)
            if current and not (current.ended or current.done.is_set()):
                if not current.stop.is_set():
                    return False
                # Stopped but not finished: saved now, its text would follow the new question.
                current.discard.set()
            self._runs[run.session_id] = run
        turn = events(run)

        def work() -> None:
            try:
                for event, payload in turn:
                    run.publish(event, payload)
                    if run.stop.is_set():
                        break
            except Exception:
                logging.exception("A chat turn failed outside its own error handling")
            finally:
                try:
                    turn.close()  # Where a stopped turn saves what it wrote.
                except Exception:
                    logging.exception("A stopped chat turn could not be closed")
                with self._lock:
                    if self._runs.get(run.session_id) is run:
                        del self._runs[run.session_id]
                run.finish()

        if not maintenance.start_thread(work):
            with self._lock:
                if self._runs.get(run.session_id) is run:
                    del self._runs[run.session_id]
            return False
        return True

    def stop(self, session_id: str, *, discard: bool = False, wait: float = STOP_WAIT_SECONDS) -> bool:
        """End a conversation's answer. True once what it had written has been saved."""
        with self._lock:
            run = self._runs.get(session_id)
        if run is None:
            return True
        if discard:
            run.discard.set()
        run.stop.set()
        return run.done.wait(wait)

    def stop_all(self, wait: float = STOP_WAIT_SECONDS) -> None:
        """Save what every answer has so far, as the server shuts down."""
        with self._lock:
            runs = list(self._runs.values())
        for run in runs:
            run.stop.set()
        deadline = time.monotonic() + wait
        for run in runs:
            run.done.wait(max(0.0, deadline - time.monotonic()))


chat_runs = ChatRuns()
