"""A follow-up question knows where the earlier answers read (`chat_memory.py`).

The conversation is replayed as message text, so what the tools returned was gone by the
next question: a follow-up searched again for a document it had just read, and an annexure
handle from an earlier answer was refused outright. Each answer's stored research steps now
say which text was delivered, and a note in the system prompt says where that was.

What these pin beyond "the note exists": it lists only what was *read*, it carries no text
and touches no ledger, and it never costs a small model its question.
"""

import json
from datetime import datetime, timedelta

import pytest

from conftest import TEST_ADMIN_ID, FakeAIClient
from sbpeye.ai import AIClient, AIConfig
from sbpeye.chat_memory import MAX_EARLIER_ANSWERS, MAX_NOTE_CHARS, _page_ranges, research_note
from sbpeye.chat_steps import build_step
from sbpeye.intelligence.budget import request_size
from sbpeye.models import ChatMessage, ChatSession

CIRCULAR = "[[circular:c-1|BPRD Circular No. 06 of 2017]]"
ANNEX = "[[attachment:a-1|C6-Annex-A.pdf]]"
LAW = "[[law:l-1|Banking Companies Ordinance, 1962]]"


def _step(name, payload, **arguments):
    return build_step(name, arguments, json.dumps(payload), label="Label")


def _annex_step(*pages, query="materiality"):
    return _step("open_document", {
        "circular": "BPRD Circular No. 06 of 2017", "citation": CIRCULAR,
        "attachment_citation": ANNEX, "filename": "C6-Annex-A.pdf",
        "passages": [{"passage": "SECRET TEXT", "page": page} for page in pages],
    }, document="[[a:C6-Annex-A]]", query=query)


def _client():
    return AIClient(AIConfig(provider="openai", api_key="test", model="test"))


# ------------------------------------------------------------------- what a step read


def test_a_search_records_only_the_rows_that_carried_text():
    step = _step("search_corpus", {
        "lexical_results": [
            {"citation": CIRCULAR, "title": "Outsourcing", "full_circular_text": "Dear Sir",
             "reference": "BPRD Circular No. 06 of 2017",
             "matching_passages": [
                 {"passage": "x", "page": 8, "attachment_citation": ANNEX},
                 {"passage": "y", "page": 9, "attachment_citation": ANNEX}]},
            {"citation": "[[circular:c-2|Other]]", "title": "Found, not read",
             "matching_passage_excerpt": "a window"},
        ],
        "law_results": [{"citation": LAW, "passages": [
            {"passage": "z", "page": 41, "locator": "Section 41"}]}],
        "withdrawn_matches": [{"citation": "[[circular:c-3|Old]]", "title": "Old"}],
    }, query="outsourcing")

    assert step["read"] == [
        {"citation": CIRCULAR, "whole": True},
        {"citation": ANNEX, "circular": "BPRD Circular No. 06 of 2017", "pages": [8, 9]},
        {"citation": LAW, "pages": [41], "sections": ["Section 41"]},
    ]


def test_a_circular_reader_records_the_annexure_pages_inside_its_text():
    step = _step("open_document", {
        "citation": CIRCULAR, "title": "Outsourcing", "reference": "BPRD Circular No. 06 of 2017",
        "document_context": (
            f"Circular: {CIRCULAR}\nAttachments:\n- {ANNEX}; type=pdf\n\n"
            "Source: [[circular:c-1|BPRD - BPRD Circular No. 06 of 2017]]\n"
            "Full extracted text:\nDear Sir, see Page 99.\n\n"
            f"Source: {ANNEX}\nPassage:\nC6-Annex-A.pdf. Page 8. The Board shall\n\n"
            f"Source: {ANNEX}\nPassage:\nThe rule on Page 77 applies"
        ),
    }, document="BPRD Circular No. 06 of 2017")

    letter, annex = step["read"]
    assert letter["whole"] and "pages" not in letter
    # Only a chunk's own reference is a page; one the text happens to mention is not.
    assert annex["pages"] == [8]


def test_a_listing_is_never_a_reading():
    step = _step("list_documents", {
        "documents_matched": 1, "results": [{"citation": CIRCULAR, "passage": "excerpt"}],
    }, query="outsourcing")
    assert step["read"] == []


# ------------------------------------------------------------------------------ note


def test_the_note_says_where_and_carries_no_text():
    note = research_note([[_annex_step(9, 8)], [_annex_step(12, query="exit strategy")]])

    line = next(line for line in note.splitlines() if ANNEX in line)
    assert "(attached to BPRD Circular No. 06 of 2017)" in line
    assert "pages 8-9, 12" in line
    assert '"exit strategy"; "materiality"' in line
    assert note.count(ANNEX) == 1
    assert "SECRET" not in note


def test_one_document_under_two_labels_is_one_line():
    letter = _step("open_document", {
        "citation": CIRCULAR, "title": "Outsourcing",
        "document_context": "Source: [[circular:c-1|BPRD - BPRD Circular No. 06 of 2017]]\n"
                            "Full extracted text:\nDear Sir",
    }, document="x")
    note = research_note([[letter]])
    assert f"- {CIRCULAR} Outsourcing — letter read in full" in note
    assert "BPRD - BPRD" not in note


def test_what_was_not_found_is_said_without_dead_handles():
    note = research_note([[
        _step("open_document", {"error": "No law, Act or regulation found matching: X Act"},
              document="X Act"),
        _step("open_document", {"resolution_note": "The corpus does not hold…",
                                "resolved_title": "Another", "citation": LAW, "passages": []},
              document="Sale of Goods Act 1930"),
        _step("open_document", {"error": "Circular not found: c:GONE-1"}, document="[[c:GONE-1]]"),
        _step("open_document", {"error": "`page` must be a number"}, document="Y Act"),
        _step("search_corpus", {"lexical_results": []}, query="crypto custody"),
    ]])
    assert "X Act" in note and "Sale of Goods Act 1930" in note and "crypto custody" in note
    assert "GONE" not in note and "Y Act" not in note


