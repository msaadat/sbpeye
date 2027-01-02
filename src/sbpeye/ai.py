"""Model calls and chat orchestration. Existing AI imports remain available here."""

import base64
import hashlib
import json
import re
import threading
import time
import uuid
from typing import Any

from openai import APIError, OpenAI
from sqlalchemy.orm import Session

from .answer_checks import LISTING_TOOLS, check_answer
from .answer_figures import resolve_figures
from .chat_charts import resolve_charts
from .chat_memory import MAX_NOTE_CHARS, research_note
from .chat_retrieval import attached_laws, law_with_parts
from .chat_runs import TurnStopped
from .chat_steps import build_step, failed_step
from .citation_handles import TOKEN_PATTERN, CitationHandles, StreamExpander
from .corpus.readers import (
    _SEARCH_RESPONSE_BUDGET_CHARS,
    LAW_SEARCH_PASSAGE_BUDGET_CHARS as LAW_SEARCH_PASSAGE_BUDGET_CHARS,
    MAX_CARD_ANNEXURES as MAX_CARD_ANNEXURES,
    MAX_CARD_REFERENCED_LAWS as MAX_CARD_REFERENCED_LAWS,
    SEARCH_INLINE_BODY_BUDGET_CHARS as SEARCH_INLINE_BODY_BUDGET_CHARS,
    SEARCH_INLINE_BODY_MAX_CHARS as SEARCH_INLINE_BODY_MAX_CHARS,
    SEARCH_PASSAGE_BUDGET_CHARS as SEARCH_PASSAGE_BUDGET_CHARS,
    SEARCH_PASSAGES_PER_RESULT_CHARS as SEARCH_PASSAGES_PER_RESULT_CHARS,
    CorpusTools,
    _chunk_ranges as _chunk_ranges,
    _passage_ledger_key as _passage_ledger_key,
    _withdrawn_section as _withdrawn_section,
)
from .corpus.values import (
    VALUES_TOOL_MIN_COVERAGE as VALUES_TOOL_MIN_COVERAGE,
    values_coverage as values_coverage,
)
from .database import AppSessionLocal
from .env import load_app_env
from .intelligence.budget import (
    InputTooLarge,
    TurnBudget,
    encoded_size,
    fair_shares,
    recent_history,
    request_size,
)
from .intelligence.generation import (
    RELATIONSHIP_CONTEXT_CHARS as RELATIONSHIP_CONTEXT_CHARS,
    TAG_TAXONOMY as TAG_TAXONOMY,
    GenerationMixin,
)
from .intelligence.prompts import (
    _ANSWER_CONTRACT,
    _CHART_RULES,
    _FIGURE_RULES,
    _CITATION_RULES,
    OCR_PROMPT,
    TOOL_LABELS as TOOL_LABELS,
    TOOLS as TOOLS,
    chat_system_prompt,
    tool_activity_label,
    tools_for_turn,
)
from .intelligence.providers import (
    GENERIC_CHAT_ERROR as GENERIC_CHAT_ERROR,
    PROVIDER_DEFINITIONS as PROVIDER_DEFINITIONS,
    AIConfig,
    MissingUserAIConfig,
    OllamaCloudClient,
    ProviderDefinition as ProviderDefinition,
    ProviderResponseError,
    _is_response_format_error,
    _status_code,
    classify_provider_state,
    encrypt_key_for_storage as encrypt_key_for_storage,
    ObservedHttpClient,
    friendly_chat_error as friendly_chat_error,
    get_provider_api_key as get_provider_api_key,
    get_provider_definition as get_provider_definition,
    is_rate_limit_error as is_rate_limit_error,
    normalize_provider as normalize_provider,
)
from .llm_debug import (
    bind_context,
    close_implicit_trace,
    emit_event,
    ensure_implicit_trace,
    exception_payload,
    finish_trace,
    to_jsonable,
    trace_operation,
    watch_http_attempts,
)
from .trace_content import register_secret

load_app_env()

# Conservative context windows (tokens) used to size checklist extraction batches
# when the provider does not report a window. detect_context_window() overrides
# these for local servers (LM Studio / Ollama) that advertise context_length.
_PROVIDER_CONTEXT_WINDOW: dict[str, int] = {
    "openai": 128_000,
    "google": 1_000_000,
    "ollama": 32_768,
    "groq": 32_768,
    "mistral": 32_768,
    "openrouter": 32_768,
    "lmstudio": 8_192,
    "custom": 8_192,
}
_DEFAULT_CONTEXT_WINDOW = 8_192
# Generation is streamed, so the client's timeout measures silence and not length: a healthy
# checklist call writes 9,000 tokens, which took 103 s on a good day and over 180 on a busy
# one. This is only the stop for an answer that never ends.
_GENERATION_CEILING_SECONDS = 900.0
# A scanned page is one call. The densest took about a minute and 3,000 tokens in trials; a
# model that writes past this is looping, or has spent it all on reasoning.
_OCR_MAX_TOKENS = 8_000
_OCR_PAGE_SECONDS = 240.0
_NO_TEXT_RE = re.compile(r"\W*no text\W*", re.IGNORECASE)
_FENCE_RE = re.compile(r"\A```\w*\n(.*?)\n?```\Z", re.DOTALL)
# Providers known to accept `stream_options`; others may reject the request over it.
_STREAMED_USAGE_PROVIDERS = {"openai", "google", "openrouter", "groq", "lmstudio"}
# Fraction of the context window reserved for prompt input; the remainder covers
# the system prompt and the JSON response.
_CONTEXT_INPUT_FRACTION = 0.6
# Floor under the synthesis step's evidence budget, matching `resolve_context_budget`'s
# own 1,000-token floor. Keeps a provider that reports an implausibly small window from
# reducing a finished turn's evidence to nothing.
_SYNTHESIS_MIN_EVIDENCE_CHARS = 4_000
# Render this template before measuring the serialized synthesis request.
_SYNTHESIS_EVIDENCE_HEADER = "Source material already gathered:"
_SYNTHESIS_FRAMING = (
    "Selected circular context:\n\n{context}\n\n" + _SYNTHESIS_EVIDENCE_HEADER + "\n\n"
)
# Structured-output capability tiers, strongest first.
_STRUCTURED_MODES = ("json_schema", "json_object", "text")
# Retries for a provider that answers 200 with no usable choice. Measured on
# OpenRouter's free tier (nvidia/nemotron-3-ultra): the same request succeeds at one
# moment and returns an empty body the next, at every structured-output tier.
_EMPTY_RESPONSE_RETRIES = 2
# Tool rounds one chat turn may take before it falls back to synthesis.
_MAX_TOOL_ITERATIONS = 5
# What the turn's input budget is divided between: one selected-circular context plus a
# tool result per round, all of which `_chat_impl` keeps for the rest of the turn.
_TURN_CONTRIBUTORS = _MAX_TOOL_ITERATIONS + 1
# A share is capped at what a whole search response was already tuned to be worth, so a
# million-token window does not turn one lookup into a corpus dump.
_TURN_SHARE_MAX_TOKENS = _SEARCH_RESPONSE_BUDGET_CHARS // 4
# The floor exists only for a provider that reports something implausible; it is set low
# enough that it never breaks the ceiling it is guarding. A floor of 1,500 was tried
# first and is what not to do: on an 8,192-token window it produced six shares of 1,500
# against an input budget of 4,915 — the floor alone guaranteeing the overflow this
# whole division exists to prevent, and on the smallest models, which are the ones that
# actually reject oversized requests. At 500 the floor binds only below a ~5,000-token
# window, where a five-round tool loop does not fit under any split.
_TURN_SHARE_MIN_TOKENS = 500

# Provider-reported context windows, cached process-wide. A chat request builds its own
# `AIClient`, so `AIClient._context_budget` never survives a turn and every budget the
# turn derives would otherwise pay a `models.list()` round trip first. Failures are
# cached too, and briefly: an unreachable provider should not be re-probed by every
# request, nor have its fallback window pinned in place for a quarter of an hour.
_WINDOW_CACHE_TTL_SECONDS = 900.0
_WINDOW_CACHE_FAILURE_TTL_SECONDS = 60.0
_WINDOW_CACHE_MISS = object()
_window_cache: dict[tuple[str, str, str, str], tuple[float, int | None]] = {}
_window_cache_lock = threading.Lock()


def _cached_context_window(key: tuple[str, str, str, str]) -> Any:
    """The cached window, ``None`` for a cached failure, ``_WINDOW_CACHE_MISS`` if unknown."""
    with _window_cache_lock:
        entry = _window_cache.get(key)
        if entry is None:
            return _WINDOW_CACHE_MISS
        expires_at, window = entry
        if expires_at < time.monotonic():
            del _window_cache[key]
            return _WINDOW_CACHE_MISS
        return window


