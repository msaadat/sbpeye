"""The counts beside the search results, and the two filters that came with them.

A count is a promise: choosing it must give a list that matches. So each is taken without
its own filter, and a department is matched whole, because SBP's codes contain each other.
"""

from datetime import datetime

import pytest

from sbpeye.search import backfill_fts, search_engine

from conftest import make_circular

ROWS = [
    ("a", "FD", 2024, "active"),
    ("b", "SHSFD", 2024, "amended"),
    ("c", "SHSFD", 2023, "superseded"),
    ("d", "BPRD", 2023, None),
]


@pytest.fixture
def corpus(client, db_factory):
    db = db_factory()
    for circular_id, department, year, status in ROWS:
        db.add(make_circular(
            circular_id, url=f"https://www.sbp.org.pk/{circular_id}.htm", department=department,
            date=datetime(year, 5, 1), status=status, title="Saving deposits",
            reference=f"{department} Circular No. 1 of {year}", content_text="saving deposits",
        ))
    db.commit()
    backfill_fts(db)
    yield client[0]
    db.close()


def _facets(client, **params):
    body = client.get("/api/circulars/facets", params=params).json()
    return (
        {row["year"]: row["count"] for row in body["years"]},
        {row["department"]: row["count"] for row in body["departments"]},
        body["statuses"],
    )


def _found(client, **params):
    body = client.get("/api/circulars/search", params=params).json()
    return sorted(item["id"] for item in body["items"])


@pytest.mark.parametrize("q", ["", "saving deposits"])
def test_counts_cover_the_results(corpus, q):
    years, departments, statuses = _facets(corpus, q=q)
    assert years == {2023: 2, 2024: 2}
    assert departments == {"SHSFD": 2, "BPRD": 1, "FD": 1}
    # A circular with no status recorded is shown as in force, so it is counted as that.
    assert statuses == {"active": 2, "amended": 1, "superseded": 1, "cancelled": 0}


@pytest.mark.parametrize("q", ["", "saving deposits"])
def test_a_filter_narrows_the_other_counts_and_not_its_own(corpus, q):
    years, departments, statuses = _facets(corpus, q=q, department="SHSFD", start_year=2024)
    assert years == {2023: 1, 2024: 1}
    assert departments == {"FD": 1, "SHSFD": 1}
    assert statuses == {"active": 0, "amended": 1, "superseded": 0, "cancelled": 0}


@pytest.mark.parametrize("q", ["", "saving deposits"])
def test_a_listed_department_is_matched_whole(corpus, q):
    assert _found(corpus, q=q, department="FD") == ["a"]


def test_a_department_named_from_memory_is_still_matched_loosely(corpus, db_factory):
    db = db_factory()
    results, _ = search_engine.search("", db, department="FD")
    assert sorted(row["circular"].id for row in results) == ["a", "b", "c"]
    db.close()


@pytest.mark.parametrize("q", ["", "saving deposits"])
def test_status_filter(corpus, q):
    assert _found(corpus, q=q, status="active") == ["a", "d"]
    assert _found(corpus, q=q, status="amended,superseded") == ["b", "c"]
    # Nothing known was named, so nothing is filtered.
    assert _found(corpus, q=q, status="nonsense") == ["a", "b", "c", "d"]


@pytest.mark.parametrize("q", ["", "saving deposits"])
def test_superseded_can_be_left_out_and_counted(corpus, q):
    assert _found(corpus, q=q, hide_superseded=True) == ["a", "b", "d"]
    params = {"q": q, "hide_superseded": True}
    body = corpus.get("/api/circulars/facets", params=params).json()
    assert body["superseded_hidden"] == 1
    assert body["statuses"]["superseded"] == 1
    assert {row["year"]: row["count"] for row in body["years"]} == {2023: 1, 2024: 2}
    assert corpus.get("/api/circulars/facets", params={"q": q}).json()["superseded_hidden"] == 0


def test_a_superseded_circular_named_by_its_reference_is_never_left_out(corpus):
    q = "SHSFD Circular No. 1 of 2023"
    assert "c" in _found(corpus, q=q, hide_superseded=True)
    params = {"q": q, "hide_superseded": True}
    assert corpus.get("/api/circulars/facets", params=params).json()["superseded_hidden"] == 0
    # The other filters still hold.
    assert "c" not in _found(corpus, q=q, hide_superseded=True, department="FD")


def test_csv_holds_what_the_page_shows(corpus):
    text = corpus.get("/api/circulars/export_csv", params={"department": "FD", "status": "active"}).text
    assert len(text.strip().splitlines()) == 2
    assert "FD Circular No. 1 of 2024" in text
