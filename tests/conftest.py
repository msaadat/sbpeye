"""Shared fixtures for route- and CLI-level characterization tests.

These tests exercise the FastAPI app and CLI batch functions against an isolated
in-memory SQLite database, with the AI client stubbed so no network calls happen.
The goal is to pin current behavior before refactoring.

Every test also runs against an in-memory vector store — see `isolated_vector_store`.
"""

import math
import os
import tempfile
from datetime import datetime

# Set before the application is imported: `auth.secret_key()` refuses to invent one, and
# the lifespan check runs the moment a TestClient starts. Tests need a stable value so a
# cookie minted in one request is still valid in the next.
os.environ.setdefault("SBPEYE_SECRET_KEY", "test-secret-key-not-used-anywhere-real-0123")

# Every TestClient starts the lifespan, and with it the daily sync schedule. Off, or a
# suite run at nine in the morning would scrape sbp.org.pk.
os.environ["SBPEYE_CIRCULAR_SYNC_TIME"] = "off"

# Isolate storage before collection imports database.py. Per-test fixtures run too
# late to protect against PersistentClient and database initialization at import.
_test_storage = tempfile.TemporaryDirectory(prefix="sbpeye-tests-", ignore_cleanup_errors=True)
os.environ["SBPEYE_DATA_DIR"] = _test_storage.name
os.environ["SBPEYE_APP_DB"] = os.path.join(_test_storage.name, "app.db")
os.environ["SBPEYE_DEBUG_DB"] = os.path.join(_test_storage.name, "debug.db")

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from sbpeye.database import AppBase, Base, DebugBase, get_app_db, get_db, get_debug_db
from sbpeye.models import Circular, User
from sbpeye.api import chat, settings
from sbpeye.corpus import files as corpus_files
import sbpeye.ai as ai_module
import sbpeye.auth_routes as auth_routes_module
import sbpeye.llm_debug as llm_debug_module
import sbpeye.main as main_module
from sbpeye.auth import SESSION_COOKIE, hash_password, issue_session


# Modules that bind `collection` at import time from `sbpeye.database`. Each one is a
# separate name that has to be redirected; patching only `sbpeye.database.collection`
# leaves the others pointing at the real store.
_COLLECTION_BINDINGS = (
    "sbpeye.database",
    "sbpeye.search",
    "sbpeye.chat_retrieval",
    "sbpeye.scraper.circulars",
)


class FakeChromaCollection:
    """In-memory stand-in for a Chroma collection.

    Supports the surface the application actually uses — get/add/delete/count/query —
    including `where` metadata filters and a brute-force cosine `query`, so ranking
    assertions still mean something.
    """

    def __init__(self):
        self.records: dict[str, dict] = {}

    # -- writes ----------------------------------------------------------------
    def add(self, documents=None, embeddings=None, metadatas=None, ids=None):
        for index, id_ in enumerate(ids or []):
            self.records[id_] = {
                "document": (documents or [""] * len(ids))[index],
                "embedding": (embeddings or [[0.0]] * len(ids))[index],
                "metadata": (metadatas or [{}] * len(ids))[index] or {},
            }

    def delete(self, ids=None, where=None):
        for id_ in list(ids or []):
            self.records.pop(id_, None)
        if where:
            for id_, record in list(self.records.items()):
                if self._matches(record["metadata"], where):
                    self.records.pop(id_, None)

    # -- reads -----------------------------------------------------------------
    @staticmethod
    def _matches(metadata: dict, where: dict) -> bool:
        return all(metadata.get(key) == value for key, value in (where or {}).items())

    def get(self, ids=None, where=None, limit=None, offset=None, include=None):
        items = [
            (id_, record) for id_, record in self.records.items()
            if (ids is None or id_ in ids) and self._matches(record["metadata"], where)
        ]
        if offset:
            items = items[offset:]
        if limit is not None:
            items = items[:limit]
        include = include if include is not None else ["metadatas", "documents"]
        page = {"ids": [id_ for id_, _ in items]}
        if "metadatas" in include:
            page["metadatas"] = [r["metadata"] for _, r in items]
        if "documents" in include:
            page["documents"] = [r["document"] for _, r in items]
        if "embeddings" in include:
            page["embeddings"] = [r["embedding"] for _, r in items]
        return page

    def query(self, query_embeddings=None, n_results=10, where=None, **kwargs):
        vector = (query_embeddings or [[]])[0]
        scored = []
        for id_, record in self.records.items():
            if not self._matches(record["metadata"], where):
                continue
            scored.append((self._cosine(vector, record["embedding"]), id_, record))
        scored.sort(key=lambda item: -item[0])
        top = scored[:n_results]
        return {
            "ids": [[id_ for _, id_, _ in top]],
            "distances": [[1.0 - score for score, _, _ in top]],
            "metadatas": [[r["metadata"] for _, _, r in top]],
            "documents": [[r["document"] for _, _, r in top]],
        }

    @staticmethod
    def _cosine(left, right) -> float:
        if not left or not right or len(left) != len(right):
            return 0.0
        dot = sum(a * b for a, b in zip(left, right))
        norm = math.sqrt(sum(a * a for a in left)) * math.sqrt(sum(b * b for b in right))
        return dot / norm if norm else 0.0

    def count(self):
        return len(self.records)


