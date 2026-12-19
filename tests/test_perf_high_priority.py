"""High-priority performance regression tests (docs/BACKEND_REVIEW.md §§3.1, 3.3–3.4, §8).

Pins the SQL statement budgets, response parity, SQLite indexes, and lighter payloads:
- Heavily linked circular detail: <= 15 SQL statements (was 539)
- Heavily linked circular relationships: <= 5 SQL statements (was 535)
- Law search (20 results): <= 8 SQL statements (was 44-45)
- Heavily linked law detail: <= 15 SQL statements (was 323)
- MCP get_relationships (150+ linked circulars): <= 15 SQL statements (was 810)
- SQLite indexes exist on fresh and migrated DBs and are used by EXPLAIN QUERY PLAN
- Department browse uses half-open date range + summary payload; recent browse clamps limit
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import datetime

import pytest
from sqlalchemy import create_engine, event, inspect, text

from sbpeye import corpus_tools
from sbpeye.database import _ensure_columns
from sbpeye.main import (
    browse_circulars,
    browse_recent_circulars,
    get_circular_detail,
    get_circular_relationships,
    get_law,
    list_laws,
)
from sbpeye.models import (
    Attachment,
    Circular,
    CircularRelationship,
    RegDocument,
    RegDocumentLink,
    RegDocumentRelationship,
    RegDocumentVersion,
)
from sbpeye.search import index_law_fts

from conftest import make_circular


class _EmptyCollection:
    def query(self, **kwargs):
        return {"ids": [[]], "metadatas": [[]], "documents": [[]], "distances": [[]]}


class _FakeEmbeddings:
    def embed_queries(self, texts):
        return [[0.1] for _ in texts]


@contextmanager
def count_sql(db):
    """Count every SQL statement executed on `db`'s engine inside the block."""
    statements: list[str] = []

    def _listener(_conn, _cursor, statement, _params, _context, _executemany):
        statements.append(statement)

    bind = db.get_bind()
    event.listen(bind, "before_cursor_execute", _listener)
    try:
        yield statements
    finally:
        event.remove(bind, "before_cursor_execute", _listener)


@pytest.fixture
def db(db_factory):
    session = db_factory()
    try:
        yield session
    finally:
        session.close()


# --------------------------------------------------------------------------- 3.1 Circular relationships & detail


