"""The committed sample corpus opens in the current application and has something of each kind.

Rebuild it with `scripts/make_sample_db.py` when it falls behind the schema.
"""

import json
import shutil
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from sbpeye.database import AppBase, Base, DebugBase, _ensure_columns
from sbpeye.models import Circular, CircularConsolidation

SAMPLE = Path(__file__).parent / "fixtures" / "sbpeye_sample.db"


@pytest.fixture
def db_factory(tmp_path):
    """Replaces the shared empty database, so `client` serves a copy of the sample."""
    path = tmp_path / "sbpeye.db"
    shutil.copy(SAMPLE, path)
    engine = create_engine(f"sqlite:///{path}", connect_args={"check_same_thread": False})
    for metadata in (Base.metadata, AppBase.metadata, DebugBase.metadata):
        metadata.create_all(engine)
    _ensure_columns(engine)
    yield sessionmaker(bind=engine, autoflush=False, autocommit=False)
    engine.dispose()


def test_sample_stays_small():
    assert SAMPLE.stat().st_size < 10 * 1024 * 1024


def test_sample_covers_each_kind_of_circular(db_factory):
    with db_factory() as db:
        statuses = {status for (status,) in db.query(Circular.status).distinct()}
        assert statuses == {"active", "amended", "superseded", "cancelled"}
        known = {circular_id for (circular_id,) in db.query(Circular.id)}
        chains = db.query(CircularConsolidation).all()
        assert chains
        for chain in chains:
            assert set(json.loads(chain.member_ids)) <= known


def test_sample_claims_no_vectors_and_carries_no_job_history(db_factory):
    with db_factory() as db:
        for table in ("semantic_index_sources", "sync_status", "ai_generation_jobs"):
            assert db.execute(text(f"SELECT count(*) FROM {table}")).scalar() == 0
        for table in ("attachments", "reg_document_versions"):
            count = f"SELECT count(*) FROM {table} WHERE is_vectorized != 0"
            assert db.execute(text(count)).scalar() == 0


def test_sample_can_be_searched_and_opened(client, monkeypatch):
    # The real backend downloads its model. The store is empty here, so any vector will do.
    monkeypatch.setattr("sbpeye.search.embedding_backend.embed_queries", lambda queries: [[0.0]])
    http, _ = client
    found = http.get("/api/circulars/search", params={"q": "foreign exchange", "source": "all"})
    assert found.status_code == 200
    assert {item["result_kind"] for item in found.json()["items"]} == {"circular", "law"}

    recent = http.get("/api/circulars/browse_recent").json()
    rows = recent if isinstance(recent, list) else next(v for v in recent.values() if isinstance(v, list))
    assert http.get(f"/api/circulars/{rows[0]['id']}").status_code == 200

    laws = http.get("/api/laws").json()
    rows = laws if isinstance(laws, list) else next(v for v in laws.values() if isinstance(v, list))
    assert http.get(f"/api/laws/{rows[0]['id']}").status_code == 200
