"""What a trace may contain: secrets never, prompts and answers only when asked for.

Two rules, used by `llm_debug`:

* `redact` removes credentials from any text, whatever field they turn up in. A provider
  that refuses a key often repeats it in the message, where no field name gives it away.
* `reduce_event` is the `calls` recording level. It keeps what an operation did (model, timing,
  tokens, status, retries) and drops what was said. It names what is kept, so a kind of event
  nobody has thought about is withheld rather than stored.
"""

from __future__ import annotations

from collections import OrderedDict
import json
import os
from pathlib import Path
import re
import threading
import traceback
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

REDACTED = "[REDACTED]"

SECRET_KEYS = {
    "authorization", "proxy_authorization", "api_key", "x_api_key",
    "access_token", "refresh_token", "client_secret", "password",
}
_URL_SECRET_KEYS = SECRET_KEYS | {"key", "token", "secret"}
_DIAGNOSTIC_SECRET_RE = re.compile(
    r"(?i)(authorization|proxy[_-]authorization|api[_-]key|x[_-]api[_-]key|"
    r"access[_-]token|refresh[_-]token|client[_-]secret|password)"
    r"([\"']?\s*[:=]\s*[\"']?)([^\s,;\"']+)"
)
_DIAGNOSTIC_URL_RE = re.compile(r"https?://[^\s\]\[\)\(<>\"']+")
# Keys by their published prefixes, for one this process does not hold.
_KEY_SHAPE_RE = re.compile(r"\b(?:sk-|gsk_|xai-|AIza)[A-Za-z0-9_-]{16,}|(?<=Bearer )[A-Za-z0-9._~+/=-]{8,}")
_SECRET_ENV_RE = re.compile(r"(?:^|_)(?:KEY|TOKEN|SECRET|PASSWORD)$", re.IGNORECASE)
# Shorter values are placeholders, and removing them would eat ordinary words.
_MIN_SECRET_CHARS = 8
_PLACEHOLDER_KEYS = {"lm-studio", "not-configured", "local-model"}
_MAX_REGISTERED = 200
_ERROR_CHARS = 300

_registered: OrderedDict[str, None] = OrderedDict()
_registered_lock = threading.Lock()


# ------------------------------------------------------------------------- secrets


def register_secret(value: str | None) -> None:
    """Remember a credential so it is removed from everything recorded from now on.

    A user's own provider key is stored encrypted and is in no environment variable, so the
    client that uses it has to say what it is.
    """
    if not value or len(value) < _MIN_SECRET_CHARS or value in _PLACEHOLDER_KEYS:
        return
    with _registered_lock:
        _registered[value] = None
        _registered.move_to_end(value)
        while len(_registered) > _MAX_REGISTERED:
            _registered.popitem(last=False)


def _known_secrets() -> list[str]:
    with _registered_lock:
        secrets = set(_registered)
    secrets.update(
        value for name, value in os.environ.items()
        if _SECRET_ENV_RE.search(name)
        and len(value) >= _MIN_SECRET_CHARS and value not in _PLACEHOLDER_KEYS
    )
    # Longest first, so one that contains another is removed whole.
    return sorted(secrets, key=len, reverse=True)


def redact(text: str) -> str:
    """`text` without any credential this process knows, plain or JSON-escaped."""
    for secret in _known_secrets():
        text = text.replace(secret, REDACTED)
        escaped = json.dumps(secret, ensure_ascii=False)[1:-1]
        if escaped != secret:
            text = text.replace(escaped, REDACTED)
    return text


def key_name(value: Any) -> str:
    return str(value).strip().lower().replace("-", "_")


def safe_url(value: str) -> str:
    try:
        parsed = urlsplit(value)
        if not parsed.scheme or not parsed.netloc:
            return value
        host = parsed.hostname or ""
        if parsed.port:
            host += f":{parsed.port}"
        query = urlencode([
            (key, REDACTED if key_name(key) in _URL_SECRET_KEYS else item)
            for key, item in parse_qsl(parsed.query, keep_blank_values=True)
        ])
        return urlunsplit((parsed.scheme, host, parsed.path, query, parsed.fragment))
    except Exception:
        return value


