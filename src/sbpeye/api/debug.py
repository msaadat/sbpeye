"""HTTP API for the gated, read-only LLM trace inspector."""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from ..database import get_app_db, get_debug_db
from ..auth_routes import require_admin
from ..llm_debug import OFF, debug_allowed, debug_ceiling, delete_traces, saved_level, trace_level
from ..models import LLMTrace, LLMTraceEvent

# Admin on top of the existing `LLM_DEBUG_ALLOWED` gate, per the deployment plan (7.3).
# Traces store whole prompts and responses, including other users' chat turns, so this is
# the most sensitive read surface in the application — the debug flag alone is a
# deployment-wide switch, not an authorization check.
router = APIRouter(
    prefix="/api/debug",
    tags=["llm-debug"],
    dependencies=[Depends(require_admin)],
)


def _parsed(value: str, fallback: Any) -> Any:
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return fallback


def _iso(value):
    # Stored in UTC without saying so; a browser takes such a time as its own.
    return f"{value.isoformat()}Z" if value else None


def _summary(row: LLMTrace) -> dict[str, Any]:
    return {
        "id": row.id, "schema_version": row.schema_version,
        "operation": row.operation, "origin": row.origin, "status": row.status,
        "provider": row.provider, "model": row.model, "job_id": row.job_id,
        "chat_session_id": row.chat_session_id, "target_kind": row.target_kind,
        "target_id": row.target_id, "command_name": row.command_name,
        "metadata": _parsed(row.metadata_json, {}), "attempt_count": row.attempt_count,
        "prompt_tokens": row.prompt_tokens, "completion_tokens": row.completion_tokens,
        "total_tokens": row.total_tokens, "payload_bytes": row.payload_bytes,
        "error_type": row.error_type, "error_message": row.error_message,
        "started_at": _iso(row.started_at), "updated_at": _iso(row.updated_at),
        "completed_at": _iso(row.completed_at), "duration_ms": row.duration_ms,
        "level": row.level or "full", "commit": row.commit_sha, "process_id": row.process_id,
        "user_id": row.user_id, "user_message_id": row.user_message_id,
        "message_id": row.message_id, "http_request_count": row.http_request_count or 0,
    }


def require_debug_allowed() -> None:
    """Saved traces stay readable with recording off; only the deployment can hide them."""
    if not debug_allowed():
        raise HTTPException(status_code=404, detail="Not found")


@router.get("/status")
def status(
    app_db: Session = Depends(get_app_db),
    debug_db: Session = Depends(get_debug_db),
):
    allowed = debug_allowed()
    # `level` is what is recorded now; `enabled` is whether Settings asks for any recording.
    level = trace_level(app_db)
    payload: dict[str, Any] = {
        "allowed": allowed, "ceiling": debug_ceiling(), "level": level,
        "enabled": saved_level(app_db) != OFF, "effective": level != OFF,
    }
    if allowed:
        count, size = debug_db.query(
            func.count(LLMTrace.id), func.coalesce(func.sum(LLMTrace.payload_bytes), 0)
        ).one()
        payload.update(trace_count=int(count), payload_bytes=int(size))
    return payload


@router.get("/traces", dependencies=[Depends(require_debug_allowed)])
def list_traces(
    status: str | None = None,
    operation: str | None = None,
    origin: str | None = None,
    provider: str | None = None,
    model: str | None = None,
    correlation: str | None = None,
    page: int = Query(1, ge=1),
    per_page: int = Query(50, ge=1, le=100),
    db: Session = Depends(get_debug_db),
):
    query = db.query(LLMTrace)
    for column, value in (
        (LLMTrace.status, status), (LLMTrace.operation, operation),
        (LLMTrace.origin, origin), (LLMTrace.provider, provider),
        (LLMTrace.model, model),
    ):
        if value:
            query = query.filter(column == value)
    if correlation:
        query = query.filter(or_(
            LLMTrace.id == correlation, LLMTrace.job_id == correlation,
            LLMTrace.chat_session_id == correlation, LLMTrace.target_id == correlation,
            LLMTrace.user_id == correlation, LLMTrace.user_message_id == correlation,
            LLMTrace.message_id == correlation,
        ))
    total = query.count()
    rows = query.order_by(LLMTrace.started_at.desc(), LLMTrace.id.desc()).offset(
        (page - 1) * per_page
    ).limit(per_page).all()

    def facet(column) -> list[str]:
        return [str(value) for (value,) in db.query(column).filter(
            column.isnot(None), column != ""
        ).distinct().order_by(column).all()]

    latest_event_id = db.query(func.max(LLMTraceEvent.id)).scalar() or 0
    return {
        "items": [_summary(row) for row in rows], "total": total,
        "page": page, "per_page": per_page,
        "total_pages": max(1, (total + per_page - 1) // per_page),
        "latest_event_id": int(latest_event_id),
        "facets": {
            "statuses": facet(LLMTrace.status), "operations": facet(LLMTrace.operation),
            "origins": facet(LLMTrace.origin), "providers": facet(LLMTrace.provider),
            "models": facet(LLMTrace.model),
        },
    }


@router.get("/traces/{trace_id}", dependencies=[Depends(require_debug_allowed)])
def trace_detail(
    trace_id: str,
    after_sequence: int = Query(0, ge=0),
    db: Session = Depends(get_debug_db),
):
    trace = db.query(LLMTrace).filter(LLMTrace.id == trace_id).first()
    if not trace:
        raise HTTPException(status_code=404, detail="Trace not found")
    events = db.query(LLMTraceEvent).filter(
        LLMTraceEvent.trace_id == trace_id,
        LLMTraceEvent.sequence > after_sequence,
    ).order_by(LLMTraceEvent.sequence.asc()).all()
    last_sequence = db.query(func.max(LLMTraceEvent.sequence)).filter(
        LLMTraceEvent.trace_id == trace_id
    ).scalar() or 0
    return {
        "trace": _summary(trace),
        "events": [{
            "id": event.id, "trace_id": event.trace_id, "sequence": event.sequence,
            "kind": event.kind, "stage": event.stage, "attempt_id": event.attempt_id,
            "attempt_number": event.attempt_number,
            "payload": _parsed(event.payload_json, {"parse_error": True}),
            "payload_bytes": event.payload_bytes, "created_at": _iso(event.created_at),
            "elapsed_ms": event.elapsed_ms,
        } for event in events],
        "last_sequence": int(last_sequence), "status": trace.status,
    }


@router.delete("/traces/{trace_id}", dependencies=[Depends(require_debug_allowed)])
def delete_trace(trace_id: str, db: Session = Depends(get_debug_db)):
    trace = db.query(LLMTrace).filter(LLMTrace.id == trace_id).first()
    if not trace:
        raise HTTPException(status_code=404, detail="Trace not found")
    if trace.status == "running":
        raise HTTPException(status_code=409, detail="A running trace cannot be deleted")
    db.query(LLMTraceEvent).filter(LLMTraceEvent.trace_id == trace_id).delete(
        synchronize_session=False
    )
    db.delete(trace)
    db.commit()
    return {"deleted": 1}


@router.delete("/traces", dependencies=[Depends(require_debug_allowed)])
def delete_all_traces(db: Session = Depends(get_debug_db)):
    deleted = delete_traces(db, LLMTrace.status != "running")
    running = db.query(LLMTrace).filter(LLMTrace.status == "running").count()
    return {"deleted": deleted, "skipped_running": running}
