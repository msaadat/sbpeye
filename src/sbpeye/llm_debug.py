"""Fail-open, persistent diagnostics for text-generation operations.

The module intentionally has no dependency on :mod:`sbpeye.ai`: the AI provider
gateway imports it, while each recorder write uses its own short database session.

There are three recording levels. `calls`, the default, keeps what each operation did and
none of what was said (`trace_content.reduce_event`), so it can stay on. `full` keeps whole
prompts and answers. `off` records nothing. A trace keeps the level it started with.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar, Token, copy_context
from dataclasses import asdict, dataclass, is_dataclass, replace
from datetime import date, datetime, timedelta
import json
import logging
import os
from pathlib import Path
import threading
import time
import traceback
from types import SimpleNamespace
from typing import Any, Callable, Iterable, Iterator, Mapping, TypeVar
import uuid

from sqlalchemy import func, inspect, or_, text
from sqlalchemy.exc import IntegrityError, OperationalError

# `AppSessionLocal` is the runtime-state database and is used for exactly one thing
# here: reading the recording level, which lives with the rest of the
# settings. Every trace write goes to `DebugSessionLocal` — a different file entirely,
# and neither of them is the corpus.
from .database import AppSessionLocal, DebugBase, DebugSessionLocal, debug_engine
from .models import LLMTrace, LLMTraceEvent, Settings
from .trace_content import (
    REDACTED,
    SECRET_KEYS,
    error_location,
    error_summary,
    key_name,
    redact,
    reduce_event,
    reduce_metadata,
    safe_url,
    sanitize_diagnostic_text,
)
from .version import COMMIT

logger = logging.getLogger(__name__)

# The recorder creates its own tables. This module is the first place where both the
# debug engine and the trace models are in scope, and every path that writes a trace
# imports it, so there is no ordering left to get wrong.
DebugBase.metadata.create_all(bind=debug_engine)


def _ensure_trace_columns(engine) -> None:
    """Add the columns a debug database made by an earlier version is missing."""
    table = LLMTrace.__table__
    present = {column["name"] for column in inspect(engine).get_columns(table.name)}
    for column in table.columns:
        if column.name in present:
            continue
        try:
            with engine.begin() as conn:
                conn.execute(text(
                    f"ALTER TABLE {table.name} ADD COLUMN {column.name} {column.type.compile(engine.dialect)}"
                ))
        except OperationalError as exc:
            # The server and a CLI command can start together.
            if "duplicate column" not in str(exc).lower():
                raise


_ensure_trace_columns(debug_engine)

OFF, CALLS, FULL = "off", "calls", "full"
LEVELS = (OFF, CALLS, FULL)
LEVEL_SETTING = "llm_debug_level"
# The switch this replaced. On meant whole prompts and answers. Off was written by every save
# of the AI settings, so it says nothing about recording without them.
_LEGACY_SETTING = "llm_debug_enabled"

PAYLOAD_DAYS = 14
TRACE_DAYS = 180

_FALSE_VALUES = {"0", "false", "no", "off"}
_TRUE_VALUES = {"1", "true", "yes", "on"}
_INTERRUPTED = "InterruptedByRestart"
# Where a process cannot be looked up, a trace this quiet is taken to be abandoned.
_ABANDONED_AFTER = timedelta(hours=1)
_locks_guard = threading.Lock()
_trace_locks: dict[str, threading.RLock] = {}


@dataclass(frozen=True)
class TraceHandle:
    trace_id: str
    enabled: bool
    origin: str
    operation: str
    stage: str | None = None
    started_monotonic: float = 0.0
    level: str = FULL


_current_trace: ContextVar[TraceHandle | None] = ContextVar(
    "sbpeye_llm_trace", default=None
)

_T = TypeVar("_T")
_EXHAUSTED = object()


def _reset_trace(token: Token | None) -> None:
    """Restore the previous handle, tolerating a token from a dead context.

    Diagnostics must never be the reason a request fails. A generator that was
    not wrapped in :func:`bind_context` can be resumed under a context the token
    does not belong to; clearing the variable is the correct approximation there,
    since the context being unwound is about to be discarded anyway.
    """
    if token is None:
        return
    try:
        _current_trace.reset(token)
    except ValueError:
        _current_trace.set(None)


def bind_context(iterable: Iterable[_T]) -> Iterator[_T]:
    """Step an iterator inside one captured context for its whole lifetime.

    A generator owns no context of its own (PEP 567): it runs in whichever
    context resumes it. Under a ``StreamingResponse`` each ``next()`` is
    dispatched to an anyio worker thread holding its own copy of the request
    context, so a ``ContextVar`` set while producing one chunk is invisible while
    producing the next. For tracing — whose whole notion of "the current trace"
    lives in a ContextVar — that meant the handle opened on the first chunk was
    gone by the second: nested ``trace_operation`` calls saw no parent and opened
    orphan traces with no chat session on them, later ``emit_event`` calls found
    nothing active and dropped the payloads, and the closing ``reset`` raised
    ``ValueError`` out of the route. Pinning every resumption to the same context
    object makes the trace opened in the first chunk still current in the last.

    Wrap the outermost generator of a streaming response; everything it drives
    inherits the pinned context.
    """
    iterator = iter(iterable)
    context = copy_context()

    def step() -> Any:
        # StopIteration must not cross ``Context.run`` and escape this generator:
        # PEP 479 would turn it into a RuntimeError instead of a clean stop.
        try:
            return next(iterator)
        except StopIteration:
            return _EXHAUSTED

    try:
        while True:
            item = context.run(step)
            if item is _EXHAUSTED:
                return
            yield item
    finally:
        # Close the wrapped generator inside the pinned context too, so its
        # cleanup — the ``finally`` that closes a trace on client disconnect —
        # still sees the handle it opened.
        close = getattr(iterator, "close", None)
        if close is not None:
            context.run(close)


def debug_ceiling() -> str:
    """The most `LLM_DEBUG_ALLOWED` lets this deployment record."""
    value = os.getenv("LLM_DEBUG_ALLOWED", "true").strip().lower()
    if value in _FALSE_VALUES:
        return OFF
    return CALLS if value == CALLS else FULL


def debug_allowed() -> bool:
    return debug_ceiling() != OFF


def saved_level(db=None) -> str:
    """The level chosen in Settings, whatever the deployment allows."""
    owns_session = db is None
    session = db or AppSessionLocal()  # app DB: Settings lives there
    try:
        saved = {
            row.key: str(row.value or "").strip().lower()
            for row in session.query(Settings).filter(
                Settings.key.in_((LEVEL_SETTING, _LEGACY_SETTING))
            )
        }
    except Exception:
        logger.warning("LLM trace setting could not be read", exc_info=True)
        return OFF
    finally:
        if owns_session:
            session.close()
    if saved.get(LEVEL_SETTING) in LEVELS:
        return saved[LEVEL_SETTING]
    return FULL if saved.get(_LEGACY_SETTING) in _TRUE_VALUES else CALLS


def trace_level(db=None) -> str:
    """What a trace started now records."""
    ceiling = debug_ceiling()
    return OFF if ceiling == OFF else min(ceiling, saved_level(db), key=LEVELS.index)


def current_trace() -> TraceHandle | None:
    handle = _current_trace.get()
    return handle if handle and handle.enabled else None


def to_jsonable(value: Any, _seen: set[int] | None = None) -> Any:
    """Convert SDK/Pydantic/domain values without losing prompt-sized strings."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Path):
        return str(value)
    seen = _seen if _seen is not None else set()
    identity = id(value)
    if identity in seen:
        return {"type": type(value).__name__, "repr": "<recursive>"}
    seen.add(identity)
    try:
        if is_dataclass(value):
            return to_jsonable(asdict(value), seen)
        if hasattr(value, "model_dump"):
            try:
                return to_jsonable(value.model_dump(mode="json"), seen)
            except TypeError:
                return to_jsonable(value.model_dump(), seen)
        if isinstance(value, Mapping):
            return {str(key): to_jsonable(item, seen) for key, item in value.items()}
        if isinstance(value, (list, tuple, set, frozenset)):
            return [to_jsonable(item, seen) for item in value]
        if hasattr(value, "__dict__"):
            return {
                str(key): to_jsonable(item, seen)
                for key, item in vars(value).items()
                if not str(key).startswith("_")
            }
        rendered = repr(value)
        return {"type": type(value).__name__, "repr": rendered[:2000]}
    finally:
        seen.discard(identity)