def test_heavily_linked_circular_detail_and_relationships_stay_within_sql_targets(db_factory):
    # Seed 1 circular with 120 incoming edges, 30 outgoing edges, 1 self-reference,
    # 1 unresolved target_reference, 1 missing endpoint ID, and 2 attachments.
    seed = db_factory()
    try:
        hub = make_circular(
            id="hub",
            reference="BSD Circular No. 18 of 2001",
            title="Cash Reserve Requirement Hub",
            department="BSD",
            date=datetime(2001, 5, 1),
            content_text="Very long circular body " * 200,
            status="amended",
        )
        seed.add(hub)
        for i in range(120):
            cid = f"in-{i:03d}"
            seed.add(
                make_circular(
                    id=cid,
                    reference=f"BPRD Circular No. {i + 1:02d} of 2020",
                    title=f"Amender {i}",
                    department="BPRD",
                    date=datetime(2020, 1, 1 + (i % 28)),
                    content_text="Body",
                    status="active",
                )
            )
            seed.add(
                CircularRelationship(
                    source_id=cid,
                    target_id="hub",
                    type="amends",
                    confidence=0.9,
                )
            )
        for i in range(30):
            cid = f"out-{i:03d}"
            seed.add(
                make_circular(
                    id=cid,
                    reference=f"BSD Circular No. {i + 1:02d} of 1998",
                    title=f"Superseded {i}",
                    department="BSD",
                    date=datetime(1998, 1, 1 + (i % 28)),
                    content_text="Body",
                    status="superseded",
                )
            )
            seed.add(
                CircularRelationship(
                    source_id="hub",
                    target_id=cid,
                    type="supersedes",
                    confidence=0.95,
                )
            )
        # Edge cases: self-reference, unresolved target_reference, missing endpoint ID
        seed.add(CircularRelationship(source_id="hub", target_id="hub", type="clarifies", confidence=0.8))
        seed.add(CircularRelationship(source_id="hub", target_id=None, target_reference="FE Circular No. 9 of 1995", type="amends", confidence=0.7))
        seed.add(CircularRelationship(source_id="hub", target_id="missing-id", target_reference="Ghost Ref", type="adds_to", confidence=0.6))
        seed.add(Attachment(
            id="att-text", circular_id="hub", filename="Annex-A.pdf",
            original_url="https://www.sbp.org.pk/a.pdf", file_type="pdf",
            content_text="Extracted text " * 500, extraction_status="extracted",
        ))
        seed.add(Attachment(
            id="att-empty", circular_id="hub", filename="Annex-B.pdf",
            original_url="https://www.sbp.org.pk/b.pdf", file_type="pdf",
            content_text="", extraction_status="scanned",
        ))
        seed.commit()
    finally:
        seed.close()

    # Measure /api/circulars/{id}/relationships on a fresh session
    s1 = db_factory()
    try:
        with count_sql(s1) as rel_sql:
            rel_payload = get_circular_relationships("hub", s1)
    finally:
        s1.close()

    # Section 8 target: <= 5 SQL statements (was 535)
    assert len(rel_sql) <= 5, f"Expected <= 5 SQL statements, ran {len(rel_sql)}: {rel_sql}"
    assert len(rel_payload["incoming"]) == 121  # 120 + 1 self-ref
    assert len(rel_payload["outgoing"]) == 33   # 30 + self-ref + unresolved + missing
    unresolved = [e for e in rel_payload["outgoing"] if e["target_id"] is None]
    assert len(unresolved) == 1 and unresolved[0]["target_reference"] == "FE Circular No. 9 of 1995"
    assert unresolved[0]["target"] is None
    missing = [e for e in rel_payload["outgoing"] if e["target_id"] == "missing-id"]
    assert len(missing) == 1 and missing[0]["target"] is None
    self_edges = [e for e in rel_payload["outgoing"] if e["target_id"] == "hub"]
    assert len(self_edges) == 1 and self_edges[0]["source"]["id"] == "hub" and self_edges[0]["target"]["id"] == "hub"

    # Measure /api/circulars/{id} on a fresh session
    s2 = db_factory()
    try:
        with count_sql(s2) as detail_sql:
            detail_payload = get_circular_detail("hub", s2)
    finally:
        s2.close()

    # Section 8 target: <= 15 SQL statements (was 539)
    assert len(detail_sql) <= 15, f"Expected <= 15 SQL statements, ran {len(detail_sql)}: {detail_sql}"
    assert detail_payload["relationships"] == rel_payload
    att_by_name = {a["filename"]: a for a in detail_payload["attachments"]}
    assert att_by_name["Annex-A.pdf"]["has_text"] is True
    assert att_by_name["Annex-B.pdf"]["has_text"] is False


# --------------------------------------------------------------------------- 3.1 Law search & detail


def test_law_search_20_results_stays_within_sql_target(db_factory, monkeypatch):
    monkeypatch.setattr("sbpeye.search.collection", _EmptyCollection())
    monkeypatch.setattr("sbpeye.search.embedding_backend", _FakeEmbeddings())

    seed = db_factory()
    try:
        now = datetime(2026, 8, 1)
        container = RegDocument(
            id="fe-manual", title="Foreign Exchange Manual", normalized_title="foreign exchange manual",
            doc_type="regulation", first_seen_at=now, last_seen_at=now,
        )
        seed.add(container)
        for i in range(25):
            doc = RegDocument(
                id=f"law-{i:02d}",
                title=f"Capital Adequacy Rule Chapter {i}",
                normalized_title=f"capital adequacy rule chapter {i}",
                doc_type="regulation",
                parent_id="fe-manual" if i % 2 == 0 else None,
                part_label=f"Chapter {i}" if i % 2 == 0 else None,
                part_order=i if i % 2 == 0 else None,
                first_seen_at=now,
                last_seen_at=now,
            )
            seed.add(doc)
            seed.add(
                RegDocumentVersion(
                    id=f"law-{i:02d}-v1",
                    document_id=doc.id,
                    content_hash=f"h-{i}",
                    file_type="pdf",
                    is_current=1,
                    content_text=f"Capital adequacy rule text {i}.",
                    first_seen_at=now,
                    last_seen_at=now,
                )
            )
            seed.flush()
            index_law_fts(seed, doc)
        seed.commit()
    finally:
        seed.close()

    s = db_factory()
    try:
        with count_sql(s) as law_search_sql:
            payload = list_laws(q="capital adequacy", per_page=20, db=s)
    finally:
        s.close()

    assert len(payload["items"]) == 20
    # Section 8 target: <= 8 SQL statements for 20 results (was 44-45)
    assert len(law_search_sql) <= 8, f"Expected <= 8 SQL statements, ran {len(law_search_sql)}: {law_search_sql}"
    # Verify parent_title populated cleanly for child items
    child_items = [item for item in payload["items"] if item["parent_id"] == "fe-manual"]
    assert child_items and all(item["parent_title"] == "Foreign Exchange Manual" for item in child_items)


