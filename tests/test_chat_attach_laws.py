"""Laws attached to a chat, read the way attached circulars are."""

import json
from datetime import datetime

import pytest

import sbpeye.chat_retrieval as retrieval
from sbpeye.ai import AIClient, AIConfig
from sbpeye.api import chat
from sbpeye.chat_retrieval import ScopedChatRetriever, build_chat_context
from sbpeye.models import ChatMessage, ChatSession, RegDocument, RegDocumentVersion

from conftest import make_circular

QUORUM = "[[SBPEYE_PAGE:1]]\nPreliminary matters.\n[[SBPEYE_PAGE:2]]\nThe quorum of the committee shall be four members."
EXPORTS = "[[SBPEYE_PAGE:1]]\nExport proceeds must be realised within the prescribed period of shipment."
IMPORTS = "[[SBPEYE_PAGE:1]]\nImport payments are made against the declared documents."


class NoVectors:
    def get(self, **_):
        raise RuntimeError("no store")

    def query(self, **_):
        raise RuntimeError("no store")


@pytest.fixture(autouse=True)
def _no_vectors(monkeypatch):
    monkeypatch.setattr(retrieval, "collection", NoVectors())
    monkeypatch.setattr(retrieval.embedding_backend, "embed_queries", lambda _: [[0.1]])


def add_law(db, document_id, title, text=None, **fields):
    db.add(RegDocument(
        id=document_id, title=title, normalized_title=f"{document_id} {title}".casefold(),
        doc_type=fields.pop("doc_type", "law"), first_seen_at=datetime(2026, 8, 1),
        last_seen_at=datetime(2026, 8, 1), **fields))
    db.add(RegDocumentVersion(
        id=f"{document_id}-v1", document_id=document_id, content_hash=f"hash-{document_id}",
        file_type="pdf" if text else "manifest", content_text=text, is_current=1,
        first_seen_at=datetime(2026, 8, 1), last_seen_at=datetime(2026, 8, 1)))
    db.commit()


@pytest.fixture
def db(db_factory):
    db_session = db_factory()
    add_law(db_session, "act", "State Bank of Pakistan Act, 1956", QUORUM)
    add_law(db_session, "other", "Banking Companies Ordinance, 1962", "A quorum for banking companies.")
    add_law(db_session, "manual", "Foreign Exchange Manual", doc_type="regulation")
    add_law(db_session, "ch12", "EXPORTS", EXPORTS, parent_id="manual", part_label="Chapter 12", part_order=12)
    add_law(db_session, "ch13", "IMPORTS", IMPORTS, parent_id="manual", part_label="Chapter 13", part_order=13)
    yield db_session
    db_session.close()


# ------------------------------------------------------------------------ retrieval


def test_only_the_attached_law_is_searched(db):
    found = ScopedChatRetriever(db, [], ["act"]).search("quorum")
    assert [item["citation"] for item in found] == ["[[law:act|State Bank of Pakistan Act, 1956]]"]
    assert found[0]["page"] == 2
    assert ScopedChatRetriever(db, [], ["ch13"]).search("quorum") == []


def test_attaching_a_manual_attaches_its_chapters(db):
    retriever = ScopedChatRetriever(db, [], ["manual", "ch12"])
    assert retriever.owner_ids == ["ch12", "ch13"]  # each once, though one is attached twice
    assert retriever.search("export proceeds")[0]["citation"] == "[[law:ch12|EXPORTS]]"
    manifest = retriever.law_manifest()
    assert "its text is in its parts" in manifest
    assert "- Chapter 12: [[law:ch12|EXPORTS]]; pages=1-1" in manifest


def test_circulars_and_laws_are_ranked_together(db):
    db.add(make_circular(id="c-1", content_text="Quorum of a board meeting."))
    db.commit()
    found = ScopedChatRetriever(db, ["c-1"], ["act"]).search("quorum", token_budget=2000)
    assert {item["source_type"] for item in found} == {"circular", "law"}


def test_the_context_names_the_law_and_gives_a_short_one_whole(db):
    context, _ = build_chat_context(db, [], "anything", 4000, law_ids=["act"])
    assert "Selected laws and regulations:\n\nLaw (law): [[law:act|" in context
    assert "circular and attachment manifest" not in context
    assert "Full extracted text:\n[[SBPEYE_PAGE:1]]" in context


def test_a_short_chapter_is_not_handed_over_just_for_being_short(db):
    context, _ = build_chat_context(db, [], "export proceeds", 4000, law_ids=["manual"])
    assert "Full extracted text" not in context
    assert "Export proceeds must be realised" in context and "Import payments" not in context


