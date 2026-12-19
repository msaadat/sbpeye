"""Phase 1 correctness regression tests (docs/BACKEND_REVIEW.md §§2.1–2.2).

Pins:
1. Filtered search applies scope predicates *before* candidate limits across web search,
   dual-arm chat search, reference matching, attachment evidence, law doc_type, and MCP
   `department_filter_relaxed`.
2. Law semantic retrieval validates every Chroma hit against SQLite's authoritative
   edition in force before scoring, evidence caps, snippet selection, and passage-ledger
   updates — rejecting superseded, missing-version, absent-edition, delisted, manifest,
   and empty-text hits, refilling displaced candidates, and preserving title-only FTS
   discovery for eligible stubs.
3. Read-only index overview surfaces `stale_sources` and `orphan_chunks`.
"""

from __future__ import annotations

import json
from datetime import datetime

import pytest

from sbpeye.ai import AIClient, AIConfig
from sbpeye.chat_retrieval import ScopedLawRetriever
from sbpeye.corpus_tools import CorpusSession
from sbpeye.models import (
    Attachment,
    Circular,
    RegDocument,
    RegDocumentVersion,
    SemanticIndexSource,
)
from sbpeye.search import (
    SearchEngine,
    backfill_fts,
    index_law_fts,
    search_engine,
)

from conftest import make_circular


class _FakeEmbeddings:
    def embed_queries(self, texts):
        return [[0.1] for _ in texts]

    def embed_documents(self, texts):
        return [[0.1] for _ in texts]


class _ScopedFakeCollection:
    """In-memory fake Chroma collection that honours `$and`, `$in`, and equality filters."""

    def __init__(self, rows: list[tuple[str, str, dict, float]]):
        # Each row: (chunk_id, document_text, metadata, distance)
        self.rows = rows
        self.calls: list[dict] = []

    @classmethod
    def _matches(cls, meta: dict, where: dict | None) -> bool:
        if not where:
            return True
        if "$and" in where:
            return all(cls._matches(meta, clause) for clause in where["$and"])
        if "$or" in where:
            return any(cls._matches(meta, clause) for clause in where["$or"])
        for key, cond in where.items():
            val = meta.get(key)
            if isinstance(cond, dict):
                if "$in" in cond and val not in cond["$in"]:
                    return False
                if "$eq" in cond and val != cond["$eq"]:
                    return False
                if "$ne" in cond and val == cond["$ne"]:
                    return False
            elif val != cond:
                return False
        return True

    def query(self, *, query_embeddings=None, n_results=10, where=None, include=None):
        self.calls.append({"n_results": n_results, "where": where})
        matched = [row for row in self.rows if self._matches(row[2], where)]
        matched.sort(key=lambda row: row[3])
        sliced = matched[:n_results]
        return {
            "ids": [[row[0] for row in sliced]],
            "documents": [[row[1] for row in sliced]],
            "metadatas": [[row[2] for row in sliced]],
            "distances": [[row[3] for row in sliced]],
        }

    def get(self, *, ids=None, where=None, include=None):
        if ids is not None:
            id_set = set(ids)
            matched = [row for row in self.rows if row[0] in id_set]
        else:
            matched = [row for row in self.rows if self._matches(row[2], where)]
        return {
            "ids": [row[0] for row in matched],
            "documents": [row[1] for row in matched],
            "metadatas": [row[2] for row in matched],
        }


@pytest.fixture
def db(db_factory):
    session = db_factory()
    try:
        yield session
    finally:
        session.close()


def _wire_vectors(monkeypatch, fake_collection):
    monkeypatch.setattr("sbpeye.search.collection", fake_collection)
    monkeypatch.setattr("sbpeye.search.embedding_backend", _FakeEmbeddings())
    monkeypatch.setattr("sbpeye.chat_retrieval.collection", fake_collection)
    monkeypatch.setattr("sbpeye.chat_retrieval.embedding_backend", _FakeEmbeddings())


