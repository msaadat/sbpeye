"""Provider configuration, errors and protocol adapters."""

import json
import os
import time
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

import httpx
import requests

from openai import DefaultHttpxClient

from ..env import resolve_env_value
from ..llm_debug import note_http_attempt
from .budget import InputTooLarge


@dataclass(frozen=True)
class ProviderDefinition:
    value: str
    label: str
    default_base_url: str
    api_key_env_vars: tuple[str, ...]
    default_model: str = "local-model"
    default_api_key: str = ""


PROVIDER_DEFINITIONS = {
    "lmstudio": ProviderDefinition(
        value="lmstudio",
        label="LM Studio (Local)",
        default_base_url="http://localhost:1234/v1",
        api_key_env_vars=("AI_API_KEY",),
        default_model="local-model",
        default_api_key="lm-studio",
    ),
    "openai": ProviderDefinition(
        value="openai",
        label="OpenAI",
        default_base_url="https://api.openai.com/v1",
        api_key_env_vars=("OPENAI_API_KEY", "AI_API_KEY"),
        default_model="gpt-4o-mini",
    ),
    "google": ProviderDefinition(
        value="google",
        label="Google Gemini",
        default_base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
        api_key_env_vars=("GEMINI_API_KEY", "GOOGLE_API_KEY", "AI_API_KEY"),
        default_model="gemini-2.0-flash",
    ),
    "ollama": ProviderDefinition(
        value="ollama",
        label="Ollama Cloud",
        default_base_url="https://ollama.com/api",
        api_key_env_vars=("OLLAMA_API_KEY", "AI_API_KEY"),
        default_model="gpt-oss:120b",
    ),
    "mistral": ProviderDefinition(
        value="mistral",
        label="Mistral AI",
        default_base_url="https://api.mistral.ai/v1",
        api_key_env_vars=("MISTRAL_API_KEY", "AI_API_KEY"),
        default_model="mistral-small-latest",
    ),
    "groq": ProviderDefinition(
        value="groq",
        label="Groq",
        default_base_url="https://api.groq.com/openai/v1",
        api_key_env_vars=("GROQ_API_KEY", "AI_API_KEY"),
        default_model="llama-3.1-8b-instant",
    ),
    "openrouter": ProviderDefinition(
        value="openrouter",
        label="OpenRouter",
        default_base_url="https://openrouter.ai/api/v1",
        api_key_env_vars=("OPENROUTER_API_KEY", "AI_API_KEY"),
        default_model="openai/gpt-4o-mini",
    ),
    "custom": ProviderDefinition(
        value="custom",
        label="Custom OpenAI-Compatible",
        default_base_url="http://localhost:1234/v1",
        api_key_env_vars=("AI_API_KEY",),
    ),
}


def normalize_provider(provider: str | None) -> str:
    value = (provider or "mistral").strip().lower()
    aliases = {
        "gemini": "google",
        "lm_studio": "lmstudio",
        "mistralai": "mistral",
        "mistral_ai": "mistral",
        "ollama_cloud": "ollama",
    }
    return aliases.get(value, value if value in PROVIDER_DEFINITIONS else "custom")


def get_provider_definition(provider: str | None) -> ProviderDefinition:
    return PROVIDER_DEFINITIONS[normalize_provider(provider)]


GENERIC_CHAT_ERROR = (
    "Sorry, something went wrong while generating a response. Please try again."
)

class MissingUserAIConfig(RuntimeError):
    """This user has not supplied provider credentials of their own."""