def sanitize(value: Any, *, parent_key: str | None = None) -> Any:
    converted = to_jsonable(value)
    if isinstance(converted, dict):
        clean: dict[str, Any] = {}
        for key, item in converted.items():
            normalized = key_name(key)
            if normalized in {"headers", "http_headers", "request_headers", "response_headers"}:
                continue
            clean[key] = REDACTED if normalized in SECRET_KEYS else sanitize(
                item, parent_key=normalized
            )
        return clean
    if isinstance(converted, list):
        return [sanitize(item, parent_key=parent_key) for item in converted]
    if isinstance(converted, str):
        if converted.startswith("data:image/"):
            return f"[image, {len(converted):,} characters]"
        if parent_key in {"url", "request_url", "base_url"}:
            return safe_url(converted)
        if parent_key in {"body", "provider_body"}:
            try:
                return sanitize(json.loads(converted), parent_key=parent_key)
            except (TypeError, ValueError):
                pass
    return converted


def serialize_payload(value: Any) -> tuple[str, int]:
    rendered = redact(json.dumps(sanitize(value), ensure_ascii=False, separators=(",", ":")))
    return rendered, len(rendered.encode("utf-8"))


# ------------------------------------------------------------------- processes


def _process_start(pid: int) -> str | None:
    """When a process started, in the kernel's own count, or None when it is not running."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        return stat.rpartition(")")[2].split()[19]
    except (OSError, IndexError):
        return None


_PROCESS_TOKEN = uuid.uuid4().hex


def process_identity() -> str:
    """This process, told apart from a later one with the same number.

    A container's web process is number 1 every time it starts, so a number alone would make
    the traces of a killed server look like the new one's.
    """
    pid = os.getpid()
    return f"{pid}:{_process_start(pid) or _PROCESS_TOKEN}"


def _still_recording(row: LLMTrace) -> bool:
    """Whether the process that opened a running trace is still there to close it."""
    if not row.process_id:
        return False
    if row.process_id == process_identity():
        return True
    pid, _, started = row.process_id.partition(":")
    if _process_start(os.getpid()) is None:  # No /proc on this system.
        return datetime.utcnow() - row.updated_at < _ABANDONED_AFTER
    return pid.isdigit() and _process_start(int(pid)) == started


def _trace_lock(trace_id: str) -> threading.RLock:
    with _locks_guard:
        return _trace_locks.setdefault(trace_id, threading.RLock())


def _release_trace_lock(trace_id: str) -> None:
    with _locks_guard:
        _trace_locks.pop(trace_id, None)


def _create_trace(
    operation: str,
    origin: str,
    *,
    provider: str | None = None,
    model: str | None = None,
    job_id: str | None = None,
    chat_session_id: str | None = None,
    target_kind: str | None = None,
    target_id: str | None = None,
    command_name: str | None = None,
    user_id: str | None = None,
    user_message_id: str | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> TraceHandle | None:
    level = trace_level()
    if level == OFF:
        return None
    trace_id = str(uuid.uuid4())
    now = datetime.utcnow()
    try:
        metadata_json, _ = serialize_payload(
            metadata or {} if level == FULL else reduce_metadata(dict(metadata or {}))
        )
    except Exception:
        logger.warning("LLM trace metadata could not be serialized", exc_info=True)
        return None
    db = DebugSessionLocal()
    try:
        db.add(LLMTrace(
            id=trace_id, operation=operation, origin=origin, status="running",
            provider=provider, model=model, job_id=job_id,
            chat_session_id=chat_session_id, target_kind=target_kind,
            target_id=target_id, command_name=command_name,
            metadata_json=metadata_json, started_at=now, updated_at=now,
            level=level, commit_sha=COMMIT, process_id=process_identity(),
            user_id=user_id, user_message_id=user_message_id,
        ))
        db.commit()
    except Exception:
        db.rollback()
        logger.warning("LLM trace could not be started", exc_info=True)
        return None
    finally:
        db.close()
    handle = TraceHandle(trace_id, True, origin, operation, None, time.monotonic(), level)
    emit_event("operation_started", {
        "origin": origin, "operation": operation, "provider": provider,
        "model": model, "job_id": job_id, "chat_session_id": chat_session_id,
        "target_kind": target_kind, "target_id": target_id,
        "command_name": command_name, "metadata": metadata or {},
    }, handle=handle)
    return handle


def emit_event(
    kind: str,
    payload: Any,
    *,
    stage: str | None = None,
    attempt_id: str | None = None,
    attempt_number: int | None = None,
    elapsed_ms: int | None = None,
    handle: TraceHandle | None = None,
) -> int | None:
    active = handle or current_trace()
    if not active or not active.enabled:
        return None
    try:
        stored = payload
        if active.level != FULL:
            stored = reduce_event(kind, sanitize(payload))
            if stored is None:
                return None
        payload_json, payload_bytes = serialize_payload(stored)
    except Exception:
        logger.warning("LLM trace event could not be serialized", exc_info=True)
        return None
    lock = _trace_lock(active.trace_id)
    with lock:
        for retry in range(3):
            db = DebugSessionLocal()
            try:
                trace = db.query(LLMTrace).filter(LLMTrace.id == active.trace_id).first()
                if trace is None:
                    return None
                sequence = int(db.query(func.max(LLMTraceEvent.sequence)).filter(
                    LLMTraceEvent.trace_id == active.trace_id
                ).scalar() or 0) + 1
                resolved_attempt_number = (
                    attempt_number
                    if attempt_number is not None
                    else ((trace.attempt_count or 0) + 1 if kind == "provider_request" else None)
                )
                event = LLMTraceEvent(
                    trace_id=active.trace_id, sequence=sequence, kind=kind,
                    stage=stage or active.stage, attempt_id=attempt_id,
                    attempt_number=resolved_attempt_number, payload_json=payload_json,
                    payload_bytes=payload_bytes, created_at=datetime.utcnow(),
                    elapsed_ms=elapsed_ms,
                )
                db.add(event)
                trace.payload_bytes = (trace.payload_bytes or 0) + payload_bytes
                trace.updated_at = datetime.utcnow()
                if kind == "provider_request":
                    trace.attempt_count = (trace.attempt_count or 0) + 1
                    trace.provider = trace.provider or str(payload.get("provider") or "") or None
                    kwargs = payload.get("kwargs", {}) if isinstance(payload, dict) else {}
                    trace.model = trace.model or str(kwargs.get("model") or "") or None
                if kind == "provider_response" and isinstance(payload, dict):
                    usage = payload.get("usage") or {}
                    for attr, key in (
                        ("prompt_tokens", "prompt_tokens"),
                        ("completion_tokens", "completion_tokens"),
                        ("total_tokens", "total_tokens"),
                    ):
                        value = usage.get(key) if isinstance(usage, dict) else None
                        if isinstance(value, int):
                            setattr(trace, attr, (getattr(trace, attr) or 0) + value)
                if kind in {"provider_response", "provider_error"} and isinstance(payload, dict):
                    trace.http_request_count = (
                        (trace.http_request_count or 0) + int(payload.get("http_requests") or 0)
                    )
                if kind == "persisted_result" and isinstance(payload, dict) and payload.get("message_id"):
                    trace.message_id = str(payload["message_id"])
                db.commit()
                return resolved_attempt_number if kind == "provider_request" else sequence
            except (IntegrityError, OperationalError):
                db.rollback()
                if retry == 2:
                    logger.warning("LLM trace event could not be recorded", exc_info=True)
                else:
                    time.sleep(0.01 * (retry + 1))
            except Exception:
                db.rollback()
                logger.warning("LLM trace event could not be recorded", exc_info=True)
                return None
            finally:
                db.close()
    return None


def finish_trace(
    handle: TraceHandle | None,
    status: str = "succeeded",
    error: BaseException | None = None,
) -> None:
    if not handle or not handle.enabled:
        return
    state_db = DebugSessionLocal()
    try:
        existing = state_db.query(LLMTrace.status, LLMTrace.error_type).filter(
            LLMTrace.id == handle.trace_id
        ).first()
        # One the server gave up on, whose process was running after all, still gets its
        # real ending.
        if existing and existing[0] in {"succeeded", "failed", "cancelled"} \
                and existing[1] != _INTERRUPTED:
            return
    except Exception:
        # The normal completion path below remains fail-open and will make its own
        # best effort; this preliminary guard only prevents a duplicate terminal.
        pass
    finally:
        state_db.close()
    duration_ms = max(0, round((time.monotonic() - handle.started_monotonic) * 1000))
    kind = {
        "succeeded": "operation_completed", "failed": "operation_failed",
        "cancelled": "operation_cancelled",
    }.get(status, "operation_failed")
    error_payload = exception_payload(error) if error else None
    emit_event(kind, {
        "status": status, "duration_ms": duration_ms,
        "error": error_payload,
    }, elapsed_ms=duration_ms, handle=handle)
    db = DebugSessionLocal()
    try:
        trace = db.query(LLMTrace).filter(LLMTrace.id == handle.trace_id).first()
        if trace:
            trace.status = status
            trace.updated_at = datetime.utcnow()
            trace.completed_at = trace.updated_at
            trace.duration_ms = duration_ms
            trace.error_type = type(error).__name__ if error else None
            trace.error_message = None if not error else (
                sanitize_diagnostic_text(str(error)) if handle.level == FULL
                else error_summary(error)
            )
            db.commit()
    except Exception:
        db.rollback()
        logger.warning("LLM trace could not be completed", exc_info=True)
    finally:
        db.close()
        _release_trace_lock(handle.trace_id)


def _ended_as(exc: BaseException) -> str:
    """`failed`, unless the exception is how a person's Stop ends the work.

    Such an exception says so itself, in `trace_status`, so this module need not know it.
    """
    if isinstance(exc, (GeneratorExit, KeyboardInterrupt)):
        return "cancelled"
    return getattr(exc, "trace_status", "failed")


@contextmanager
def trace_operation(operation: str, origin: str, **kwargs: Any) -> Iterator[TraceHandle | None]:
    existing = current_trace()
    if existing:
        yield existing
        return
    handle = _create_trace(operation, origin, **kwargs)
    token: Token | None = _current_trace.set(handle) if handle else None
    try:
        yield handle
    except BaseException as exc:
        finish_trace(handle, _ended_as(exc), exc)
        raise
    else:
        finish_trace(handle, "succeeded")
    finally:
        _reset_trace(token)


@contextmanager
def trace_span(stage: str, metadata: Mapping[str, Any] | None = None):
    active = current_trace()
    if not active:
        yield None
        return
    child = replace(active, stage=stage)
    token = _current_trace.set(child)
    if metadata:
        emit_event("context", dict(metadata), stage=stage, handle=child)
    try:
        yield child
    finally:
        _reset_trace(token)


def ensure_implicit_trace(provider: str | None = None, model: str | None = None):
    """Return ``(handle, owns_trace, context_token)`` for the provider gateway."""
    active = current_trace()
    if active:
        return active, False, None
    handle = _create_trace(
        "implicit.completion", "implicit", provider=provider, model=model
    )
    token = _current_trace.set(handle) if handle else None
    return handle, bool(handle), token


def close_implicit_trace(
    handle: TraceHandle | None,
    owns_trace: bool,
    token: Token | None,
    *,
    error: BaseException | None = None,
    cancelled: bool = False,
) -> None:
    if owns_trace:
        finish_trace(handle, "cancelled" if cancelled else ("failed" if error else "succeeded"), error)
        _reset_trace(token)


def run_in_copied_context(function: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Run one worker in its own fresh context snapshot."""
    return copy_context().run(function, *args, **kwargs)