def test_law_detail_and_mcp_relationships_for_heavily_linked_law_stay_within_sql_targets(db_factory):
    seed = db_factory()
    try:
        now = datetime(2026, 8, 1)
        bco = RegDocument(
            id="bco-1962", title="Banking Companies Ordinance, 1962",
            normalized_title="banking companies ordinance 1962",
            doc_type="law", first_seen_at=now, last_seen_at=now,
        )
        other_law = RegDocument(
            id="sbp-act", title="SBP Act, 1956", normalized_title="sbp act 1956",
            doc_type="law", first_seen_at=now, last_seen_at=now,
        )
        seed.add_all([bco, other_law])
        seed.add(RegDocumentVersion(
            id="bco-v1", document_id="bco-1962", content_hash="h-bco",
            file_type="pdf", is_current=1, content_text="Banking law text.",
            first_seen_at=now, last_seen_at=now,
        ))
        seed.add(RegDocumentRelationship(
            source_document_id="bco-1962", target_document_id="sbp-act",
            type="references", detected_via="name_match", confidence=0.9,
        ))
        amender = make_circular(
            id="c-amender", reference="BPRD Circular No. 99 of 2025",
            title="Latest Amendment", department="BPRD", date=datetime(2025, 1, 1),
            status="active",
        )
        seed.add(amender)
        for i in range(160):
            cid = f"c-bco-{i:03d}"
            seed.add(
                make_circular(
                    id=cid,
                    reference=f"BPRD Circular No. {i + 1:02d} of 2022",
                    title=f"Linked Circular {i}",
                    department="BPRD",
                    date=datetime(2022, 1, 1 + (i % 28)),
                    content_text="Body " * 50,
                    status="amended" if i % 5 == 0 else "active",
                )
            )
            seed.add(
                RegDocumentLink(
                    circular_id=cid,
                    document_id="bco-1962",
                    link_type="references",
                    detected_via="url_scan",
                    confidence=0.9,
                )
            )
            if i % 5 == 0:
                seed.add(
                    CircularRelationship(
                        source_id="c-amender",
                        target_id=cid,
                        type="amends",
                        confidence=0.9,
                    )
                )
        seed.commit()
    finally:
        seed.close()

    # 1. GET /api/laws/{id}
    s1 = db_factory()
    try:
        with count_sql(s1) as law_detail_sql:
            detail = get_law("bco-1962", s1)
    finally:
        s1.close()

    assert len(detail["linked_circulars"]) == 160
    assert len(law_detail_sql) <= 15, f"Expected <= 15 SQL statements, ran {len(law_detail_sql)}: {law_detail_sql}"

    # 2. MCP get_relationships(db, "bco-1962")
    s2 = db_factory()
    try:
        with count_sql(s2) as mcp_sql:
            mcp_rel = corpus_tools.get_relationships(s2, "bco-1962", max_chars=120_000)
    finally:
        s2.close()

    # Section 8 target: <= 15 SQL statements (was 810)
    assert len(mcp_sql) <= 15, f"Expected <= 15 SQL statements, ran {len(mcp_sql)}: {mcp_sql}"
    assert len(mcp_rel["circulars"]) > 0
    # Currency annotation (`amended_by`) is preserved on amended linked circulars.
    amended_rows = [row for row in mcp_rel["circulars"] if row["document"]["status"] == "amended"]
    assert amended_rows and all(row["document"].get("amended_by") for row in amended_rows)
    assert len(json.dumps(mcp_rel, ensure_ascii=False)) <= 120_000


