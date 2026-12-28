"""Laws API routes."""

from fastapi import APIRouter, Depends
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from sqlalchemy import and_, func, or_
from sqlalchemy.orm import Session, aliased

from ..checklist_export import build_checklist_workbook, law_subject
from ..corpus.files import _ensure_law_version_cached, _law_archive_path
from ..database import get_db
from ..models import Circular, RegDocument, RegDocumentLink, RegDocumentVersion
from ..search import search_engine
from .serializers import (
    _isoformat,
    _law_detail,
    _law_summary,
    _law_version_payload,
    _safe_json_object,
    law_detail_load_options,
    law_summary_load_options,
)

router = APIRouter()


@router.get("/api/laws")
def list_laws(
    q: str = "",
    doc_type: str | None = None,
    parent_id: str | None = None,
    top_level: bool = False,
    include_delisted: bool = False,
    sort_by: str = "title",
    page: int = 1,
    per_page: int = 20,
    db: Session = Depends(get_db),
):
    """List laws & regulations, or search them.

    With `q` this runs the hybrid engine against the law corpus, ordered by relevance;
    `sort_by` applies to the plain listing only. `top_level` hides the parts of container
    documents (FE Manual chapters and the like), which are documents in their own right
    but noise in a flat list.

    `sort_by=captured` orders by when we first saw the edition now in force, newest first
    — the "what moved recently" view, and the one thing SBP's own site cannot answer,
    since it replaces files in place and keeps no history.
    """
    page = max(page, 1)
    per_page = min(max(per_page, 1), 100)
    offset = (page - 1) * per_page

    if q.strip():
        results, total = search_engine.search(
            q, db, offset=offset, limit=per_page, source="laws", doc_type=doc_type,
        )
        items = [_law_summary(item["law"], item.get("snippet")) for item in results]
        return {"items": items, "total": total, "page": page, "per_page": per_page}

    query = db.query(RegDocument)
    if doc_type and doc_type.strip():
        query = query.filter(RegDocument.doc_type == doc_type.strip())
    if parent_id:
        query = query.filter(RegDocument.parent_id == parent_id)
    elif top_level:
        query = query.filter(RegDocument.parent_id.is_(None))
    if not include_delisted:
        query = query.filter(RegDocument.delisted_at.is_(None))

    total = query.count()

    if sort_by == "captured":
        # Outer join, not inner: the 21 documents with no version at all (stubs, external
        # laws, dead links) must still appear, and they sort to the end. `is_current` is
        # unique per document, so this cannot multiply rows.
        current = aliased(RegDocumentVersion)
        query = query.outerjoin(
            current,
            and_(
                current.document_id == RegDocument.id,
                current.is_current == 1,
            ),
        ).order_by(
            # Explicit nulls-last, rather than NULLS LAST, so the ordering does not
            # depend on the SQLite version underneath.
            current.first_seen_at.is_(None),
            current.first_seen_at.desc(),
            RegDocument.title,
        )
    else:
        query = query.order_by(RegDocument.doc_type, RegDocument.title)

    # Preloaded rather than lazily walked: `_law_summary` touches versions, children and
    # the current version per document, and the versions carry the full extracted text of
    # each PDF. Left to lazy loading, a 100-document page read 3.54 MB of law text off
    # disk to build a payload that contains none of it.
    documents = (
        query.options(*law_summary_load_options())
        .offset(offset).limit(per_page).all()
    )
    return {
        "items": [_law_summary(document) for document in documents],
        "total": total,
        "page": page,
        "per_page": per_page,
    }


@router.get("/api/laws/types")
def list_law_types(db: Session = Depends(get_db)):
    """Document-type facets with counts, for filter UI."""
    rows = (
        db.query(RegDocument.doc_type, func.count(RegDocument.id))
        .filter(RegDocument.delisted_at.is_(None))
        .group_by(RegDocument.doc_type)
        .all()
    )
    return [
        {"doc_type": doc_type, "count": count}
        for doc_type, count in sorted(rows, key=lambda row: -row[1])
        if doc_type
    ]


