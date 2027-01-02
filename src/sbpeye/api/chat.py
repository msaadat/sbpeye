"""Chat API routes."""

import json
import logging
import time
import uuid
from collections.abc import Collection, Iterator
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Body, Depends
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import and_, func, or_
from sqlalchemy.orm import Session

from ..ai import friendly_chat_error, get_ai_client_for_user
from ..answer_figures import FIGURES_BLOCK, without_figures
from ..answer_sources import answer_sources
from ..auth_routes import current_user
from ..chat_charts import CHART_BLOCK, NOT_CHECKED
from ..chat_export import plain_text, render_session_markdown, session_filename
from ..chat_memory import MAX_EARLIER_ANSWERS
from ..chat_retrieval import attached_laws, build_chat_context, query_context_circular_ids
from ..chat_runs import ChatRun, Event, TurnStopped, chat_runs
from ..chat_steps import STEP_SCHEMA_VERSION
from ..database import AppSessionLocal, SessionLocal, get_app_db, get_db
from ..identity_aliases import resolve_ids as resolve_identity_ids
from ..llm_debug import TraceHandle, emit_event, trace_operation
from ..models import (
    ChatMessage,
    ChatSession,
    Circular,
    ResearchWorkspace,
    User,
    WorkspaceCircular,
)
from ..trace_content import describe_failure
from .serializers import (
    _chat_session_payload,
    _circular_summary,
    _ensure_default_workspace,
    _get_workspace_for_chat_session,
    _isoformat,
    _law_summary,
    _load_workspace_circulars,
    _normalize_circular_ids,
    _safe_json_list,
    _workspace_chat_session_id,
    _workspace_chat_session_payload,
    _workspace_circular_ids,
    _workspace_circular_summaries,
    _workspace_id_from_chat_session,
)

router = APIRouter()


# How many conversations the list, or a search of them, brings at a time.
SESSION_PAGE = 50


@router.get("/api/chat/sessions")
def list_chat_sessions(
    limit: int = SESSION_PAGE,
    db: Session = Depends(get_db),
    app_db: Session = Depends(get_app_db),
    user: User = Depends(current_user),
):
    """The user's workspaces, then the newest `limit` conversations."""
    return _session_rows(db, app_db, user, limit)


@router.get("/api/chat/sessions/search")
def search_chat_sessions(
    q: str = "",
    db: Session = Depends(get_db),
    app_db: Session = Depends(get_app_db),
    user: User = Depends(current_user),
):
    """The user's conversations that say every word of `q`, in the title or in one message.

    All of them, not only those the list has loaded. Each row found by what was said carries
    a `snippet` of it.
    """
    words = list(dict.fromkeys(q.lower().split()))[:10]
    if not words:
        return []
    said = _messages_saying(app_db, user, words)
    rows = _session_rows(db, app_db, user, SESSION_PAGE, or_(
        ChatSession.id.in_(said),
        and_(*(ChatSession.title.icontains(word, autoescape=True) for word in words)),
    ))
    return [
        {**row, "snippet": said.get(row["id"])} for row in rows
        if row["id"] in said or all(word in (row["title"] or "").lower() for word in words)
    ]


def _messages_saying(app_db: Session, user: User, words: list[str]) -> dict[str, str]:
    """``{conversation: an extract}`` for the newest message in each that has every word."""
    rows = app_db.query(ChatMessage.session_id, ChatMessage.content).join(
        ChatSession, ChatSession.id == ChatMessage.session_id
    ).filter(
        ChatSession.user_id == user.id,
        *(ChatMessage.content.icontains(word, autoescape=True) for word in words),
    ).order_by(ChatMessage.created_at.desc())
    found: dict[str, str] = {}
    for session_id, content in rows:
        if session_id in found:
            continue
        # Checked again as it is read: a stored answer also holds ids and chart code, so
        # "law" or "bar" is in messages that never say it.
        text = plain_text(content)
        lowered = text.lower()
        if not all(word in lowered for word in words):
            continue
        start = max(0, min(lowered.find(word) for word in words) - 40)
        start = text.find(" ", start) + 1 if start else 0
        extract = text[start : start + 160]
        found[session_id] = f"{'…' if start else ''}{extract}{'…' if start + 160 < len(text) else ''}"
    return found