# --------------------------------------------------------------------------- 3.3 Indexes & 3.4 Browse payloads


def test_performance_indexes_exist_on_fresh_and_migrated_dbs(db_factory, tmp_path):
    # 1. Fresh DB created via Base.metadata.create_all
    s = db_factory()
    try:
        insp = inspect(s.get_bind())
        circ_indexes = {idx["name"] for idx in insp.get_indexes("circulars")}
        rel_indexes = {idx["name"] for idx in insp.get_indexes("circular_relationships")}
        assert {"ix_circulars_date", "ix_circulars_department_date", "ix_circulars_indexed_at"} <= circ_indexes
        assert {"ix_relationships_source", "ix_relationships_target"} <= rel_indexes

        # Verify SQLite planner uses the new indexes
        plan_date = " ".join(str(r) for r in s.execute(text(
            "EXPLAIN QUERY PLAN SELECT * FROM circulars ORDER BY date DESC LIMIT 20"
        )).fetchall())
        plan_src = " ".join(str(r) for r in s.execute(text(
            "EXPLAIN QUERY PLAN SELECT * FROM circular_relationships WHERE source_id = 'x'"
        )).fetchall())
        plan_tgt = " ".join(str(r) for r in s.execute(text(
            "EXPLAIN QUERY PLAN SELECT * FROM circular_relationships WHERE target_id = 'x'"
        )).fetchall())
        assert "ix_circulars_date" in plan_date
        assert "ix_relationships_source" in plan_src
        assert "ix_relationships_target" in plan_tgt
    finally:
        s.close()

    # 2. Legacy DB upgraded via _ensure_columns()
    legacy_engine = create_engine(f"sqlite:///{tmp_path / 'legacy.db'}")
    with legacy_engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE circulars (id VARCHAR PRIMARY KEY, reference VARCHAR, title VARCHAR NOT NULL, "
            "department VARCHAR, date DATETIME, url VARCHAR, content_text TEXT)"
        ))
        conn.execute(text(
            "CREATE TABLE circular_relationships (id INTEGER PRIMARY KEY, source_id VARCHAR, "
            "target_id VARCHAR, type VARCHAR)"
        ))
    _ensure_columns(legacy_engine)
    insp2 = inspect(legacy_engine)
    assert {"ix_circulars_date", "ix_circulars_department_date", "ix_circulars_indexed_at"} <= {
        idx["name"] for idx in insp2.get_indexes("circulars")
    }
    assert {"ix_relationships_source", "ix_relationships_target"} <= {
        idx["name"] for idx in insp2.get_indexes("circular_relationships")
    }
    legacy_engine.dispose()


def test_browse_returns_compact_summaries_and_clamps_recent_limit(db):
    for i in range(5):
        db.add(
            make_circular(
                id=f"br-{i}",
                reference=f"BPRD Circular No. {i + 1:02d} of 2024",
                title=f"Browse Circular {i}",
                department="BPRD",
                date=datetime(2024, 1, i + 1),
                content_text="Huge full text blob " * 500,
                compliance_checklist=json.dumps({"items": ["x" * 1000]}),
                tags=json.dumps(["Capital"]),
            )
        )
    db.commit()

    rows = browse_circulars(department="BPRD", year=2024, db=db)
    assert len(rows) == 5
    # Compact summary serializer shape (no full content_text or compliance_checklist blobs)
    assert all("content_text" not in row and "compliance_checklist" not in row for row in rows)
    assert all(row["result_kind"] == "circular" and row["tags"] == ["Capital"] for row in rows)

    # browse_recent clamps extreme limits cleanly
    recent = browse_recent_circulars(limit=999_999, db=db)
    assert len(recent) == 5
    recent_min = browse_recent_circulars(limit=0, db=db)
    assert len(recent_min) == 1