def _seed_decoy_circulars(db, count: int = 60, *, keyword: str = "financing"):
    """Seed `count` high-scoring BPRD 2024 circulars outside the target scope."""
    rows: list[tuple[str, str, dict, float]] = []
    for i in range(count):
        cid = f"decoy-{i:03d}"
        db.add(
            make_circular(
                id=cid,
                reference=f"BPRD Circular No. {i + 1:02d} of 2024",
                title=f"{keyword.title()} {keyword} framework {i}",
                department="BPRD",
                date=datetime(2024, 6, 1),
                content_text=f"{keyword} {keyword} {keyword} rules for banks ({i}).",
                tags=json.dumps(["General"]),
            )
        )
        rows.append(
            (
                f"{cid}__chunk_0",
                f"{keyword} framework rules ({i}).",
                {"circular_id": cid, "doc_type": "circular", "department": "BPRD", "chunk_index": 0},
                0.01 + i * 0.001,
            )
        )
    return rows


# --------------------------------------------------------------------------- 2.1 Filter before ranking


def test_department_filter_finds_in_scope_match_behind_over_50_decoys(db, monkeypatch):
    vec_rows = _seed_decoy_circulars(db, 60, keyword="financing")
    target = make_circular(
        id="epd-target",
        reference="EPD Circular Letter No. 05 of 2023",
        title="Export Trade Procedure",
        department="EPD",
        date=datetime(2023, 3, 15),
        content_text="Guidelines on trade financing for authorized dealers.",
        tags=json.dumps(["Foreign Exchange"]),
    )
    db.add(target)
    db.commit()
    backfill_fts(db, force=True)

    # Target ranks worse globally (distance 0.90) than all 60 BPRD decoys (0.01..0.07).
    vec_rows.append(
        (
            "epd-target__chunk_0",
            "Guidelines on trade financing for authorized dealers.",
            {"circular_id": "epd-target", "doc_type": "circular", "department": "EPD", "chunk_index": 0},
            0.90,
        )
    )
    _wire_vectors(monkeypatch, _ScopedFakeCollection(vec_rows))

    # 1. Web search finds the EPD match instead of returning 0.
    web_results, web_total = search_engine.search("financing", db, department="EPD")
    assert web_total == 1
    assert [r["circular"].id for r in web_results] == ["epd-target"]

    # 2. Both chat arms (lexical and semantic) find the EPD match.
    arms = search_engine.dual_arm_search("financing", db, department="EPD", include_laws=False)
    assert [r["circular"].id for r in arms["lexical_results"]] == ["epd-target"]
    assert [r["circular"].id for r in arms["semantic_results"]] == ["epd-target"]

    # 3. MCP search_corpus does NOT relax department when an in-scope match exists.
    session = CorpusSession()
    mcp_res = session.run_tool("search_corpus", {"query": "financing", "department": "EPD"}, db)
    assert mcp_res["department_filter_relaxed"] is False
    assert any(r["citation"]["id"] == "epd-target" for r in mcp_res["lexical_results"])
    assert any(r["citation"]["id"] == "epd-target" for r in mcp_res["semantic_results"])

    # 4. MCP still relaxes explicitly when a real scoped lookup finds nothing.
    relaxed = session.run_tool("search_corpus", {"query": "financing", "department": "NONEXISTENT"}, db)
    assert relaxed["department_filter_relaxed"] is True
    assert relaxed["count"] > 0
    assert "laws_excluded_by_filter" not in relaxed

    # 5. Unfiltered search still ranks the higher-scoring BPRD decoys ahead of epd-target.
    unfiltered, _ = search_engine.search("financing", db, limit=5)
    assert all(r["circular"].department == "BPRD" for r in unfiltered)


def test_date_range_and_tag_filters_scope_before_candidate_limits(db, monkeypatch):
    vec_rows = _seed_decoy_circulars(db, 60, keyword="remittance")
    old_tagged = make_circular(
        id="c-2007-sme",
        reference="FE Circular No. 04 of 2007",
        title="Home Transfers Policy",
        department="EPD",
        date=datetime(2007, 5, 10),
        content_text="Procedure for inward remittance settlement.",
        tags=json.dumps(["SME Financing"]),
    )
    db.add(old_tagged)
    db.commit()
    backfill_fts(db, force=True)

    vec_rows.append(
        (
            "c-2007-sme__chunk_0",
            "Procedure for inward remittance settlement.",
            {"circular_id": "c-2007-sme", "doc_type": "circular", "department": "EPD", "chunk_index": 0},
            0.95,
        )
    )
    _wire_vectors(monkeypatch, _ScopedFakeCollection(vec_rows))

    # Date range filter (2007)
    by_year, total_year = search_engine.search("remittance", db, start_year=2007, end_year=2007)
    assert total_year == 1
    assert [r["circular"].id for r in by_year] == ["c-2007-sme"]

    year_arms = search_engine.dual_arm_search(
        "remittance", db, start_year=2007, end_year=2007, include_laws=False
    )
    assert [r["circular"].id for r in year_arms["lexical_results"]] == ["c-2007-sme"]
    assert [r["circular"].id for r in year_arms["semantic_results"]] == ["c-2007-sme"]

    # Tag filter ("SME Financing")
    by_tag, total_tag = search_engine.search("remittance", db, tag="SME Financing")
    assert total_tag == 1
    assert [r["circular"].id for r in by_tag] == ["c-2007-sme"]

    tag_arms = search_engine.dual_arm_search(
        "remittance", db, tag="SME Financing", include_laws=False
    )
    assert [r["circular"].id for r in tag_arms["lexical_results"]] == ["c-2007-sme"]
    assert [r["circular"].id for r in tag_arms["semantic_results"]] == ["c-2007-sme"]


