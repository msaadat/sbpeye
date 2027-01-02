"""Settings API routes."""

import logging
from typing import Any

from fastapi import APIRouter, Body, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from ..ai import (
    AIClient,
    AIConfig,
    classify_provider_state,
    get_ai_client,
    get_provider_api_key,
    get_provider_definition,
    normalize_provider,
)
from ..auth_routes import require_admin
from ..database import get_app_db, get_db
from ..embeddings import EmbeddingConfig, create_embedding_backend
from ..intelligence.providers import normalize_ocr_reasoning
from ..llm_debug import LEVEL_SETTING, LEVELS, trace_operation
from ..models import upsert_settings
from .serializers import _save_ai_secret, _save_embedding_secret, _settings_payload

router = APIRouter()


@router.get("/api/settings", dependencies=[Depends(require_admin)])
def get_settings(db: Session = Depends(get_app_db)):
    config = AIConfig.from_db(db) or AIConfig.from_env()
    embedding = EmbeddingConfig.from_db(db)
    return _settings_payload(config, embedding, db)


@router.post("/api/settings/adopt-my-provider", dependencies=[Depends(require_admin)])
def adopt_my_provider(request: Request, db: Session = Depends(get_app_db)):
    """Copy the calling admin's own provider settings into the deployment configuration.

    An admin otherwise types the same credentials twice: once under Settings for their
    chat, once here for corpus generation. The two genuinely are separate — generation
    runs in background threads with no user attached, and tying it to one account would
    break the moment that account was deleted — but "separate" should not mean "entered
    twice".

    Copied server-side rather than in the browser because the personal key is write-only
    through the API: `GET /api/settings/ai` reports whether one is stored, never its
    value. A client-side copy would have to send the key back out to do it.

    It is a copy, not a link. Changing your personal key afterwards leaves the deployment
    on the old one, which is the safe direction: corpus generation keeps working when an
    admin rotates their own credentials or leaves.
    """
    from ..auth import decrypt_secret

    user = request.state.user
    chosen = (getattr(user, "ai_provider", "") or "").strip()
    if not chosen:
        return JSONResponse(
            {"error": "Set your own AI provider under Settings first, then copy it here."},
            status_code=400,
        )

    provider = normalize_provider(chosen)
    definition = get_provider_definition(provider)
    api_key = decrypt_secret(getattr(user, "ai_api_key_encrypted", None))
    if not api_key and not definition.default_api_key:
        return JSONResponse(
            {"error": "Your provider settings have no API key stored to copy."},
            status_code=400,
        )

    _save_ai_secret(provider=provider, api_key=api_key or None, clear_secret=False)

    existing = AIConfig.from_db(db)
    config = AIConfig(
        provider=provider,
        base_url=(user.ai_base_url or definition.default_base_url),
        api_key="",
        model=(user.ai_model or definition.default_model),
        chat_model=(user.ai_chat_model or ""),
        # Carried over rather than re-detected: detection calls the provider, and this
        # route should not fail because the vendor is briefly unreachable.
        max_context_tokens=(existing.max_context_tokens if existing else 4000),
        # A model name belongs to its provider.
        ocr_model=(existing.ocr_model if existing and existing.provider == provider else ""),
        ocr_reasoning=(existing.ocr_reasoning if existing else ""),
    )
    config.api_key, _ = get_provider_api_key(provider)
    config.save_to_db(db)
    logging.warning("%s copied their provider settings to the deployment", user.email)
    return {"ok": True, "provider": provider}