def _session_rows(
    db: Session, app_db: Session, user: User, limit: int, *filters,
) -> list[dict]:
    _ensure_default_workspace(app_db, user.id)
    workspaces = app_db.query(ResearchWorkspace).filter(
        ResearchWorkspace.user_id == user.id
    ).order_by(
        ResearchWorkspace.is_default.desc(),
        func.coalesce(ResearchWorkspace.updated_at, ResearchWorkspace.created_at).desc()
    ).all()
    circulars = _load_workspace_circulars(db, *workspaces)
    workspace_session_ids = [
        _workspace_chat_session_id(workspace, user.id) for workspace in workspaces
    ]
    workspace_sessions = app_db.query(ChatSession).filter(
        ChatSession.id.in_(workspace_session_ids),
        ChatSession.user_id == user.id,
    ).all() if workspace_session_ids else []
    workspace_session_by_id = {
        session.id: session for session in workspace_sessions
    }
    sessions = app_db.query(ChatSession).order_by(
        func.coalesce(ChatSession.updated_at, ChatSession.created_at).desc()
    ).filter(
        ChatSession.user_id == user.id,
        ~ChatSession.id.in_(workspace_session_ids),
        *filters,
    ).limit(max(1, min(limit, 1000))).all()
    rows = [
        *[
            _workspace_chat_session_payload(
                workspace,
                circulars,
                workspace_session_by_id.get(
                    _workspace_chat_session_id(workspace, user.id)
                ),
                user_id=user.id,
            )
            for workspace in workspaces
        ],
        *[_chat_session_payload(session) for session in sessions],
    ]
    for row in rows:
        row["running"] = chat_runs.get(row["id"]) is not None
    return rows


@router.get("/api/chat/sessions/{session_id}")
def get_chat_session(
    session_id: str,
    db: Session = Depends(get_db),
    app_db: Session = Depends(get_app_db),
    user: User = Depends(current_user),
):
    # Before the messages are read: an answer saved in between is then shown as running for
    # a moment, and following it finds it finished. The other order would show neither.
    run = chat_runs.get(session_id)
    running = {"running": run is not None,
               "running_for": round(time.time() - run.started, 1) if run else None}
    workspace = _get_workspace_for_chat_session(app_db, session_id, user.id)
    if workspace:
        circulars = _load_workspace_circulars(db, workspace)
        session = _owned_chat_session(app_db, session_id, user)
        messages = _ordered_chat_messages(app_db, session_id) if session else []
        return {
            **_workspace_chat_session_payload(
                workspace, circulars, session, user_id=user.id
            ),
            **running,
            "messages": [_message_payload(m, db, user) for m in messages],
            "circulars": _workspace_circular_summaries(workspace, circulars),
        }
    if _workspace_id_from_chat_session(session_id):
        return JSONResponse({"error": "Workspace not found"}, status_code=404)

    session = _owned_chat_session(app_db, session_id, user)
    if not session:
        return JSONResponse({"error": "Session not found"}, status_code=404)
    messages = app_db.query(ChatMessage).filter(
        ChatMessage.session_id == session_id
    ).order_by(ChatMessage.created_at, ChatMessage.id).all()
    circular_ids = resolve_identity_ids(db, _normalize_circular_ids(_safe_json_list(session.circular_ids)))
    circulars = db.query(Circular).filter(Circular.id.in_(circular_ids)).all() if circular_ids else []
    circular_by_id = {circular.id: circular for circular in circulars}
    return {
        "id": session.id,
        "title": session.title,
        "session_type": "chat",
        **running,
        "messages": [_message_payload(m, db, user) for m in messages],
        "circulars": [
            _circular_summary(circular_by_id[circular_id])
            for circular_id in circular_ids
            if circular_id in circular_by_id
        ],
        "laws": [_law_summary(law) for law in attached_laws(
            db, _normalize_circular_ids(_safe_json_list(session.law_ids)))],
    }


@router.get("/api/chat/sessions/{session_id}/export.md")
def export_chat_session(
    session_id: str,
    db: Session = Depends(get_db),
    app_db: Session = Depends(get_app_db),
    user: User = Depends(current_user),
):
    """The whole conversation as one markdown file, both sides, citations linked to SBP.

    Server-side because only the database knows where a cited document lives on
    sbp.org.pk; the chat view has the labels but not the URLs behind them.
    """
    workspace = _get_workspace_for_chat_session(app_db, session_id, user.id)
    if workspace:
        title = workspace.name
    elif _workspace_id_from_chat_session(session_id):
        return JSONResponse({"error": "Workspace not found"}, status_code=404)
    else:
        session = _owned_chat_session(app_db, session_id, user)
        if not session:
            return JSONResponse({"error": "Session not found"}, status_code=404)
        title = session.title

    # The corpus session: the citations being resolved are circulars and law versions.
    markdown = render_session_markdown(
        db, title,
        _ordered_chat_messages(app_db, session_id)
        if _owned_chat_session(app_db, session_id, user) else [],
    )
    return StreamingResponse(
        iter([markdown]),
        media_type="text/markdown; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{session_filename(title)}"'
        },
    )


@router.patch("/api/chat/sessions/{session_id}")
def rename_chat_session(
    session_id: str,
    data: dict = Body(...),
    app_db: Session = Depends(get_app_db),
    user: User = Depends(current_user),
):
    if _workspace_id_from_chat_session(session_id):
        return JSONResponse({"error": "Workspace chat sessions use the workspace name"}, status_code=400)

    session = _owned_chat_session(app_db, session_id, user)
    if not session:
        return JSONResponse({"error": "Session not found"}, status_code=404)

    title = data.get("title")
    if not isinstance(title, str) or not title.strip():
        return JSONResponse({"error": "Title cannot be empty"}, status_code=400)

    session.title = title.strip()[:120]
    session.updated_at = datetime.utcnow()
    app_db.commit()
    return {"id": session.id, "title": session.title, "updated_at": _isoformat(session.updated_at)}