def test_scoped_vector_keeps_attachment_evidence_and_excludes_law_chunks(db, monkeypatch):
    vec_rows = _seed_decoy_circulars(db, 60, keyword="liquidity")
    target = make_circular(
        id="c-annex",
        reference="DMMMD Circular No. 01 of 2024",
        title="Market Operations Notice",
        department="DMMMD",
        date=datetime(2024, 2, 1),
        content_text="See enclosed annexure for details.",
    )
    target.attachments = [
        Attachment(
            id="att-1",
            circular_id="c-annex",
            filename="Liquidity-Rules.pdf",
            original_url="https://www.sbp.org.pk/dmmmd/2024/Liquidity-Rules.pdf",
            file_type="pdf",
            content_text="Banks shall observe liquidity coverage ratios.",
            extraction_status="extracted",
        )
    ]
    db.add(target)
    db.commit()
    backfill_fts(db, force=True)

    # Attachment hit for c-annex plus a foreign law chunk sharing the same circular_id field
    # (defensive check: law chunks must never enter circular candidates).
    vec_rows.append(
        (
            "att-1__chunk_0",
            "Banks shall observe liquidity coverage ratios.",
            {
                "circular_id": "c-annex",
                "attachment_id": "att-1",
                "filename": "Liquidity-Rules.pdf",
                "doc_type": "attachment",
                "department": "DMMMD",
                "chunk_index": 0,
                "page_start": 4,
            },
            0.85,
        )
    )
    vec_rows.append(
        (
            "law-leak__chunk_0",
            "Liquidity statutory clause.",
            {
                "circular_id": "c-annex",
                "document_id": "some-law",
                "doc_type": "law",
                "kind": "law",
                "chunk_index": 0,
            },
            0.001,
        )
    )
    _wire_vectors(monkeypatch, _ScopedFakeCollection(vec_rows))

    results, total = search_engine.search("liquidity", db, department="DMMMD")
    assert total == 1
    assert results[0]["circular"].id == "c-annex"
    assert results[0]["match_source"] == "attachment"
    assert results[0]["source_page"] == 4
    assert results[0]["attachment_filename"] == "Liquidity-Rules.pdf"


def test_reference_search_applies_scope_before_limit(db):
    # Seed 110 circulars matching "BPRD Circular No. 08" in other years so an unscoped
    # SQL limit(100) ordered by date DESC would push the 2005 target out of candidates.
    for i in range(110):
        year = 2024 if i < 109 else 2005
        db.add(
            make_circular(
                id=f"ref-{i:03d}",
                reference=f"BPRD Circular No. 08 of {year}",
                title=f"Reference match {i}",
                department="BPRD" if i < 109 else "EPD",
                date=datetime(year, 1, 1 + (i % 28)),
                content_text="Body text.",
            )
        )
    db.commit()

    hits = SearchEngine._search_by_reference(
        "BPRD Circular No. 08", db, limit=5, department="EPD", start_year=2005, end_year=2005
    )
    assert [c.id for c in hits] == ["ref-109"]