def test_a_law_with_no_text_says_so(db):
    add_law(db, "scan", "A Scanned Act", None)
    context, _ = build_chat_context(db, [], "anything", 4000, law_ids=["scan"])
    assert "[[law:scan|A Scanned Act]]; text_available=no" in context


# ---------------------------------------------------------------------------- the turn


def _client(law_ids):
    client = AIClient(AIConfig(provider="openai", api_key="test", model="test"))
    client.selected_law_ids = law_ids
    return client


def test_a_turn_with_only_a_law_attached_can_search_it(db):
    client = _client(["act"])
    _, tools, messages, _ = client._start_chat_turn(
        [{"role": "user", "content": "quorum?"}], db,
        build_chat_context(db, [], "quorum?", 4000, law_ids=["act"])[0], [])
    search = next(tool for tool in tools if tool["function"]["name"] == "search_corpus")
    assert "scope" in search["function"]["parameters"]["properties"]
    assert "Pre-selected documents:" in messages[0]["content"]
    assert "[[l:State-Bank-of-Pakistan-Act-1956]]" in messages[0]["content"]

    call = {"query": "quorum", "scope": "selected"}
    first = json.loads(client._execute_tool("search_corpus", call, db, []))
    assert "four members" in first["results"][0]["passage"]
    again = json.loads(client._execute_tool("search_corpus", call, db, []))
    assert again["results"][0]["provided_earlier"] is True
    # The same ledger the law reader keeps.
    opened = json.loads(client._execute_tool("open_document", {"document": "[[l:State-Bank-of-Pakistan-Act-1956]]", "page": 2}, db, []))
    assert opened["passages"] == []


def test_an_attached_law_and_its_parts_count_as_read(db):
    client = _client(["manual"])
    assert client.verify_answer("See [[law:ch12|EXPORTS]].", db) == []
    assert client.verify_answer("See [[law:act|The Act]].", db)[0]["check"] == "grounding"


# -------------------------------------------------------------------------- the routes


class RecordingClient:
    turn_steps: list = []

    def __init__(self):
        self.config = AIConfig(provider="openai", api_key="test", model="test")
        self.seen = []

    def stream_chat(self, messages, db, circulars_context=None, selected_circular_ids=None, earlier_steps=None):
        self.seen.append((circulars_context, selected_circular_ids, self.selected_law_ids))
        yield "Answered."


_build_context = chat._build_chat_circulars_context


@pytest.fixture
def http(client, monkeypatch):
    http, db_factory = client
    with db_factory() as db:
        add_law(db, "act", "State Bank of Pakistan Act, 1956", QUORUM)
        db.add(make_circular(id="c-1", content_text="The letter."))
        add_law(db, "listed", "A circular in the laws listing", None, circular_id="c-1")
    model = RecordingClient()
    monkeypatch.setattr(chat, "get_ai_client_for_user", lambda user: model)
    # The shared fixture stubs this out, and it is what these tests are about.
    monkeypatch.setattr(chat, "_build_chat_circulars_context", _build_context)
    return http, db_factory, model


def test_attached_laws_reach_the_model_and_come_back_with_the_chat(http):
    http, db_factory, model = http
    http.post("/api/chat/stream", json={"message": "quorum?", "law_ids": ["act", "gone"]})
    context, circulars, laws = model.seen[0]
    assert "four members" in context and circulars == [] and laws == ["act"]

    with db_factory() as db:
        session_id = db.query(ChatSession).one().id
    data = http.get(f"/api/chat/sessions/{session_id}").json()
    assert [law["id"] for law in data["laws"]] == ["act"]
    assert data["messages"][0]["law_ids"] == ["act"]

    # Taken off again with the next message.
    http.post("/api/chat/stream", json={"message": "and now?", "session_id": session_id})
    assert http.get(f"/api/chat/sessions/{session_id}").json()["laws"] == []


def test_a_laws_listing_row_that_is_a_circular_attaches_the_circular(http):
    http, _, model = http
    http.post("/api/chat/stream", json={"message": "hello", "law_ids": ["listed"]})
    assert model.seen[0][1:] == (["c-1"], [])


def test_a_workspace_keeps_to_its_pins(http):
    http, db_factory, model = http
    workspace = next(row for row in http.get("/api/chat/sessions").json() if row["session_type"] == "workspace")
    http.post("/api/chat/stream", json={"message": "hi", "session_id": workspace["id"], "law_ids": ["act"]})
    assert model.seen[0][2] == []
    with db_factory() as db:
        assert db.query(ChatMessage).filter(ChatMessage.role == "user").one().law_ids is None