def friendly_chat_error(exc: Exception) -> str:
    """Translate a provider/SDK exception into a clear, user-facing message.

    Always returns a non-empty string so callers can surface it directly. Raw
    provider payloads (status codes, JSON dumps, stack traces) are never exposed.
    """
    status = getattr(exc, "status_code", None)
    text = str(exc).lower()

    def has(*needles: str) -> bool:
        return any(needle in text for needle in needles)

    # Not a provider failure at all: this user has no credentials of their own. Handled
    # first so it never falls through to the generic "provider is unreachable" message,
    # which would send someone debugging a network problem they do not have.
    if isinstance(exc, InputTooLarge):
        return "This question and the selected documents are too large for this model. Shorten the question or select fewer documents."
    if isinstance(exc, MissingUserAIConfig):
        return str(exc)

    # The provider was reachable and accepted the request but sent back no completion.
    # Measured as intermittent on OpenRouter free tiers, so "try again" is genuinely
    # the right advice here and the generic message would bury it.
    if isinstance(exc, ProviderResponseError):
        return (
            "The AI provider accepted the request but returned an empty response. "
            "This is usually temporary — please try again."
        )

    # Request too large / rate limited / context window exceeded.
    if status in (413, 429) or has(
        "rate_limit_exceeded",
        "request too large",
        "tokens per minute",
        "requests per minute",
        "context_length_exceeded",
        "maximum context length",
        "reduce your message size",
    ):
        return (
            "This request was too large for the selected model. The provider "
            "rejected it because the conversation plus the selected circulars' "
            "context exceeded its token/rate limit. Try selecting fewer "
            "circulars (or ones with smaller attachments), or ask a more "
            "specific question."
        )

    # Authentication / authorization problems.
    if status in (401, 403) or has(
        "invalid api key",
        "incorrect api key",
        "authentication",
        "unauthorized",
        "permission",
    ):
        return (
            "The AI provider rejected the request due to an authentication "
            "problem. Check that a valid API key is configured for the selected "
            "provider in Settings."
        )

    # Model not found / not available.
    if status == 404 or has(
        "model not found",
        "does not exist",
        "no such model",
        "model_not_found",
    ):
        return (
            "The configured chat model could not be found at the AI provider. "
            "Verify the model name in Settings."
        )

    # Network / connection / timeout issues reaching the provider.
    if exc.__class__.__name__ in {"APIConnectionError", "APITimeoutError"} or has(
        "connection error",
        "connection refused",
        "timed out",
        "timeout",
        "failed to establish",
        "name resolution",
        "max retries",
    ):
        return (
            "Could not reach the AI provider. Check your network connection and "
            "that the provider's base URL is correct in Settings, then try again."
        )

    # Provider-side server errors.
    if (isinstance(status, int) and status >= 500) or has(
        "internal server error",
        "service unavailable",
        "bad gateway",
        "overloaded",
    ):
        return (
            "The AI provider is temporarily unavailable or overloaded. Please "
            "wait a moment and try again."
        )

    return GENERIC_CHAT_ERROR


def classify_provider_state(exc: Exception) -> tuple[str, str]:
    """Map a provider/SDK exception to a coarse availability state and short detail.

    States: ``rate_limited``, ``auth_error``, ``not_found``, ``offline``,
    ``server_error``, ``error``. The detail is a short, user-facing phrase.
    """
    status = getattr(exc, "status_code", None)
    text = str(exc).lower()

    def has(*needles: str) -> bool:
        return any(needle in text for needle in needles)

    if isinstance(exc, ProviderResponseError):
        return "server_error", "Provider returned an empty response"

    if status in (413, 429) or has(
        "rate_limit", "rate limit", "too many requests",
        "tokens per minute", "requests per minute", "quota",
    ):
        return "rate_limited", "Rate limited or quota exceeded"

    if status in (401, 403) or has(
        "invalid api key", "incorrect api key", "authentication",
        "unauthorized", "permission",
    ):
        return "auth_error", "Authentication failed — check API key"

    if status == 404 or has("model not found", "model_not_found", "no such model"):
        return "not_found", "Configured model not found"

    if exc.__class__.__name__ in {"APIConnectionError", "APITimeoutError"} or has(
        "connection error", "connection refused", "timed out", "timeout",
        "failed to establish", "name resolution", "max retries",
    ):
        return "offline", "Provider unreachable"

    if (isinstance(status, int) and status >= 500) or has(
        "internal server error", "service unavailable", "bad gateway", "overloaded",
    ):
        return "server_error", "Provider temporarily unavailable"

    return "error", "Provider check failed"


