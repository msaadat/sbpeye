"""Pure serialization, payload-shaping, and workspace/settings helpers for the API.

These were extracted from ``main.py`` so route handlers stay thin and the response
shapes live in one place (and can be reused from the CLI). Nothing here owns the
FastAPI app; functions take a SQLAlchemy ``Session`` explicitly where they touch the DB.
"""

from datetime import datetime

import json

from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, defer, joinedload, selectinload

from ..ai import AIConfig, get_provider_api_key, get_provider_definition, normalize_provider
from ..embeddings import EmbeddingConfig
from ..env import managed_env_path, set_managed_env_value, unset_managed_env_value
from ..models import (
    Attachment,
    CachedDocument,
    ChatSession,
    Circular,
    CircularRelationship,
    RegDocument,
    RegDocumentLink,
    RegDocumentRelationship,
    RegDocumentVersion,
    ResearchWorkspace,
    WorkspaceCircular,
)
from ..ocr import machine_read_pages
from ..scraper.laws import split_law_title

DEFAULT_WORKSPACE_ID = "default"
DEFAULT_WORKSPACE_NAME = "Default"
WORKSPACE_CHAT_SESSION_PREFIX = "workspace:"


# --- Primitive formatting helpers ---

def _parse_year(val: str | None) -> int | None:
    return int(val) if val and val.isdigit() else None


def _format_timestamp(value: datetime | str | None) -> str:
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M")
    return value or "Never"


def _safe_json_list(value: str | None) -> list:
    if not value:
        return []
    try:
        parsed = json.loads(value)
    except (json.JSONDecodeError, TypeError):
        return []
    return parsed if isinstance(parsed, list) else []


def _safe_json_object(value: str | None) -> dict | None:
    if not value:
        return None
    try:
        parsed = json.loads(value)
    except (json.JSONDecodeError, TypeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _normalize_circular_ids(value) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(item) for item in value if isinstance(item, (str, int))]


def _isoformat(value: datetime | None) -> str | None:
    return value.isoformat() if isinstance(value, datetime) else None


