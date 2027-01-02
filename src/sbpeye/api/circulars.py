"""Circulars API routes."""

import csv
import io
from datetime import datetime
from urllib.parse import urlencode

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy import extract, func
from sqlalchemy.orm import Session, defer, selectinload

from ..checklist_export import build_checklist_workbook, circular_subject
from ..database import get_db
from ..identity_aliases import resolve_id as resolve_identity_id
from ..models import Attachment, Circular, RegDocumentLink
from ..ocr import machine_read_pages
from ..search import search_engine
from .serializers import (
    _circular_regulations,
    _circular_summary,
    _isoformat,
    _law_summary,
    _parse_year,
    _safe_json_list,
    _safe_json_object,
    law_summary_load_options,
    load_circular_relationships,
)
from .values import _entity_dict

router = APIRouter()

STATUSES = ("active", "amended", "superseded", "cancelled")


def _parse_statuses(value: str | None) -> list[str] | None:
    """``"active,amended"`` as a list. All of them, or none that is known, filters nothing."""
    chosen = [status for status in STATUSES if status in (value or "").lower().split(",")]
    return chosen if 0 < len(chosen) < len(STATUSES) else None


@router.get("/api/circulars/tags")
def get_tags(db: Session = Depends(get_db)):
    rows = db.query(Circular.tags).filter(Circular.tags != None, Circular.tags != "").all()
    tag_counts = {}
    for row in rows:
        for t in _safe_json_list(row[0]):
            tag_counts[t] = tag_counts.get(t, 0) + 1
    sorted_tags = sorted(tag_counts.items(), key=lambda x: -x[1])
    return [{"tag": t, "count": c} for t, c in sorted_tags]