@router.post("/api/settings", dependencies=[Depends(require_admin)])
def save_settings(data: dict = Body(...), db: Session = Depends(get_app_db)):
    if "llm_debug_level" in data and data["llm_debug_level"] not in LEVELS:
        return JSONResponse(
            {"error": f"The recording level must be one of: {', '.join(LEVELS)}."}, status_code=400
        )
    provider = normalize_provider(data.get("provider", data.get("ai_provider", "lmstudio")))
    provider_definition = get_provider_definition(provider)
    saved = AIConfig.from_db(db) or AIConfig.from_env()
    config = AIConfig(
        provider=provider,
        base_url=(
            data.get("base_url")
            or data.get("ai_base_url")
            or provider_definition.default_base_url
        ),
        api_key="",
        # A caller that does not know these settings leaves them as they are.
        ocr_model=str(data.get("ocr_model", saved.ocr_model) or "").strip(),
        ocr_reasoning=normalize_ocr_reasoning(data.get("ocr_reasoning", saved.ocr_reasoning)),
        model=data.get("model", data.get("ai_model", provider_definition.default_model)),
        chat_model=data.get("chat_model", data.get("ai_chat_model", "")),
        max_context_tokens=int(data.get("max_context_tokens", data.get("ai_max_context_tokens", 4000))),
    )
    _save_ai_secret(
        provider=provider,
        api_key=data.get("api_key", data.get("ai_api_key")),
        clear_secret=bool(data.get("clear_api_key")),
    )
    config.api_key, _ = get_provider_api_key(provider)
    detected_context_window = AIClient(config).detect_context_window()
    if detected_context_window is not None:
        config.max_context_tokens = detected_context_window
    config.save_to_db(db)
    embedding = EmbeddingConfig(
        provider=data.get("embedding_provider", "fastembed"),
        model=data.get("embedding_model", "BAAI/bge-base-en-v1.5"),
        base_url=data.get("embedding_base_url", "http://localhost:1234/v1"),
        api_key="",
    )
    embedding.save_to_db(db)
    if "llm_debug_level" in data:
        upsert_settings(db, {LEVEL_SETTING: data["llm_debug_level"]})
    _save_embedding_secret(
        api_key=data.get("embedding_api_key"),
        clear_secret=bool(data.get("clear_embedding_api_key")),
    )
    config = AIConfig.from_db(db) or AIConfig.from_env()
    embedding = EmbeddingConfig.from_db(db)
    context_message = (
        f" Provider context window detected: {detected_context_window:,} tokens."
        if detected_context_window is not None
        else " Provider context metadata was unavailable; the configured token limit was retained."
    )
    return {
        "message": (
            "Settings saved. LLM provider changes apply immediately."
            f"{context_message} Run sbpeye reindex after changing the embedding provider or model."
        ),
        "settings": _settings_payload(config, embedding, db),
        "context_window_detected": detected_context_window is not None,
    }


@router.post("/api/settings/models", dependencies=[Depends(require_admin)])
def list_settings_models(data: dict[str, Any] = Body(default_factory=dict)):
    provider = normalize_provider(data.get("provider", data.get("ai_provider", "lmstudio")))
    provider_definition = get_provider_definition(provider)
    api_key = (data.get("api_key") or data.get("ai_api_key") or "").strip()
    if not api_key and not data.get("clear_api_key"):
        api_key, _ = get_provider_api_key(provider)
    config = AIConfig(
        provider=provider,
        base_url=(
            data.get("base_url")
            or data.get("ai_base_url")
            or provider_definition.default_base_url
        ),
        api_key=api_key,
        model=data.get("model", data.get("ai_model", provider_definition.default_model)),
        chat_model=data.get("chat_model", data.get("ai_chat_model", "")),
    )
    try:
        return {
            "success": True,
            "provider": provider,
            "models": AIClient(config).list_models(),
        }
    except Exception as exc:
        state, detail = classify_provider_state(exc)
        return {
            "success": False,
            "provider": provider,
            "state": state,
            "error": detail,
            "models": [],
        }


@router.post("/api/settings/embeddings/test", dependencies=[Depends(require_admin)])
def test_embedding_connection(db: Session = Depends(get_app_db)):
    try:
        config = EmbeddingConfig.from_db(db)
        backend = create_embedding_backend(config)
        embedding = backend.embed_queries(["SBP monetary policy"])
        return {"success": True, "dimensions": len(embedding[0]), "provider": config.provider}
    except Exception as e:
        return {"success": False, "error": str(e)}


@router.post("/api/settings/test", dependencies=[Depends(require_admin)])
def test_ai_connection(db: Session = Depends(get_db)):
    try:
        client = get_ai_client(db)
        with trace_operation(
            "settings.connection_test", "connection_test",
            provider=client.config.provider, model=client.config.model,
        ):
            result = client.test_connection()
            return result
    except Exception as e:
        return {"success": False, "error": str(e)}