def _summary_preview(value: str | None, limit: int = 200) -> str | None:
    if not value:
        return None
    collapsed = " ".join(value.split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[:limit].rstrip() + "…"


# --- Circular serialization ---

def _circular_summary(
    circular: Circular,
    snippet: str | None = None,
    match_source: str = "circular",
    attachment_id: str | None = None,
    attachment_filename: str | None = None,
    source_ref: str | None = None,
    source_page: int | None = None,
) -> dict:
    return {
        # Lets a caller tell circular results from law results in a mixed list.
        "result_kind": "circular",
        "id": circular.id,
        "title": circular.title,
        "department": circular.department,
        "reference": circular.reference,
        "date": circular.date.strftime("%Y-%m-%d") if circular.date else None,
        "url": circular.url,
        "new_url": circular.new_url or circular.url,
        "old_url": circular.old_url,
        "summary": _summary_preview(circular.summary),
        "tags": _safe_json_list(circular.tags),
        "status": circular.status or "active",
        "snippet": snippet or "",
        "match_source": match_source,
        "attachment_id": attachment_id,
        "attachment_filename": attachment_filename,
        "source_ref": source_ref,
        "source_page": source_page,
    }


# --- Laws & regulations serialization ---

def _law_version_payload(version: RegDocumentVersion | None, include_text: bool = False) -> dict | None:
    """One captured version. `in_force` is state, not a stored flag: a version whose
    effective date has not arrived is captured but pending (see the plan's §3)."""
    if version is None:
        return None
    effective_from = version.effective_from
    payload = {
        "id": version.id,
        "content_hash": version.content_hash,
        "file_url": version.file_url,
        "file_type": version.file_type,
        "version_label": version.version_label,
        "effective_from": _isoformat(effective_from),
        "pending": bool(effective_from and effective_from > datetime.utcnow()),
        "is_current": bool(version.is_current),
        "extraction_status": version.extraction_status,
        # Pages whose text a model read off a scan, so the reader can be told.
        "machine_read_pages": machine_read_pages(version),
        "source": version.source,
        "first_seen_at": _isoformat(version.first_seen_at),
        "last_seen_at": _isoformat(version.last_seen_at),
        "has_file": bool(version.local_path),
        # Uploaded-version provenance (LAWS_UPLOADS_PLAN.md). `pinned` is the admin
        # override of the currency tiers, so a reader can say "pinned over SBP's copy"
        # rather than leaving an unexplained edition in force.
        "pinned": bool(version.pinned),
        "uploaded_by": version.uploaded_by,
        "original_filename": version.original_filename,
    }
    if include_text:
        payload["content_text"] = version.content_text
    return payload


class _EmptyAnalysis:
    """Stands in for a document that has no row to carry analysis."""

    summary = None
    tags = None
    summary_generated_at = None
    tags_generated_at = None


def _analysis_row(document: RegDocument):
    """The row carrying this document's summary and tags.

    A container's rollup is on the `RegDocument`; everything else reads from the edition
    in force. Chosen by document shape rather than by falling back from an empty value,
    so a superseded edition's analysis can never surface as the document's own.
    """
    if document.children:
        return document
    return document.current_version or _EmptyAnalysis


def load_circular_relationships(db: Session, circular_id: str) -> dict:
    """Load outgoing and incoming relationships for one circular in two SQL queries.

    Shared by ``GET /api/circulars/{id}`` and ``GET /api/circulars/{id}/relationships``
    so both endpoints return identical shapes without per-edge endpoint queries.
    Preserves unresolved targets, raw ``target_reference``, self-references, date
    formatting, and ``status`` defaults.
    """
    edges = (
        db.query(CircularRelationship)
        .filter(
            or_(
                CircularRelationship.source_id == circular_id,
                CircularRelationship.target_id == circular_id,
            )
        )
        .all()
    )
    related_ids = {
        endpoint_id
        for edge in edges
        for endpoint_id in (edge.source_id, edge.target_id)
        if endpoint_id
    }
    endpoints: dict[str, dict] = {}
    if related_ids:
        rows = (
            db.query(
                Circular.id,
                Circular.title,
                Circular.reference,
                Circular.url,
                Circular.status,
                Circular.date,
            )
            .filter(Circular.id.in_(related_ids))
            .all()
        )
        for row in rows:
            endpoints[row.id] = {
                "id": row.id,
                "title": row.title,
                "reference": row.reference,
                "url": row.url,
                "status": row.status or "active",
                "date": row.date.strftime("%Y-%m-%d") if row.date else None,
            }

    def _edge_payload(edge: CircularRelationship) -> dict:
        source = endpoints.get(edge.source_id) if edge.source_id else None
        target = endpoints.get(edge.target_id) if edge.target_id else None
        return {
            "type": edge.type,
            "source_id": edge.source_id,
            "target_id": edge.target_id,
            "target_reference": edge.target_reference,
            "confidence": edge.confidence,
            "source": dict(source) if source is not None else None,
            "target": dict(target) if target is not None else None,
        }

    return {
        "outgoing": [_edge_payload(e) for e in edges if e.source_id == circular_id],
        "incoming": [_edge_payload(e) for e in edges if e.target_id == circular_id],
    }


def law_summary_load_options():
    """Loader options for a query whose rows are going through `_law_summary`.

    `_law_summary` looks like a pure formatter and is not: reaching `current_version`
    walks `document.versions`, `_analysis_row` walks `document.children`, `parent_title`
    walks `document.parent`, and `version_count` walks the versions again. Lazily, that
    is four round trips per document — and the first of them drags
    `RegDocumentVersion.content_text` and `compliance_checklist` along.

    Use on any query that feeds `_law_summary` and does not need the text; see
    `docs/PERFORMANCE_PLAN.md` P5 and `docs/BACKEND_REVIEW.md` §3.1.
    """
    return (
        selectinload(RegDocument.versions)
        .defer(RegDocumentVersion.content_text)
        .defer(RegDocumentVersion.compliance_checklist),
        selectinload(RegDocument.children),
        selectinload(RegDocument.parent),
    )


def law_detail_load_options():
    """Loader options for a query feeding `_law_detail` (avoids per-link circular N+1)."""
    return (
        selectinload(RegDocument.versions)
        .defer(RegDocumentVersion.content_text),
        selectinload(RegDocument.parent),
        selectinload(RegDocument.children)
        .selectinload(RegDocument.versions)
        .defer(RegDocumentVersion.content_text)
        .defer(RegDocumentVersion.compliance_checklist),
        selectinload(RegDocument.entities),
        selectinload(RegDocument.outgoing_relationships)
        .joinedload(RegDocumentRelationship.target),
        selectinload(RegDocument.incoming_relationships)
        .joinedload(RegDocumentRelationship.source),
        joinedload(RegDocument.circular)
        .defer(Circular.content_text)
        .defer(Circular.compliance_checklist),
        selectinload(RegDocument.circular_links)
        .joinedload(RegDocumentLink.circular)
        .defer(Circular.content_text)
        .defer(Circular.compliance_checklist),
    )


def _law_summary(document: RegDocument, snippet: str | None = None) -> dict:
    """List-shaped payload. `result_kind` lets a caller badge mixed search results.

    Callers that hand this more than a handful of documents should build the query with
    `law_summary_load_options()`; the docstring there says what it costs when they do not.
    """
    current = document.current_version
    # "(Updated till July 16, 2026)" is state, not name. Raw `title` stays as SBP wrote
    # it; `display_title`/`version_suffix` are the split, done here because the phrase
    # set that recognises a suffix lives (and is tested) in the scraper.
    display_title, version_suffix = split_law_title(document.title)
    return {
        "result_kind": "law",
        "id": document.id,
        "title": document.title,
        "display_title": display_title,
        "version_suffix": version_suffix,
        "doc_type": document.doc_type,
        "part_label": document.part_label,
        "part_order": document.part_order,
        "parent_id": document.parent_id,
        # A part is meaningless without its container — "EXPORTS" is Chapter 12 of the
        # Foreign Exchange Manual or it is nothing. Callers that hold the whole corpus can
        # resolve `parent_id` themselves; the ones that show a law among circulars cannot.
        "parent_title": (
            split_law_title(document.parent.title)[0] if document.parent else None
        ),
        "source_url": document.source_url,
        # Stays true after an upload — SBP does still host it elsewhere. Readers
        # distinguish "we hold no copy" from "we hold an uploaded copy" by
        # `current_version`, never by this flag (LAWS_UPLOADS_PLAN.md §1.2).
        "is_external": bool(document.is_external),
        "origin": document.origin,
        "source_note": document.source_note,
        "circular_id": document.circular_id,
        "listed_date": _isoformat(document.listed_date),
        "delisted_at": _isoformat(document.delisted_at),
        "version_count": len(document.versions),
        "current_version": _law_version_payload(current),
        # Analysis of the edition in force, never of an older one (LAWS_AI_PLAN.md §4).
        # A document whose current edition has not been analysed is un-analysed, even
        # when a superseded version carries a summary — showing that one would describe
        # wording SBP no longer publishes.
        #
        # A container is the exception and is selected on explicitly, not by falling back:
        # it *has* a current version (a manifest), so a fallback would never fire, and its
        # rollup lives on the document because the manifest's hash changes whenever any
        # part does.
        "summary": _summary_preview(_analysis_row(document).summary),
        "tags": _safe_json_list(_analysis_row(document).tags),
        "snippet": snippet or "",
    }


# How much an edge is worth believing when two describe the same pair. A hyperlink to the
# document beats SBP's own grouping, which beats a model's judgement, which beats the
# document's name turning up in the text — the last of which can be an incidental mention.
_DETECTION_PRECEDENCE = ("url_scan", "listing", "ai", "name_match")


def _link_strength(link: RegDocumentLink) -> tuple[float, int]:
    precedence = _DETECTION_PRECEDENCE.index(link.detected_via) if (
        link.detected_via in _DETECTION_PRECEDENCE
    ) else len(_DETECTION_PRECEDENCE)
    return (link.confidence or 0.0, -precedence)


def _circular_regulations(circular: Circular) -> list[dict]:
    """The regulations a circular cites — the mirror of a law's `linked_circulars`.

    The graph was one-way in the UI: 688 circulars carry links, but a circular's payload
    never mentioned them, so the 809 edges were only navigable regulation-first. People
    read circular-first.

    Deduped by document: a few pairs are detected twice and the payload should name a
    document once. Confidence decides, and where it is absent — which is every duplicate
    in the corpus today — detection method breaks the tie, so the winner does not depend
    on the order rows happen to come back in.
    """
    best: dict[str, RegDocumentLink] = {}
    for link in circular.reg_links:
        if link.document is None:
            continue
        seen = best.get(link.document_id)
        if seen is None or _link_strength(link) > _link_strength(seen):
            best[link.document_id] = link

    return [
        {
            "document": _law_summary(link.document),
            "link_type": link.link_type,
            "detected_via": link.detected_via,
            "confidence": link.confidence,
        }
        for link in sorted(best.values(), key=_regulation_sort_key)
    ]


def _regulation_sort_key(link: RegDocumentLink) -> tuple:
    """Group parts under their container, container first, then chapter order.

    Sorting these by title alone strands the container among its own chapters — an FE
    circular revising four chapters lists them as BLOCKED ACCOUNTS, DEALINGS…, Foreign
    Exchange Manual, INTRODUCTORY. Grouping reads as the manual and the chapters of it.
    """
    document = link.document
    container = document.parent or document
    return (
        document.doc_type or "",
        split_law_title(container.title)[0],
        document.parent_id is not None,
        document.part_order if document.part_order is not None else 0,
        split_law_title(document.title)[0],
    )


def _law_entity_payload(entity) -> dict:
    """One regulatory value, shaped exactly like `CircularDetail.entities` entries.

    Field-for-field with the circular arm on purpose: the detail rail that renders these
    is meant to be one shared component, not two that drift.
    """
    return {
        "id": entity.id,
        "entity_type": entity.entity_type,
        "metric": entity.metric,
        "comparator": entity.comparator,
        "value_numeric": entity.value_numeric,
        "value_high": entity.value_high,
        "unit": entity.unit,
        "value_text": entity.value_text,
        "subject": entity.subject,
        "effective_date": _isoformat(entity.effective_date),
        "context_snippet": entity.context_snippet,
        "page_start": entity.page_start,
        "confidence": entity.confidence,
    }


def _law_relationship_payload(edge, other) -> dict:
    """One law → law edge, from the perspective of the document being viewed."""
    return {
        "type": edge.type or "references",
        "confidence": edge.confidence,
        "detected_via": edge.detected_via,
        "target_reference": edge.target_reference,
        "document": (
            {
                "id": other.id,
                "title": other.title,
                "display_title": split_law_title(other.title)[0],
                "doc_type": other.doc_type,
                "part_label": other.part_label,
            }
            if other is not None else None
        ),
    }


def _law_detail(document: RegDocument) -> dict:
    """Detail payload: what is in force, the whole timeline, parts, and linked circulars."""
    payload = _law_summary(document)
    current = document.current_version
    payload.update({
        # The list payload clips to a 200-char preview for result cards; the detail rail
        # renders the summary in full, as the circular detail endpoint already does.
        "summary": _analysis_row(document).summary,
        # Field-for-field with `CircularDetail.generation`, so the detail rail can be one
        # component rather than two. A null means "not analysed", which for a freshly
        # captured edition is the honest answer even when the previous one was analysed.
        "generation": {
            # Summary and tags follow the rollup rule; the rest are version-only, and a
            # container legitimately reports null for them — it can never produce one.
            "summary": _isoformat(_analysis_row(document).summary_generated_at),
            "tags": _isoformat(_analysis_row(document).tags_generated_at),
            "checklist": _isoformat(current.checklist_generated_at) if current else None,
            "entities": _isoformat(current.entities_generated_at) if current else None,
            "relationships": (
                _isoformat(current.relationships_generated_at) if current else None
            ),
        },
        "checklist_available": bool(current and current.compliance_checklist),
        # Only the edition in force states values that are true today; an earlier
        # edition's rows stay in the table for version comparison, not for the reader.
        "entities": [
            _law_entity_payload(entity)
            for entity in sorted(
                (e for e in document.entities if current and e.version_id == current.id),
                key=lambda e: (e.entity_type or "", e.metric or ""),
            )
        ],
        # Law → law edges, both ways. Shaped like `CircularDetail.relationships` so the
        # same grouped-pills rail renders either corpus.
        "relationships": {
            "outgoing": [
                _law_relationship_payload(edge, edge.target)
                for edge in document.outgoing_relationships
            ],
            "incoming": [
                _law_relationship_payload(edge, edge.source)
                for edge in document.incoming_relationships
            ],
        },
        "normalized_title": document.normalized_title,
        "page_slug": document.page_slug,
        "first_seen_at": _isoformat(document.first_seen_at),
        "last_seen_at": _isoformat(document.last_seen_at),
        "versions": [
            _law_version_payload(version)
            for version in sorted(
                document.versions,
                key=lambda v: v.first_seen_at or datetime.min,
                reverse=True,
            )
        ],
        "parent": (
            {
                "id": document.parent.id,
                "title": document.parent.title,
                "display_title": split_law_title(document.parent.title)[0],
            }
            if document.parent else None
        ),
        "children": [
            {
                "id": child.id,
                "title": child.title,
                "display_title": split_law_title(child.title)[0],
                "part_label": child.part_label,
                "part_order": child.part_order,
                "has_content": child.current_version is not None,
                "delisted_at": _isoformat(child.delisted_at),
            }
            for child in sorted(
                document.children, key=lambda c: (c.part_order is None, c.part_order or 0)
            )
        ],
        "circular": (
            _circular_summary(document.circular) if document.circular else None
        ),
        "linked_circulars": [
            {
                "circular": _circular_summary(link.circular),
                "link_type": link.link_type,
                "detected_via": link.detected_via,
                "confidence": link.confidence,
            }
            for link in document.circular_links
            if link.circular is not None
        ],
    })
    return payload


def _document_payload(attachment: Attachment | CachedDocument) -> dict:
    from ..database import PROJECT_ROOT
    from ..env import CIRCULAR_FILES_DIR

    local_path = None
    if attachment.local_path:
        candidate_path = (PROJECT_ROOT / attachment.local_path).resolve()
        if CIRCULAR_FILES_DIR.resolve() in candidate_path.parents and candidate_path.is_file():
            local_path = candidate_path
    return {
        "id": attachment.id,
        "circular_id": getattr(attachment, "circular_id", None),
        "filename": attachment.filename,
        "file_type": attachment.file_type,
        "original_url": attachment.original_url,
        "cached": bool(local_path),
        "content_url": f"/api/documents/{attachment.id}/content",
        "extraction_status": getattr(attachment, "extraction_status", None),
        "error": getattr(attachment, "extraction_error", None) or getattr(attachment, "error", None),
    }


# --- Research workspaces ---

def _workspace_search_state(value: str | None) -> dict:
    return _safe_json_object(value) or {}


def _load_workspace_circulars(
    corpus_db: Session, *workspaces: ResearchWorkspace
) -> dict[str, Circular]:
    """Resolve the workspaces' pinned circular ids against the corpus database.

    Workspaces live in the application database and circulars in the corpus, so the
    ORM cannot walk from one to the other; every caller that needs circular data for a
    workspace goes through here first and passes the result down. One batched query
    replaces what the old `WorkspaceCircular.circular` relationship did per row, and
    the varargs keep it at one query when a route lists every workspace at once.
    """
    ids = {
        link.circular_id
        for workspace in workspaces
        for link in list(workspace.pinned_circulars or [])
        if link.circular_id
    }
    ids.update(workspace.last_circular_id for workspace in workspaces if workspace.last_circular_id)
    if not ids:
        return {}
    from ..mirror_models import IdentityAlias
    aliases = dict(corpus_db.query(IdentityAlias.old_id, IdentityAlias.new_id).filter(
        IdentityAlias.kind == "circular", IdentityAlias.old_id.in_(ids),
    ).all())
    canonical = set(aliases.get(identity, identity) for identity in ids)
    loaded = {circular.id: circular for circular in corpus_db.query(Circular).filter(Circular.id.in_(canonical))}
    return {identity: loaded[aliases.get(identity, identity)] for identity in ids if aliases.get(identity, identity) in loaded}


def _sorted_workspace_pinned_links(
    workspace: ResearchWorkspace, circulars: dict[str, Circular]
) -> list[WorkspaceCircular]:
    """Pinned links, newest circular first, dropping any whose circular is gone.

    `circulars` comes from `_load_workspace_circulars`. A pin whose id is absent from it
    is skipped rather than rendered — the same behaviour as before the split, when the
    relationship simply returned None for a circular the corpus no longer held.
    """
    def _sort_key(link: WorkspaceCircular) -> tuple:
        circular = circulars.get(link.circular_id)
        circular_date = circular.date if circular and circular.date else datetime.min
        added_at = link.added_at or datetime.min
        title = (circular.title if circular and circular.title else "").lower()
        circular_id = link.circular_id or ""
        return (circular_date, added_at, title, circular_id)

    return sorted(
        [
            link
            for link in list(workspace.pinned_circulars or [])
            if circulars.get(link.circular_id) is not None
        ],
        key=_sort_key,
        reverse=True,
    )


def default_workspace_id(user_id: str) -> str:
    """The id a user's Default workspace is created under.

    Derived rather than random, so two first requests arriving together collide on the
    primary key instead of leaving the user with two Defaults.
    """
    return f"{DEFAULT_WORKSPACE_ID}:{user_id}"


def _ensure_default_workspace(app_db: Session, user_id: str) -> ResearchWorkspace:
    """Workspaces live in the application database; `db` here would be the corpus."""
    mine = app_db.query(ResearchWorkspace).filter(
        ResearchWorkspace.user_id == user_id, ResearchWorkspace.is_default == 1
    )
    workspace = mine.first()
    if workspace:
        return workspace

    app_db.add(ResearchWorkspace(
        id=default_workspace_id(user_id),
        user_id=user_id,
        name=DEFAULT_WORKSPACE_NAME,
        is_default=1,
        search_state=json.dumps({}),
    ))
    try:
        app_db.commit()
    except IntegrityError:  # Another request of theirs created it first.
        app_db.rollback()
    return mine.one()


def _owned_workspace(
    app_db: Session, workspace_id: str, user_id: str
) -> ResearchWorkspace | None:
    """A workspace, but only if it belongs to this user.

    Every route that loads one by id goes through here, as chat does with
    `_owned_chat_session`, and None likewise covers both "no such workspace" and "not
    yours". "default" means the user's own Default, whatever its row is called.
    """
    if workspace_id == DEFAULT_WORKSPACE_ID:
        return _ensure_default_workspace(app_db, user_id)
    return app_db.query(ResearchWorkspace).filter(
        ResearchWorkspace.id == workspace_id, ResearchWorkspace.user_id == user_id
    ).first()


def _workspace_payload(
    workspace: ResearchWorkspace,
    circulars: dict[str, Circular],
    include_circulars: bool = True,
) -> dict:
    pinned_links = _sorted_workspace_pinned_links(workspace, circulars)
    pinned_circulars = [
        _circular_summary(circulars[link.circular_id])
        for link in pinned_links
    ] if include_circulars else []

    return {
        "id": workspace.id,
        "name": workspace.name,
        "is_default": bool(workspace.is_default),
        "search_state": _workspace_search_state(workspace.search_state),
        "last_circular_id": circulars[workspace.last_circular_id].id if workspace.last_circular_id in circulars else workspace.last_circular_id,
        "pinned_circular_ids": list(dict.fromkeys(circulars[link.circular_id].id for link in pinned_links)),
        "pinned_circulars": pinned_circulars,
        "pinned_count": len(pinned_links),
        "created_at": _isoformat(workspace.created_at),
        "updated_at": _isoformat(workspace.updated_at or workspace.created_at),
    }


def _workspace_chat_session_id(workspace: ResearchWorkspace, user_id: str) -> str:
    """The deterministic chat session id for one user's conversation in a workspace.

    The Default workspace is called "default" here whatever its row's id, so conversations
    from when everyone shared one keep their ids. That is why the owner is in the id. It is
    a convenience, not the access check: ownership is enforced by `user_id` on the row.
    """
    key = DEFAULT_WORKSPACE_ID if workspace.is_default else workspace.id
    return f"{WORKSPACE_CHAT_SESSION_PREFIX}{user_id}:{key}"


def _workspace_id_from_chat_session(session_id: str | None) -> str | None:
    """The workspace a chat session id refers to, or None if it refers to none.

    Accepts the pre-authentication form (`workspace:<workspace_id>`) as well as the
    owned form (`workspace:<user_id>:<workspace_id>`), so sessions created before this
    column existed still resolve to their workspace instead of silently becoming
    ordinary chats.
    """
    if not isinstance(session_id, str):
        return None
    if not session_id.startswith(WORKSPACE_CHAT_SESSION_PREFIX):
        return None
    rest = session_id[len(WORKSPACE_CHAT_SESSION_PREFIX):]
    if not rest:
        return None
    head, separator, tail = rest.partition(":")
    if not separator:
        return head or None
    return tail or None


def _workspace_circular_ids(
    workspace: ResearchWorkspace, circulars: dict[str, Circular]
) -> list[str]:
    return list(dict.fromkeys(
        circulars[link.circular_id].id
        for link in _sorted_workspace_pinned_links(workspace, circulars)
    ))


def _workspace_circular_summaries(
    workspace: ResearchWorkspace, circulars: dict[str, Circular]
) -> list[dict]:
    return [
        _circular_summary(circulars[link.circular_id])
        for link in _sorted_workspace_pinned_links(workspace, circulars)
    ]


def _chat_session_payload(session: ChatSession) -> dict:
    return {
        "id": session.id,
        "title": session.title,
        "session_type": "chat",
        "created_at": _isoformat(session.created_at),
        "updated_at": _isoformat(session.updated_at or session.created_at),
    }


def _workspace_chat_session_payload(
    workspace: ResearchWorkspace,
    circulars: dict[str, Circular],
    session: ChatSession | None = None,
    user_id: str = "",
) -> dict:
    return {
        "id": _workspace_chat_session_id(workspace, user_id),
        "title": workspace.name,
        "session_type": "workspace",
        "workspace_id": workspace.id,
        "is_default_workspace": bool(workspace.is_default),
        "pinned_count": len(list(workspace.pinned_circulars or [])),
        "circular_ids": _workspace_circular_ids(workspace, circulars),
        "created_at": _isoformat(session.created_at if session else workspace.created_at),
        "updated_at": _isoformat(
            (session.updated_at or session.created_at) if session else (workspace.updated_at or workspace.created_at)
        ),
    }


def _get_workspace_for_chat_session(
    app_db: Session,
    session_id: str | None,
    user_id: str,
) -> ResearchWorkspace | None:
    """The user's workspace a chat session id names; None if it names another user's."""
    workspace_id = _workspace_id_from_chat_session(session_id)
    if not workspace_id:
        return None
    workspace = _owned_workspace(app_db, workspace_id, user_id)
    # "default" resolves for everyone, so the owner written in the id is checked as well.
    # The pre-authentication form names none.
    if workspace and session_id not in (
        f"{WORKSPACE_CHAT_SESSION_PREFIX}{workspace_id}",
        f"{WORKSPACE_CHAT_SESSION_PREFIX}{user_id}:{workspace_id}",
    ):
        return None
    return workspace


# --- Settings ---

def _settings_payload(
    config: AIConfig, embedding: EmbeddingConfig, app_db=None
) -> dict:
    from ..llm_debug import OFF, debug_ceiling, saved_level, trace_level

    ai_secret = AIConfig.secret_state(config.provider)
    embedding_secret = EmbeddingConfig.secret_state(embedding.provider)
    ceiling, level = debug_ceiling(), saved_level(app_db)
    return {
        "provider": config.provider,
        "base_url": config.base_url,
        "api_key": "",
        "api_key_configured": ai_secret["api_key_configured"],
        "api_key_env_var": ai_secret["api_key_env_var"],
        "model": config.model,
        "chat_model": config.chat_model,
        "max_context_tokens": config.max_context_tokens,
        "ocr_model": config.ocr_model,
        "ocr_reasoning": config.ocr_reasoning,
        "ai_provider": config.provider,
        "ai_base_url": config.base_url,
        "ai_api_key": "",
        "ai_model": config.model,
        "ai_chat_model": config.chat_model,
        "ai_max_context_tokens": config.max_context_tokens,
        "embedding_provider": embedding.provider,
        "embedding_model": embedding.model,
        "embedding_base_url": embedding.base_url,
        "embedding_api_key": "",
        "embedding_api_key_configured": embedding_secret["api_key_configured"],
        "embedding_api_key_env_var": embedding_secret["api_key_env_var"],
        "managed_env_file": str(managed_env_path().name),
        "llm_debug_allowed": ceiling != OFF,
        "llm_debug_ceiling": ceiling,
        "llm_debug_level": level,
        "llm_debug_effective": trace_level(app_db) != OFF,
    }


def _save_ai_secret(provider: str, api_key: str | None, clear_secret: bool) -> None:
    definition = get_provider_definition(provider)
    secret_state = AIConfig.secret_state(provider)
    target_env_var = definition.api_key_env_vars[0]
    if clear_secret:
        unset_managed_env_value(str(secret_state["api_key_env_var"]))
        return
    if api_key is None or not api_key.strip():
        return
    set_managed_env_value(target_env_var, api_key.strip())


def _save_embedding_secret(api_key: str | None, clear_secret: bool) -> None:
    target_env_var = "EMBEDDING_API_KEY"
    secret_state = EmbeddingConfig.secret_state()
    if clear_secret:
        unset_managed_env_value(str(secret_state["api_key_env_var"]))
        return
    if api_key is None or not api_key.strip():
        return
    set_managed_env_value(target_env_var, api_key.strip())