def is_rate_limit_error(exc: Exception) -> bool:
    """True if the exception is a provider 429 / rate-limit / quota rejection.

    The CLI uses this to abort batch LLM operations on the first 429 instead of
    sending the rest of the batch into the same limit. Handles both SDK errors
    (``status_code`` attribute) and ``requests`` HTTP errors (status on
    ``response``).
    """
    status = getattr(exc, "status_code", None)
    if status is None:
        status = getattr(getattr(exc, "response", None), "status_code", None)
    if status == 429:
        return True
    text = str(exc).lower()
    return any(
        needle in text
        for needle in (
            "rate_limit", "rate limit", "too many requests",
            "requests per minute", "tokens per minute", "quota",
        )
    )


def provider_refused(exc: Exception) -> bool:
    """True when the next request would fail the same way: a bad key, no credit, a limit
    reached, or a model that is missing or takes no pictures."""
    status = _status_code(exc)
    return is_rate_limit_error(exc) or status in {401, 402, 404} or (
        status in {400, 415, 422} and "image" in str(exc).lower())


def is_transient_error(exc: Exception) -> bool:
    """True for a stalled, dropped or overloaded request, which may work if sent again."""
    if is_rate_limit_error(exc):
        return False
    if isinstance(exc, ProviderResponseError):
        return True  # accepted, then answered with nothing; intermittent
    status = _status_code(exc)
    if status is not None:
        return status == 408 or status >= 500
    # The SDK wraps errors up to the first byte; one that cuts a stream short is httpx's own.
    # `requests` is the native Ollama client's.
    return exc.__class__.__name__ in {"APIConnectionError", "APITimeoutError"} or isinstance(
        exc,
        (
            TimeoutError, httpx.TransportError, requests.Timeout, requests.ConnectionError,
            requests.exceptions.ChunkedEncodingError,
        ),
    )


def get_provider_api_key(provider: str | None) -> tuple[str, str | None]:
    definition = get_provider_definition(provider)
    return resolve_env_value(
        *definition.api_key_env_vars,
        default=definition.default_api_key,
    )


class ObservedHttpClient(DefaultHttpxClient):
    """The SDK's own HTTP client, reporting each request it sends.

    The SDK retries inside itself, so this is the only place a refused first try is seen.
    """

    def send(self, request: httpx.Request, **kwargs: Any) -> httpx.Response:
        started = time.monotonic()
        try:
            response = super().send(request, **kwargs)
        except Exception as exc:
            note_http_attempt(started, error=exc)
            raise
        note_http_attempt(started, status=response.status_code, headers=response.headers)
        return response

    def __del__(self) -> None:
        # As the SDK's default client does; one is made for every chat request.
        try:
            self.close()
        except Exception:
            pass


