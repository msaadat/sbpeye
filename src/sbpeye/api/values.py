"""Values API routes."""

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from ..corpus.values import regulatory_values, value_type_counts
from ..database import get_db
from ..models import CircularEntity
from .serializers import split_law_title

router = APIRouter()


def _entity_dict(e: CircularEntity, *, include_circular: bool = False) -> dict:
    payload = {
        "id": e.id,
        "subject_kind": e.subject_kind or "circular",
        "circular_id": e.circular_id,
        "document_id": e.document_id,
        "entity_type": e.entity_type,
        "metric": e.metric,
        "comparator": e.comparator,
        "value_numeric": e.value_numeric,
        "value_high": e.value_high,
        "unit": e.unit,
        "value_text": e.value_text,
        "subject": e.subject,
        "effective_date": e.effective_date.strftime("%Y-%m-%d") if e.effective_date else None,
        "context_snippet": e.context_snippet,
        "page_start": e.page_start,
        "confidence": e.confidence,
    }
    if include_circular and e.circular is not None:
        c = e.circular
        payload["circular"] = {
            "id": c.id,
            "reference": c.reference,
            "title": c.title,
            "department": c.department,
            "date": c.date.strftime("%Y-%m-%d") if c.date else None,
            "status": c.status or "active",
        }
    # The law arm's equivalent. Named `document` rather than folded into `circular` so a
    # consumer cannot mistake a regulation for a circular by reading one field.
    if include_circular and e.document is not None:
        d = e.document
        payload["document"] = {
            "id": d.id,
            "title": d.title,
            "display_title": split_law_title(d.title)[0],
            "doc_type": d.doc_type,
            "part_label": d.part_label,
            "parent_title": (split_law_title(d.parent.title)[0] if d.parent is not None else None),
            # Whether the edition this value came from is still the one in force.
            "in_force": bool(e.version is not None and e.version.is_current),
        }
    return payload


@router.get("/api/circulars/entities/query")
def query_circular_entities(
    metric: str | None = None,
    entity_type: str | None = None,
    unit: str | None = None,
    comparator: str | None = None,
    subject: str | None = None,
    department: str | None = None,
    min_value: float | None = None,
    max_value: float | None = None,
    current_only: bool = False,
    source: str = "all",
    group: bool = False,
    page: int = 1,
    per_page: int = 50,
    db: Session = Depends(get_db),
):
    """Structured query over extracted regulatory values. Examples:
    ?unit=%&comparator=min&min_value=10 -> thresholds above 10%;
    ?metric=Paid-up Capital&subject=MFB&current_only=true -> the current MFB minimum capital.

    `source` selects the corpus: circulars | laws | all (default). It defaults to `all`
    because the values people look for — CAR, MCR, LTV ceilings — are stated in the
    Prudential Regulations and only moved by circulars.

    `group` keeps each document's values together, newest document first, and adds `types`:
    how many of each type match the other filters.
    """
    per_page = max(1, min(per_page, 200))
    page = max(1, page)
    filters = {
        "metric": metric,
        "entity_type": entity_type,
        "unit": unit,
        "comparator": comparator,
        "subject": subject,
        "department": department,
        "min_value": min_value,
        "max_value": max_value,
        "current_only": current_only,
        "source": source,
    }
    window, total = regulatory_values(
        db,
        **filters,
        by_document=group,
        offset=(page - 1) * per_page,
        limit=per_page,
        count=True,
    )
    return {
        "total": total,
        "page": page,
        "per_page": per_page,
        "results": [_entity_dict(e, include_circular=True) for e in window],
        **({"types": value_type_counts(db, **filters)} if group else {}),
    }