def exception_payload(exc: BaseException | None) -> dict[str, Any]:
    if exc is None:
        return {}
    status = getattr(exc, "status_code", None)
    response = getattr(exc, "response", None)
    body = getattr(exc, "body", None)
    if body is None and response is not None:
        body = getattr(response, "text", None)
    try:
        request = getattr(exc, "request", None)
    except RuntimeError:  # httpx raises this when no request was attached
        request = None
    url = getattr(request, "url", None) if request is not None else None
    if isinstance(body, str):
        try:
            body = json.loads(body)
        except (TypeError, ValueError):
            body = sanitize_diagnostic_text(body)
    return sanitize({
        "type": type(exc).__name__, "message": sanitize_diagnostic_text(str(exc)),
        "status": status, "body": body,
        "summary": error_summary(exc), "where": error_location(exc),
        "request_url": str(url) if url else None,
        "traceback": sanitize_diagnostic_text(
            "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
        ),
    })


# ---------------------------------------------------------------- HTTP attempts

_http_attempts: ContextVar[dict[str, Any] | None] = ContextVar(
    "sbpeye_llm_http_attempts", default=None
)
_LIMIT_HEADERS = (
    "retry-after", "x-ratelimit-limit-requests", "x-ratelimit-remaining-requests",
    "x-ratelimit-reset-requests", "x-ratelimit-limit-tokens", "x-ratelimit-remaining-tokens",
    "x-ratelimit-reset-tokens",
)