class OllamaCloudClient:
    """Minimal OpenAI-shaped adapter for Ollama's native cloud API."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        timeout: float = 120.0,
        max_retries: int = 2,
    ):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout
        self.max_retries = max_retries
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._chat_completion_create))
        self.models = SimpleNamespace(list=self._models_list)

    def with_options(
        self,
        timeout: float | None = None,
        max_retries: int | None = None,
    ) -> "OllamaCloudClient":
        return OllamaCloudClient(
            base_url=self.base_url,
            api_key=self.api_key,
            timeout=self.timeout if timeout is None else timeout,
            max_retries=self.max_retries if max_retries is None else max_retries,
        )

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def _request(self, method: str, path: str, **kwargs: Any) -> requests.Response:
        last_exc: Exception | None = None
        for attempt in range(self.max_retries + 1):
            started = time.monotonic()
            try:
                response = requests.request(
                    method,
                    f"{self.base_url}{path}",
                    headers=self._headers(),
                    timeout=self.timeout,
                    **kwargs,
                )
                response.raise_for_status()
                note_http_attempt(started, status=response.status_code)
                return response
            except Exception as exc:
                last_exc = exc
                refused = getattr(exc, "response", None)
                note_http_attempt(
                    started, error=exc, status=getattr(refused, "status_code", None),
                    headers=getattr(refused, "headers", None),
                )
                # Stop immediately on a 429 (rate exceeded) — retrying just walks
                # further into the provider's rate limit.
                if attempt >= self.max_retries or is_rate_limit_error(exc):
                    break
                time.sleep(0.25 * (attempt + 1))
        raise last_exc or RuntimeError("Ollama Cloud request failed")

    @staticmethod
    def _tool_call_to_namespace(tool_call: dict[str, Any], index: int = 0) -> SimpleNamespace:
        function = tool_call.get("function") or {}
        arguments = function.get("arguments", {})
        if not isinstance(arguments, str):
            arguments = json.dumps(arguments)
        return SimpleNamespace(
            id=tool_call.get("id") or f"call_{index}",
            index=index,
            type=tool_call.get("type") or "function",
            function=SimpleNamespace(
                name=function.get("name") or "",
                arguments=arguments,
            ),
        )

    @classmethod
    def _message_to_namespace(cls, message: dict[str, Any]) -> SimpleNamespace:
        tool_calls = message.get("tool_calls") or []
        return SimpleNamespace(
            content=message.get("content") or "",
            tool_calls=[
                cls._tool_call_to_namespace(tool_call, index)
                for index, tool_call in enumerate(tool_calls)
            ],
        )

    @classmethod
    def _chunk_to_namespace(cls, body: dict[str, Any]) -> SimpleNamespace:
        message = body.get("message") or {}
        return SimpleNamespace(
            id=body.get("id"),
            model=body.get("model"),
            usage=body.get("usage"),
            raw_provider_json=body,
            choices=[
                SimpleNamespace(
                    delta=cls._message_to_namespace(message),
                    finish_reason=body.get("done_reason"),
                )
            ]
        )

    @staticmethod
    def _normalize_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        normalized = []
        for message in messages:
            item = dict(message)
            if isinstance(item.get("content"), list):
                # Ollama takes text and bare base64 pictures side by side, not a list of parts.
                parts = item["content"]
                item["content"] = "\n".join(part["text"] for part in parts if part["type"] == "text")
                item["images"] = [part["image_url"]["url"].split(",", 1)[1]
                                  for part in parts if part["type"] == "image_url"]
            if isinstance(item.get("tool_calls"), list):
                converted = []
                for tool_call in item["tool_calls"]:
                    converted_call = dict(tool_call)
                    function = dict(converted_call.get("function") or {})
                    arguments = function.get("arguments")
                    if isinstance(arguments, str):
                        try:
                            function["arguments"] = json.loads(arguments)
                        except json.JSONDecodeError:
                            function["arguments"] = {}
                    converted_call["function"] = function
                    converted.append(converted_call)
                item["tool_calls"] = converted
            normalized.append(item)
        return normalized

    @staticmethod
    def _response_format(format_value: dict[str, Any] | None) -> Any:
        if not format_value:
            return None
        if format_value.get("type") == "json_schema":
            return (format_value.get("json_schema") or {}).get("schema")
        if format_value.get("type") == "json_object":
            return "json"
        return None

    def _chat_payload(self, **kwargs: Any) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": kwargs["model"],
            "messages": self._normalize_messages(kwargs.get("messages", [])),
            "stream": bool(kwargs.get("stream", False)),
        }
        options: dict[str, Any] = {}
        if "max_tokens" in kwargs and kwargs["max_tokens"] is not None:
            options["num_predict"] = kwargs["max_tokens"]
        if options:
            payload["options"] = options
        if kwargs.get("tools"):
            payload["tools"] = kwargs["tools"]
        response_format = self._response_format(kwargs.get("response_format"))
        if response_format:
            payload["format"] = response_format
        return payload

    def _chat_completion_create(self, **kwargs: Any) -> Any:
        payload = self._chat_payload(**kwargs)
        response = self._request("POST", "/chat", json=payload, stream=payload["stream"])
        if payload["stream"]:
            return self._stream_chat(response)
        body = response.json()
        message = self._message_to_namespace(body.get("message") or {})
        return SimpleNamespace(
            id=body.get("id"), model=body.get("model") or payload.get("model"),
            usage=body.get("usage"), raw_provider_json=body,
            choices=[SimpleNamespace(
                message=message,
                finish_reason=body.get("done_reason") or ("stop" if body.get("done") else None),
            )],
        )

    def _stream_chat(self, response: requests.Response):
        for line in response.iter_lines(decode_unicode=True):
            if not line:
                continue
            body = json.loads(line)
            yield self._chunk_to_namespace(body)

    def _models_list(self) -> SimpleNamespace:
        response = self._request("GET", "/tags")
        body = response.json()
        models = [
            SimpleNamespace(
                id=model.get("model") or model.get("name") or "",
                model=model.get("model") or model.get("name") or "",
                name=model.get("name") or model.get("model") or "",
            )
            for model in body.get("models", [])
        ]
        return SimpleNamespace(data=models)

OCR_REASONING = ("off", "low", "medium", "high")


def normalize_ocr_reasoning(value: str | None) -> str:
    value = (value or "").strip().lower()
    return value if value in OCR_REASONING else ""


@dataclass
class AIConfig:
    # Kept in step with PROVIDER_DEFINITIONS["mistral"]. Mistral rather than LM Studio
    # because LM Studio's default points at localhost:1234, which exists on a developer's
    # machine and nowhere else: a deployment falling back to it fails every call with a
    # connection error instead of the configuration error it actually is.
    provider: str = "mistral"
    base_url: str = "https://api.mistral.ai/v1"
    api_key: str = ""
    model: str = "mistral-small-latest"
    chat_model: str = ""
    max_context_tokens: int = 4000
    # Reads scanned pages (`ocr.py`). It has to accept images, which the default model may
    # not, so there is no fallback: empty means nobody has chosen one.
    ocr_model: str = ""
    # "" leaves reasoning to the provider; else one of OCR_REASONING.
    ocr_reasoning: str = ""

    @property
    def effective_chat_model(self) -> str:
        return self.chat_model or self.model

    @staticmethod
    def for_user(user) -> "AIConfig | None":
        """This user's own provider configuration, or None if they have not set one.

        Returns None rather than falling back to the deployment config. The fallback is
        exactly what per-user keys exist to prevent: a tester who never sets a key would
        otherwise spend the admin's budget silently, which is the situation 7.5
        describes. "Not configured" has to be a state the caller can see and report.
        """
        from ..auth import decrypt_secret

        api_key = decrypt_secret(getattr(user, "ai_api_key_encrypted", None))
        # Tested before normalizing: `normalize_provider("")` answers with the default
        # provider, so normalizing first would turn "never configured" into a usable
        # lmstudio config pointed at a localhost that does not exist in the cloud.
        chosen = (getattr(user, "ai_provider", "") or "").strip()
        if not chosen:
            return None
        provider = normalize_provider(chosen)
        definition = get_provider_definition(provider)
        # A local provider ships a placeholder credential (`default_api_key`); a hosted
        # one has none, and is unusable without a real key. Reporting that here beats a
        # 401 from the vendor halfway through a chat turn.
        if not definition.default_api_key and not api_key:
            return None
        return AIConfig(
            provider=provider,
            base_url=(getattr(user, "ai_base_url", "") or definition.default_base_url),
            api_key=api_key or definition.default_api_key,
            model=(getattr(user, "ai_model", "") or definition.default_model),
            chat_model=(getattr(user, "ai_chat_model", "") or ""),
        )

    @staticmethod
    def from_env() -> "AIConfig":
        provider = normalize_provider(os.getenv("AI_PROVIDER", "mistral"))
        definition = get_provider_definition(provider)
        api_key, _ = get_provider_api_key(provider)
        return AIConfig(
            provider=provider,
            base_url=os.getenv("AI_BASE_URL", definition.default_base_url),
            api_key=api_key,
            model=os.getenv("AI_MODEL", definition.default_model),
            chat_model=os.getenv("AI_CHAT_MODEL", ""),
            max_context_tokens=int(os.getenv("AI_MAX_CONTEXT_TOKENS", "4000")),
            ocr_model=os.getenv("AI_OCR_MODEL", ""),
            ocr_reasoning=normalize_ocr_reasoning(os.getenv("AI_OCR_REASONING")),
        )

    @staticmethod
    def from_db(db) -> "AIConfig | None":
        try:
            from ..models import Settings
            rows = db.query(Settings).all()
            if not rows:
                return None
            kv = {r.key: r.value for r in rows}
            if "ai_provider" not in kv:
                return None
            provider = normalize_provider(kv.get("ai_provider", "mistral"))
            env_config = AIConfig.from_env()
            api_key, _ = get_provider_api_key(provider)
            return AIConfig(
                provider=provider,
                base_url=kv.get("ai_base_url", get_provider_definition(provider).default_base_url),
                api_key=api_key,
                model=kv.get("ai_model", env_config.model),
                chat_model=kv.get("ai_chat_model", ""),
                max_context_tokens=int(kv.get("ai_max_context_tokens", str(env_config.max_context_tokens))),
                ocr_model=kv.get("ai_ocr_model", env_config.ocr_model),
                ocr_reasoning=normalize_ocr_reasoning(kv.get("ai_ocr_reasoning", env_config.ocr_reasoning)),
            )
        except Exception:
            return None

    def save_to_db(self, db):
        from ..models import upsert_settings
        upsert_settings(db, {
            "ai_provider": normalize_provider(self.provider),
            "ai_base_url": self.base_url,
            "ai_model": self.model,
            "ai_chat_model": self.chat_model,
            "ai_max_context_tokens": str(self.max_context_tokens),
            "ai_ocr_model": self.ocr_model,
            "ai_ocr_reasoning": self.ocr_reasoning,
        })

    @classmethod
    def secret_state(cls, provider: str | None) -> dict[str, str | bool]:
        normalized = normalize_provider(provider)
        definition = get_provider_definition(normalized)
        api_key, env_var = get_provider_api_key(normalized)
        return {
            "provider": normalized,
            "api_key_configured": bool(env_var and api_key),
            "api_key_env_var": env_var or definition.api_key_env_vars[0],
        }


def encrypt_key_for_storage(api_key: str) -> str:
    """Wrapper so routes do not import `auth` for one call, and so the encryption used
    for stored provider keys has exactly one entry point."""
    from ..auth import encrypt_secret

    return encrypt_secret(api_key)


class ProviderResponseError(RuntimeError):
    """The provider answered, but with no completion in it."""


def _status_code(exc: Exception) -> int | None:
    """Best-effort HTTP status from OpenAI SDK or requests exceptions."""
    status = getattr(exc, "status_code", None)
    if status is None:
        response = getattr(exc, "response", None)
        status = getattr(response, "status_code", None)
    return status if isinstance(status, int) else None


def _is_response_format_error(exc: Exception) -> bool:
    """Heuristically detect that a model/provider rejected structured output.

    Covers explicit SDK BadRequestError messages as well as the varied 400/422
    responses local and third-party providers return when they do not support
    ``response_format`` / ``json_schema``.
    """
    text = str(exc).lower()
    keywords = (
        "response_format",
        "response format",
        "json_schema",
        "json schema",
        "structured output",
        "structured_output",
        "schema",
    )
    if any(keyword in text for keyword in keywords):
        return True
    status = _status_code(exc)
    if status in (400, 422) and ("format" in text or "not support" in text or "unsupported" in text):
        return True
    return False


def _is_context_size_error(exc: Exception) -> bool:
    """True when the model rejected the request for being too large (not a 429)."""
    if _status_code(exc) == 413:
        return True
    text = str(exc).lower()
    return any(
        needle in text
        for needle in (
            "context_length_exceeded",
            "maximum context length",
            "context window",
            "request too large",
            "reduce your message size",
            "too many tokens",
        )
    )
