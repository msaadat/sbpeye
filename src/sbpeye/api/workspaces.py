"""Workspaces API routes."""

import json
import uuid
from datetime import datetime

from fastapi import APIRouter, Body, Depends
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from ..auth_routes import current_user
from ..database import get_app_db, get_db
from ..identity_aliases import resolve_id as resolve_identity_id
from ..models import (
    ChatMessage,
    ChatSession,
    Circular,
    ResearchWorkspace,
    User,
    WorkspaceCircular,
)
from .serializers import (
    WORKSPACE_CHAT_SESSION_PREFIX,
    _ensure_default_workspace,
    _load_workspace_circulars,
    _owned_workspace,
    _workspace_id_from_chat_session,
    _workspace_payload,
)

router = APIRouter()


# --- Research Workspaces ---

@router.get("/api/workspaces")
def list_research_workspaces(
    db: Session = Depends(get_db),
    app_db: Session = Depends(get_app_db),
    user: User = Depends(current_user),
):
    _ensure_default_workspace(app_db, user.id)
    workspaces = app_db.query(ResearchWorkspace).filter(
        ResearchWorkspace.user_id == user.id
    ).order_by(
        ResearchWorkspace.is_default.desc(),
        ResearchWorkspace.created_at.asc(),
        ResearchWorkspace.id.asc(),
    ).all()
    # Loaded even though the circulars themselves are not serialized here: the pin ids
    # and count are filtered against the corpus, so an empty map would report every
    # workspace as holding nothing.
    circulars = _load_workspace_circulars(db, *workspaces)
    return [
        _workspace_payload(workspace, circulars, include_circulars=False)
        for workspace in workspaces
    ]


@router.get("/api/workspaces/default")
def get_default_research_workspace(
    db: Session = Depends(get_db),
    app_db: Session = Depends(get_app_db),
    user: User = Depends(current_user),
):
    workspace = _ensure_default_workspace(app_db, user.id)
    return _workspace_payload(workspace, _load_workspace_circulars(db, workspace))


@router.post("/api/workspaces")
def create_research_workspace(
    data: dict = Body(...),
    db: Session = Depends(get_db),
    app_db: Session = Depends(get_app_db),
    user: User = Depends(current_user),
):
    name = data.get("name")
    if not isinstance(name, str) or not name.strip():
        return JSONResponse({"error": "Workspace name cannot be empty"}, status_code=400)

    search_state = data.get("search_state", {})
    if search_state is None:
        search_state = {}
    if not isinstance(search_state, dict):
        return JSONResponse({"error": "search_state must be an object"}, status_code=400)

    last_circular_id = data.get("last_circular_id")
    if last_circular_id is not None and not isinstance(last_circular_id, str):
        return JSONResponse({"error": "last_circular_id must be a string"}, status_code=400)

    workspace = ResearchWorkspace(
        id=str(uuid.uuid4()),
        user_id=user.id,
        name=name.strip()[:120],
        is_default=0,
        search_state=json.dumps(search_state),
        last_circular_id=last_circular_id or None,
    )
    app_db.add(workspace)
    app_db.commit()
    app_db.refresh(workspace)
    return _workspace_payload(workspace, _load_workspace_circulars(db, workspace))


@router.get("/api/workspaces/{workspace_id}")
def get_research_workspace(
    workspace_id: str,
    db: Session = Depends(get_db),
    app_db: Session = Depends(get_app_db),
    user: User = Depends(current_user),
):
    workspace = _owned_workspace(app_db, workspace_id, user.id)
    if not workspace:
        return JSONResponse({"error": "Workspace not found"}, status_code=404)
    return _workspace_payload(workspace, _load_workspace_circulars(db, workspace))