def test_law_doc_type_filter_scopes_before_candidate_limits(db, monkeypatch):
    vec_rows: list[tuple[str, str, dict, float]] = []
    for i in range(60):
        did = f"act-{i:03d}"
        doc = RegDocument(
            id=did,
            title=f"Banking Capital Act {i}",
            normalized_title=f"banking capital act {i}",
            doc_type="law",
            first_seen_at=datetime(2026, 1, 1),
            last_seen_at=datetime(2026, 1, 1),
        )
        db.add(doc)
        db.add(
            RegDocumentVersion(
                id=f"{did}-v1",
                document_id=did,
                content_hash=f"h-{did}",
                file_type="pdf",
                content_text=f"Capital capital capital adequacy Act provision {i}.",
                is_current=1,
                first_seen_at=datetime(2026, 1, 1),
                last_seen_at=datetime(2026, 1, 1),
            )
        )
        db.flush()
        index_law_fts(db, doc)
        vec_rows.append(
            (
                f"{did}-v1__chunk_0",
                f"Capital adequacy Act provision {i}.",
                {
                    "kind": "law",
                    "doc_type": "law",
                    "law_type": "law",
                    "document_id": did,
                    "version_id": f"{did}-v1",
                    "chunk_index": 0,
                },
                0.01 + i * 0.001,
            )
        )

    guide = RegDocument(
        id="guide-1",
        title="Risk Management Guidance",
        normalized_title="risk management guidance",
        doc_type="guideline",
        first_seen_at=datetime(2026, 1, 1),
        last_seen_at=datetime(2026, 1, 1),
    )
    db.add(guide)
    db.add(
        RegDocumentVersion(
            id="guide-1-v1",
            document_id="guide-1",
            content_hash="h-guide-1",
            file_type="pdf",
            content_text="Guidance on bank capital planning.",
            is_current=1,
            first_seen_at=datetime(2026, 1, 1),
            last_seen_at=datetime(2026, 1, 1),
        )
    )
    db.commit()
    index_law_fts(db, guide)

    vec_rows.append(
        (
            "guide-1-v1__chunk_0",
            "Guidance on bank capital planning.",
            {
                "kind": "law",
                "doc_type": "law",
                "law_type": "guideline",
                "document_id": "guide-1",
                "version_id": "guide-1-v1",
                "chunk_index": 0,
                "page_start": 3,
            },
            0.95,
        )
    )
    _wire_vectors(monkeypatch, _ScopedFakeCollection(vec_rows))

    results, total = search_engine.search("capital", db, source="laws", doc_type="guideline")
    assert total == 1
    assert [r["law"].id for r in results] == ["guide-1"]
    assert results[0]["source_page"] == 3


def test_pagination_uses_deterministic_id_tie_breaker(db, monkeypatch):
    for cid in ("c-b", "c-a", "c-d", "c-c"):
        db.add(
            make_circular(
                id=cid,
                reference=f"BPRD Circular {cid}",
                title="Uniform Policy",
                department="BPRD",
                date=datetime(2024, 1, 1),
                content_text="Identical policy text for tie break test.",
            )
        )
    db.commit()
    backfill_fts(db, force=True)
    _wire_vectors(monkeypatch, _ScopedFakeCollection([]))

    page1, total1 = search_engine.search("policy", db, limit=2, offset=0)
    page2, total2 = search_engine.search("policy", db, limit=2, offset=2)
    ids1 = [r["circular"].id for r in page1]
    ids2 = [r["circular"].id for r in page2]
    assert total1 == total2 == 4
    assert ids1 == ["c-a", "c-b"]
    assert ids2 == ["c-c", "c-d"]


# --------------------------------------------------------------------------- 2.2 Validate law evidence against current edition