@contextmanager
def watch_http_attempts(stage: str, attempt_id: str) -> Iterator[dict[str, Any]]:
    """Count the HTTP requests one provider call makes.

    The provider clients retry by themselves, so a call that was refused twice and then
    answered looked like one clean, slow request.
    """
    watch: dict[str, Any] = {"count": 0, "stage": stage, "attempt_id": attempt_id}
    token = _http_attempts.set(watch)
    try:
        yield watch
    finally:
        _http_attempts.reset(token)


def note_http_attempt(
    started: float, *, status: int | None = None, headers: Mapping[str, str] | None = None,
    error: BaseException | None = None,
) -> None:
    """Record one HTTP request. Only a failed one is an event of its own."""
    watch = _http_attempts.get()
    if watch is None:
        return
    watch["count"] += 1
    if error is None and (status or 0) < 400:
        return
    headers = headers or {}
    emit_event("http_attempt", {
        "number": watch["count"], "status": status,
        "duration_ms": round((time.monotonic() - started) * 1000),
        "request_id": headers.get("x-request-id"),
        "limits": {name: headers[name] for name in _LIMIT_HEADERS if name in headers},
        "error": error_summary(error) if error else None,
    }, stage=watch["stage"], attempt_id=watch["attempt_id"])


def fail_interrupted_traces() -> int:
    """Close rows which cannot still be active after a server restart.

    A CLI command records into the same database and outlives the server, so a trace whose
    process is still running is left alone.
    """
    db = DebugSessionLocal()
    try:
        rows = db.query(LLMTrace).filter(LLMTrace.status == "running").all()
        interrupted = [(row.id, row.level or FULL) for row in rows if not _still_recording(row)]
    finally:
        db.close()
    for trace_id, level in interrupted:
        handle = TraceHandle(
            trace_id, True, "implicit", "implicit.completion",
            started_monotonic=time.monotonic(), level=level,
        )
        error = RuntimeError("Trace was interrupted by a server restart.")
        emit_event("operation_failed", {
            "status": "failed", "reason": "interrupted_by_restart",
            "error": exception_payload(error),
        }, handle=handle)
        db = DebugSessionLocal()
        try:
            row = db.query(LLMTrace).filter(LLMTrace.id == trace_id, LLMTrace.status == "running").first()
            if row:
                row.status = "failed"
                row.error_type = _INTERRUPTED
                row.error_message = str(error)
                row.completed_at = datetime.utcnow()
                row.updated_at = row.completed_at
                db.commit()
        except Exception:
            db.rollback()
            logger.warning("Interrupted LLM trace could not be repaired", exc_info=True)
        finally:
            db.close()
    return len(interrupted)