def test_steps_from_before_the_field_still_count_when_they_opened_a_document():
    opened, searched = _annex_step(15), _step(
        "search_corpus", {"lexical_results": [{"citation": CIRCULAR, "title": "T"}]}, query="q")
    del opened["read"], searched["read"]
    note = research_note([[opened, searched]])
    assert ANNEX in note and "page 15" in note
    assert CIRCULAR not in note


def test_the_oldest_reading_gives_way_and_the_note_says_so():
    answers = [[_step("read_attachment", {
        "attachment_citation": f"[[attachment:a-{n}|Annex-{n}.pdf]]", "filename": f"Annex-{n}.pdf",
        "circular": "BPRD Circular", "passages": [{"passage": "x", "page": 1}],
    }, query=f"{n} " + "long question " * 12)] for n in range(8)]
    note = research_note(answers, 1_600)
    assert len(note) <= 1_600
    assert "Annex-7.pdf" in note and "Annex-0.pdf" not in note
    assert "more read earlier, not listed" in note


@pytest.mark.parametrize("answers", [[], [[]], [["not a step"]], [[{"tool": "x", "hits": None}]]])
def test_nothing_read_means_no_note(answers):
    assert research_note(answers) == ""


def test_page_ranges():
    assert _page_ranges([9, 3, 8, 8, 10]) == "3, 8-10"


# ------------------------------------------------------------------------------ turn


def _start(client, earlier, question="And the next page?"):
    history = [{"role": "user", "content": "q"}, {"role": "assistant", "content": f"See {CIRCULAR}."},
               {"role": "user", "content": question}]
    return client._start_chat_turn(history, None, None, None, earlier)


def test_a_follow_up_can_open_an_annexure_by_its_earlier_handle():
    client = _client()
    handles, _, messages, _ = _start(client, [[_annex_step(8)]])

    assert handles.lookup("[[a:C6-Annex-A]]")[:2] == ("attachment", "a-1")
    system = messages[0]["content"]
    assert "[[a:C6-Annex-A]]" in system and "attachment:a-1" not in system
    # The transcript and the question are the reader's words, untouched.
    assert messages[-1]["content"] == "And the next page?"
    # Nothing is held: the passage must be sent again when it is asked for.
    assert client._sent_passages == {} and client._sent_text_keys == {}


def test_a_first_question_has_no_note():
    _, _, messages, _ = _start(_client(), [])
    assert "EARLIER IN THIS CONVERSATION" not in messages[0]["content"]


def test_on_a_small_model_the_note_gives_way_to_the_conversation(monkeypatch):
    client = _client()
    _, tools, plain, _ = _start(client, [])
    monkeypatch.setattr(client, "resolve_context_budget",
                        lambda: (request_size(plain, tools) + 400) // 4)
    _, _, messages, budget = _start(client, [[_annex_step(8)]])
    assert messages == plain
    assert budget.remaining >= 0


def test_the_note_never_exceeds_its_ceiling():
    answers = [[_annex_step(*range(1, 200, 2), query=f"question {n} " * 12)] for n in range(8)]
    assert len(research_note(answers, 10**6)) <= MAX_NOTE_CHARS


# ---------------------------------------------------------------------------- routes


def _conversation(db_factory, answers):
    start = datetime(2026, 1, 1)
    with db_factory() as db:
        db.add(ChatSession(id="s-1", user_id=TEST_ADMIN_ID, title="t"))
        for n in range(answers):
            db.add(ChatMessage(id=f"u-{n}", session_id="s-1", role="user", content=f"q{n}",
                               created_at=start + timedelta(minutes=2 * n)))
            db.add(ChatMessage(id=f"a-{n}", session_id="s-1", role="assistant", content=f"r{n}",
                               steps_json=json.dumps([{"tool": "t", "n": n}]),
                               created_at=start + timedelta(minutes=2 * n + 1)))
        db.commit()


@pytest.fixture
def seen(monkeypatch):
    captured = {}

    def answer(self, messages, db, **kwargs):
        captured.update(kwargs, messages=messages)
        return "ok"

    monkeypatch.setattr(FakeAIClient, "chat", answer)
    monkeypatch.setattr(FakeAIClient, "stream_chat", lambda *a, **kw: iter([answer(*a, **kw)]))
    return captured


@pytest.mark.parametrize("path", ["/api/chat", "/api/chat/stream"])
def test_both_routes_hand_over_the_latest_answers_steps(client, seen, path):
    http, db_factory = client
    _conversation(db_factory, MAX_EARLIER_ANSWERS + 2)
    http.post(path, json={"message": "follow-up", "session_id": "s-1"})

    assert [steps[0]["n"] for steps in seen["earlier_steps"]] == list(
        range(2, MAX_EARLIER_ANSWERS + 2))
    # Steps travel beside the transcript, never in it: those rows go to the provider.
    assert all(set(message) == {"role", "content"} for message in seen["messages"])


def test_editing_a_question_forgets_the_answers_it_removed(client, seen):
    http, db_factory = client
    _conversation(db_factory, 3)
    http.post("/api/chat/stream", json={
        "message": "edited", "session_id": "s-1", "replace_message_id": "u-1"})
    assert [steps[0]["n"] for steps in seen["earlier_steps"]] == [0]
