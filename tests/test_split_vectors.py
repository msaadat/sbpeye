"""Exercise real persistent Chroma with tiny fixed embeddings and no model downloads."""
from types import SimpleNamespace

import chromadb
import pytest

from sbpeye import chat_retrieval, database, search
from sbpeye.cli import split_vectors
from sbpeye.inventory.index import load_snapshot
from sbpeye.inventory.ledger import chunk_counts_by_source
from sbpeye.scraper import circulars
from sbpeye.vector_store import SPLIT_DIR, SplitIndex, open_index, stores


def seed(root, extra=None):
    rows = {
        "c": {"doc_type": "circular", "circular_id": "c"},
        "a": {"doc_type": "attachment", "circular_id": "c", "attachment_id": "a"},
        "v": {"doc_type": "law", "kind": "law", "version_id": "v", "document_id": "d"},
    }
    if extra:
        rows["bad"] = extra
    with chromadb.PersistentClient(path=str(root)) as client:
        col = client.create_collection("circulars", embedding_function=None)
        col.add(ids=[f"{key}__chunk_0" for key in rows], documents=list(rows),
                embeddings=[[float(i), 1.0] for i in range(len(rows))], metadatas=list(rows.values()))


@pytest.fixture
def root(tmp_path, monkeypatch):
    # Other system processes may be invisible on CI. Only this test owns tmp_path.
    monkeypatch.setattr(split_vectors, "require_exclusive_store", lambda path: None)
    return tmp_path / "chroma_db"


def test_migration_preserves_records_and_inventory(root):
    seed(root)
    client, old = open_index(root)
    with client:
        assert not isinstance(old, SplitIndex)
        assert old.count() == 3
    split_vectors.migrate(root, batch_size=1)
    client, index = open_index(root)
    with client:
        assert [c.configuration["hnsw"]["ef_search"] for c in stores(index)] == [200, 200]
        assert index.count() == 3
        assert chunk_counts_by_source(index, batch_size=1) == {"a": 1, "c": 1, "v": 1}
        snapshot = load_snapshot(index, "test")
        assert snapshot.chunk_ids == ["a__chunk_0", "c__chunk_0", "v__chunk_0"]
        assert snapshot.documents == ["a", "c", "v"]
        row = index.laws.get(include=["embeddings", "metadatas"])
        assert row["embeddings"].tolist() == [[2.0, 1.0]]
        assert row["metadatas"][0]["version_id"] == "v"
    with chromadb.PersistentClient(path=str(root)) as original:
        assert original.get_collection("circulars", embedding_function=None).count() == 3
    with pytest.raises(ValueError, match="overwrite"):
        split_vectors.migrate(root)


@pytest.mark.parametrize("extra", [{"doc_type": "other"}, {"kind": "law", "doc_type": "circular"}])
def test_invalid_partition_never_activates(root, extra):
    seed(root, extra)
    with pytest.raises(ValueError, match="unclassified"):
        split_vectors.migrate(root)
    assert not (root / SPLIT_DIR).exists()
    client, index = open_index(root)
    with client:
        assert index.count() == 4 and not isinstance(index, SplitIndex)


def test_search_routes_both_arms_and_preserves_id_scopes(root, monkeypatch):
    seed(root)
    split_vectors.migrate(root)
    client, index = open_index(root)
    with client:
        monkeypatch.setattr(search, "collection", index)
        monkeypatch.setattr(search, "embedding_backend", SimpleNamespace(embed_queries=lambda qs: [[0., 1.]]))
        engine = search.SearchEngine()
        monkeypatch.setattr(engine, "_valid_law_versions", lambda *args, **kwargs: {"d": "v"})
        calls = []
        for store in stores(index):
            def record(*, original=store.query, name=store.name, **kw):
                calls.append((name, kw["where"]))
                return original(**kw)
            monkeypatch.setattr(store, "query", record)
        assert engine._vector_ranks("retention")[0] == {"c": 1}
        assert engine._law_vector_ranks("retention", db=object())[0] == {"d": 1}
        assert engine._vector_ranks("retention", eligible_ids={"other"})[0] == {}
        assert engine._law_vector_ranks("retention", db=object(), doc_type="law")[0] == {"d": 1}
        assert calls == [
            ("circulars", None), ("laws", None),
            ("circulars", {"circular_id": {"$in": ["other"]}}),
            ("laws", {"version_id": {"$in": ["v"]}}),
        ]


