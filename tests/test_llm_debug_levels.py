"""Recording levels, redaction, HTTP attempts, endings and pruning of AI request traces."""

from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import re
import subprocess
import sys
import threading

from pydantic import BaseModel, ValidationError
import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import OperationalError

from sbpeye import llm_debug, trace_content
from sbpeye.ai import AIClient, AIConfig
from sbpeye.api import debug as debug_api
from sbpeye.chat_runs import TurnStopped
from sbpeye.database import _relocate_trace_tables
from sbpeye.models import LLMTrace, LLMTraceEvent, Settings
from test_llm_debug import _debug_database

QUESTION = "What is the minimum capital requirement?"
ANSWER = "It is a confidential number."
KEY = "sk-test-0123456789abcdef"


class Provider:
    """A local provider: answers in order from `script`, each a status or "ok"."""

    def __init__(self):
        self.script, self.requests = [], []
        provider = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["content-length"])))
                provider.requests.append(body)
                step = provider.script.pop(0) if provider.script else "ok"
                if step != "ok":
                    payload = json.dumps({"error": {"message": f"Incorrect API key provided: {KEY}"}}).encode()
                    self.send_response(step)
                    self.send_header("x-request-id", "req-1")
                    self.send_header("retry-after-ms", "1")
                    self.send_header("x-ratelimit-remaining-requests", "0")
                    self.send_header("content-length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                self.send_response(200)
                self.send_header("content-type", "text/event-stream")
                self.end_headers()
                base = {"id": "x", "object": "chat.completion.chunk", "created": 1, "model": "m"}
                chunks = [{**base, "choices": [
                    {"index": 0, "delta": {"role": "assistant", "content": ANSWER}, "finish_reason": "stop"}]}]
                if (body.get("stream_options") or {}).get("include_usage"):
                    chunks.append({**base, "choices": [], "usage": {
                        "prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12}})
                for chunk in chunks:
                    self.wfile.write(b"data: " + json.dumps(chunk).encode() + b"\n\n")
                self.wfile.write(b"data: [DONE]\n\n")

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def client(self) -> AIClient:
        return AIClient(AIConfig(
            provider="openrouter", base_url=f"http://127.0.0.1:{self.server.server_port}/v1",
            api_key=KEY, model="m", chat_model="m",
        ))


@pytest.fixture
def provider():
    running = Provider()
    yield running
    running.server.shutdown()
    running.server.server_close()


def _ask(client: AIClient) -> None:
    list(client._create_traced_completion(
        stage="chat.iteration.1", model="m", stream=True, max_tokens=50,
        messages=[{"role": "user", "content": QUESTION}],
    ))


def _stored(factory) -> tuple[LLMTrace, list[tuple[str, dict]], str]:
    """The one trace, its events, and everything stored about it as one text."""
    with factory() as db:
        trace = db.query(LLMTrace).one()
        events = db.query(LLMTraceEvent).order_by(LLMTraceEvent.sequence).all()
        everything = " ".join(
            [str(getattr(trace, column.name)) for column in LLMTrace.__table__.columns]
            + [event.payload_json for event in events]
        )
        db.expunge_all()
        return trace, [(event.kind, json.loads(event.payload_json)) for event in events], everything


# --- levels ---


@pytest.mark.parametrize("allowed, saved, legacy, expected", [
    ("true", None, None, "calls"),
    # Every save of the AI settings wrote "false", so it was nobody's decision.
    ("true", None, "false", "calls"),
    ("true", None, "true", "full"),
    ("true", "off", "true", "off"),
    ("true", "full", None, "full"),
    ("calls", "full", None, "calls"),
    ("calls", "off", None, "off"),
    ("false", "full", None, "off"),
])
def test_the_level_recorded(tmp_path, monkeypatch, allowed, saved, legacy, expected):
    factory = _debug_database(tmp_path, monkeypatch)
    monkeypatch.setenv("LLM_DEBUG_ALLOWED", allowed)
    with factory() as db:
        db.query(Settings).delete()
        for key, value in (("llm_debug_level", saved), ("llm_debug_enabled", legacy)):
            if value:
                db.add(Settings(key=key, value=value))
        db.commit()
    assert llm_debug.trace_level() == expected


def test_calls_level_keeps_the_numbers_and_none_of_the_words(tmp_path, monkeypatch, provider):
    factory = _debug_database(tmp_path, monkeypatch, "calls")
    with llm_debug.trace_operation(
        "chat.turn", "web_chat", user_id="u1", user_message_id="q1",
        metadata={"query": QUESTION, "workspace_id": "w1"},
    ):
        llm_debug.emit_event("context", {"user_message": QUESTION})
        _ask(provider.client())
        llm_debug.emit_event("tool_result", {"name": "search_corpus", "result": ANSWER, "success": True})
        llm_debug.emit_event("something_new", {"text": ANSWER})
        llm_debug.emit_event("persisted_result", {"persisted": True, "message_id": "a1", "result": ANSWER})

    trace, events, everything = _stored(factory)
    assert QUESTION not in everything and ANSWER not in everything
    assert (trace.level, trace.total_tokens, trace.attempt_count, trace.http_request_count) == ("calls", 12, 1, 1)
    assert (trace.user_id, trace.user_message_id, trace.message_id) == ("u1", "q1", "a1")
    assert trace.commit_sha == llm_debug.COMMIT and trace.process_id == llm_debug.process_identity()
    assert json.loads(trace.metadata_json) == {"workspace_id": "w1"}
    by_kind = dict(events)
    assert "context" not in by_kind and "something_new" not in by_kind
    assert by_kind["provider_request"]["settings"] == {"max_tokens": 50, "stream": True}
    assert by_kind["provider_response"]["content_chars"] == len(ANSWER)
    assert by_kind["tool_result"]["result_chars"] == len(ANSWER)


def test_every_recorded_kind_has_a_rule():
    """A new kind is withheld at `calls` until someone decides what of it is safe."""
    source = Path(llm_debug.__file__).parent
    kinds = {
        kind for path in source.rglob("*.py")
        for kind in re.findall(r'emit_event\(\s*"(\w+)"', path.read_text(encoding="utf-8"))
    }
    assert len(kinds) > 15
    assert kinds <= trace_content.KNOWN_KINDS


def test_error_summary_leaves_out_what_the_error_was_raised_over():
    class Shape(BaseModel):
        amount: int

    with pytest.raises(ValidationError) as caught:
        Shape(amount=ANSWER)
    assert trace_content.error_summary(caught.value) == "ValidationError: amount: int_parsing"

    query = OperationalError("SELECT :q", {"q": QUESTION}, Exception("database is locked"))
    assert QUESTION in str(query)
    assert "database is locked" in trace_content.error_summary(query)
    assert QUESTION not in trace_content.error_summary(query)


# --- defects ---


@pytest.mark.parametrize("level", ["calls", "full"])
def test_a_key_the_provider_repeats_is_not_stored(tmp_path, monkeypatch, provider, level):
    factory = _debug_database(tmp_path, monkeypatch, level)
    provider.script = [401]
    with pytest.raises(Exception, match="Incorrect API key"):
        _ask(provider.client())
    trace, _events, everything = _stored(factory)
    assert trace.status == "failed" and "Incorrect API key" in trace.error_message
    assert KEY not in everything


def test_retries_inside_the_sdk_are_counted(tmp_path, monkeypatch, provider):
    factory = _debug_database(tmp_path, monkeypatch, "calls")
    provider.script = [503, 503, "ok"]
    _ask(provider.client())
    trace, events, _ = _stored(factory)
    assert len(provider.requests) == 3
    assert (trace.status, trace.attempt_count, trace.http_request_count) == ("succeeded", 1, 3)
    attempts = [payload for kind, payload in events if kind == "http_attempt"]
    assert [(item["number"], item["status"], item["request_id"]) for item in attempts] == [
        (1, 503, "req-1"), (2, 503, "req-1")]
    assert attempts[0]["limits"] == {"x-ratelimit-remaining-requests": "0"}


def test_a_refused_connection_is_an_attempt(tmp_path, monkeypatch, provider):
    factory = _debug_database(tmp_path, monkeypatch, "calls")
    client = provider.client()
    client._client = client._client.with_options(max_retries=0)
    provider.server.shutdown()
    provider.server.server_close()
    with pytest.raises(Exception):
        _ask(client)
    trace, events, _ = _stored(factory)
    (attempt,) = [payload for kind, payload in events if kind == "http_attempt"]
    assert "ConnectError" in attempt["error"] and trace.http_request_count == 1


def test_a_stopped_turn_is_cancelled_not_failed(tmp_path, monkeypatch):
    factory = _debug_database(tmp_path, monkeypatch)
    with pytest.raises(TurnStopped):
        with llm_debug.trace_operation("chat.turn", "web_chat"):
            raise TurnStopped
    trace, events, _ = _stored(factory)
    assert trace.status == "cancelled" and events[-1][0] == "operation_cancelled"


def test_a_restart_closes_only_what_a_dead_process_left(tmp_path, monkeypatch):
    factory = _debug_database(tmp_path, monkeypatch, "calls")
    if llm_debug._process_start(1) is None:
        pytest.skip("needs /proc")
    other = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE)
    try:
        alive = f"{other.pid}:{llm_debug._process_start(other.pid)}"
        now = datetime.utcnow()
        with factory() as db:
            for name, process in {
                "cli": alive, "unknown": None,
                # A container's server is process 1 before and after a restart.
                "reused-number": f"{other.pid}:1",
            }.items():
                db.add(LLMTrace(id=name, operation="o", origin="cli", status="running", metadata_json="{}",
                                started_at=now, updated_at=now, process_id=process, level="calls"))
            db.commit()
        assert llm_debug.fail_interrupted_traces() == 2
    finally:
        other.communicate(b"\n")
    with factory() as db:
        assert {row.id: row.status for row in db.query(LLMTrace)} == {
            "cli": "running", "unknown": "failed", "reused-number": "failed"}


def test_a_trace_given_up_on_still_gets_its_real_ending(tmp_path, monkeypatch):
    factory = _debug_database(tmp_path, monkeypatch)
    with llm_debug.trace_operation("circular.summary", "cli"):
        with factory() as db:  # As recorded by a process the server cannot see.
            db.query(LLMTrace).one().process_id = "999999:1"
            db.commit()
        assert llm_debug.fail_interrupted_traces() == 1
    trace, _events, _ = _stored(factory)
    assert (trace.status, trace.error_type, trace.error_message) == ("succeeded", None, None)


# --- keeping and pruning ---


def _aged(factory, days: int) -> None:
    with factory() as db:
        db.query(LLMTrace).update({LLMTrace.started_at: datetime.utcnow() - timedelta(days=days)})
        db.commit()


def test_pruning_drops_the_words_first_and_the_trace_later(tmp_path, monkeypatch, provider):
    factory = _debug_database(tmp_path, monkeypatch, "full")
    with pytest.raises(ValueError):
        with llm_debug.trace_operation("chat.turn", "web_chat", metadata={"query": QUESTION}):
            llm_debug.emit_event("context", {"user_message": QUESTION})
            _ask(provider.client())
            raise ValueError("the reason")
    assert QUESTION in _stored(factory)[2] and ANSWER in _stored(factory)[2]

    _aged(factory, 13)
    assert llm_debug.prune_traces() == {"deleted": 0, "reduced": 0}
    _aged(factory, 15)
    assert llm_debug.prune_traces() == {"deleted": 0, "reduced": 1}
    assert llm_debug.prune_traces() == {"deleted": 0, "reduced": 0}
    trace, events, everything = _stored(factory)
    assert QUESTION not in everything and ANSWER not in everything
    assert (trace.level, trace.total_tokens, trace.error_message) == ("calls", 12, "ValueError: the reason")
    assert "context" not in dict(events) and dict(events)["provider_response"]["content_chars"] == len(ANSWER)

    _aged(factory, 181)
    assert llm_debug.prune_traces() == {"deleted": 1, "reduced": 0}
    with factory() as db:
        assert db.query(LLMTraceEvent).count() == 0


def test_retention_can_be_changed_or_turned_off(tmp_path, monkeypatch):
    factory = _debug_database(tmp_path, monkeypatch, "full")
    with llm_debug.trace_operation("chat.turn", "web_chat"):
        pass
    _aged(factory, 1000)
    monkeypatch.setenv("LLM_DEBUG_PAYLOAD_DAYS", "0")
    monkeypatch.setenv("LLM_DEBUG_TRACE_DAYS", "0")
    assert llm_debug.prune_traces() == {"deleted": 0, "reduced": 0}
    monkeypatch.setenv("LLM_DEBUG_TRACE_DAYS", "999")
    assert llm_debug.prune_traces() == {"deleted": 1, "reduced": 0}


def test_saved_traces_stay_readable_with_recording_off(tmp_path, monkeypatch):
    factory = _debug_database(tmp_path, monkeypatch)
    with llm_debug.trace_operation("chat.turn", "web_chat", user_message_id="q1"):
        pass
    with factory() as db:
        db.query(Settings).one().value = "off"
        db.commit()
        status = debug_api.status(db, db)
        assert (status["level"], status["effective"], status["trace_count"]) == ("off", False, 1)
        debug_api.require_debug_allowed()
        assert debug_api.list_traces(
            status=None, operation=None, origin=None, provider=None, model=None,
            correlation="q1", page=1, per_page=50, db=db)["total"] == 1
        assert debug_api._iso(datetime(2027, 1, 2, 7)) == "2027-01-02T07:00:00Z"


def _older_table(engine) -> None:
    with engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE llm_traces (id VARCHAR PRIMARY KEY, operation VARCHAR, origin VARCHAR, "
            "status VARCHAR, metadata_json TEXT)"))
        conn.execute(text("INSERT INTO llm_traces VALUES ('old', 'chat.turn', 'web_chat', 'succeeded', '{}')"))


def test_an_older_debug_database_gains_the_new_columns(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'debug.db'}")
    _older_table(engine)
    for _ in range(2):
        llm_debug._ensure_trace_columns(engine)
    present = {column["name"] for column in inspect(engine).get_columns("llm_traces")}
    assert present == {column.name for column in LLMTrace.__table__.columns}


def test_traces_move_into_a_table_that_has_gained_columns(tmp_path):
    source = create_engine(f"sqlite:///{tmp_path / 'corpus.db'}")
    target = create_engine(f"sqlite:///{tmp_path / 'debug.db'}")
    _older_table(source)
    _older_table(target)
    with target.begin() as conn:
        conn.execute(text("DELETE FROM llm_traces"))
    llm_debug._ensure_trace_columns(target)
    assert _relocate_trace_tables(source, target, tmp_path / "debug.db") == 1


def test_chat_timing_separates_research_prose_from_answer(tmp_path, monkeypatch):
    factory = _debug_database(tmp_path, monkeypatch, "calls")
    client = AIClient(AIConfig())
    clock = [10.0]
    monkeypatch.setattr(llm_debug.time, "monotonic", lambda: clock[0])

    def stream(*args):
        yield {"phase": "thinking"}
        yield " "
        clock[0] += 1
        yield QUESTION
        client._turn_round = 1
        yield {"phase": "tools"}
        clock[0] += 2
        yield ANSWER

    monkeypatch.setattr(client, "_stream_chat_impl", stream)
    assert list(client.stream_chat([], None))[-1] == ANSWER
    _, events, everything = _stored(factory)
    assert dict(events)["chat_timing"] == {
        "first_text_ms": 1000, "first_answer_ms": 3000, "tool_rounds": 1,
    }
    assert ANSWER not in everything and QUESTION not in everything


def test_calls_retains_only_inventory_measurements_and_tool_round():
    for kind, expected in [
        ("inventory_timing", {"terms_ms": 12.5, "candidate_count": 5, "success": True}),
        ("inventory_output", {"assembly_ms": 1.2, "omitted_count": 3}),
        ("tool_result", {"round": 2}),
        ("tool_request", {"round": 2}),
    ]:
        assert trace_content.reduce_event(kind, {
            **expected, "query": QUESTION, "terms": [ANSWER],
        }) == expected