@router.delete("/api/chat/sessions/{session_id}")
def delete_chat_session(
    session_id: str,
    app_db: Session = Depends(get_app_db),
    user: User = Depends(current_user),
):
    workspace = _get_workspace_for_chat_session(app_db, session_id, user.id)
    session = _owned_chat_session(app_db, session_id, user)
    if session:
        chat_runs.stop(session_id, discard=True, wait=1)
    if workspace:
        if session:
            app_db.query(ChatMessage).filter(ChatMessage.session_id == session_id).delete()
            app_db.query(ChatSession).filter(ChatSession.id == session_id).delete()
        if workspace.is_default:
            app_db.query(WorkspaceCircular).filter(
                WorkspaceCircular.workspace_id == workspace.id
            ).delete()
            workspace.last_circular_id = None
            workspace.updated_at = datetime.utcnow()
        else:
            app_db.delete(workspace)
        app_db.commit()
        return {"success": True}
    if _workspace_id_from_chat_session(session_id):
        return JSONResponse({"error": "Workspace not found"}, status_code=404)

    if not session:
        return JSONResponse({"error": "Session not found"}, status_code=404)
    app_db.query(ChatMessage).filter(ChatMessage.session_id == session_id).delete()
    app_db.delete(session)
    app_db.commit()
    return {"success": True}


def _owned_chat_session(
    app_db: Session, session_id: str, user: User
) -> ChatSession | None:
    """A chat session, but only if it belongs to this user.

    Every route that loads a session by id goes through here. Filtering by owner at each
    call site instead would work right up until someone adds the eleventh route and
    forgets, and the failure mode of that omission is one tester reading another's
    conversation.

    Returns None for both "no such session" and "not yours", which the routes turn into
    the same 404. A 403 would confirm the id exists.
    """
    return (
        app_db.query(ChatSession)
        .filter(ChatSession.id == session_id, ChatSession.user_id == user.id)
        .first()
    )


def _ordered_chat_messages(app_db: Session, session_id: str) -> list[ChatMessage]:
    """Chat messages live in the application database — `db` here would be the corpus."""
    return app_db.query(ChatMessage).filter(
        ChatMessage.session_id == session_id
    ).order_by(ChatMessage.created_at, ChatMessage.id).all()


def _generation_history(app_db: Session, session_id: str) -> list[dict]:
    """Read only prompt fields and return the connection before provider I/O.

    Both routes have already committed the user message. Rollback ends just the
    history read and keeps the blocking route's session object attached for saving.
    """
    rows = app_db.query(ChatMessage.role, ChatMessage.content).filter(
        ChatMessage.session_id == session_id
    ).order_by(ChatMessage.created_at, ChatMessage.id).all()
    app_db.rollback()
    return [{"role": row.role, "content": row.content} for row in rows]


def _earlier_steps(app_db: Session, session_id: str) -> list[list[dict]]:
    """The research steps behind the latest answers, oldest first, for `chat_memory`.

    Beside `_generation_history` rather than in it: those rows go to the provider as they
    are. An edited question has already had the answers after it deleted, so their reading
    is not remembered either.
    """
    rows = app_db.query(ChatMessage.steps_json).filter(
        ChatMessage.session_id == session_id,
        ChatMessage.role == "assistant",
        ChatMessage.steps_json.isnot(None),
    ).order_by(
        ChatMessage.created_at.desc(), ChatMessage.id.desc()
    ).limit(MAX_EARLIER_ANSWERS).all()
    app_db.rollback()
    return [_safe_json_list(row.steps_json) for row in reversed(rows)]


def _truncate_chat_messages(
    app_db: Session,
    session_id: str,
    message_id: str,
    *,
    include_message: bool,
) -> ChatMessage | None:
    messages = _ordered_chat_messages(app_db, session_id)
    target_index = next(
        (index for index, message in enumerate(messages) if message.id == message_id),
        None,
    )
    if target_index is None:
        return None

    target = messages[target_index]
    delete_from = target_index if include_message else target_index + 1
    delete_ids = [message.id for message in messages[delete_from:]]
    if delete_ids:
        app_db.query(ChatMessage).filter(ChatMessage.id.in_(delete_ids)).delete(
            synchronize_session=False
        )
    return target


@router.delete("/api/chat/sessions/{session_id}/messages/{message_id}")
def truncate_chat_session(
    session_id: str,
    message_id: str,
    app_db: Session = Depends(get_app_db),
    user: User = Depends(current_user),
):
    session = _owned_chat_session(app_db, session_id, user)
    if not session:
        return JSONResponse({"error": "Session not found"}, status_code=404)
    chat_runs.stop(session_id, discard=True, wait=1)
    if not _truncate_chat_messages(
        app_db, session_id, message_id, include_message=True
    ):
        return JSONResponse({"error": "Message not found"}, status_code=404)

    session.updated_at = datetime.utcnow()
    app_db.commit()
    return {"success": True}


