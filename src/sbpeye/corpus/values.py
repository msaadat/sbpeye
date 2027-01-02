"""Regulatory value selection shared by the API, chat and MCP."""

from sqlalchemy import and_, func, or_
from sqlalchemy.orm import Session, joinedload

from ..models import Circular, CircularEntity, RegDocument, RegDocumentVersion
from ..retrieval.terms import resolve_metric_terms

# `query_regulatory_values` answers from `circular_entities`, which holds what the entity
# extraction pass has been run over: 57 values from 7 of 3,655 circulars on 2026-09-26.
# Over that, most quantitative questions get nothing back — or one circular's figure
# presented as the corpus's — and offering the tool costs ~1,900 characters on every
# round of every turn. `CHAT_REDESIGN.md` §8: an intent whose backing table is below a
# coverage threshold is not offered. A tenth of the circulars is a floor for "extraction
# has been run over the corpus", not a claim that 10% is enough; only some circulars
# state a value at all, so a complete run lands well above it.
VALUES_TOOL_MIN_COVERAGE = 0.10


def values_coverage(db: Session | None) -> float:
    """The share of circulars `circular_entities` holds a value from, 0.0 without a db."""
    if db is None:
        return 0.0
    try:
        circulars = db.query(func.count(Circular.id)).scalar() or 0
        if not circulars:
            return 0.0
        covered = (
            db.query(func.count(func.distinct(CircularEntity.circular_id)))
            .filter(CircularEntity.circular_id.isnot(None))
            .scalar()
            or 0
        )
    except Exception:
        # A turn is not worth failing over a coverage probe; the tool is simply withheld.
        return 0.0
    return covered / circulars


# What `current_only` keeps one of: the same metric for the same subject.
_GROUPING = (
    func.lower(func.coalesce(CircularEntity.metric, "")),
    func.lower(func.coalesce(CircularEntity.subject, "")),
)


def _filtered(
    db: Session,
    *,
    metric=None,
    entity_type=None,
    unit=None,
    comparator=None,
    subject=None,
    department=None,
    min_value=None,
    max_value=None,
    current_only=False,
    source="all",
):
    # Outer joins, not inner: a law-sourced value has no circular, and the inner join this
    # replaced would have silently dropped every one of them from the browser.
    query = (
        db.query(CircularEntity.id)
        .outerjoin(Circular, CircularEntity.circular_id == Circular.id)
        .outerjoin(RegDocumentVersion, CircularEntity.version_id == RegDocumentVersion.id)
    )
    if source == "circulars":
        query = query.filter(CircularEntity.subject_kind == "circular")
    elif source == "laws":
        query = query.filter(CircularEntity.subject_kind == "law")
    if metric:
        distinct_metrics = [m[0] for m in db.query(CircularEntity.metric).distinct() if m[0]]
        matched = resolve_metric_terms(metric, distinct_metrics)
        if matched:
            query = query.filter(CircularEntity.metric.in_(matched))
        else:
            query = query.filter(CircularEntity.metric.ilike(f"%{metric}%"))
    if entity_type:
        query = query.filter(CircularEntity.entity_type == entity_type)
    if unit:
        query = query.filter(CircularEntity.unit == unit)
    if comparator:
        query = query.filter(CircularEntity.comparator == comparator)
    if subject:
        query = query.filter(CircularEntity.subject.ilike(f"%{subject}%"))
    if department:
        # A department is a circular's attribute, so this narrows to circulars by nature.
        query = query.filter(Circular.department.ilike(f"%{department}%"))
    if min_value is not None:
        query = query.filter(CircularEntity.value_numeric >= min_value)
    if max_value is not None:
        query = query.filter(CircularEntity.value_numeric <= max_value)
    if current_only:
        # "Current" means something different per corpus: a circular is superseded by
        # another circular, while a law's value ages out when SBP replaces the edition
        # that stated it. Both arms have to be expressed or one corpus filters to nothing.
        query = query.filter(
            or_(
                and_(
                    CircularEntity.subject_kind == "circular",
                    ~Circular.status.in_(("superseded", "cancelled")),
                ),
                and_(
                    CircularEntity.subject_kind == "law",
                    RegDocumentVersion.is_current == 1,
                ),
            )
        )
    return query


def value_type_counts(db: Session, **filters) -> dict[str, int]:
    """How many values of each type match, and `all` of them, leaving the type filter out."""
    key = _GROUPING if filters.get("current_only") else (CircularEntity.id,)
    query = _filtered(db, **{**filters, "entity_type": None})
    rows = query.with_entities(CircularEntity.entity_type, *key).distinct().subquery()
    types = db.query(rows.c.entity_type, func.count()).group_by(rows.c.entity_type).all()
    return {"all": query.with_entities(*key).distinct().count(), **dict(types)}


def regulatory_values(
    db: Session,
    *,
    current_only=False,
    by_document=False,
    offset=0,
    limit=50,
    count=False,
    **filters,
):
    """Rank IDs in SQL, then hydrate just the requested page and citation labels.

    `by_document` keeps each document's values together, newest document first. A law has no
    date of its own unless its edition states one, and those without come last: when SBPEye
    first saw it is not when it was issued.
    """
    query = _filtered(db, current_only=current_only, **filters)
    grouping = _GROUPING

    # Rank within groups before pagination. The ID breaks ties across successive pages.
    effective = CircularEntity.effective_date
    published = func.coalesce(Circular.date, RegDocumentVersion.first_seen_at)
    order = (effective.desc().nullslast(), published.desc().nullslast(), CircularEntity.id)
    total = None
    if count:
        # Counting the groups directly avoids sorting the full window twice.
        counts = query.with_entities(*grouping).distinct() if current_only else query
        total = counts.count()
    issued = func.coalesce(Circular.date, RegDocumentVersion.effective_from)
    document = func.coalesce(CircularEntity.circular_id, CircularEntity.document_id)
    query = query.add_columns(
        effective.label("effective"),
        published.label("published"),
        issued.label("issued"),
        document.label("document"),
    )
    if current_only:
        position = func.row_number().over(partition_by=grouping, order_by=order)
        ranked = query.add_columns(position.label("position")).subquery()
        query = db.query(
            ranked.c.id, ranked.c.effective, ranked.c.published, ranked.c.issued, ranked.c.document
        ).filter(ranked.c.position == 1)
        effective, published = ranked.c.effective, ranked.c.published
        issued, document = ranked.c.issued, ranked.c.document
        order = (effective.desc().nullslast(), published.desc().nullslast(), ranked.c.id)
    if by_document:
        order = (issued.desc().nullslast(), document, order[-1])

    page = query.order_by(*order).offset(offset).limit(limit).subquery()
    shown = (
        (page.c.issued.desc().nullslast(), page.c.document)
        if by_document
        else (page.c.effective.desc().nullslast(), page.c.published.desc().nullslast())
    )
    rows = (
        db.query(CircularEntity)
        .join(page, page.c.id == CircularEntity.id)
        .options(
            joinedload(CircularEntity.circular).load_only(
                Circular.reference,
                Circular.title,
                Circular.department,
                Circular.date,
                Circular.status,
            ),
            joinedload(CircularEntity.document)
            .load_only(RegDocument.title, RegDocument.doc_type, RegDocument.part_label)
            .joinedload(RegDocument.parent)
            .load_only(RegDocument.title),
            joinedload(CircularEntity.version).load_only(RegDocumentVersion.is_current),
        )
        .order_by(*shown, page.c.id)
        .all()
    )
    return rows, total
