"""What may mark a circular Amended, and what may not.

On 2 January 2027, 12 of the 14 newest circulars read Amended and nothing had amended
them. SBP answers the address of DFIs & ECID Circular No. 1 of 2011 with its list of
circulars, so the thirty newest were recorded as clarified by a circular from 2011.
"""

from datetime import datetime

import pytest
from click.testing import CliRunner

from sbpeye.circular_ai import _persist_outputs, remove_stale_link_edges
from sbpeye.circular_status import can_change, recompute_statuses
from sbpeye.cli import commands
from sbpeye.link_routing import harvest_reference_links
from sbpeye.models import Circular, CircularRelationship
from sbpeye.search import _relationship_annotation

SITE = "https://www.sbp.org.pk/circulars/"
NO_RELATIONSHIPS = {
    "amends": [], "supersedes": [], "cancels": [], "adds_to": [], "clarifies": [],
}


def listing_page(*slugs: str) -> str:
    rows = "".join(
        f'<div class="publication-box-new"><h4 class="mb-2"><a href="{SITE}{slug}">{slug}</a></h4></div>'
        for slug in slugs
    )
    return f'<body><div class="container"><div class="col-lg-9">{rows}</div></div></body>'


def letter_page(*slugs: str, outside: str = "") -> str:
    links = " and ".join(f'<a href="{SITE}{slug}">{slug}</a>' for slug in slugs)
    return (
        f'<body><div class="related"><a href="{SITE}{outside}">Latest</a></div>'
        '<div class="pdfcontenttodownload"><h2>Title</h2>'
        f'<div class="border-box"><div class="circular-body">Please refer to {links}.</div></div>'
        "</div></body>"
    )


@pytest.fixture
def db(db_factory):
    return db_factory()


@pytest.fixture
def saved_pages(monkeypatch):
    """Circular id -> the page saved for it."""
    pages: dict[str, str] = {}
    monkeypatch.setattr(
        "sbpeye.scraper.circulars.cached_circular_html", lambda circular: pages.get(circular.id)
    )
    return pages


def add(db, circular_id: str, date: datetime | None, status: str = "active") -> Circular:
    circular = Circular(
        id=circular_id, reference=circular_id.upper(), title=f"Title {circular_id}",
        department="BPRD", date=date, url=f"{SITE}{circular_id}", content_text="Text.",
        status=status,
    )
    db.add(circular)
    db.commit()
    return circular


def relate(db, source: str, target: str, kind: str, confidence: float | None = None) -> None:
    db.add(CircularRelationship(
        source_id=source, target_id=target, target_reference=target.upper(),
        type=kind, confidence=confidence,
    ))
    db.commit()


# ---------------------------------------------------------------- what a page's links say


def test_a_list_of_circulars_is_not_a_letter(db):
    source = add(db, "old", datetime(2011, 4, 29))
    add(db, "new-1", datetime(2026, 12, 29))
    add(db, "new-2", datetime(2026, 12, 23))

    assert harvest_reference_links(listing_page("new-1", "new-2"), db, source) == []


def test_only_links_inside_the_letter_are_read(db):
    source = add(db, "source", datetime(2026, 5, 1))
    add(db, "cited", datetime(2020, 5, 1))
    add(db, "latest", datetime(2026, 4, 1))

    targets = harvest_reference_links(letter_page("cited", outside="latest"), db, source)

    assert [target.id for target in targets] == ["cited"]


def test_analysing_a_circular_saved_as_a_list_amends_nothing(db, saved_pages):
    """The web path, end to end. Same year, so only the page can rule it out."""
    source = add(db, "source", datetime(2026, 4, 29))
    add(db, "listed", datetime(2026, 3, 1))
    saved_pages["source"] = listing_page("listed")

    _persist_outputs(db, source, {"relationships": NO_RELATIONSHIPS})
    db.commit()

    assert db.query(CircularRelationship).count() == 0
    assert db.get(Circular, "listed").status == "active"


# ------------------------------------------------------------------ which edges count


@pytest.mark.parametrize("kind", ["amends", "adds_to", "clarifies", "supersedes", "cancels"])
def test_a_circular_from_an_earlier_year_changes_nothing(db, kind):
    add(db, "old", datetime(2011, 4, 29))
    add(db, "new", datetime(2026, 12, 29))
    relate(db, "old", "new", kind)

    recompute_statuses(db)

    assert db.get(Circular, "new").status == "active"