def _message_steps(message: ChatMessage) -> list[dict]:
    """The stored research steps of one message, or nothing readable."""
    return [
        step for step in _safe_json_list(message.steps_json)
        if isinstance(step, dict) and step.get("v") == STEP_SCHEMA_VERSION
    ]


def _steps_visible_to(user: User) -> bool:
    """Whether research steps are offered to this account at all.

    Admin-only while the feature settles: every turn records its steps regardless, so
    lifting the gate later exposes the history that was accumulating behind it rather
    than starting the record from that day.
    """
    return bool(user.is_admin)


def _message_payload(message: ChatMessage, db: Session, user: User) -> dict:
    return {
        "id": message.id,
        "role": message.role,
        "content": message.content,
        "circular_ids": resolve_identity_ids(
            db, _normalize_circular_ids(_safe_json_list(message.circular_ids))),
        "law_ids": _normalize_circular_ids(_safe_json_list(message.law_ids)),
        "steps": _step_headers(message, user),
        **_message_verification(message, user),
        "created_at": _isoformat(message.created_at),
    }


def _step_headers(message: ChatMessage, user: User) -> list[dict]:
    """The name of each step, and nothing else.

    What a step *found* does not travel with the conversation: a turn that searched
    the corpus three times carries more evidence than the answer it produced, and
    almost none of it is ever opened. One is fetched when a reader clicks it.

    The names do travel, because a list of "Step 1, Step 2, Step 3" gives a reader no
    way to choose which one to open — and the live turn already shows these labels as
    it works, so a reloaded conversation would otherwise read as less than it did
    while it was running.
    """
    if not _steps_visible_to(user):
        return []
    return [{"label": step.get("label") or "Research step"} for step in _message_steps(message)]


# Which R6 checks the chat shows. Every check still runs, is stored on the message and is
# recorded in the trace, so benchmark rounds keep measuring it; this only decides what a
# reader sees. Supersession is off: its false positives (reference spellings, coarse
# `amends` edges) cost more trust in the chat than its hits earn, and warnings are stored
# when an answer is written, so ones raised before a fix stay on old answers.
_CHAT_VISIBLE_CHECKS = frozenset({"grounding"})


def _chat_visible_warnings(warnings: list | None) -> list[dict]:
    return [
        item for item in warnings or []
        if isinstance(item, dict) and item.get("check") in _CHAT_VISIBLE_CHECKS
    ]


def _message_verification(message: ChatMessage, user: User) -> dict:
    """R6's warnings on one answer, as a payload fragment — empty when there are none.

    Behind the same gate as the research steps while warn-only checks are being measured:
    a false positive shown to every reader would cost more trust than the check earns
    until the rate is known. Only `_CHAT_VISIBLE_CHECKS` are shown.
    """
    if not _steps_visible_to(user):
        return {}
    warnings = _chat_visible_warnings(_safe_json_list(message.verification_json))
    return {"verification": warnings} if warnings else {}


def _log_failed_turn(exc: Exception, session_id: str, trace: TraceHandle | None) -> None:
    """Keep the reason an answer failed. The reader is told only what they can act on."""
    logging.error(
        "Chat answer failed (session %s, trace %s): %s",
        session_id, trace.trace_id if trace else "not recorded", describe_failure(exc),
    )


def _finish_answer(client, answer: str, db: Session) -> str:
    """What is done to an answer before it is saved: its citations' pages, its charts and its figures."""
    try:
        place = getattr(client, "place_citations", None)
        answer = place(answer) if place else answer
    except Exception:
        logging.warning("Citation pages could not be added", exc_info=True)
    return _draw_charts(client, answer, db)


def _draw_charts(client, answer: str, db: Session) -> str:
    """Check the answer's charts and key figures before it is saved. None is ever saved unchecked."""
    if not (CHART_BLOCK.search(answer) or FIGURES_BLOCK.search(answer)):
        return answer
    try:
        return client.draw_charts(answer, db)
    except Exception:
        logging.warning("Chart checking failed", exc_info=True)
        return CHART_BLOCK.sub(NOT_CHECKED, without_figures(answer).rstrip())


def _verify_turn(client, answer: str, db: Session, selected_ids: list[str]) -> list[dict]:
    """Run R6 on a finished answer with the turn's own client; nothing on failure.

    Guarded here as well as inside `AIClient.verify_answer`: the answer is already
    written when this runs, and no check — or a client that has none — may cost the
    reader it.
    """
    verify = getattr(client, "verify_answer", None)
    if verify is None or not answer.strip():
        return []
    try:
        return verify(answer, db, selected_ids) or []
    except Exception:
        logging.warning("Answer verification failed", exc_info=True)
        return []