def test_new_install_writes_and_resets_both_collections(root, monkeypatch):
    client, index = open_index(root)
    with client:
        monkeypatch.setattr(database, "chroma_client", client)
        for module in (database, circulars, search, chat_retrieval):
            monkeypatch.setattr(module, "collection", index)
        monkeypatch.setattr(circulars, "embedding_backend", SimpleNamespace(embed_documents=lambda texts: [[0., 1.]]))
        monkeypatch.setattr(circulars, "prepare_index_chunks", lambda doc: [{"embed_text": "a", "text": "a"}])
        for key, selector, meta in [
            ("c", {"circular_id": "c"}, {"doc_type": "circular", "circular_id": "c"}),
            ("v", {"law_document_id": "d"}, {"kind": "law", "document_id": "d"}),
        ]:
            circulars._replace_document_chunks(
                {"doc_id": key}, metadata_for=lambda chunk, i: meta, delete_kwargs=selector,
            )
        assert index.circulars.get()["ids"] == ["c__chunk_0"]
        assert index.laws.get()["ids"] == ["v__chunk_0"]
        circulars._delete_document_chunks(law_document_id="d")
        assert index.laws.count() == 0 and index.circulars.count() == 1
        fresh = database.reset_collection()
        assert fresh.count() == 0
        assert circulars.collection is search.collection is chat_retrieval.collection is fresh


def test_generic_chat_search_finds_both_sources_and_rejects_stale_law(root, monkeypatch, db_factory):
    from datetime import datetime
    from sbpeye.models import Circular, RegDocument, RegDocumentVersion

    seed(root)
    split_vectors.migrate(root)
    client, index = open_index(root)
    with client, db_factory() as db:
        monkeypatch.setattr(search, "collection", index)
        monkeypatch.setattr(search, "embedding_backend", SimpleNamespace(embed_queries=lambda qs: [[0., 1.]]))
        engine = search.SearchEngine()
        # No lexical hits can mask a missing vector arm.
        monkeypatch.setattr(engine, "_fts_ranks", lambda *args, **kw: {})
        monkeypatch.setattr(engine, "_law_fts_ranks", lambda *args, **kw: {})
        now = datetime(2026, 1, 1)
        version = RegDocumentVersion(id="v", document_id="d", content_hash="hash", file_type="pdf",
                                     content_text="Record keeping", is_current=1, first_seen_at=now, last_seen_at=now)
        db.add_all([
            Circular(id="c", reference="BPRD Circular No 01", title="Retention", date=now,
                     department="BPRD", url="https://example.org/c", content_text="Retention period"),
            RegDocument(id="d", title="Record keeping", normalized_title="record keeping",
                        doc_type="regulation", first_seen_at=now, last_seen_at=now),
            version,
        ])
        db.commit()
        results = engine.dual_arm_search("how long to keep records", db)
        assert [r["circular"].id for r in results["semantic_results"]] == ["c"]
        assert [r["law"].id for r in results["law_results"]] == ["d"]
        version.is_current = 0
        db.commit()
        assert not engine.dual_arm_search("how long to keep records", db)["law_results"]


def test_migration_refuses_an_open_store_before_copy(root, monkeypatch):
    seed(root)

    def busy(path):
        assert path == root
        raise ValueError("store busy")

    monkeypatch.setattr(split_vectors, "require_exclusive_store", busy)
    with pytest.raises(ValueError, match="store busy"):
        split_vectors.migrate(root)
    assert not (root / SPLIT_DIR).exists()


def test_orphan_cleanup_visits_both_stores(root, db_factory):
    from sbpeye.cli.inventory_cmd import _purge_orphans

    seed(root)
    split_vectors.migrate(root)
    client, index = open_index(root)
    with client, db_factory() as db:
        assert _purge_orphans(db, index, batch_size=1) == 3
        assert index.count() == 0