def _seed_mixed_edition_laws(db):
    """Seed current, superseded, missing-vid, absent, delisted, manifest, and empty-text laws."""
    now = datetime(2026, 8, 1)

    # 1. Valid current edition
    d_current = RegDocument(
        id="law-current", title="Valid Banking Act", normalized_title="valid banking act",
        doc_type="law", first_seen_at=now, last_seen_at=now,
    )
    db.add(d_current)
    db.add(RegDocumentVersion(
        id="law-current-v1", document_id="law-current", content_hash="h-cur",
        file_type="pdf", is_current=1, content_text="Section 10. Current capital clause.",
        first_seen_at=now, last_seen_at=now,
    ))

    # 2. Superseded version chunk (v1 is old, v2 is current)
    d_sup = RegDocument(
        id="law-superseded", title="Superseded Edition Act", normalized_title="superseded edition act",
        doc_type="law", first_seen_at=now, last_seen_at=now,
    )
    db.add(d_sup)
    db.add(RegDocumentVersion(
        id="law-superseded-v1", document_id="law-superseded", content_hash="h-sup1",
        file_type="pdf", is_current=0, content_text="Old repealed clause.",
        first_seen_at=datetime(2025, 1, 1), last_seen_at=datetime(2025, 1, 1),
    ))
    db.add(RegDocumentVersion(
        id="law-superseded-v2", document_id="law-superseded", content_hash="h-sup2",
        file_type="pdf", is_current=1, content_text="Unrelated new edition wording.",
        first_seen_at=now, last_seen_at=now,
    ))

    # 3. Missing version_id on chunk
    d_novid = RegDocument(
        id="law-novid", title="Missing Version Metadata Act", normalized_title="missing version metadata act",
        doc_type="law", first_seen_at=now, last_seen_at=now,
    )
    db.add(d_novid)
    db.add(RegDocumentVersion(
        id="law-novid-v1", document_id="law-novid", content_hash="h-nv",
        file_type="pdf", is_current=1, content_text="Some unrelated text.",
        first_seen_at=now, last_seen_at=now,
    ))

    # 4. Absent edition (stub with 0 version rows — like BCO 1962 in review)
    d_absent = RegDocument(
        id="law-absent", title="Banking Companies Ordinance 1962 (being updated)",
        normalized_title="banking companies ordinance 1962",
        doc_type="law", first_seen_at=now, last_seen_at=now,
    )
    db.add(d_absent)

    # 5. Delisted document
    d_delisted = RegDocument(
        id="law-delisted", title="Withdrawn Banking Act", normalized_title="withdrawn banking act",
        doc_type="law", delisted_at=datetime(2026, 8, 5), first_seen_at=now, last_seen_at=now,
    )
    db.add(d_delisted)
    db.add(RegDocumentVersion(
        id="law-delisted-v1", document_id="law-delisted", content_hash="h-del",
        file_type="pdf", is_current=1, content_text="Withdrawn capital clause.",
        first_seen_at=now, last_seen_at=now,
    ))

    # 6. Manifest version (non-text bookkeeping)
    d_manifest = RegDocument(
        id="law-manifest", title="Container Manual", normalized_title="container manual",
        doc_type="regulation", first_seen_at=now, last_seen_at=now,
    )
    db.add(d_manifest)
    db.add(RegDocumentVersion(
        id="law-manifest-v1", document_id="law-manifest", content_hash="h-man",
        file_type="manifest", is_current=1, content_text='{"parts": []}',
        first_seen_at=now, last_seen_at=now,
    ))

    # 7. Current version with empty text
    d_empty = RegDocument(
        id="law-empty", title="Scanned Unextracted Act", normalized_title="scanned unextracted act",
        doc_type="law", first_seen_at=now, last_seen_at=now,
    )
    db.add(d_empty)
    db.add(RegDocumentVersion(
        id="law-empty-v1", document_id="law-empty", content_hash="h-emp",
        file_type="pdf", is_current=1, content_text="   ",
        first_seen_at=now, last_seen_at=now,
    ))

    db.commit()
    for doc in (d_current, d_sup, d_novid, d_absent, d_delisted, d_manifest, d_empty):
        index_law_fts(db, doc)
    backfill_fts(db, force=True)

    # Single fake vector response returning all 7 (invalid ones ranked *higher* than valid).
    return [
        (
            "orphan-chunk-0",
            "ORPHAN TEXT THAT MUST NOT LEAK.",
            {"kind": "law", "doc_type": "law", "document_id": "law-absent", "version_id": "orphan-v99", "chunk_index": 0, "page_start": 12},
            0.01,
        ),
        (
            "sup-chunk-0",
            "SUPERSEDED TEXT THAT MUST NOT LEAK.",
            {"kind": "law", "doc_type": "law", "document_id": "law-superseded", "version_id": "law-superseded-v1", "chunk_index": 0, "page_start": 4},
            0.02,
        ),
        (
            "novid-chunk-0",
            "MISSING VERSION ID TEXT THAT MUST NOT LEAK.",
            {"kind": "law", "doc_type": "law", "document_id": "law-novid", "chunk_index": 0, "page_start": 5},
            0.03,
        ),
        (
            "delisted-chunk-0",
            "DELISTED TEXT THAT MUST NOT LEAK.",
            {"kind": "law", "doc_type": "law", "document_id": "law-delisted", "version_id": "law-delisted-v1", "chunk_index": 0, "page_start": 6},
            0.04,
        ),
        (
            "manifest-chunk-0",
            "MANIFEST JSON THAT MUST NOT LEAK.",
            {"kind": "law", "doc_type": "law", "document_id": "law-manifest", "version_id": "law-manifest-v1", "chunk_index": 0, "page_start": 7},
            0.05,
        ),
        (
            "empty-chunk-0",
            "STALE TEXT FOR EMPTY EDITION.",
            {"kind": "law", "doc_type": "law", "document_id": "law-empty", "version_id": "law-empty-v1", "chunk_index": 0, "page_start": 8},
            0.06,
        ),
        (
            "cur-chunk-0",
            "Section 10. Current capital clause.",
            {"kind": "law", "doc_type": "law", "document_id": "law-current", "version_id": "law-current-v1", "chunk_index": 0, "page_start": 10},
            0.20,
        ),
    ]