@router.get("/api/chat/sessions/{session_id}/messages/{message_id}/steps/{step_index}")
def chat_message_step(
    session_id: str,
    message_id: str,
    step_index: int,
    app_db: Session = Depends(get_app_db),
    user: User = Depends(current_user),
):
    """One research step behind an answer, as it was recorded when the turn ran.

    Read-only and entirely deterministic — the digest was parsed from the tool's own
    payload at the time, so opening a step costs a database read and nothing else.
    """
    # 404 rather than 403 on the gate as well as on ownership: an account that is not
    # offered steps should see the route the way it sees any path that is not there.
    if not _steps_visible_to(user):
        return JSONResponse({"error": "Not found"}, status_code=404)
    if not _owned_chat_session(app_db, session_id, user):
        return JSONResponse({"error": "Session not found"}, status_code=404)
    message = app_db.query(ChatMessage).filter(
        ChatMessage.id == message_id, ChatMessage.session_id == session_id
    ).first()
    if not message:
        return JSONResponse({"error": "Message not found"}, status_code=404)
    steps = _message_steps(message)
    if step_index < 0 or step_index >= len(steps):
        return JSONResponse({"error": "Step not found"}, status_code=404)
    return {"index": step_index, "step_count": len(steps), "step": steps[step_index]}


@router.get("/api/chat/sessions/{session_id}/messages/{message_id}/sources")
def chat_message_sources(
    session_id: str,
    message_id: str,
    db: Session = Depends(get_db),
    app_db: Session = Depends(get_app_db),
    user: User = Depends(current_user),
):
    """The documents an answer cites, each with the sentence that bears it out.

    For every account, unlike the research steps: it says only what the corpus says.
    """
    if not _owned_chat_session(app_db, session_id, user):
        return JSONResponse({"error": "Session not found"}, status_code=404)
    message = app_db.query(ChatMessage).filter(
        ChatMessage.id == message_id, ChatMessage.session_id == session_id
    ).first()
    if not message:
        return JSONResponse({"error": "Message not found"}, status_code=404)
    return answer_sources(db, message.content) if message.role == "assistant" else []


def _build_chat_circulars_context(
    db: Session,
    circular_ids: list[str],
    query: str = "",
    max_context_tokens: int = 4000,
    law_ids: Collection[str] = (),
) -> str:
    circular_ids = resolve_identity_ids(db, circular_ids or [])
    context, _ = build_chat_context(
        db, circular_ids, query, max_context_tokens, law_ids=law_ids
    )
    return context


def _requested_documents(
    db: Session, body: "ChatMessageRequest", workspace: ResearchWorkspace | None,
) -> tuple[list[str], list[str]]:
    """The circulars and laws a message asks to attach.

    A workspace's selection is its pins, which are circulars. Some rows of SBP's laws listing
    are circulars we hold, and have no text of their own: those are attached as the circular.
    """
    circular_ids = resolve_identity_ids(db, _normalize_circular_ids(body.circular_ids))
    if workspace:
        return circular_ids, []
    laws = attached_laws(db, _normalize_circular_ids(body.law_ids))
    circular_ids = list(dict.fromkeys(
        [*circular_ids, *(law.circular_id for law in laws if law.circular_id)]))
    return circular_ids, [law.id for law in laws if not law.circular_id]


def _chat_turn_circular_ids(
    db: Session,
    circular_ids: list[str],
    message: str,
) -> list[str]:
    """Add referenced or freshness-matched circulars without pinning them."""
    circular_ids = resolve_identity_ids(db, circular_ids or [])
    inferred_ids = query_context_circular_ids(db, message)
    return list(dict.fromkeys([
        *inferred_ids,
        *circular_ids,
    ]))


def get_or_create_chat_session(
    app_db, session_id, message, circular_ids, workspace, user, workspace_circulars=None,
    law_ids=(),
):
    """Resolve (and persist) the ChatSession for a chat turn.

    Returns ``(session, session_id, circular_ids)``. A new id is minted when none was
    supplied or the referenced session is missing; workspace sessions always adopt the
    workspace name and its pinned circulars as the authoritative selection.

    ``workspace_circulars`` is the corpus lookup from ``_load_workspace_circulars``,
    needed only on the workspace path; sessions live in the application database, so
    this function never holds a corpus session of its own.
    """
    if workspace:
        circular_ids = _workspace_circular_ids(workspace, workspace_circulars or {})
        session = _owned_chat_session(app_db, session_id, user)
        if not session:
            session = ChatSession(
                id=session_id,
                user_id=user.id,
                title=workspace.name,
                circular_ids=json.dumps(circular_ids),
            )
            app_db.add(session)
        else:
            session.title = workspace.name
    elif not session_id:
        session_id = str(uuid.uuid4())
        session = ChatSession(
            id=session_id,
            user_id=user.id,
            title=message[:80],
            circular_ids=json.dumps(circular_ids),
        )
        app_db.add(session)
    else:
        session = _owned_chat_session(app_db, session_id, user)
        if not session:
            session_id = str(uuid.uuid4())
            session = ChatSession(
                id=session_id,
                user_id=user.id,
                title=message[:80],
                circular_ids=json.dumps(circular_ids),
            )
            app_db.add(session)
    session.circular_ids = json.dumps(circular_ids)
    session.law_ids = json.dumps(list(law_ids)) if law_ids else None
    session.updated_at = datetime.utcnow()
    return session, session_id, circular_ids


class ChatMessageRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    message: str = ""
    session_id: str | None = None
    circular_ids: Any = Field(default_factory=list)
    law_ids: Any = Field(default_factory=list)


class ChatStreamRequest(ChatMessageRequest):
    replace_message_id: str | None = None


@router.post("/api/chat")
def chat_message(
    body: ChatMessageRequest,
    db: Session = Depends(get_db),
    app_db: Session = Depends(get_app_db),
    user: User = Depends(current_user),
):
    message = body.message or ""
    session_id = body.session_id
    workspace = _get_workspace_for_chat_session(app_db, session_id, user.id)

    if not message.strip():
        return JSONResponse({"error": "Message cannot be empty"}, status_code=400)
    if _workspace_id_from_chat_session(session_id) and not workspace:
        return JSONResponse({"error": "Workspace not found"}, status_code=404)

    circular_ids, law_ids = _requested_documents(db, body, workspace)
    session, session_id, circular_ids = get_or_create_chat_session(
        app_db, session_id, message, circular_ids, workspace, user,
        _load_workspace_circulars(db, workspace) if workspace else None, law_ids,
    )
    turn_circular_ids = _chat_turn_circular_ids(db, circular_ids, message)

    user_msg = ChatMessage(
        id=str(uuid.uuid4()),
        session_id=session_id,
        role="user",
        content=message,
        circular_ids=json.dumps(circular_ids) if circular_ids else None,
        law_ids=json.dumps(law_ids) if law_ids else None,
    )
    app_db.add(user_msg)
    app_db.commit()

    trace_kwargs = {
        "chat_session_id": session_id,
        "target_kind": "chat_session",
        "target_id": session_id,
        "user_id": user.id,
        "user_message_id": user_msg.id,
        "metadata": {
            "user_message_id": user_msg.id,
            "selected_circular_ids": turn_circular_ids,
            "selected_law_ids": law_ids,
            "workspace_id": workspace.id if workspace else None,
        },
    }
    trace = None
    try:
        with trace_operation("chat.turn", "web_chat", **trace_kwargs) as trace:
            emit_event("context", {
                "user_message": message,
                "selected_circular_ids": turn_circular_ids,
                "selected_law_ids": law_ids,
            }, stage="chat.context")
            chat_messages = _generation_history(app_db, session_id)
            earlier_steps = _earlier_steps(app_db, session_id)
            db.rollback()  # Selection and reference resolution are read-only.
            client = get_ai_client_for_user(user)
            client.selected_law_ids = law_ids
            circulars_context = _build_chat_circulars_context(
                db, turn_circular_ids, message, client.config.max_context_tokens, law_ids
            )
            db.rollback()
            db.info["chat_read_only"] = True
            response_text = client.chat(
                chat_messages, db, circulars_context=circulars_context,
                selected_circular_ids=turn_circular_ids,
                earlier_steps=earlier_steps,
            )
            emit_event("normalized_result", {"response": response_text}, stage="chat.result")
            response_text = _finish_answer(client, response_text, db)
            verification = _verify_turn(client, response_text, db, turn_circular_ids)
            # No narration to attach on this path: without a stream there is nothing
            # to have narrated, so the steps carry their tool labels alone.
            steps = client.turn_steps
            assistant_msg = ChatMessage(
                id=str(uuid.uuid4()), session_id=session_id,
                role="assistant", content=response_text,
                steps_json=json.dumps(steps) if steps else None,
                verification_json=json.dumps(verification) if verification else None,
            )
            app_db.add(assistant_msg)
            session.updated_at = datetime.utcnow()
            app_db.commit()
            emit_event("persisted_result", {
                "persisted": True, "message_id": assistant_msg.id,
                "chat_session_id": session_id,
            }, stage="chat.persist")
    except Exception as exc:
        _log_failed_turn(exc, session_id, trace)
        response_text = friendly_chat_error(exc)
        assistant_msg = ChatMessage(
            id=str(uuid.uuid4()), session_id=session_id,
            role="assistant", content=response_text,
        )
        app_db.add(assistant_msg)
        session.updated_at = datetime.utcnow()
        app_db.commit()

    payload = {"response": response_text, "session_id": session_id}
    if assistant_msg.verification_json:
        payload.update(_message_verification(assistant_msg, user))
    return payload


_BUSY = "An answer is still being written in this conversation. Wait for it, or stop it first."