@router.get("/api/circulars/search")
def search_circulars(
    q: str = "",
    start_year: str | None = None,
    end_year: str | None = None,
    department: str | None = None,
    sort_by: str = "relevance",
    tag: str | None = None,
    status: str | None = None,
    hide_superseded: bool = False,
    source: str = "circulars",
    doc_type: str | None = None,
    page: int = 1,
    per_page: int = 20,
    db: Session = Depends(get_db)
):
    """Hybrid search. `source` is circulars (default) | laws | all.

    The default keeps this endpoint circular-only, because law results carry a different
    shape and the SPA has no way to render them yet; a caller that opts in gets mixed
    items discriminated by `result_kind`. `status` is a comma-separated list, and
    `department` is one the page listed, so it is matched whole. `hide_superseded` is how the
    page starts: it leaves those out unless `q` names one by its reference.
    """
    page = max(page, 1)
    per_page = min(max(per_page, 1), 100)
    offset = (page - 1) * per_page
    try:
        results, total = search_engine.search(
            q, db,
            offset=offset,
            limit=per_page,
            start_year=_parse_year(start_year),
            end_year=_parse_year(end_year),
            department=department,
            sort_by=sort_by,
            tag=tag,
            source=source,
            doc_type=doc_type,
            statuses=_parse_statuses(status),
            hide_superseded=hide_superseded,
            exact_department=True,
        )
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    total_pages = max(1, (total + per_page - 1) // per_page)
    return {
        "items": [
            _law_summary(r["law"], r.get("snippet"))
            if r.get("result_kind") == "law"
            else _circular_summary(
                r["circular"],
                r.get("snippet"),
                r.get("match_source", "circular"),
                r.get("attachment_id"),
                r.get("attachment_filename"),
                r.get("source_ref"),
                r.get("source_page"),
            )
            for r in results
        ],
        "total": total,
        "page": page,
        "per_page": per_page,
        "total_pages": total_pages,
    }


@router.get("/api/circulars/facets")
def get_search_facets(
    q: str = "",
    start_year: str | None = None,
    end_year: str | None = None,
    department: str | None = None,
    tag: str | None = None,
    status: str | None = None,
    hide_superseded: bool = False,
    db: Session = Depends(get_db),
):
    """How many of a search's results fall in each year, department and status.

    Apart from the search, so the results never wait for it. See `SearchEngine.facets` for
    what is counted when there is a query.
    """
    counts = search_engine.facets(
        q, db,
        start_year=_parse_year(start_year),
        end_year=_parse_year(end_year),
        department=department,
        tag=tag,
        statuses=_parse_statuses(status),
        hide_superseded=hide_superseded,
        exact_department=True,
    )
    return {
        "years": [
            {"year": int(year), "count": count} for year, count in sorted(counts["years"].items())
        ],
        "departments": [
            {"department": name, "count": count}
            for name, count in sorted(
                counts["departments"].items(), key=lambda item: (-item[1], item[0])
            )
        ],
        "statuses": {status: counts["statuses"].get(status, 0) for status in STATUSES},
        "superseded_hidden": counts["superseded_hidden"],
    }


@router.get("/api/circulars/departments")
def get_departments(db: Session = Depends(get_db)):
    from sqlalchemy import func
    results = db.query(
        Circular.department,
        func.count(Circular.id).label("count")
    ).group_by(Circular.department).order_by(Circular.department.asc()).all()
    return [{"department": r.department, "count": r.count} for r in results]


@router.get("/api/circulars/years")
def get_years(department: str, db: Session = Depends(get_db)):
    from sqlalchemy import extract, func
    results = db.query(
        extract("year", Circular.date).label("year"),
        func.count(Circular.id).label("count")
    ).filter(
        Circular.department == department
    ).group_by(
        extract("year", Circular.date)
    ).order_by(
        extract("year", Circular.date).desc()
    ).all()
    return [{"year": int(r.year), "count": r.count} for r in results]


@router.get("/api/circulars/browse")
def browse_circulars(department: str, year: int, db: Session = Depends(get_db)):
    q_obj = (
        db.query(Circular)
        .options(
            defer(Circular.content_text),
            defer(Circular.compliance_checklist),
        )
        .filter(Circular.department == department)
    )
    if 1 <= year <= 9998:
        q_obj = q_obj.filter(
            Circular.date >= datetime(year, 1, 1),
            Circular.date < datetime(year + 1, 1, 1),
        )
    else:
        q_obj = q_obj.filter(extract("year", Circular.date) == year)
    circulars = q_obj.order_by(Circular.date.desc(), Circular.id.asc()).all()
    return [_circular_summary(c) for c in circulars]


@router.get("/api/circulars/browse_recent")
def browse_recent_circulars(limit: int = 100, db: Session = Depends(get_db)):
    limit = min(max(limit, 1), 500)
    circulars = (
        db.query(Circular)
        .options(
            defer(Circular.content_text),
            defer(Circular.compliance_checklist),
        )
        .order_by(Circular.date.desc(), Circular.id.asc())
        .limit(limit)
        .all()
    )
    return [
        _circular_summary(c)
        for c in circulars
    ]


@router.get("/api/circulars/by_url")
def get_circular_by_url(url: str, db: Session = Depends(get_db)):
    c = db.query(Circular).filter(Circular.url == url).first()
    if not c:
        normalized = url.rstrip("/")
        c = db.query(Circular).filter(Circular.url == normalized).first()
    if not c:
        c = db.query(Circular).filter(func.lower(Circular.url) == url.lower()).first()
    if not c:
        return JSONResponse({"error": "Circular not found"}, status_code=404)
    return _circular_summary(c)


@router.get("/api/circulars/export_csv")
def export_search_csv(
    q: str = "",
    start_year: str | None = None,
    end_year: str | None = None,
    department: str | None = None,
    sort_by: str = "relevance",
    tag: str | None = None,
    status: str | None = None,
    hide_superseded: bool = False,
    db: Session = Depends(get_db)
):
    results, _ = search_engine.search(
        q, db, limit=500,
        start_year=_parse_year(start_year),
        end_year=_parse_year(end_year),
        department=department,
        sort_by=sort_by,
        tag=tag,
        statuses=_parse_statuses(status),
        hide_superseded=hide_superseded,
        exact_department=True,
    )

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["Circular Ref", "Title", "Department", "Date", "Url"])

    for r in results:
        c = r["circular"]
        date_str = c.date.strftime('%Y-%m-%d') if c.date else 'N/A'
        writer.writerow([c.reference, c.title, c.department, date_str, c.url])

    output.seek(0)
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=sbpeye_search_results.csv"}
    )