def test_invalid_law_chunks_are_rejected_across_web_chat_and_mcp(db, monkeypatch):
    vec_rows = _seed_mixed_edition_laws(db)
    _wire_vectors(monkeypatch, _ScopedFakeCollection(vec_rows))

    # --- 1. Web search (`source="laws"`): query matches only vector for invalid docs + current
    web_results, _ = search_engine.search("capital clause", db, source="laws")
    web_ids = [r["law"].id for r in web_results]
    assert web_ids == ["law-current"], f"only current edition may score: {web_ids}"
    assert web_results[0]["source_page"] == 10
    assert "MUST NOT LEAK" not in json.dumps([r["snippet"] for r in web_results])

    # Title-only discovery for stub `law-absent` still works via FTS, with NO leaked text/page.
    bco_results, _ = search_engine.search("Banking Companies Ordinance", db, source="laws")
    bco = next(r for r in bco_results if r["law"].id == "law-absent")
    assert bco["version"] is None
    assert bco["snippet"] == ""
    assert bco["passages"] == []
    assert bco.get("source_page") is None
    assert bco.get("source_ref") is None

    # Delisted law never appears even on title match in web search!
    withdrawn_results, _ = search_engine.search("Withdrawn Banking Act", db, source="laws")
    assert all(r["law"].id != "law-delisted" for r in withdrawn_results)

    # --- 2. Chat (`dual_arm_search` + `AIClient._execute_tool`): no score, quote, page, or ledger entry
    arms = search_engine.dual_arm_search("Banking Companies Ordinance", db)
    for row in arms["law_results"]:
        assert row["law"].id != "law-delisted"
        if row["law"].id == "law-absent":
            assert row["semantic_rank"] is None
            assert row["passages"] == []
            assert row["snippet"] == ""
            assert row.get("source_page") is None

    client = AIClient(AIConfig(provider="openai", api_key="test", model="test"))
    chat_payload = json.loads(
        client._execute_tool("search_corpus", {"query": "Banking Companies Ordinance"}, db)
    )
    assert "MUST NOT LEAK" not in json.dumps(chat_payload)
    # Only `law-current` may have a passage-ledger entry; none of the invalid docs may.
    for invalid_id in ("law-absent", "law-superseded", "law-novid", "law-delisted", "law-manifest", "law-empty"):
        assert invalid_id not in client._sent_passages
    assert "law-current" in client._sent_passages

    # --- 3. MCP (`CorpusSession.run_tool`): no leaked passage and no polluted ledger
    session = CorpusSession()
    mcp_payload = session.run_tool(
        "search_corpus", {"query": "Banking Companies Ordinance", "max_chars": 120_000}, db
    )
    assert "MUST NOT LEAK" not in json.dumps(mcp_payload)
    bco_mcp = next(r for r in mcp_payload["law_results"] if r["citation"]["id"] == "law-absent")
    assert "passages" not in bco_mcp
    assert "matching_passage_excerpt" not in bco_mcp
    for invalid_id in ("law-absent", "law-superseded", "law-novid", "law-delisted", "law-manifest", "law-empty"):
        assert invalid_id not in session._sent_passages
    assert "law-current" in session._sent_passages