# ------------------------------------------------------------------------ pruning


def _retention_days(name: str, default: int) -> int:
    """Days to keep, from the environment. 0 keeps for good."""
    raw = os.getenv(name, "").strip()
    try:
        return max(0, int(raw)) if raw else default
    except ValueError:
        logger.warning("%s=%r is not a number of days; using %d.", name, raw, default)
        return default


def _drop_content(db, trace: LLMTrace) -> None:
    """Reduce a full trace to what the `calls` level would have recorded."""
    total = 0
    error = None
    for event in db.query(LLMTraceEvent).filter(LLMTraceEvent.trace_id == trace.id):
        reduced = reduce_event(event.kind, json.loads(event.payload_json))
        if reduced is None:
            db.delete(event)
            continue
        if event.kind in {"operation_failed", "operation_cancelled"}:
            error = (reduced.get("error") or {}).get("summary")
        event.payload_json, event.payload_bytes = serialize_payload(reduced)
        total += event.payload_bytes
    trace.metadata_json, _ = serialize_payload(reduce_metadata(json.loads(trace.metadata_json or "{}")))
    trace.payload_bytes = total
    trace.error_message = error
    trace.level = CALLS


def prune_traces(now: datetime | None = None) -> dict[str, int]:
    """Drop prompts and answers after `LLM_DEBUG_PAYLOAD_DAYS`, and traces after `LLM_DEBUG_TRACE_DAYS`."""
    now = now or datetime.utcnow()
    payload_days = _retention_days("LLM_DEBUG_PAYLOAD_DAYS", PAYLOAD_DAYS)
    trace_days = _retention_days("LLM_DEBUG_TRACE_DAYS", TRACE_DAYS)
    result = {"deleted": 0, "reduced": 0}
    with DebugSessionLocal() as db:
        finished = db.query(LLMTrace).filter(LLMTrace.status != "running")
        if trace_days:
            result["deleted"] = delete_traces(
                db, LLMTrace.status != "running", LLMTrace.started_at < now - timedelta(days=trace_days),
            )
        if payload_days:
            ids = [trace_id for (trace_id,) in finished.filter(
                or_(LLMTrace.level.is_(None), LLMTrace.level != CALLS),
                LLMTrace.started_at < now - timedelta(days=payload_days),
            ).with_entities(LLMTrace.id)]
            # One commit each: a full trace can be megabytes, and a live one is waiting to write.
            for trace_id in ids:
                _drop_content(db, db.get(LLMTrace, trace_id))
                db.commit()
                db.expunge_all()
            result["reduced"] = len(ids)
    return result


def delete_traces(db, *conditions) -> int:
    """Delete the traces that match, with their events. A subquery, as SQLite limits how many
    ids one statement may name."""
    matching = db.query(LLMTrace.id).filter(*conditions)
    db.query(LLMTraceEvent).filter(
        LLMTraceEvent.trace_id.in_(matching.scalar_subquery())
    ).delete(synchronize_session=False)
    deleted = db.query(LLMTrace).filter(*conditions).delete(synchronize_session=False)
    db.commit()
    return deleted