@router.get("/api/laws/most_cited")
def most_cited_laws(limit: int = 12, db: Session = Depends(get_db)):
    """The documents circulars cite most, for the laws landing page.

    Counted in distinct circulars, with a part's citations rolled up to its container: a
    circular revising four FE Manual chapters cites the Manual once, and the Manual is
    the thing a newcomer should be pointed at. The hierarchy is one level deep, so
    `coalesce(parent_id, id)` is the container.

    A circular-backed row's link to its own circular is not a citation — it is SBP listing
    the circular as the document (`link_type="listing"`), or the name pass finding the
    document's title inside itself — so those edges are left out.

    Most of these edges are name matches (`detected_via="name_match"`), which is why the
    count is of circulars that *cite* a document, never of ones that amend it.
    """
    limit = min(max(limit, 1), 24)
    part = aliased(RegDocument)
    container_id = func.coalesce(part.parent_id, part.id).label("container_id")
    circular_count = func.count(func.distinct(RegDocumentLink.circular_id))
    rows = (
        db.query(container_id, circular_count, func.max(Circular.date))
        .select_from(RegDocumentLink)
        .join(part, part.id == RegDocumentLink.document_id)
        .join(Circular, Circular.id == RegDocumentLink.circular_id)
        .filter(or_(part.circular_id.is_(None), part.circular_id != RegDocumentLink.circular_id))
        .group_by(container_id)
        .order_by(circular_count.desc(), func.max(Circular.date).desc())
        .all()
    )
    ids = [row[0] for row in rows]
    documents = {
        document.id: document
        for document in db.query(RegDocument)
        .options(*law_summary_load_options())
        .filter(RegDocument.id.in_(ids), RegDocument.delisted_at.is_(None))
        .all()
    }
    items = []
    for document_id, count, latest in rows:
        document = documents.get(document_id)
        if document is None:
            continue
        items.append({
            "document": _law_summary(document),
            "circular_count": count,
            "latest_cited_at": _isoformat(latest),
            "part_count": len(document.children),
        })
        if len(items) == limit:
            break
    return {"items": items}


@router.get("/api/laws/{document_id}")
def get_law(document_id: str, db: Session = Depends(get_db)):
    """One document: what is in force, its version timeline, parts, linked circulars."""
    document = (
        db.query(RegDocument)
        .options(*law_detail_load_options())
        .filter(RegDocument.id == document_id)
        .first()
    )
    if document is None:
        return JSONResponse({"error": "Document not found"}, status_code=404)
    return _law_detail(document)


@router.get("/api/laws/{document_id}/versions/{version_id}")
def get_law_version(document_id: str, version_id: str, db: Session = Depends(get_db)):
    """One captured version, including its extracted text and archived-file reference.

    The archive copy is exposed as a `/api/documents/open`-style local path rather than
    the SBP URL: the point of the archive is that SBP's copy may already be gone.
    """
    version = (
        db.query(RegDocumentVersion)
        .filter(
            RegDocumentVersion.id == version_id,
            RegDocumentVersion.document_id == document_id,
        )
        .first()
    )
    if version is None:
        return JSONResponse({"error": "Version not found"}, status_code=404)

    payload = _law_version_payload(version, include_text=True)
    payload["document"] = {
        "id": version.document.id,
        "title": version.document.title,
        "doc_type": version.document.doc_type,
        "part_label": version.document.part_label,
    }
    # A pure read: reports what is on disk and never fetches. Downloading belongs to
    # `/file`, where the caller has actually asked for the bytes.
    payload["archive_path"] = None
    candidate = _law_archive_path(version)
    if candidate is not None:
        payload["archive_path"] = version.local_path
        payload["archive_size"] = candidate.stat().st_size
    return payload


@router.get("/api/laws/{document_id}/checklist.xlsx")
def export_law_checklist(document_id: str, db: Session = Depends(get_db)):
    """The obligations checklist for a regulation, as a workbook.

    Exports the edition in force. A checklist stored against a superseded edition is
    still on disk but is not what this document requires today, so it is never served —
    the same rule the detail payload follows.
    """
    document = db.query(RegDocument).filter(RegDocument.id == document_id).first()
    if document is None:
        return JSONResponse({"error": "Document not found"}, status_code=404)

    version = document.current_version
    checklist = _safe_json_object(version.compliance_checklist) if version else None
    if not checklist:
        return JSONResponse(
            {"error": "This document does not have a generated checklist"},
            status_code=404,
        )

    subject = law_subject(document, version)
    return StreamingResponse(
        build_checklist_workbook(subject, checklist),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": f'attachment; filename="{subject.safe_filename()}"'
        },
    )


@router.get("/api/laws/{document_id}/file")
def get_law_file(document_id: str, version_id: str | None = None, db: Session = Depends(get_db)):
    """Serve a version's archived file from disk (defaults to the version in force)."""
    query = db.query(RegDocumentVersion).filter(
        RegDocumentVersion.document_id == document_id
    )
    if version_id:
        version = query.filter(RegDocumentVersion.id == version_id).first()
    else:
        version = query.filter(RegDocumentVersion.is_current == 1).first()
    if version is None:
        return JSONResponse({"error": "No archived file for this version"}, status_code=404)

    candidate, cache_error = _ensure_law_version_cached(db, version)
    if candidate is None:
        return JSONResponse(
            {"error": cache_error or "Archived file is missing"}, status_code=404
        )
    # `inline`, not the default `attachment`: the reader renders this in an iframe, and an
    # attachment disposition makes the browser download it instead of showing it. The
    # filename is kept so saving it from the viewer still gets a meaningful name.
    return FileResponse(
        candidate, filename=candidate.name, content_disposition_type="inline"
    )