@router.patch("/api/workspaces/{workspace_id}")
def update_research_workspace(
    workspace_id: str,
    data: dict = Body(...),
    db: Session = Depends(get_db),
    app_db: Session = Depends(get_app_db),
    user: User = Depends(current_user),
):
    workspace = _owned_workspace(app_db, workspace_id, user.id)
    if not workspace:
        return JSONResponse({"error": "Workspace not found"}, status_code=404)

    if "name" in data:
        if workspace.is_default:
            return JSONResponse({"error": "Default workspace cannot be renamed"}, status_code=400)
        name = data.get("name")
        if not isinstance(name, str) or not name.strip():
            return JSONResponse({"error": "Workspace name cannot be empty"}, status_code=400)
        workspace.name = name.strip()[:120]

    if "search_state" in data:
        search_state = data.get("search_state") or {}
        if not isinstance(search_state, dict):
            return JSONResponse({"error": "search_state must be an object"}, status_code=400)
        workspace.search_state = json.dumps(search_state)

    if "last_circular_id" in data:
        last_circular_id = data.get("last_circular_id")
        if last_circular_id is not None and not isinstance(last_circular_id, str):
            return JSONResponse({"error": "last_circular_id must be a string"}, status_code=400)
        workspace.last_circular_id = last_circular_id or None

    workspace.updated_at = datetime.utcnow()
    app_db.commit()
    app_db.refresh(workspace)
    return _workspace_payload(workspace, _load_workspace_circulars(db, workspace))


@router.delete("/api/workspaces/{workspace_id}")
def delete_research_workspace(
    workspace_id: str,
    app_db: Session = Depends(get_app_db),
    user: User = Depends(current_user),
):
    workspace = _owned_workspace(app_db, workspace_id, user.id)
    if not workspace:
        return JSONResponse({"error": "Workspace not found"}, status_code=404)
    if workspace.is_default:
        return JSONResponse({"error": "Default workspace cannot be deleted"}, status_code=400)
    doomed = [
        session.id
        for session in app_db.query(ChatSession).filter(
            ChatSession.user_id == user.id,
            ChatSession.id.startswith(WORKSPACE_CHAT_SESSION_PREFIX),
        ).all()
        if _workspace_id_from_chat_session(session.id) == workspace.id
    ]
    if doomed:
        app_db.query(ChatMessage).filter(
            ChatMessage.session_id.in_(doomed)
        ).delete(synchronize_session=False)
        app_db.query(ChatSession).filter(
            ChatSession.id.in_(doomed)
        ).delete(synchronize_session=False)
    app_db.delete(workspace)
    app_db.commit()
    return {"success": True}


@router.post("/api/workspaces/{workspace_id}/circulars")
def pin_workspace_circular(
    workspace_id: str,
    data: dict = Body(...),
    db: Session = Depends(get_db),
    app_db: Session = Depends(get_app_db),
    user: User = Depends(current_user),
):
    workspace = _owned_workspace(app_db, workspace_id, user.id)
    if not workspace:
        return JSONResponse({"error": "Workspace not found"}, status_code=404)

    circular_id = data.get("circular_id")
    if not isinstance(circular_id, str) or not circular_id.strip():
        return JSONResponse({"error": "circular_id is required"}, status_code=400)
    circular_id = resolve_identity_id(db, circular_id)

    circular = db.query(Circular).filter(Circular.id == circular_id).first()
    if not circular:
        return JSONResponse({"error": "Circular not found"}, status_code=404)

    link = app_db.query(WorkspaceCircular).filter(
        WorkspaceCircular.workspace_id == workspace.id,
        WorkspaceCircular.circular_id == circular_id,
    ).first()
    if not link:
        link = WorkspaceCircular(
            workspace_id=workspace.id,
            circular_id=circular_id,
            role="pinned",
            added_at=datetime.utcnow(),
        )
        app_db.add(link)
    link.last_viewed_at = datetime.utcnow()
    workspace.updated_at = datetime.utcnow()
    app_db.commit()
    app_db.refresh(workspace)
    return _workspace_payload(workspace, _load_workspace_circulars(db, workspace))


@router.delete("/api/workspaces/{workspace_id}/circulars/{circular_id}")
def unpin_workspace_circular(
    workspace_id: str,
    circular_id: str,
    db: Session = Depends(get_db),
    app_db: Session = Depends(get_app_db),
    user: User = Depends(current_user),
):
    circular_id = resolve_identity_id(db, circular_id)
    workspace = _owned_workspace(app_db, workspace_id, user.id)
    if not workspace:
        return JSONResponse({"error": "Workspace not found"}, status_code=404)

    link = app_db.query(WorkspaceCircular).filter(
        WorkspaceCircular.workspace_id == workspace.id,
        WorkspaceCircular.circular_id == circular_id,
    ).first()
    if link:
        app_db.delete(link)
        if workspace.last_circular_id == circular_id:
            workspace.last_circular_id = None
        workspace.updated_at = datetime.utcnow()
        app_db.commit()
    app_db.refresh(workspace)
    return _workspace_payload(workspace, _load_workspace_circulars(db, workspace))