@router.get("/api/circulars/{circular_id}")
def get_circular_detail(circular_id: str, db: Session = Depends(get_db)):
    # The `regulations` block runs each linked law through `_law_summary`, so this pays
    # the same lazy walk the laws listing does — the text of every version of every law
    # this circular cites, to render titles and version counts. Fewer documents than a
    # listing page, but the same wasted read; preloaded on the same terms.
    circular_id = resolve_identity_id(db, circular_id)
    c = (
        db.query(Circular)
        .options(
            defer(Circular.content_text),
            selectinload(Circular.entities),
            selectinload(Circular.reg_links)
            .joinedload(RegDocumentLink.document)
            .options(*law_summary_load_options()),
        )
        .filter(Circular.id == circular_id)
        .first()
    )
    if not c:
        return JSONResponse({"error": "Circular not found"}, status_code=404)

    relationships = load_circular_relationships(db, circular_id)

    # Compute `has_text` in SQL rather than hydrating extracted PDF blobs into Python.
    attachment_rows = (
        db.query(
            Attachment.id,
            Attachment.filename,
            Attachment.original_url,
            Attachment.file_type,
            Attachment.extraction_status,
            Attachment.ocr_state,
            Attachment.is_vectorized,
            (func.length(func.coalesce(Attachment.content_text, "")) > 0).label("has_text"),
        )
        .filter(Attachment.circular_id == circular_id)
        .order_by(Attachment.filename.asc())
        .all()
    )

    return {
        "id": c.id,
        "title": c.title,
        "department": c.department,
        "reference": c.reference,
        "date": c.date.strftime("%Y-%m-%d") if c.date else None,
        "url": c.url,
        "new_url": c.new_url or c.url,
        "old_url": c.old_url,
        "summary": c.summary,
        "tags": _safe_json_list(c.tags),
        "compliance_checklist": _safe_json_object(c.compliance_checklist),
        "entities": [_entity_dict(e) for e in c.entities],
        "status": c.status or "active",
        "attachments": [
            {
                "id": attachment.id,
                "filename": attachment.filename,
                "original_url": attachment.original_url,
                "file_type": attachment.file_type,
                "extraction_status": attachment.extraction_status,
                "is_scanned": attachment.extraction_status == "scanned",
                "machine_read_pages": machine_read_pages(attachment),
                "is_vectorized": bool(attachment.is_vectorized),
                "has_text": bool(attachment.has_text),
                "local_url": f"/documents/open?{urlencode({'id': attachment.id})}",
            }
            for attachment in attachment_rows
        ],
        "attachment_count": len(attachment_rows),
        "relationships": relationships,
        # The laws & regulations this circular cites. `relationships` above is
        # circular↔circular; this is the other half of the graph.
        "regulations": _circular_regulations(c),
        "generation": {
            "summary": _isoformat(c.summary_generated_at),
            "tags": _isoformat(c.tags_generated_at),
            "checklist": _isoformat(c.checklist_generated_at),
            "relationships": _isoformat(c.relationships_generated_at),
            "entities": _isoformat(c.entities_generated_at),
        },
    }


@router.get("/api/circulars/{circular_id}/checklist.xlsx")
def export_circular_checklist(circular_id: str, db: Session = Depends(get_db)):
    circular_id = resolve_identity_id(db, circular_id)
    circular = db.query(Circular).filter(Circular.id == circular_id).first()
    if not circular:
        return JSONResponse({"error": "Circular not found"}, status_code=404)

    checklist = _safe_json_object(circular.compliance_checklist)
    if not checklist:
        return JSONResponse({"error": "This circular does not have a generated checklist"}, status_code=404)

    subject = circular_subject(circular)
    return StreamingResponse(
        build_checklist_workbook(subject, checklist),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": f'attachment; filename="{subject.safe_filename()}"'
        },
    )


@router.get("/api/circulars/{circular_id}/relationships")
def get_circular_relationships(circular_id: str, db: Session = Depends(get_db)):
    circular_id = resolve_identity_id(db, circular_id)
    return load_circular_relationships(db, circular_id)


@router.get("/api/circulars/{circular_id}/consolidation")
def get_circular_consolidation(circular_id: str, db: Session = Depends(get_db)):
    """The consolidated requirement view of the circular's amendment chain.

    Shared by every chain member: any circular connected through resolved
    `amends` relationships returns the same chain and stored consolidation."""
    circular_id = resolve_identity_id(db, circular_id)
    from ..consolidation import consolidation_payload

    circular = db.query(Circular).filter(Circular.id == circular_id).first()
    if not circular:
        return JSONResponse({"error": "Circular not found"}, status_code=404)
    return consolidation_payload(db, circular)