@pytest.fixture(autouse=True)
def isolated_vector_store(monkeypatch):
    """Redirect every module's Chroma handle at a fresh in-memory collection.

    Without this the suite writes to the developer's real `chroma_db/`: `sync_laws`
    reaches `scraper.circulars.collection`, and a full run on 2026-08-14 deleted the
    chunks of 31 real law versions and left 31 fixture chunks behind in the live store.

    Autouse and blanket by design. Isolation that each test has to remember to request is
    isolation that the next test forgets, and the failure is silent — the suite passes
    while quietly corrupting production data. Tests needing their own double simply patch
    over this one.
    """
    import importlib

    fake = FakeChromaCollection()
    for module_name in _COLLECTION_BINDINGS:
        # Import rather than read `sys.modules`: a module the test imports *later* would
        # otherwise bind the real collection and slip past this guard entirely.
        module = importlib.import_module(module_name)
        if hasattr(module, "collection"):
            monkeypatch.setattr(module, "collection", fake)
    return fake


@pytest.fixture(autouse=True)
def isolated_parse_cache(monkeypatch, tmp_path):
    """Point `checklist.segment_document`'s Docling cache at a per-test directory.

    Autouse for the same reason as `isolated_vector_store`, and with a sharper failure
    mode: the cache is keyed on the input bytes, not on the code that parsed them, so a
    suite sharing the developer's real `cache/parses/` would serve segmentation results
    produced by an *older build* of `reference_units_from_docling` and pass while the
    change under test never ran.
    """
    import sbpeye.checklist as checklist_module

    monkeypatch.setattr(checklist_module, "PARSE_CACHE_DIR", tmp_path / "parses")


def use_tmp_data_root(monkeypatch, tmp_path):
    """Point every file-tree root at `tmp_path`, and return it.

    Two binding styles have to be covered or the redirect is only half applied:
    modules that imported a root at import time hold their own reference, while
    `api.serializers` imports it inside the function and so reads `sbpeye.env` at call
    time. Patching one and not the other leaves a path-containment guard comparing
    against the developer's real tree, which fails open or closed depending on layout.
    """
    import sbpeye.database as database_module
    import sbpeye.env as env_module
    import sbpeye.main as main_module

    files = tmp_path / "files"
    roots = {
        "FILES_ROOT": files,
        "LAWS_ARCHIVE_DIR": files / "laws",
        "CIRCULAR_FILES_DIR": files / "circulars",
        "FILES_CACHE_DIR": files / "cache",
        "HTML_CACHE_DIR": files / "cache" / "html",
        "PARSE_CACHE_DIR": files / "cache" / "parses",
        "MODEL_CACHE_DIR": tmp_path / "models",
    }
    for name, value in roots.items():
        monkeypatch.setattr(env_module, name, value)
    for name in ("CIRCULAR_FILES_DIR", "LAWS_ARCHIVE_DIR"):
        monkeypatch.setattr(corpus_files, name, roots[name])
    for module in (main_module, database_module, corpus_files):
        monkeypatch.setattr(module, "PROJECT_ROOT", tmp_path)
    return tmp_path


class FakeAIConfig:
    max_context_tokens = 4000


class FakeAIClient:
    """Deterministic stand-in for AIClient used by chat route tests."""

    def __init__(self):
        self.config = FakeAIConfig()
        # Part of the interface the chat routes read after a turn: they save the
        # research steps beside the answer. A stub that answers without calling a
        # tool has none, but it still has to have the attribute.
        self.turn_steps = []

    def chat(self, messages, db, **kwargs):
        return "fake assistant reply"

    def stream_chat(self, messages, db, **kwargs):
        yield "fake "
        yield "stream reply"


@pytest.fixture(autouse=True)
def quarantined_trace_recorder(monkeypatch):
    """Keep the LLM trace recorder out of the developer's real ``sbpeye.db``.

    ``llm_debug`` opens its own sessions rather than joining the request's, so an
    unpatched suite records live rows into the database the app is actually
    using — the debug page fills up with test traffic. Off by default here; a
    test that asserts on traces re-enables it and points the recorder at its own
    database (see ``tests/test_llm_debug.py``).
    """
    monkeypatch.setenv("LLM_DEBUG_ALLOWED", "false")