@pytest.mark.parametrize("kind, status", [
    ("amends", "amended"), ("adds_to", "amended"), ("clarifies", "active"),
    ("supersedes", "superseded"), ("cancels", "cancelled"),
])
def test_what_a_later_circular_does(db, kind, status):
    add(db, "old", datetime(2011, 4, 29))
    add(db, "new", datetime(2026, 12, 29))
    relate(db, "new", "old", kind)

    recompute_statuses(db)

    assert db.get(Circular, "old").status == status


def test_a_wrong_date_within_the_year_does_not_lose_an_amendment(db):
    """BPRD Circular Letter No. 18 of 2020 is stored as 14 March. It continues No. 17,
    "dated April 07, 2020"."""
    add(db, "cl-17", datetime(2020, 4, 7))
    add(db, "cl-18", datetime(2020, 3, 14))
    relate(db, "cl-18", "cl-17", "adds_to")

    recompute_statuses(db)

    assert db.get(Circular, "cl-17").status == "amended"


@pytest.mark.parametrize("date", [None, datetime(998, 5, 11)])
def test_an_unusable_date_rules_nothing_out(date):
    """SBP prints F.E. Circular No. 10 of 1998 as the year 0998."""
    assert can_change("a", date, "b", datetime(1994, 12, 14))
    assert can_change("a", datetime(1994, 12, 14), "b", date)


@pytest.mark.parametrize("kind", ["amends", "supersedes"])
def test_a_circular_does_not_change_itself(db, kind):
    add(db, "self", datetime(2019, 1, 1))
    relate(db, "self", "self", kind)

    recompute_statuses(db)

    assert db.get(Circular, "self").status == "active"


@pytest.mark.parametrize("confidence", [None, 0.4])
def test_a_clarified_circular_is_not_described_as_amended(db, confidence):
    """Whether the model read it or it is only a link. The relationship itself stays."""
    add(db, "base", datetime(2020, 1, 1), status="amended")
    add(db, "later", datetime(2021, 1, 1))
    relate(db, "later", "base", "clarifies", confidence)

    recompute_statuses(db)

    assert db.get(Circular, "base").status == "active"
    assert _relationship_annotation(db.get(Circular, "base")) is None
    assert db.query(CircularRelationship).count() == 1


def test_search_and_chat_do_not_name_an_earlier_circular_as_the_amender(db):
    add(db, "old", datetime(2011, 4, 29))
    add(db, "new", datetime(2026, 12, 29))
    relate(db, "old", "new", "amends")
    assert _relationship_annotation(db.get(Circular, "new")) is None

    add(db, "newer", datetime(2027, 1, 1))
    relate(db, "newer", "new", "amends")
    db.expire_all()
    named = _relationship_annotation(db.get(Circular, "new"))["amended_by"]
    assert [row["type"] for row in named] == ["amends"]


# ------------------------------------------------------------- correcting stored rows


def _stored_mistake(db, saved_pages):
    """A list saved as a letter, beside one link that really is in its letter."""
    add(db, "listed-source", datetime(2011, 4, 29))
    add(db, "new", datetime(2026, 12, 29), status="amended")
    add(db, "letter", datetime(2026, 5, 1))
    add(db, "cited", datetime(2020, 5, 1))
    add(db, "unsaved", datetime(2026, 5, 1))
    relate(db, "listed-source", "new", "clarifies", 0.4)
    relate(db, "letter", "cited", "clarifies", 0.4)
    relate(db, "unsaved", "cited", "clarifies", 0.4)
    relate(db, "listed-source", "cited", "clarifies")  # the model's own, never touched
    saved_pages["listed-source"] = listing_page("new", "cited")
    saved_pages["letter"] = letter_page("cited")


def _edges(db):
    return {(edge.source_id, edge.target_id) for edge in db.query(CircularRelationship)}


def test_rechecking_links_deletes_only_what_the_saved_page_disproves(db, saved_pages):
    _stored_mistake(db, saved_pages)

    removed = remove_stale_link_edges(db)
    db.commit()

    assert [(edge.source_id, edge.target_id) for edge in removed] == [("listed-source", "new")]
    assert _edges(db) == {("letter", "cited"), ("unsaved", "cited"), ("listed-source", "cited")}


@pytest.mark.parametrize("options, links_left", [([], 4), (["--recheck-links"], 3)])
def test_the_status_command_agrees_with_the_web_path(
    db, db_factory, saved_pages, monkeypatch, options, links_left
):
    _stored_mistake(db, saved_pages)
    monkeypatch.setattr(commands, "SessionLocal", db_factory)

    result = CliRunner().invoke(commands.circulars, ["status", "-v", *options])

    assert result.exit_code == 0, result.output
    assert "NEW: amended -> active" in result.output
    db.expire_all()
    assert len(_edges(db)) == links_left
    assert db.get(Circular, "new").status == "active"
    assert recompute_statuses(db) == []
