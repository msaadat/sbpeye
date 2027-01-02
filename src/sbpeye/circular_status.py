"""Which relationships change a circular, and the status they give it.

The one place that decides it: the web path, both CLI paths, the rebuild, the removal of
legacy circulars and the "amended by" note on a search result all read it from here, so a circular cannot be
Amended in one and Active in another.
"""
from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime

from sqlalchemy.orm import Session

from .models import Circular, CircularRelationship

# The edges that leave a circular *amended*: still the rule, with something later changing
# or adding to part of it. `clarifies` is not one: it is defined as changing nothing, and a
# link the model did not name is recorded as one.
AMENDING_RELATIONSHIPS = frozenset({"amends", "adds_to"})
REPLACING_RELATIONSHIPS = frozenset({"supersedes", "cancels"})

# Recorded on a `clarifies` edge that is only a link on the circular's page: the model
# read the letter and did not name it.
LINK_ONLY_CONFIDENCE = 0.4

# SBP was founded in 1948. An earlier year is a typing error on its site ("0998").
_FIRST_YEAR = 1948


def _year(date: datetime | None) -> int | None:
    return date.year if date is not None and date.year >= _FIRST_YEAR else None


def can_change(
    source_id: str, source_date: datetime | None,
    target_id: str, target_date: datetime | None,
) -> bool:
    """Whether one circular could have changed the other at all.

    Not itself, and not one from a later year. Years rather than days, because stored
    dates are often wrong within a year: BPRD Circular Letter No. 18 of 2020 is dated
    14 March and continues a letter it says is dated 7 April. By day, that would discard
    real amendments. An unknown date rules nothing out.
    """
    if source_id == target_id:
        return False
    source_year, target_year = _year(source_date), _year(target_date)
    return source_year is None or target_year is None or source_year >= target_year


def status_from(
    target_id: str, target_date: datetime | None,
    edges: Iterable[tuple[str, str, datetime | None]],
) -> str:
    """A circular's status, from its incoming edges as (type, source_id, source_date)."""
    kinds = {
        kind for kind, source_id, source_date in edges
        if can_change(source_id, source_date, target_id, target_date)
    }
    if "cancels" in kinds:
        return "cancelled"
    if "supersedes" in kinds:
        return "superseded"
    return "amended" if kinds & AMENDING_RELATIONSHIPS else "active"


def recompute_statuses(db: Session) -> list[tuple[Circular, str, str]]:
    """Set every circular's status from its relationships. Returns what changed, as
    (circular, old, new). The caller flushes first and commits after."""
    incoming: dict[str, list[tuple[str, str, datetime | None]]] = {}
    for target_id, *edge in (
        db.query(CircularRelationship.target_id, CircularRelationship.type,
                 CircularRelationship.source_id, Circular.date)
        .outerjoin(Circular, Circular.id == CircularRelationship.source_id)
        .filter(CircularRelationship.target_id.isnot(None))
    ):
        incoming.setdefault(target_id, []).append(tuple(edge))

    changed = []
    for circular in db.query(Circular):
        status = status_from(circular.id, circular.date, incoming.get(circular.id, ()))
        if circular.status != status:
            changed.append((circular, circular.status, status))
            circular.status = status
    return changed