def _store_context_window(key: tuple[str, str, str, str], window: int | None) -> None:
    ttl = (
        _WINDOW_CACHE_TTL_SECONDS if window is not None
        else _WINDOW_CACHE_FAILURE_TTL_SECONDS
    )
    with _window_cache_lock:
        _window_cache[key] = (time.monotonic() + ttl, window)


def _first_choice_message(response: Any) -> Any | None:
    """The first choice's message, or ``None`` when the provider returned no choice.

    Indexing ``choices[0]`` directly turns an empty body into
    ``TypeError: 'NoneType' object is not subscriptable``, which reaches the caller as
    an opaque crash rather than as the transient provider fault it actually is.

    Callers that need the whole message — the tool-calling loop reads ``tool_calls`` —
    use this; callers that only want text use :func:`_first_choice_content`.
    """
    choices = getattr(response, "choices", None) or []
    if not choices:
        return None
    return getattr(choices[0], "message", None)


def _first_choice_content(response: Any) -> str | None:
    """The completion text, or ``None`` when the provider returned no usable choice."""
    message = _first_choice_message(response)
    if message is None:
        return None
    # A reasoning model that spends its whole budget thinking returns content=None with
    # the text in `reasoning`. That is not an answer, so it counts as no choice.
    return getattr(message, "content", None)


def _empty_response_error(
    provider: str, model: str, detail: str = ""
) -> ProviderResponseError:
    suffix = f" ({detail})" if detail else ""
    return ProviderResponseError(
        f"{provider} returned no completion for {model}{suffix}"
    )


def _messages_with_handles(
    messages: list[dict[str, str]], handles: CitationHandles
) -> list[dict[str, str]]:
    """Replay a stored conversation with handles in place of ids.

    Only assistant turns carry citations, and only they are rewritten — a user's own words
    are left exactly as typed.
    """
    return [
        {**message, "content": handles.for_history(message.get("content"))}
        if message.get("role") == "assistant"
        else message
        for message in messages
    ]


def _report_dropped_citations(handles: CitationHandles) -> None:
    """Log citations the gate refused to render.

    A drop is a source the reader will not get, so it is worth an event even though the
    answer itself reads normally without it — silently correct output is exactly how the
    old dead-link bug stayed invisible for so long.
    """
    dropped = handles.take_dropped()
    if dropped:
        emit_event(
            "citation_drop",
            {"dropped": dropped, "count": len(dropped)},
            stage="chat.citations",
        )


def _expanded_answer(content: str, handles: CitationHandles) -> str:
    expanded = handles.expand(content)
    _report_dropped_citations(handles)
    return expanded