@pytest.fixture
def db_factory():
    """An isolated in-memory DB shared across every connection in one test."""
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    # The corpus, runtime state, and traces live in three separate databases in
    # production; tests collapse all of them onto one in-memory file so a single
    # factory can assert across corpus rows, workspace/chat rows, and trace rows.
    # Nothing in the app joins across the boundaries in SQL, so one engine serving
    # all three metadata sets exercises the same queries the split code issues.
    AppBase.metadata.create_all(engine)
    DebugBase.metadata.create_all(engine)
    return sessionmaker(bind=engine, autoflush=False, autocommit=False)


@pytest.fixture
def client(db_factory, monkeypatch):
    """A TestClient wired to the in-memory DB with the AI layer stubbed out."""
    monkeypatch.setattr(main_module, "SessionLocal", db_factory)
    # `/api/chat/stream` opens its own application session for the generator, for the
    # same reason it opens its own corpus one: the request's are closed by the time it
    # runs. Unpatched, the streamed messages would land in the real sbpeye_app.db.
    monkeypatch.setattr(chat, "AppSessionLocal", db_factory)
    monkeypatch.setattr(chat, "SessionLocal", db_factory)
    # The trace recorder opens its own sessions rather than joining the request's.
    # Left unpatched it resolves to the real sbpeye.db, so every chat-route test
    # wrote live rows into the user's debug log — five per run of this module.
    monkeypatch.setattr(llm_debug_module, "AppSessionLocal", db_factory)
    monkeypatch.setattr(llm_debug_module, "DebugSessionLocal", db_factory)
    # `get_ai_client` reads the provider settings from its own application session.
    monkeypatch.setattr(ai_module, "AppSessionLocal", db_factory)
    # `resolve_request_user` opens its own application session per request, for the same
    # reason the stream and the trace recorder do: the request's is not available to it.
    monkeypatch.setattr(auth_routes_module, "AppSessionLocal", db_factory)
    monkeypatch.setattr(settings, "get_ai_client", lambda db=None: FakeAIClient())
    # Chat resolves the *requesting user's* credentials now, so the stub has to cover
    # this too or every chat test asks a real provider for a key it does not have.
    monkeypatch.setattr(main_module, "get_ai_client_for_user", lambda user: FakeAIClient())
    monkeypatch.setattr(chat, "get_ai_client_for_user", lambda user: FakeAIClient())
    monkeypatch.setattr(chat, "_build_chat_circulars_context", lambda *a, **k: "")

    def override_get_db():
        db = db_factory()
        try:
            yield db
        finally:
            db.close()

    main_module.app.dependency_overrides[get_db] = override_get_db
    main_module.app.dependency_overrides[get_app_db] = override_get_db
    main_module.app.dependency_overrides[get_debug_db] = override_get_db
    with TestClient(main_module.app) as test_client:
        # Signed in as an admin by default. These tests characterize behaviour, not the
        # authentication boundary, and making each of them log in first would say nothing
        # about the thing under test. The boundary has its own tests, which sign in as a
        # tester or not at all - see `test_auth.py`.
        sign_in(test_client, db_factory, is_admin=True)
        yield test_client, db_factory
    main_module.app.dependency_overrides.clear()


# Deterministic, so a test can build a chat session owned by the signed-in user without
# having to thread the fixture's return value through to wherever the row is made.
TEST_ADMIN_ID = "test-admin"
TEST_TESTER_ID = "test-tester"


def sign_in(test_client, db_factory, *, user_id=None, email=None, is_admin=False):
    """Create a user and attach their session cookie to the client. Returns the user.

    Builds the row directly rather than through `auth.create_user` so the id is fixed;
    the validation that helper does is its own subject and is tested separately.
    """
    app_db = db_factory()
    try:
        user = User(
            id=user_id or (TEST_ADMIN_ID if is_admin else TEST_TESTER_ID),
            email=email or ("admin@example.com" if is_admin else "tester@example.com"),
            password_hash=hash_password("correct-horse-battery-staple"),
            is_admin=1 if is_admin else 0,
        )
        app_db.add(user)
        app_db.commit()
        token = issue_session(user)
        app_db.expunge(user)
    finally:
        app_db.close()
    test_client.cookies.set(SESSION_COOKIE, token)
    return user


def sign_out(test_client):
    test_client.cookies.delete(SESSION_COOKIE)


def make_circular(circular_id: str = "circular-1", **overrides) -> Circular:
    fields = dict(
        id=circular_id,
        reference="BPRD Circular No. 01 of 2025",
        title="Test circular",
        department="BPRD",
        date=datetime(2025, 1, 1),
        url=f"https://www.sbp.org.pk/{circular_id}.htm",
        content_text="Circular body text",
    )
    fields.update(overrides)
    return Circular(**fields)