def test_law_vector_arm_refills_candidate_pool_when_orphans_fill_top_50(db, monkeypatch):
    now = datetime(2026, 8, 1)
    valid = RegDocument(
        id="law-valid", title="Deposit Protection Act", normalized_title="deposit protection act",
        doc_type="law", first_seen_at=now, last_seen_at=now,
    )
    db.add(valid)
    db.add(RegDocumentVersion(
        id="law-valid-v1", document_id="law-valid", content_hash="h-dp",
        file_type="pdf", is_current=1, content_text="Protected deposits coverage rule.",
        first_seen_at=now, last_seen_at=now,
    ))
    db.commit()

    # 60 orphan chunks rank ahead of the single valid chunk, completely filling the initial top 50.
    vec_rows = [
        (
            f"orphan-{i}",
            f"Orphan chunk {i}",
            {"kind": "law", "doc_type": "law", "document_id": "law-orphan", "version_id": "orphan-v1", "chunk_index": i},
            0.001 + i * 0.001,
        )
        for i in range(60)
    ]
    vec_rows.append(
        (
            "law-valid-v1__chunk_0",
            "Protected deposits coverage rule.",
            {"kind": "law", "doc_type": "law", "document_id": "law-valid", "version_id": "law-valid-v1", "chunk_index": 0, "page_start": 2},
            0.50,
        )
    )
    fake = _ScopedFakeCollection(vec_rows)
    _wire_vectors(monkeypatch, fake)

    ranks, evidence = search_engine._law_vector_ranks("protected deposits", db)
    assert ranks == {"law-valid": 1}
    assert len(evidence["law-valid"]) == 1
    assert evidence["law-valid"][0].source_id == "law-valid-v1"
    # Second call refilled via authoritative version_id filter.
    assert len(fake.calls) == 2


def test_scoped_law_retriever_rejects_orphan_and_superseded_chunks(db, monkeypatch):
    now = datetime(2026, 8, 1)
    absent = RegDocument(
        id="law-stub", title="Stub Ordinance", normalized_title="stub ordinance",
        doc_type="law", first_seen_at=now, last_seen_at=now,
    )
    updated = RegDocument(
        id="law-updated", title="Updated Act", normalized_title="updated act",
        doc_type="law", first_seen_at=now, last_seen_at=now,
    )
    db.add_all([absent, updated])
    db.add(RegDocumentVersion(
        id="law-updated-v1", document_id="law-updated", content_hash="h1",
        file_type="pdf", is_current=0, content_text="Old text.", first_seen_at=now, last_seen_at=now,
    ))
    db.add(RegDocumentVersion(
        id="law-updated-v2", document_id="law-updated", content_hash="h2",
        file_type="pdf", is_current=1, content_text="New text.", first_seen_at=now, last_seen_at=now,
    ))
    db.commit()

    fake = _ScopedFakeCollection([
        ("stub-0", "ORPHAN CHUNK", {"document_id": "law-stub", "version_id": "gone-v1", "chunk_index": 0}, 0.1),
        ("upd-old", "OLD SUPERSEDED CHUNK", {"document_id": "law-updated", "version_id": "law-updated-v1", "chunk_index": 0}, 0.1),
        ("upd-new", "NEW CURRENT CHUNK", {"document_id": "law-updated", "version_id": "law-updated-v2", "chunk_index": 1}, 0.2),
    ])
    _wire_vectors(monkeypatch, fake)

    assert ScopedLawRetriever(db, absent).chunk_count == 0
    retriever = ScopedLawRetriever(db, updated)
    assert retriever.chunk_count == 1
    passages = retriever.search("chunk", limit=5, token_budget=2000)
    assert [p["passage"] for p in passages] == ["NEW CURRENT CHUNK"]


def test_admin_index_overview_surfaces_stale_and_orphan_counts_read_only(client, monkeypatch):
    test_client, db_factory = client
    db = db_factory()
    try:
        db.add(
            SemanticIndexSource(
                id="src-stale",
                source_kind="circular",
                source_id="c-1",
                logical_kind="circular",
                logical_document_id="c-1",
                status="stale",
                expected_chunks=4,
                indexed_chunks=4,
            )
        )
        db.commit()
    finally:
        db.close()

    # Pretend Chroma holds 10 chunks while ledger accounts for 4 -> 6 orphan chunks.
    monkeypatch.setattr("sbpeye.api.admin._vector_store_state", lambda: (10, "ok"))

    body = test_client.get("/api/admin/index").json()
    assert body["ledger"]["stale_sources"] == 1
    assert body["drift"]["stale_sources"] == 1
    assert body["drift"]["orphan_chunks"] == 6