class AIClient(GenerationMixin, CorpusTools):
    # Set by the chat route, whose reader can stop a turn while the model is silent.
    stop_requested: threading.Event | None = None

    def __init__(self, config: AIConfig | None = None):
        if config is None:
            config = AIConfig.from_env()
        self.config = config
        register_secret(config.api_key)
        self._client = self._create_client()
        # Negotiated lazily; capable providers start at strict schema, others at
        # json_object so weaker models avoid a guaranteed-to-fail first call.
        self._structured_mode = (
            "json_schema"
            if self.config.provider in {"openai", "google", "ollama"}
            else "json_object"
        )
        # Set once a model has turned down the reasoning setting for scanned pages.
        self._ocr_reasoning_refused = False
        self._reasoning_off_refused: set[str] = set()
        self._context_budget: int | None = None
        # Which text-bearing payload keys this turn has already sent, per document id.
        # Reset at the top of each chat loop; spent by `_withhold_repeated_text`. One
        # `AIClient` serves one request and therefore one turn, so instance scope is
        # turn scope — the same reasoning `_context_budget` above relies on.
        self._sent_text_keys: dict[str, list[str]] = {}
        # Which *passages* this turn has already sent, per circular id, keyed by
        # `chat_retrieval.passage_key` — the index's own chunk ids, so a passage from
        # `search_corpus`, `get_circular_details` and `read_attachment` is the same
        # passage under the same key. The text-key ledger above says *that* a document
        # was sent; this says *which parts*, which is what lets a later search hand
        # over the parts it has not. Same scope, same reset.
        self._sent_passages: dict[str, set[str]] = {}
        # The turn's handle map, so a tool handed back a handle it was shown — the model
        # cites with them and passes them as arguments too — resolves it exactly rather
        # than parsing it as a reference. Set by the chat loops; `None` outside a turn.
        self._turn_handles: CitationHandles | None = None
        # C6's two inputs beside the ledgers above: the documents cited by results of
        # tools that write neither ledger, and whether the round in progress had a call
        # fail. Turn-scoped and round-scoped respectively; see `_round_added_nothing`.
        self._result_documents: set[tuple[str, str]] = set()
        self._round_failed = False
        # R6's third input: the rows of the tools whose rows *are* what they list
        # (`answer_checks.LISTING_TOOLS`). Turn-scoped with the ledgers.
        self._listed_documents: set[tuple[str, str]] = set()
        # One digested record per tool call this turn makes, in execution order, for
        # the route to persist beside the answer. Turn-scoped for the same reason as
        # the ledger above.
        self._turn_steps: list[dict] = []
        # The tool round in progress, from 1; 0 before the first. See `_record_step`.
        self._turn_messages: list[dict] = []
        self._turn_round = 0

    @property
    def turn_steps(self) -> list[dict]:
        """The research steps of the turn just run, oldest first."""
        return list(self._turn_steps)

    def _create_client(self) -> Any:
        if self.config.provider == "ollama":
            return OllamaCloudClient(
                base_url=self.config.base_url,
                api_key=self.config.api_key,
            )
        kwargs: dict[str, Any] = {
            "base_url": self.config.base_url,
            # The SDK refuses to construct without *some* credential, so an unset key
            # becomes a placeholder here rather than an exception at construction. The
            # result is a 401 from the provider, which `friendly_chat_error` turns into
            # an "check your API key" message — a far better report than a crash while
            # building the client. Callers that must not reach a provider keyless check
            # first: `AIConfig.for_user` returns None instead of a keyless config.
            "api_key": self.config.api_key or "not-configured",
            # Bound each request so a stuck connection cannot hang generation for
            # the SDK default (~10 min) and then retry. Matches OllamaCloudClient.
            "timeout": 120.0,
            "http_client": ObservedHttpClient(),
        }
        if self.config.provider == "openrouter":
            kwargs["default_headers"] = {"X-Title": "SBPEye"}
        return OpenAI(**kwargs)

    @staticmethod
    def _model_metadata(model: Any) -> dict[str, Any]:
        if isinstance(model, dict):
            return model
        if hasattr(model, "model_dump"):
            return model.model_dump()
        return {}

    def _window_cache_key(self) -> tuple[str, str, str, str]:
        return (
            self.config.provider,
            self.config.base_url,
            self.config.model,
            self.config.effective_chat_model,
        )

    def detect_context_window(self) -> int | None:
        """Return the smallest provider-reported window used by this config.

        Cached per (provider, base URL, model, chat model) — see `_window_cache`. The
        models the key names are the only inputs to the answer, so an admin who changes
        the model in Settings misses the cache and gets a fresh probe, which is what
        that route reports on.
        """
        if self.config.provider in {"openai", "google"}:
            return None
        cache_key = self._window_cache_key()
        cached = _cached_context_window(cache_key)
        if cached is not _WINDOW_CACHE_MISS:
            return cached
        try:
            response = self._client.with_options(timeout=5.0, max_retries=0).models.list()
        except Exception:
            _store_context_window(cache_key, None)
            return None

        windows: dict[str, int] = {}
        for model in response.data:
            metadata = self._model_metadata(model)
            model_id = str(metadata.get("id") or getattr(model, "id", ""))
            for key in ("context_window", "context_length", "max_context_length"):
                value = metadata.get(key)
                if isinstance(value, int) and value > 0:
                    windows[model_id] = value
                    break

        model_ids = {self.config.model, self.config.effective_chat_model}
        detected = [windows.get(model_id) for model_id in model_ids]
        if any(value is None for value in detected):
            _store_context_window(cache_key, None)
            return None
        window = min(value for value in detected if value is not None)
        _store_context_window(cache_key, window)
        return window

    @staticmethod
    def _estimate_tokens(text: str) -> int:
        """Cheap token estimate (~4 chars/token) used only for batch sizing."""
        return max(1, len(text) // 4)

    def resolve_context_budget(self) -> int:
        """Return the per-call input token budget for checklist extraction."""
        if self._context_budget is not None:
            return self._context_budget
        window = self.detect_context_window()
        if not window:
            window = _PROVIDER_CONTEXT_WINDOW.get(self.config.provider, _DEFAULT_CONTEXT_WINDOW)
        budget = int(window * _CONTEXT_INPUT_FRACTION)
        self._context_budget = max(budget, 1_000)
        return self._context_budget

    def resolve_turn_share(self) -> int:
        """Input tokens one contributor to a chat turn may spend.

        A turn is assembled from the selected-circular context plus up to
        `_MAX_TOOL_ITERATIONS` tool results, and the loop keeps every one of them for the
        rest of the turn. Sizing a single contributor against the whole window therefore
        fits on the first round and overflows by the third, which is the shape of every
        oversized request in the trace log: iteration 1 around 3k tokens, iteration 5
        around 114k, against per-tool ceilings that never moved between them. Dividing
        the input budget gives a target for each reader. TurnBudget checks actual
        requests, including history, schemas and multiple calls within a round.

        Clamped at both ends, for the reasons `_TURN_SHARE_MAX_TOKENS` and
        `_TURN_SHARE_MIN_TOKENS` record.
        """
        share = self.resolve_context_budget() // _TURN_CONTRIBUTORS
        return max(_TURN_SHARE_MIN_TOKENS, min(_TURN_SHARE_MAX_TOKENS, share))

    def _search_allowance_chars(self) -> int:
        return self.resolve_turn_share() * 4

    def list_models(self) -> list[dict[str, str]]:
        """Return provider model IDs in a normalized shape for the settings UI."""
        response = self._client.with_options(timeout=10.0, max_retries=0).models.list()
        models: list[dict[str, str]] = []
        seen: set[str] = set()
        for item in response.data:
            metadata = self._model_metadata(item)
            model_id = str(
                metadata.get("id")
                or metadata.get("model")
                or metadata.get("name")
                or getattr(item, "id", "")
                or getattr(item, "model", "")
                or getattr(item, "name", "")
            ).strip()
            if not model_id or model_id in seen:
                continue
            seen.add(model_id)
            label = str(
                metadata.get("name")
                or metadata.get("display_name")
                or getattr(item, "name", "")
                or model_id
            ).strip()
            models.append({"id": model_id, "name": label or model_id})
        return sorted(models, key=lambda model: model["id"].lower())

    @staticmethod
    def _downgrade_structured_mode(mode: str) -> str:
        index = _STRUCTURED_MODES.index(mode)
        return _STRUCTURED_MODES[min(index + 1, len(_STRUCTURED_MODES) - 1)]

    def _build_completion_kwargs(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        model: str,
        json_schema: dict[str, Any] | None,
        mode: str,
    ) -> dict[str, Any]:
        system = system_prompt
        kwargs: dict[str, Any] = {
            "model": model,
        }
        if json_schema and mode == "json_schema":
            kwargs["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": "sbpeye_response",
                    "strict": True,
                    "schema": json_schema,
                },
            }
        elif json_schema and mode == "json_object":
            kwargs["response_format"] = {"type": "json_object"}
        elif json_schema:
            # Plain-text mode: no provider enforcement, so ask explicitly.
            system = (
                system_prompt
                + "\n\nRespond with only a single valid JSON object and no other text."
            )
        kwargs["messages"] = [
            {"role": "system", "content": system},
            {"role": "user", "content": user_prompt},
        ]
        return kwargs

    @staticmethod
    def _normalized_completion_response(response: Any) -> dict[str, Any]:
        """Return a stable view plus the provider's complete JSON when available."""
        raw = to_jsonable(response)
        choices = getattr(response, "choices", None) or []
        choice = choices[0] if choices else None
        message = getattr(choice, "message", None) if choice is not None else None
        tool_calls = getattr(message, "tool_calls", None) or [] if message else []
        usage = getattr(response, "usage", None)
        usage_data = to_jsonable(usage) if usage is not None else {}
        if not isinstance(usage_data, dict):
            usage_data = {}
        return {
            "id": getattr(response, "id", None),
            "model": getattr(response, "model", None),
            "content": getattr(message, "content", None) if message else None,
            "role": getattr(message, "role", None) if message else None,
            "tool_calls": to_jsonable(tool_calls),
            "finish_reason": getattr(choice, "finish_reason", None) if choice else None,
            "usage": usage_data,
            "raw": raw,
        }

    def _trace_stream(
        self,
        stream: Any,
        *,
        handle: Any,
        owns_trace: bool,
        context_token: Any,
        attempt_id: str,
        attempt_number: int | None,
        stage: str,
        started: float,
        http_requests: int,
    ):
        content_parts: list[str] = []
        tool_calls: dict[int, dict[str, Any]] = {}
        role: str | None = None
        finish_reason: str | None = None
        response_id: str | None = None
        response_model: str | None = None
        usage: dict[str, Any] = {}
        first_delta_ms: int | None = None
        try:
            for chunk in stream:
                response_id = getattr(chunk, "id", None) or response_id
                response_model = getattr(chunk, "model", None) or response_model
                chunk_usage = getattr(chunk, "usage", None)
                if chunk_usage is not None:
                    converted = to_jsonable(chunk_usage)
                    if isinstance(converted, dict):
                        usage = converted
                choices = getattr(chunk, "choices", None) or []
                for choice in choices:
                    finish_reason = getattr(choice, "finish_reason", None) or finish_reason
                    delta = getattr(choice, "delta", None)
                    if delta is None:
                        continue
                    role = getattr(delta, "role", None) or role
                    content = getattr(delta, "content", None)
                    if content:
                        content_parts.append(content)
                        if first_delta_ms is None:
                            first_delta_ms = round((time.monotonic() - started) * 1000)
                    for tc in getattr(delta, "tool_calls", None) or []:
                        index = int(getattr(tc, "index", 0) or 0)
                        item = tool_calls.setdefault(index, {
                            "id": "", "type": "function",
                            "function": {"name": "", "arguments": ""},
                        })
                        item["id"] = getattr(tc, "id", None) or item["id"]
                        item["type"] = getattr(tc, "type", None) or item["type"]
                        function = getattr(tc, "function", None)
                        if function:
                            item["function"]["name"] += getattr(function, "name", None) or ""
                            item["function"]["arguments"] += getattr(function, "arguments", None) or ""
                            if first_delta_ms is None:
                                first_delta_ms = round((time.monotonic() - started) * 1000)
                yield chunk
            elapsed = round((time.monotonic() - started) * 1000)
            emit_event("provider_response", {
                "id": response_id, "model": response_model, "role": role,
                "content": "".join(content_parts),
                "tool_calls": [tool_calls[key] for key in sorted(tool_calls)],
                "finish_reason": finish_reason, "usage": usage,
                "stream": True, "first_token_ms": first_delta_ms,
                "duration_ms": elapsed, "http_requests": http_requests,
            }, stage=stage, attempt_id=attempt_id, attempt_number=attempt_number,
               elapsed_ms=elapsed, handle=handle)
            close_implicit_trace(handle, owns_trace, context_token)
        except GeneratorExit as exc:
            elapsed = round((time.monotonic() - started) * 1000)
            emit_event("provider_response", {
                "content": "".join(content_parts), "stream": True,
                "abandoned": True, "duration_ms": elapsed, "http_requests": http_requests,
            }, stage=stage, attempt_id=attempt_id, attempt_number=attempt_number,
               elapsed_ms=elapsed, handle=handle)
            close_implicit_trace(handle, owns_trace, context_token, error=exc, cancelled=True)
            raise
        except BaseException as exc:
            elapsed = round((time.monotonic() - started) * 1000)
            emit_event("provider_error", {
                **exception_payload(exc), "duration_ms": elapsed, "http_requests": http_requests,
            }, stage=stage, attempt_id=attempt_id, attempt_number=attempt_number,
               elapsed_ms=elapsed, handle=handle)
            close_implicit_trace(handle, owns_trace, context_token, error=exc)
            raise

    def _create_traced_completion(
        self,
        *,
        stage: str,
        structured_mode: str | None = None,
        **kwargs: Any,
    ) -> Any:
        """The sole text-generation provider boundary in SBPEye."""
        if kwargs.get("stream") and self.config.provider in _STREAMED_USAGE_PROVIDERS:
            # A streamed answer reports its token counts only when asked.
            kwargs.setdefault("stream_options", {"include_usage": True})
        handle, owns_trace, context_token = ensure_implicit_trace(
            self.config.provider, str(kwargs.get("model") or "") or None
        )
        attempt_id = str(uuid.uuid4())
        attempt_number = emit_event("provider_request", {
            "provider": self.config.provider,
            "base_url": self.config.base_url,
            "structured_mode": structured_mode or "text",
            "kwargs": kwargs,
        }, stage=stage, attempt_id=attempt_id, handle=handle)
        started = time.monotonic()
        try:
            with watch_http_attempts(stage, attempt_id) as http:
                response = self._client.chat.completions.create(**kwargs)
        except BaseException as exc:
            elapsed = round((time.monotonic() - started) * 1000)
            emit_event("provider_error", {
                **exception_payload(exc), "duration_ms": elapsed, "http_requests": http["count"],
            }, stage=stage, attempt_id=attempt_id, attempt_number=attempt_number,
               elapsed_ms=elapsed, handle=handle)
            close_implicit_trace(handle, owns_trace, context_token, error=exc)
            raise
        if kwargs.get("stream"):
            return self._trace_stream(
                response, handle=handle, owns_trace=owns_trace,
                context_token=context_token, attempt_id=attempt_id,
                attempt_number=attempt_number, stage=stage, started=started,
                http_requests=http["count"],
            )
        elapsed = round((time.monotonic() - started) * 1000)
        normalized = self._normalized_completion_response(response)
        normalized["duration_ms"] = elapsed
        normalized["stream"] = False
        normalized["http_requests"] = http["count"]
        emit_event("provider_response", normalized, stage=stage,
                   attempt_id=attempt_id, attempt_number=attempt_number,
                   elapsed_ms=elapsed, handle=handle)
        close_implicit_trace(handle, owns_trace, context_token)
        return response

    @staticmethod
    def _read_stream(stream: Any) -> str:
        """The whole text of a streamed completion."""
        deadline = time.monotonic() + _GENERATION_CEILING_SECONDS
        parts: list[str] = []
        for chunk in stream:
            for choice in getattr(chunk, "choices", None) or []:
                parts.append(getattr(getattr(choice, "delta", None), "content", None) or "")
            if time.monotonic() > deadline:
                raise TimeoutError("The AI provider's answer did not end in time.")
        return "".join(parts)

    def _ocr_reasoning_kwargs(self) -> dict[str, Any]:
        effort = self.config.ocr_reasoning
        if not effort or self._ocr_reasoning_refused:
            return {}
        if self.config.provider == "openrouter":
            return {"extra_body": {"reasoning": (
                {"enabled": False} if effort == "off" else {"effort": effort})}}
        return {"reasoning_effort": "none" if effort == "off" else effort}

    def read_page_image(self, jpeg: bytes) -> str:
        """The text on a picture of one page, or "" when the page has none.

        Anything short of a whole answer raises: a cut-off page would pass for a complete
        one, and an empty answer for a blank page. Called from several threads (`ocr.py`).
        """
        picture = "data:image/jpeg;base64," + base64.b64encode(jpeg).decode("ascii")
        limit = "max_completion_tokens" if self.config.provider == "openai" else "max_tokens"
        request: dict[str, Any] = {
            "model": self.config.ocr_model,
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": OCR_PROMPT},
                {"type": "image_url", "image_url": {"url": picture}},
            ]}],
            limit: _OCR_MAX_TOKENS,
        }
        with trace_operation(
            "ocr.page", "ocr", provider=self.config.provider, model=self.config.ocr_model,
        ):
            reasoning = self._ocr_reasoning_kwargs()
            try:
                stream = self._create_traced_completion(stage="ocr", stream=True, **request, **reasoning)
            except Exception as exc:
                if not reasoning or _status_code(exc) not in {400, 422} or "reason" not in str(exc).lower():
                    raise
                # Some models cannot have it turned off, others have none to turn down.
                self._ocr_reasoning_refused = True
                stream = self._create_traced_completion(stage="ocr", stream=True, **request)
            deadline = time.monotonic() + _OCR_PAGE_SECONDS
            parts: list[str] = []
            finish = None
            for chunk in stream:
                for choice in getattr(chunk, "choices", None) or []:
                    parts.append(getattr(getattr(choice, "delta", None), "content", None) or "")
                    finish = getattr(choice, "finish_reason", None) or finish
                if time.monotonic() > deadline:
                    raise TimeoutError("The AI provider's answer did not end in time.")
        if finish in {"length", "content_filter", "error"}:
            raise ProviderResponseError(
                "The answer was cut off at the length limit." if finish == "length"
                else f"The answer was stopped by the provider ({finish}).")
        text = "".join(parts).strip()
        if not text:
            raise _empty_response_error(self.config.provider, self.config.ocr_model)
        if fenced := _FENCE_RE.match(text):
            text = fenced.group(1).strip()
        return "" if _NO_TEXT_RE.fullmatch(text) else text

    def _complete(
        self,
        system_prompt: str,
        user_prompt: str,
        model: str = "",
        json_schema: dict[str, Any] | None = None,
        disable_reasoning: bool = False,
    ) -> str:
        with trace_operation(
            "implicit.completion", "implicit", provider=self.config.provider,
            model=model or self.config.model,
        ):
            return self._complete_impl(
                system_prompt, user_prompt, model=model,
                json_schema=json_schema, disable_reasoning=disable_reasoning,
            )

    def _complete_impl(
        self,
        system_prompt: str,
        user_prompt: str,
        model: str = "",
        json_schema: dict[str, Any] | None = None,
        disable_reasoning: bool = False,
    ) -> str:
        model = model or self.config.model
        empty_responses = 0
        while True:
            mode = self._structured_mode if json_schema else "text"
            kwargs = self._build_completion_kwargs(
                system_prompt,
                user_prompt,
                model=model,
                json_schema=json_schema,
                mode=mode,
            )
            if disable_reasoning and model not in self._reasoning_off_refused:
                if self.config.provider == "openrouter":
                    kwargs["extra_body"] = {"reasoning": {"enabled": False}}
                elif self.config.provider == "openai":
                    kwargs["reasoning_effort"] = "none"
            try:
                content = self._read_stream(self._create_traced_completion(
                    stage="completion", structured_mode=mode, stream=True, **kwargs
                ))
            except Exception as exc:
                if (("reasoning_effort" in kwargs or "reasoning" in kwargs.get("extra_body", {}))
                        and _status_code(exc) in {400, 422} and "reasoning" in str(exc).lower()):
                    # Retry the same structured mode once without the unsupported option.
                    self._reasoning_off_refused.add(model)
                    emit_event("retry", {"reason": "reasoning_off_unsupported"}, stage="completion")
                    continue
                if json_schema and mode != "text" and _is_response_format_error(exc):
                    # Provider rejected this structured-output tier; drop down and
                    # cache so the rest of the run skips the dead mode.
                    new_mode = self._downgrade_structured_mode(mode)
                    emit_event("structured_mode_changed", {
                        "old_mode": mode, "new_mode": new_mode,
                        "reason": "provider_rejection",
                    }, stage="completion")
                    emit_event("retry", {
                        "reason": "response_format_rejected", "retry_tier": new_mode,
                    }, stage="completion")
                    self._structured_mode = new_mode
                    continue
                raise

            if content:
                return content

            # Retry the *same* tier rather than downgrading. The tier cache is a
            # one-way ratchet, so feeding an intermittent fault into it would strand
            # the client in a weaker mode for the rest of the process on evidence that
            # says nothing about what the model supports.
            empty_responses += 1
            emit_event("retry", {
                "reason": "empty_completion", "attempt": empty_responses,
                "retry_tier": mode,
            }, stage="completion")
            if empty_responses > _EMPTY_RESPONSE_RETRIES:
                raise _empty_response_error(
                    self.config.provider,
                    model,
                    f"{empty_responses} attempts, mode={mode}",
                )

    def _complete_json(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        json_schema: dict[str, Any],
        disable_reasoning: bool = False,
    ) -> str:
        with trace_operation(
            "implicit.completion", "implicit", provider=self.config.provider,
            model=self.config.model,
        ):
            return self._complete_json_impl(
                system_prompt, user_prompt, json_schema=json_schema, disable_reasoning=disable_reasoning,
            )

    def _complete_json_impl(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        json_schema: dict[str, Any],
        disable_reasoning: bool = False,
    ) -> str:
        """Complete and return text that parses as a JSON object.

        Beyond the API-error downgrade in :meth:`_complete`, this handles models
        that accept the structured-output request but answer with prose anyway:
        on an unparseable result it downgrades the cached mode and retries once.
        """
        raw = self._complete(
            system_prompt, user_prompt, json_schema=json_schema, disable_reasoning=disable_reasoning
        )
        try:
            self._parse_json_object(raw)
            return raw
        except ValueError as exc:
            emit_event("parse_error", {
                "parser": "json_object", "error": str(exc),
            }, stage="structured_output")
            if self._structured_mode == "text":
                return raw
            old_mode = self._structured_mode
            self._structured_mode = self._downgrade_structured_mode(old_mode)
            emit_event("structured_mode_changed", {
                "old_mode": old_mode, "new_mode": self._structured_mode,
                "reason": "invalid_json",
            }, stage="structured_output")
            emit_event("retry", {
                "reason": "invalid_json", "retry_tier": self._structured_mode,
            }, stage="structured_output")
            return self._complete(
                system_prompt, user_prompt, json_schema=json_schema, disable_reasoning=disable_reasoning
            )

    def _complete_chat(self, messages: list[dict[str, str]], model: str = "") -> str:
        model = model or self.config.effective_chat_model
        response = self._create_traced_completion(
            stage="chat.helper",
            model=model,
            messages=messages,
        )
        content = _first_choice_content(response)
        if content is None:
            raise _empty_response_error(self.config.provider, model)
        return content

    @staticmethod
    def _is_tool_choice_none_error(exc: Exception) -> bool:
        return "Tool choice is none, but model called a tool" in str(exc)

    @staticmethod
    def _tool_iteration_limit_message() -> str:
        return (
            "I could not complete the answer because the model kept requesting "
            "additional database tool calls after the lookup limit was reached. "
            "Please retry the question, or narrow it to the selected circulars."
        )

    def _synthesis_evidence_budget(self) -> int:
        """Characters of tool results the final synthesis step may carry.

        This used to be ``max(4000, max_context_tokens * 4)``, which was wrong at both
        ends. `max_context_tokens` is not a context window: `_truncate_context` clips a
        single document's *characters* with it, and `laws_ai` already notes the unit
        mismatch as pre-existing. Its 4,000 default belongs to that meaning; read as a
        token window it allowed 16,000 characters of evidence for a whole turn, which is
        what the 2026-08-23 round ran with — a ten-lookup turn got one lookup. And where
        a real window *had* been detected the same expression handed the entire window to
        tool results, leaving nothing for the system prompt, the conversation or the
        answer.

        `resolve_context_budget` is the existing answer to both: it takes the provider's
        reported window where there is one, falls back to a per-provider default, and
        reserves `_CONTEXT_INPUT_FRACTION` of it for input. Reusing it makes the budget
        scale with the model instead of with a placeholder, and keeps a genuinely small
        local model (LM Studio's 8,192) safe without a special case.

        Roughly, in characters: LM Studio 19k, OpenRouter 78k, OpenAI 307k, Gemini 2.4M —
        against 16k for every one of them before. It is a ceiling, not a target; a turn
        that gathered less sends less.
        """
        return max(_SYNTHESIS_MIN_EVIDENCE_CHARS, self.resolve_context_budget() * 4)

    _fair_shares = staticmethod(fair_shares)

    @staticmethod
    def _tool_result_sections(full_messages: list[dict[str, Any]]) -> list[tuple[str, str]]:
        """Every tool result of the turn as ``(label, content)``, in call order.

        The label names the tool and the arguments it was called with. Without it the
        synthesis prompt is a run of unattributed JSON blobs, and a model asked to weigh
        a broad first search against a narrow fifth one cannot tell which is which.

        The tool message on the wire carries only `tool_call_id`, so the name is
        recovered from the assistant turn that requested it.
        """
        names: dict[str, str] = {}
        for item in full_messages:
            for call in item.get("tool_calls") or []:
                function = call.get("function") or {}
                arguments = function.get("arguments")
                if not isinstance(arguments, str):
                    arguments = json.dumps(arguments, ensure_ascii=False) if arguments else ""
                names[call.get("id")] = (
                    f"{function.get('name') or 'tool'}({arguments[:160]})"
                )

        sections: list[tuple[str, str]] = []
        for item in full_messages:
            if item.get("role") != "tool":
                continue
            content = str(item.get("content") or "")
            if content:
                sections.append((names.get(item.get("tool_call_id"), "tool"), content))
        return sections

    def _tool_result_synthesis_messages(
        self,
        messages: list[dict[str, str]],
        full_messages: list[dict[str, Any]],
        circulars_context: str | None,
    ) -> list[dict[str, str]]:
        """Rebuild the turn for a final, tool-free answer.

        The budget is shared, not served first-come. It used to be spent in call order
        with no per-result bound, so the first tool result could take all of it and the
        loop then `break`; measured on chat session `9f5724b0` (benchmark P15, run 2),
        ten tool calls produced exactly one section of 16,000 characters, clipped
        mid-JSON, and the other nine never reached the model. The fifth of those nine had
        returned the State Bank of Pakistan Act — the one document that could answer the
        question — and the answer went out saying the Act was "not among the provided
        sources". Run 1 of the same question differed only in which tool the model
        happened to call first.

        So every result now gets a fair share of the window, what is clipped is marked as
        clipped, and the system prompt is told when the evidence in front of it is
        partial. An answer built on a truncated record is not automatically wrong; one
        that cannot tell it is reading a truncated record has no way to say so.
        """
        sections = self._tool_result_sections(full_messages)
        no_context = "No selected circular context was provided."
        instructions = (
            "You are an expert assistant for SBP circulars and regulations. "
            "No tools are available in this step. Answer using only the selected "
            "context and source material below.\n\n"
            f"{_CITATION_RULES}\n\n{_CHART_RULES}\n\n{_FIGURE_RULES}\n\n{_ANSWER_CONTRACT}"
        )
        warning = (
            "\n\nSome extracts below were too long to include whole and are marked "
            "where they were clipped. If the answer depends on a clipped part, identify "
            "the source and say you could not see all of it. Do not guess at clipped content."
        )
        selected = circulars_context or no_context
        context = (_SYNTHESIS_FRAMING.format(context=selected) if sections
                   else "Selected circular context:\n\n" + selected)

        def render(history, available):
            shares = self._fair_shares([len(text) for _, text in sections], available)
            clipped = False
            results = []
            for (label, text), share in zip(sections, shares):
                body = text[:share]
                if share < len(text):
                    clipped = True
                    body += f"\n… [clipped: {len(text) - share} characters of this result are not shown]"
                results.append(f"Result of {label}:\n{body}")
            return [
                {"role": "system", "content": instructions + (warning if clipped else "")},
                *history,
                {"role": "user", "content": context + "\n\n".join(results)},
            ]

        # Reserve actual framing and clip markers before keeping older exchanges.
        # Selected evidence costs space again because it is sent again.
        capacity = self._synthesis_evidence_budget()
        remaining = capacity - request_size(render([], 0))
        reserve = min(max(remaining // 2, 0), sum(len(text) for _, text in sections))
        try:
            history = recent_history(messages, remaining - reserve)
        except InputTooLarge:
            history = recent_history(messages, remaining)
        available = capacity - request_size(render(history, 0))
        if available < 0:
            raise InputTooLarge("Insufficient space for the synthesis instructions.")
        # JSON escaping can expand the raw strings. Re-share any reduction fairly.
        while True:
            result = render(history, available)
            excess = request_size(result) - capacity
            if excess <= 0:
                return result
            # Scale down by the actual expansion ratio, including escaped JSON.
            # Removing the entire excess can discard all evidence for quoted text.
            available = available * available // (available + excess)

    _chat_system_prompt = staticmethod(chat_system_prompt)

    def _chat_full_messages(
        self,
        messages: list[dict[str, str]],
        circulars_context: str | None,
        selected_circular_ids: list[str] | None,
        handles: CitationHandles | None = None,
        offers_economic_data: bool = False,
    ) -> list[dict]:
        """Prepend the (context-aware) system prompt to the conversation.

        Given a handle map, the selected-circular context and every replayed assistant
        turn are rewritten so the model sees short handles instead of ids. Rewriting the
        history is not optional: answers are persisted with real tokens and the routes
        rebuild the conversation from those rows, so a turn-scoped map alone would leave
        the model reading uuids off its own transcript from the second turn onward.
        """
        if handles is not None:
            handles.pages.read(circulars_context)
            circulars_context = handles.to_handles(circulars_context)
            messages = _messages_with_handles(messages, handles)
        system_prompt = self._chat_system_prompt(
            circulars_context if selected_circular_ids or self.selected_law_ids else None,
            offers_economic_data=offers_economic_data,
        )
        return [{"role": "system", "content": system_prompt}] + messages

    def _note_round_result(self, name: str, result: str) -> None:
        """Record what one tool result contributes to C6's evidence state.

        Read from the result as the tool built it — real citation tokens, before the
        rewrite to handles. `search_corpus` and the drill-in tools are accounted by the
        ledgers they write; every other tool (values, latest, tags, inventory, circular
        details) writes none, so the documents its result cites stand in. Search is left
        out of that on purpose: its rows name amenders, withdrawn matches and referenced
        laws as pointers, which would read as new evidence on every call.
        """
        try:
            payload = json.loads(result)
        except (TypeError, ValueError):
            payload = None
        if isinstance(payload, dict) and payload.get("error"):
            self._round_failed = True
        if name != "search_corpus":
            documents = {
                (match.group(1), match.group(2).strip())
                for match in TOKEN_PATTERN.finditer(result or "")
            }
            self._result_documents.update(documents)
            if name in LISTING_TOOLS:
                self._listed_documents.update(documents)
        if name == "get_economic_data" and isinstance(payload, dict):
            # Figures carry no citation, so each stands as its own evidence. The period is
            # part of it: the same rate asked for over last year is something new.
            for row in payload.get("results") or []:
                period = row.get("history") or {}
                self._result_documents.add(("economic_data", "|".join(str(part) for part in (
                    row.get("id"), row.get("as_of"), period.get("first"), period.get("last"),
                    period.get("from"), period.get("to")))))
        if name == "analyze_economic_data" and isinstance(payload, dict) and not payload.get("error"):
            # The whole result: one over other dates, series or lags is something new.
            self._result_documents.add((
                "economic_analysis", hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()))

    def place_citations(self, answer: str) -> str:
        """The finished answer with a page on each citation whose page is clear."""
        return self._turn_handles.pages.complete(answer) if self._turn_handles else answer

    def draw_charts(self, answer: str, db: Session) -> str:
        """The finished answer with its charts and key figures checked against what this turn was given.

        A message that made tool calls is the model's own words, so a figure in one proves
        nothing. An earlier answer does count: "chart those" is a fair follow-up.
        """
        given = [str(message.get("content") or "") for message in self._turn_messages
                 if not message.get("tool_calls")]
        return resolve_figures(resolve_charts(answer, db, given), given)

    def verify_answer(
        self, answer: str, db: Session, selected_circular_ids: list[str] | None = None,
    ) -> list[dict]:
        """R6, warn-only: the grounding and supersession warnings for a finished answer.

        Called by the chat routes on the text they save — for a streamed turn that is the
        segment after the last tool call, not the narration before it — using the ledgers
        this client kept while the turn ran, so it must be the turn's own client. Never
        alters the answer, and never raises: a check that fails is logged and reports
        nothing, because an unverified answer is still an answer.
        """
        try:
            warnings = check_answer(
                answer, db,
                sent_text_keys=self._sent_text_keys,
                sent_passages=self._sent_passages,
                listed_documents=self._listed_documents,
                selected_ids=[
                    *(selected_circular_ids or ()),
                    *(part.id for law in attached_laws(db, self.selected_law_ids) for part in law_with_parts(law)),
                ],
            )
        except Exception as exc:
            emit_event("verification_failed", exception_payload(exc), stage="chat.verify")
            return []
        emit_event("verification", {
            "grounding": sum(item["check"] == "grounding" for item in warnings),
            "supersession": sum(item["check"] == "supersession" for item in warnings),
            "warnings": warnings,
        }, stage="chat.verify")
        return warnings

    def _evidence_state(self) -> frozenset:
        """Everything the turn has put in front of the model, as one comparable value.

        Documents and the text keys they carried (`_sent_text_keys`, C1a), passages by
        index id (`_sent_passages`, C12/C5), and the documents cited by tools that keep
        no ledger. Taken before a round (`_begin_round`) and compared after it.
        """
        return frozenset(
            [("doc", doc) for doc in self._sent_text_keys]
            + [("text", doc, key) for doc, keys in self._sent_text_keys.items() for key in keys]
            + [("chunk", key) for keys in self._sent_passages.values() for key in keys]
            + [("cited", *doc) for doc in self._result_documents]
        )

    def _round_added_nothing(self, before: frozenset, iteration: int) -> bool:
        """C6: end the tool loop when a round put nothing new in front of the model.

        `CHAT_CONTEXT_PLAN.md` §5.6. Measured before it: 15% of tool calls returned only
        documents already seen, and two thirds of turns ran four or five rounds; on the
        worked example iterations 3, 4 and 5 produced nothing new. With C1a/C12/C5 a
        repeat now *costs* little, but it still costs a round trip, and a model that got
        nothing from a round tends to try again. In the 2026-09-26 round P01 and P02 hit
        the ceiling after repeated reads of one regulation.

        Three conditions keep it from ending a turn that is still going somewhere:

        - **Something has been found.** A turn whose searches have all come back empty is
          still looking, and rephrasing is exactly what it should do next.
        - **No call in the round failed.** A failed call — an ambiguous reference, a
          circular not found — is the model's cue to correct an argument, as P02 did
          after its handle was misread; stopping there would answer from the mistake.
        - **It is not the last round anyway.** The loop's own ceiling already ends there,
          and recording that as an early stop would count it twice.

        Ending means the existing final synthesis, not a tool-less continuation of the
        conversation: that was the design before `29386e5`, and models kept calling
        tools with `tool_choice="none"` until the provider refused the request.
        """
        after = self._evidence_state()
        if after != before or not after or self._round_failed:
            return False
        if iteration + 1 >= _MAX_TOOL_ITERATIONS:
            return False
        emit_event("early_stop", {
            "reason": "no_new_evidence",
            "iteration": iteration + 1,
            "evidence_items": len(after),
        }, stage="chat.tools")
        return True

    def _begin_round(self) -> frozenset:
        """Start a tool round: clear its failure flag, return the evidence state before it."""
        self._round_failed = False
        self._turn_round += 1
        return self._evidence_state()

    def _record_step(self, step: dict) -> None:
        """Keep a step with the message, marked with the round it ran in.

        A round can hold several calls, so the number of steps does not say how many rounds
        a turn took. A step in round `_MAX_TOOL_ITERATIONS` means the turn used them all,
        which is otherwise known only from a trace, and tracing is usually off.
        """
        if self._turn_round:
            step["round"] = self._turn_round
        self._turn_steps.append(step)

    def _apply_tool_calls(
        self,
        full_messages: list[dict],
        assistant_content: str,
        tool_call_dicts: list[dict],
        db: Session,
        selected_circular_ids: list[str] | None,
        handles: CitationHandles | None = None,
    ) -> None:
        """Record the assistant's tool requests, run each tool, and append its result.

        `tool_call_dicts` are normalized to the OpenAI on-the-wire shape so the streaming
        and non-streaming paths share this loop.
        """
        full_messages.append({
            "role": "assistant",
            "content": assistant_content,
            "tool_calls": tool_call_dicts,
        })
        user_query = next(
            (
                str(item.get("content") or "")
                for item in reversed(full_messages)
                if item.get("role") == "user"
            ),
            "",
        )
        for tc in tool_call_dicts:
            self._check_stopped()
            emit_event("tool_request", {
                "round": self._turn_round,
                "tool_call_id": tc.get("id"),
                "name": (tc.get("function") or {}).get("name"),
                "raw_arguments": (tc.get("function") or {}).get("arguments"),
            }, stage="chat.tools")
            tool_started = time.monotonic()
            try:
                args = json.loads(tc["function"]["arguments"])
            except json.JSONDecodeError as exc:
                args = {}
                emit_event("parse_error", {
                    "parser": "tool_arguments", "tool_call_id": tc.get("id"),
                    "error": str(exc),
                }, stage="chat.tools")
            try:
                result = self._execute_tool(
                    tc["function"]["name"], args, db,
                    selected_circular_ids, user_query,
                )
                # Digested from the payload as the tools built it, before the rewrite
                # below: the step is read by a person, and a person needs the real
                # citation tokens the UI resolves, not the model's handles.
                self._record_step(build_step(
                    tc["function"]["name"], args, result,
                    label=tool_activity_label(tc["function"]["name"]),
                    elapsed_ms=round((time.monotonic() - tool_started) * 1000),
                ))
                self._note_round_result(tc["function"]["name"], result)
                if handles is not None:
                    handles.pages.read(result)
                    # Recorded post-rewrite so the trace shows what the model was
                    # actually handed, handles and all.
                    result = handles.to_handles(result)
                emit_event("tool_result", {
                    "round": self._turn_round,
                    "tool_call_id": tc.get("id"), "name": tc["function"]["name"],
                    "arguments": args, "result": result, "success": True,
                }, stage="chat.tools", elapsed_ms=round((time.monotonic() - tool_started) * 1000))
            except Exception as exc:
                emit_event("tool_result", {
                    "round": self._turn_round,
                    "tool_call_id": tc.get("id"), "name": tc["function"]["name"],
                    "arguments": args, "success": False, "error": exception_payload(exc),
                }, stage="chat.tools", elapsed_ms=round((time.monotonic() - tool_started) * 1000))
                # A turn that dies here still persists what it managed to answer, so
                # the step that killed it belongs in the record beside the rest.
                self._record_step(failed_step(
                    tc["function"]["name"], args,
                    label=tool_activity_label(tc["function"]["name"]),
                    error=str(exc) or exc.__class__.__name__,
                    elapsed_ms=round((time.monotonic() - tool_started) * 1000),
                ))
                raise
            full_messages.append({
                "role": "tool",
                "tool_call_id": tc["id"],
                "content": result,
            })

    def chat(
        self,
        messages: list[dict[str, str]],
        db: Session,
        circulars_context: str | None = None,
        selected_circular_ids: list[str] | None = None,
        earlier_steps: list[list[dict]] | None = None,
    ) -> str:
        with trace_operation(
            "chat.turn", "implicit", provider=self.config.provider,
            model=self.config.effective_chat_model,
        ):
            return self._chat_impl(
                messages, db, circulars_context, selected_circular_ids, earlier_steps
            )

    @staticmethod
    def _release_chat_reads(db):
        # Only HTTP chat owns a dedicated read-only session. Library callers
        # may have pending writes or an outer transaction that must survive.
        if isinstance(db, Session) and db.info.get("chat_read_only"):
            db.rollback()

    def _add_research_note(self, full_messages, turn_tools, handles, earlier_steps) -> None:
        """Tell a follow-up question where the earlier answers read (`chat_memory`).

        In the system prompt rather than the transcript: inside an earlier answer the model
        would copy its format into the next one, and beside the question it would become
        part of the query the tools fall back to. It takes at most a quarter of what the
        question leaves free, so on a small model it gives way before the history does.
        Its handles are minted last, so it never changes one the transcript already uses.
        """
        if not earlier_steps:
            return
        free = (
            self.resolve_context_budget() * 4
            - request_size(full_messages[:1], turn_tools)
            - encoded_size(full_messages[-1])
        )
        note = research_note(earlier_steps, min(MAX_NOTE_CHARS, free // 4))
        if not note:
            return
        full_messages[0] = {
            **full_messages[0],
            "content": f"{full_messages[0]['content']}\n\n{handles.to_handles(note)}",
        }
        emit_event("earlier_research", {"note": note}, stage="chat.context")

    def _start_chat_turn(self, messages, db, circulars_context, selected_circular_ids,
                         earlier_steps=None):
        handles = CitationHandles()
        # One turn, one ledger. `AIClient` is built per request so this is already empty,
        # but the reset states the scope rather than relying on the caller's lifecycle.
        self._sent_text_keys = {}
        self._sent_passages = {}
        self._turn_handles = handles
        self._result_documents = set()
        self._listed_documents = set()
        self._turn_steps = []
        self._turn_round = 0
        # Once per turn: the values gate is a query, and the offer must not change mid-turn.
        turn_tools = tools_for_turn([*(selected_circular_ids or ()), *self.selected_law_ids], db)
        self._release_chat_reads(db)
        full_messages = self._chat_full_messages(
            messages, circulars_context, selected_circular_ids, handles,
            offers_economic_data=any(
                tool["function"]["name"] == "get_economic_data" for tool in turn_tools),
        )

        self._add_research_note(full_messages, turn_tools, handles, earlier_steps)
        # The loop appends to this list, so after the turn it is everything the model was given.
        self._turn_messages = full_messages
        budget = TurnBudget(full_messages, turn_tools, self.resolve_context_budget() * 4)
        if len(full_messages) - 1 < len(messages):
            emit_event("history_trimmed", {"omitted": len(messages) + 1 - len(full_messages)}, stage="chat")
        return handles, turn_tools, full_messages, budget

    def _chat_impl(
        self,
        messages: list[dict[str, str]],
        db: Session,
        circulars_context: str | None = None,
        selected_circular_ids: list[str] | None = None,
        earlier_steps: list[list[dict]] | None = None,
    ) -> str:
        handles, turn_tools, full_messages, budget = self._start_chat_turn(
            messages, db, circulars_context, selected_circular_ids, earlier_steps
        )

        for iteration in range(_MAX_TOOL_ITERATIONS):
            response = self._create_traced_completion(
                stage=f"chat.iteration.{iteration + 1}",
                model=self.config.effective_chat_model,
                messages=full_messages,
                tools=turn_tools,
                tool_choice="auto",
            )

            msg = _first_choice_message(response)
            if msg is None:
                # Raised, not swallowed: the chat routes already funnel exceptions
                # through friendly_chat_error, so this reaches the user as a clear
                # "try again" rather than as an empty assistant turn that looks like
                # the model chose to say nothing.
                raise _empty_response_error(
                    self.config.provider, self.config.effective_chat_model
                )

            if not msg.tool_calls:
                return _expanded_answer(msg.content or "", handles)

            before = self._begin_round()
            self._apply_tool_calls(
                full_messages,
                msg.content or "",
                [
                    {
                        "id": tc.id,
                        "type": "function",
                        "function": {
                            "name": tc.function.name,
                            "arguments": tc.function.arguments,
                        },
                    }
                    for tc in msg.tool_calls
                ],
                db,
                selected_circular_ids,
                handles,
            )
            self._release_chat_reads(db)
            if not budget.charge(full_messages):
                emit_event("early_stop", {"reason": "input_budget", "iteration": iteration + 1},
                           stage="chat.tools")
                break
            if self._round_added_nothing(before, iteration):
                break

        # Fallback if max iterations reached, or C6 ended the loop early. Use a fresh synthesis prompt so
        # models that keep requesting tools do not see prior tool-call messages.
        synthesis_messages = self._tool_result_synthesis_messages(
            _messages_with_handles(messages, handles),
            full_messages,
            handles.to_handles(circulars_context),
        )
        try:
            final_response = self._create_traced_completion(
                stage="chat.final_synthesis",
                model=self.config.effective_chat_model,
                messages=synthesis_messages,
            )
        except APIError as exc:
            if self._is_tool_choice_none_error(exc):
                return self._tool_iteration_limit_message()
            raise
        content = _first_choice_content(final_response)
        if content is None:
            raise _empty_response_error(
                self.config.provider, self.config.effective_chat_model
            )
        return _expanded_answer(content, handles)

    def stream_chat(
        self,
        messages: list[dict[str, str]],
        db: Session,
        circulars_context: str | None = None,
        selected_circular_ids: list[str] | None = None,
        earlier_steps: list[list[dict]] | None = None,
    ):
        # Pinned to one context so the trace opened below — and any trace the
        # caller already opened around this loop — stays current across every
        # resumption of the stream, whichever thread drives it.
        yield from bind_context(
            self._stream_chat_traced(
                messages, db, circulars_context, selected_circular_ids, earlier_steps
            )
        )

    def _stream_chat_traced(
        self,
        messages: list[dict[str, str]],
        db: Session,
        circulars_context: str | None = None,
        selected_circular_ids: list[str] | None = None,
        earlier_steps: list[list[dict]] | None = None,
    ):
        with trace_operation(
            "chat.turn", "implicit", provider=self.config.provider,
            model=self.config.effective_chat_model,
        ) as trace:
            stream = self._stream_chat_impl(
                messages, db, circulars_context, selected_circular_ids, earlier_steps
            )

            if trace is None:
                yield from stream
                return
            # A later tools marker reclassifies the preceding prose as a research
            # note. Only the last segment becomes the saved answer.
            first_text = first_answer = None
            for chunk in stream:
                if isinstance(chunk, dict) and chunk.get("phase") == "tools":
                    first_answer = None
                elif first_answer is None and isinstance(chunk, str) and chunk.strip():
                    first_answer = round((time.monotonic() - trace.started_monotonic) * 1000)
                    if first_text is None:
                        first_text = first_answer
                yield chunk
            emit_event("chat_timing", {
                "first_text_ms": first_text, "first_answer_ms": first_answer,
                "tool_rounds": self._turn_round,
            }, stage="chat.stream")

    def _check_stopped(self) -> None:
        if self.stop_requested is not None and self.stop_requested.is_set():
            raise TurnStopped

    def _stream_chat_impl(
        self,
        messages: list[dict[str, str]],
        db: Session,
        circulars_context: str | None = None,
        selected_circular_ids: list[str] | None = None,
        earlier_steps: list[list[dict]] | None = None,
    ):
        handles, turn_tools, full_messages, budget = self._start_chat_turn(
            messages, db, circulars_context, selected_circular_ids, earlier_steps
        )

        for iteration in range(_MAX_TOOL_ITERATIONS):
            self._check_stopped()
            yield {"phase": "thinking"}
            stream = self._create_traced_completion(
                stage=f"chat.iteration.{iteration + 1}",
                model=self.config.effective_chat_model,
                messages=full_messages,
                tools=turn_tools,
                tool_choice="auto",
                stream=True,
            )

            content_parts: list[str] = []
            tool_calls: dict[int, dict] = {}
            saw_choice = False
            # Deltas split a citation anywhere, so what reaches the client is the
            # expander's output rather than the provider's — the route downstream
            # persists exactly the text the reader saw, with real tokens in it.
            expander = StreamExpander(handles)

            for chunk in stream:
                # A reasoning model can think for minutes without a word to pass on.
                self._check_stopped()
                if not chunk.choices:
                    continue
                saw_choice = True
                delta = chunk.choices[0].delta
                if delta.content:
                    content_parts.append(delta.content)
                    ready = expander.feed(delta.content)
                    if ready:
                        yield ready

                for tc in delta.tool_calls or []:
                    index = tc.index
                    item = tool_calls.setdefault(
                        index,
                        {"id": "", "type": "function", "function": {"name": "", "arguments": ""}},
                    )
                    if tc.id:
                        item["id"] = tc.id
                    if tc.type:
                        item["type"] = tc.type
                    if tc.function:
                        if tc.function.name:
                            item["function"]["name"] += tc.function.name
                        if tc.function.arguments:
                            item["function"]["arguments"] += tc.function.arguments

            # An empty `choices` on an individual chunk is normal framing and is skipped
            # above. A whole stream without a single one is the streaming form of the
            # empty-body fault, and would otherwise end the turn silently — the user
            # sees a blank answer and no reason for it. Only status markers have been
            # yielded so far, never assistant text, so the route's handler turns this
            # into an error event rather than truncating a half-written reply.
            if not saw_choice:
                raise _empty_response_error(
                    self.config.provider, self.config.effective_chat_model, "streamed"
                )

            trailing = expander.close()
            if trailing:
                yield trailing
            _report_dropped_citations(handles)

            if not tool_calls:
                return

            ordered_calls = [tool_calls[index] for index in sorted(tool_calls)]
            yield {
                "phase": "tools",
                "tools": [
                    tool_activity_label(call["function"]["name"])
                    for call in ordered_calls
                ],
                # Where this round's calls will land in `turn_steps`. The narration
                # that belongs to them is assembled by the route from streamed tokens
                # and cannot be passed down here, so the route is told which steps to
                # attach it to instead. Read before `_apply_tool_calls` runs, so it is
                # the index of the round's first call.
                "step_offset": len(self._turn_steps),
            }

            before = self._begin_round()
            self._apply_tool_calls(
                full_messages,
                "".join(content_parts),
                ordered_calls,
                db,
                selected_circular_ids,
                handles,
            )
            self._release_chat_reads(db)
            if not budget.charge(full_messages):
                emit_event("early_stop", {"reason": "input_budget", "iteration": iteration + 1},
                           stage="chat.tools")
                break
            if self._round_added_nothing(before, iteration):
                break

        yield {"phase": "thinking"}
        synthesis_messages = self._tool_result_synthesis_messages(
            _messages_with_handles(messages, handles),
            full_messages,
            handles.to_handles(circulars_context),
        )
        try:
            final_stream = self._create_traced_completion(
                stage="chat.final_synthesis",
                model=self.config.effective_chat_model,
                messages=synthesis_messages,
                stream=True,
            )
            final_expander = StreamExpander(handles)
            for chunk in final_stream:
                self._check_stopped()
                if not chunk.choices:
                    continue
                content = chunk.choices[0].delta.content
                if content:
                    ready = final_expander.feed(content)
                    if ready:
                        yield ready
            trailing = final_expander.close()
            if trailing:
                yield trailing
            _report_dropped_citations(handles)
        except APIError as exc:
            if self._is_tool_choice_none_error(exc):
                yield self._tool_iteration_limit_message()
                return
            raise

    def check_availability(self) -> dict:
        """Lightweight reachability/auth probe for the configured provider.

        Uses ``models.list()`` (with a short timeout and no retries) so it does
        not consume chat tokens or count against tight generation rate limits.
        Returns a coarse state the sidebar can render without exposing raw
        provider payloads.
        """
        try:
            self._client.with_options(timeout=5.0, max_retries=0).models.list()
        except Exception as exc:
            state, detail = classify_provider_state(exc)
            return {
                "available": False,
                "state": state,
                "detail": detail,
                "provider": self.config.provider,
                "model": self.config.effective_chat_model,
            }
        return {
            "available": True,
            "state": "online",
            "detail": "Backend reachable",
            "provider": self.config.provider,
            "model": self.config.effective_chat_model,
        }

    def test_connection(self) -> dict:
        with trace_operation(
            "settings.connection_test", "connection_test",
            provider=self.config.provider, model=self.config.model,
        ) as trace:
            result = self._test_connection_impl()
            emit_event("normalized_result", result, stage="settings.connection_test")
            if not result.get("success"):
                finish_trace(
                    trace, "failed",
                    RuntimeError(str(result.get("error") or "Connection test failed")),
                )
            return result

    def _test_connection_impl(self) -> dict:
        try:
            response = self._create_traced_completion(
                stage="settings.connection_test",
                model=self.config.model,
                messages=[{"role": "user", "content": "Say 'Connection successful.'"}],
                max_tokens=10,
            )
            content = _first_choice_content(response)
            if content is None:
                # Reaching the provider but getting nothing back is a failed connection
                # test, not a successful one with an empty string.
                return {
                    "success": False,
                    "error": str(
                        _empty_response_error(self.config.provider, self.config.model)
                    ),
                }
            return {"success": True, "response": content}
        except Exception as e:
            return {"success": False, "error": str(e)}


def get_ai_client(db=None) -> AIClient:
    """Build a client from the stored provider settings, falling back to the environment.

    `db` is accepted but no longer read: `settings` moved to the runtime-state database,
    while most of the seventeen call sites hold a corpus session. Rather than thread a
    second session through all of them, the config is read from its own short-lived app
    session here. The parameter stays so those call sites — and the tests that stub this
    function — are unaffected.
    """
    session = AppSessionLocal()
    try:
        config = AIConfig.from_db(session)
    finally:
        session.close()
    if config is None:
        config = AIConfig.from_env()
    return AIClient(config)


def get_ai_client_for_user(user) -> AIClient:
    """The client for a user-initiated request, built from that user's own credentials.

    Separate from `get_ai_client` on purpose. That one resolves the deployment-level
    config and drives admin-triggered corpus generation, which is the admin's spend under
    1.3. This one drives chat, which is per-user and unmetered, and it refuses to fall
    back — a tester without a key gets told to add one rather than quietly billing
    somebody else.
    """
    config = AIConfig.for_user(user)
    if config is None:
        raise MissingUserAIConfig(
            "Add your own AI provider API key in Settings before using chat. "
            "Each account uses its own credentials on this deployment."
        )
    client = AIClient(config)
    # `AIConfig.for_user` cannot fill this in: it has no client to ask the provider
    # with, so it left the dataclass default of 4,000 — which is not this model's
    # window, or any model's. Nothing in chat reads the field's other meaning (the
    # character clip in `_truncate_context` belongs to the corpus generation paths,
    # which build their config with `get_ai_client`), so what belongs in it here is
    # the turn share for the model actually in use. `build_chat_context` spends it
    # across two retrieval arms at `// 4` each, hence two halves of one share.
    #
    # Both ends of this were measured on the same deployment. Left at 4,000, a
    # 1,310,720-token model grounded a turn on 1,000 tokens per arm; set to the raw
    # window — which is what the settings row still holds — one turn's context reached
    # 927,622 characters and the request 285,007 prompt tokens.
    config.max_context_tokens = client.resolve_turn_share() * 2
    return client