def sanitize_diagnostic_text(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    value = _DIAGNOSTIC_URL_RE.sub(lambda match: safe_url(match.group(0)), redact(value))
    value = _KEY_SHAPE_RE.sub(REDACTED, value)
    return _DIAGNOSTIC_SECRET_RE.sub(
        lambda match: f"{match.group(1)}{match.group(2)}{REDACTED}", value
    )


# -------------------------------------------------------------------------- errors


def _error_text(exc: BaseException) -> str:
    """An exception's message without the data it was raised over.

    Two libraries put that data in the message: Pydantic quotes the model's answer, and
    SQLAlchemy prints the query's parameters, which hold the reader's words. An error of our
    own that quotes an answer says what to record instead in `trace_message`.
    """
    if isinstance(getattr(exc, "trace_message", None), str):
        return exc.trace_message
    if hasattr(exc, "error_count") and callable(getattr(exc, "errors", None)):
        try:
            return "; ".join(
                f"{'.'.join(str(part) for part in item['loc'])}: {item['type']}"
                for item in exc.errors()[:5]
            )
        except Exception:
            return ""
    if hasattr(exc, "statement") and hasattr(exc, "params"):
        return str(getattr(exc, "orig", None) or "")
    return str(exc)


def error_summary(exc: BaseException) -> str:
    """One line for a failure and what caused it.

    The causes matter: the SDK says only "Connection error." and the reason is underneath.
    """
    parts: list[str] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen and len(parts) < 4:
        seen.add(id(current))
        text = " ".join(str(sanitize_diagnostic_text(_error_text(current))).split())
        if len(text) > _ERROR_CHARS:
            text = text[:_ERROR_CHARS].rstrip() + "…"
        parts.append(f"{type(current).__name__}: {text}" if text else type(current).__name__)
        current = current.__cause__ or (None if current.__suppress_context__ else current.__context__)
    return " <- ".join(parts)


def error_location(exc: BaseException, limit: int = 8) -> list[str]:
    """The last frames of a traceback, without the values a printed one can carry."""
    frames = traceback.extract_tb(exc.__traceback__)[-limit:]
    return [
        f"{'/'.join(Path(frame.filename).parts[-2:])}:{frame.lineno} in {frame.name}"
        for frame in frames
    ]


def describe_failure(exc: BaseException) -> str:
    """A failure for the server log: safe to keep, and enough to find the line."""
    return "\n    at ".join([error_summary(exc), *reversed(error_location(exc))])


# ------------------------------------------------------------- the `calls` level

_METADATA = (
    "user_message_id", "selected_circular_ids", "selected_law_ids", "workspace_id", "stream",
    "feature", "invocation_id", "member_ids", "version_id", "source",
    "diagnostic_attachment_only",
)
_ERROR = ("type", "status", "request_url", "summary", "where")
_KEPT: dict[str, tuple[str, ...]] = {
    "operation_started": (
        "origin", "operation", "provider", "model", "job_id", "chat_session_id",
        "target_kind", "target_id", "command_name",
    ),
    "operation_completed": ("status", "duration_ms"),
    "operation_failed": ("status", "duration_ms", "reason"),
    "operation_cancelled": ("status", "duration_ms"),
    "provider_request": ("provider", "base_url", "structured_mode"),
    "provider_response": (
        "id", "model", "finish_reason", "usage", "stream", "first_token_ms", "duration_ms",
        "abandoned", "http_requests",
    ),
    "provider_error": (*_ERROR, "duration_ms", "http_requests"),
    "http_attempt": ("number", "status", "duration_ms", "request_id", "limits", "error"),
    "chat_timing": ("first_text_ms", "first_answer_ms", "tool_rounds"),
    "inventory_timing": (
        "scope_ms", "ledger_ms", "fts_coverage_ms", "fingerprint_ms",
        "terms_ms", "lexical_ms", "hyde_ms", "embedding_ms",
        "snapshot_ms", "dense_ms", "merge_ms", "records_ms", "locate_ms",
        "passages_ms", "adjudication_ms", "results_ms", "response_ms",
        "term_count", "term_warnings", "filtered_terms", "candidate_count", "returned_count", "success",
    ),
    "inventory_output": ("assembly_ms", "serialization_ms", "returned_count", "omitted_count"),
    "tool_request": ("tool_call_id", "name", "round"),
    "tool_result": ("tool_call_id", "name", "success", "round"),
    "parse_error": ("parser", "tool_call_id", "attempt"),
    "retry": ("reason", "attempt", "next_attempt", "retry_tier"),
    "structured_mode_changed": ("old_mode", "new_mode", "reason"),
    "early_stop": ("reason", "iteration", "evidence_items"),
    "history_trimmed": ("omitted",),
    "citation_drop": ("count",),
    "verification": ("grounding", "supersession"),
    "verification_failed": _ERROR,
    "persisted_result": (
        "persisted", "message_id", "chat_session_id", "partial", "job_id", "target_id", "features",
    ),
}
# Nothing but what was said: not worth a row without it.
WITHHELD = frozenset({"context", "normalized_result", "earlier_research"})
KNOWN_KINDS = frozenset(_KEPT) | WITHHELD


def _pick(payload: dict, names: tuple[str, ...]) -> dict:
    return {name: payload[name] for name in names if payload.get(name) is not None}


def _chars(value: Any) -> int:
    return len(value) if isinstance(value, str) else len(json.dumps(value, ensure_ascii=False))


def reduce_metadata(metadata: Any) -> dict:
    return _pick(metadata, _METADATA) if isinstance(metadata, dict) else {}


def _tool_names(calls: Any) -> list[str]:
    return [
        str((call.get("function") or {}).get("name") or "")
        for call in calls or [] if isinstance(call, dict)
    ]


def reduce_event(kind: str, payload: Any) -> dict | None:
    """An event's payload at the `calls` level, or None when nothing of it may be kept.

    Takes the sanitized payload, which is also what is stored, so pruning can reduce an old
    event exactly as recording would have.
    """
    if kind not in _KEPT or not isinstance(payload, dict):
        return None
    kept = _pick(payload, _KEPT[kind])
    if kind == "operation_started":
        kept["metadata"] = reduce_metadata(payload.get("metadata"))
    if kind in {"operation_failed", "operation_cancelled", "tool_result"}:
        if isinstance(payload.get("error"), dict):
            kept["error"] = _pick(payload["error"], _ERROR)
    if kind == "provider_request":
        kwargs = payload.get("kwargs")
        kwargs = kwargs if isinstance(kwargs, dict) else {}
        kept.update({
            "model": kwargs.get("model"),
            "message_count": len(kwargs.get("messages") or []),
            "request_chars": _chars([kwargs.get("messages") or [], kwargs.get("tools") or []]),
            "tools": _tool_names(kwargs.get("tools")),
            "settings": {
                name: value for name, value in kwargs.items()
                if name not in {"model", "messages", "tools", "response_format"}
                and isinstance(value, (str, int, float, bool))
            },
        })
    if kind == "provider_response":
        kept["content_chars"] = _chars(payload.get("content") or "")
        kept["tool_calls"] = _tool_names(payload.get("tool_calls"))
    if kind == "tool_result" and payload.get("result") is not None:
        kept["result_chars"] = _chars(payload["result"])
    return kept