def _follow(run: ChatRun) -> StreamingResponse:
    return StreamingResponse(
        run.follow(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/api/chat/sessions/{session_id}/stream")
def follow_chat_answer(
    session_id: str,
    app_db: Session = Depends(get_app_db),
    user: User = Depends(current_user),
):
    """The answer being written in a conversation, from its start. 204 when there is none."""
    if not _owned_chat_session(app_db, session_id, user):
        return JSONResponse({"error": "Session not found"}, status_code=404)
    run = chat_runs.get(session_id)
    return _follow(run) if run else Response(status_code=204)


@router.post("/api/chat/sessions/{session_id}/stop")
def stop_chat_answer(
    session_id: str,
    app_db: Session = Depends(get_app_db),
    user: User = Depends(current_user),
):
    """End the answer being written. `saved` is false if it is still on its way out."""
    if not _owned_chat_session(app_db, session_id, user):
        return JSONResponse({"error": "Session not found"}, status_code=404)
    app_db.rollback()  # Nothing is held open while the turn writes what it has.
    return {"saved": chat_runs.stop(session_id)}


@router.post("/api/chat/stream")
def chat_message_stream(
    body: ChatStreamRequest,
    db: Session = Depends(get_db),
    app_db: Session = Depends(get_app_db),
    user: User = Depends(current_user),
):
    message = body.message or ""
    session_id = body.session_id
    replace_message_id = body.replace_message_id
    workspace = _get_workspace_for_chat_session(app_db, session_id, user.id)

    if not message.strip():
        return JSONResponse({"error": "Message cannot be empty"}, status_code=400)
    if _workspace_id_from_chat_session(session_id) and not workspace:
        return JSONResponse({"error": "Workspace not found"}, status_code=404)

    if replace_message_id and not session_id:
        return JSONResponse(
            {"error": "A session is required to replace a message"}, status_code=400
        )
    if session_id and _owned_chat_session(app_db, session_id, user):
        if chat_runs.get(session_id):
            return JSONResponse({"error": _BUSY}, status_code=409)
        # One that was stopped and is still ending must not save under the new question.
        chat_runs.stop(session_id, discard=True, wait=0)

    circular_ids, law_ids = _requested_documents(db, body, workspace)
    session, session_id, circular_ids = get_or_create_chat_session(
        app_db, session_id, message, circular_ids, workspace, user,
        _load_workspace_circulars(db, workspace) if workspace else None, law_ids,
    )
    turn_circular_ids = _chat_turn_circular_ids(db, circular_ids, message)

    if replace_message_id:
        user_msg = _truncate_chat_messages(
            app_db, session_id, replace_message_id, include_message=False
        )
        if not user_msg or user_msg.role != "user":
            app_db.rollback()
            return JSONResponse({"error": "User message not found"}, status_code=404)
        user_msg.content = message
        user_msg.circular_ids = json.dumps(circular_ids) if circular_ids else None
        user_msg.law_ids = json.dumps(law_ids) if law_ids else None
    else:
        user_msg = ChatMessage(
            id=str(uuid.uuid4()),
            session_id=session_id,
            role="user",
            content=message,
            circular_ids=json.dumps(circular_ids) if circular_ids else None,
            law_ids=json.dumps(law_ids) if law_ids else None,
        )
        app_db.add(user_msg)
    # Capture before commit expires ORM objects. Reading them inside the
    # generator would reopen the request session or touch detached instances.
    user_message_id = user_msg.id
    workspace_id = workspace.id if workspace else None
    user_id, shows_steps = user.id, _steps_visible_to(user)
    app_db.commit()
    db.rollback()

    def turn_events(run: ChatRun) -> Iterator[Event]:
        # The turn runs on its own thread and outlives this request, whose sessions are
        # closed when the handler returns, so it opens its own pair: the corpus for retrieval,
        # the application database for the messages it writes.
        stream_db = SessionLocal()
        stream_app_db = AppSessionLocal()
        # Text streamed since the last tool call. A model that is about to call a
        # tool narrates first ("Let me search the corpus…"); that narration is
        # progress reporting, not part of the answer. It is flushed into the tool
        # status event when the call arrives, so only the final segment — the text
        # written after the last tool returned — survives as the saved answer.
        answer_parts: list[str] = []
        persisted = False
        # The turn's client, hoisted so the persist paths below — including the ones
        # that run after a failure — can read the research steps off it.
        client = None
        # (index into the step list, narration that preceded it). The model's
        # "Let me pull the circular…" is the best label a step has, but it is
        # assembled here from streamed tokens, so it is stitched on at the end.
        note_marks: list[tuple[int, str]] = []
        trace = None

        def collected_steps() -> list[dict]:
            if client is None:
                return []
            steps = client.turn_steps
            for offset, note in note_marks:
                if 0 <= offset < len(steps):
                    steps[offset]["note"] = note
            return steps

        def persist(
            text: str, partial: bool, verification: list[dict] | None = None,
        ) -> str | None:
            """Save the assistant turn. Returns the new message id, or None."""
            nonlocal persisted
            if persisted or not text.strip() or run.discard.is_set():
                return None
            stream_session = stream_app_db.query(ChatSession).filter(
                ChatSession.id == session_id, ChatSession.user_id == user_id
            ).first()
            if stream_session is None:  # Deleted while the answer was being written.
                return None
            steps = collected_steps()
            assistant_msg = ChatMessage(
                id=str(uuid.uuid4()), session_id=session_id,
                role="assistant", content=text,
                steps_json=json.dumps(steps) if steps else None,
                verification_json=json.dumps(verification) if verification else None,
            )
            stream_app_db.add(assistant_msg)
            stream_session.updated_at = datetime.utcnow()
            stream_app_db.commit()
            persisted = True
            emit_event("persisted_result", {
                "persisted": True, "message_id": assistant_msg.id,
                "chat_session_id": session_id, "partial": partial,
            }, stage="chat.persist")
            return assistant_msg.id

        try:
            with trace_operation(
                "chat.turn", "web_chat", chat_session_id=session_id,
                target_kind="chat_session", target_id=session_id,
                user_id=user_id, user_message_id=user_message_id,
                metadata={
                    "user_message_id": user_message_id,
                    "selected_circular_ids": turn_circular_ids,
                    "selected_law_ids": law_ids,
                    "workspace_id": workspace_id,
                    "stream": True,
                },
            ) as trace:
                emit_event("context", {
                    "user_message": message,
                    "selected_circular_ids": turn_circular_ids,
                    "selected_law_ids": law_ids,
                }, stage="chat.context")
                yield "meta", {
                    "session_id": session_id, "user_message_id": user_message_id,
                }

                chat_messages = _generation_history(stream_app_db, session_id)
                earlier_steps = _earlier_steps(stream_app_db, session_id)
                client = get_ai_client_for_user(user)
                client.stop_requested = run.stop
                client.selected_law_ids = law_ids
                circulars_context = _build_chat_circulars_context(
                    stream_db, turn_circular_ids, message,
                    client.config.max_context_tokens, law_ids,
                )

                stream_db.rollback()
                stream_db.info["chat_read_only"] = True
                for chunk in client.stream_chat(
                    chat_messages, stream_db,
                    circulars_context=circulars_context,
                    selected_circular_ids=turn_circular_ids,
                    earlier_steps=earlier_steps,
                ):
                    if isinstance(chunk, dict):
                        if chunk.get("phase") == "tools":
                            note = "".join(answer_parts).strip()
                            offset = chunk.get("step_offset")
                            if isinstance(offset, int) and note:
                                note_marks.append((offset, note))
                            # `step_offset` is bookkeeping for the note above. The
                            # client is told nothing about stored steps here — it asks
                            # for one when a reader opens it.
                            chunk = {
                                key: value for key, value in chunk.items()
                                if key != "step_offset"
                            }
                            chunk["note"] = note
                            answer_parts.clear()
                        yield "status", chunk
                        continue
                    answer_parts.append(chunk)
                    yield "token", {"content": chunk}

                response_text = _finish_answer(client, "".join(answer_parts), stream_db)
                emit_event("normalized_result", {"response": response_text}, stage="chat.result")
                # Checked on the saved segment — the text after the last tool call —
                # since that is the answer a reader keeps. A partial answer is not
                # checked: the model had not finished citing.
                verification = _verify_turn(client, response_text, stream_db, turn_circular_ids)
                message_id = persist(response_text, partial=False, verification=verification)
                done = {"session_id": session_id, "message_id": message_id}
                shown = _chat_visible_warnings(verification)
                if shown and shows_steps:
                    done["verification"] = shown
                yield "done", done
        except TurnStopped:
            pass  # Saved below, with every other way a turn is stopped.
        except Exception as e:
            _log_failed_turn(e, session_id, trace)
            stream_db.rollback()
            stream_app_db.rollback()
            # A stream that dies mid-answer used to discard everything the model had
            # already written — the user watched text appear, then lose it on the
            # next reload. Keep the partial so the turn survives in history and the
            # UI can offer to continue it.
            partial_text = "".join(answer_parts)
            persist(_finish_answer(client, partial_text, stream_db), partial=True)
            yield "error", {
                "error": friendly_chat_error(e),
                "session_id": session_id,
                "partial": bool(partial_text.strip()),
            }
        finally:
            # Reached unsaved only when the turn was stopped: `chat_runs` closes this
            # generator, or the client raised `TurnStopped`. Unlike the error path — where the
            # fragment is the whole of what the model managed to say, however
            # short — a stop usually lands mid tool-loop, where the buffer holds
            # the model's narration ("Let me pull the circular…") rather than an
            # answer. Keeping those turned history into a list of stubs, so only a
            # substantive fragment is worth a row.
            leftover = "".join(answer_parts)
            if not persisted and (len(leftover.strip()) >= 160 or "\n" in leftover):
                try:
                    persist(_finish_answer(client, leftover, stream_db), partial=True)
                except Exception:
                    stream_app_db.rollback()
            stream_db.close()
            stream_app_db.close()

    run = ChatRun(session_id)
    if not chat_runs.start(run, turn_events):
        return JSONResponse({"error": _BUSY}, status_code=409)
    return _follow(run)
