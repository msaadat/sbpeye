"""Finding a conversation that is not among the newest."""

from datetime import datetime, timedelta

import pytest

from sbpeye.chat_export import plain_text
from sbpeye.models import ChatMessage, ChatSession

from conftest import TEST_ADMIN_ID


@pytest.fixture
def chats(client):
    http, db_factory = client

    def add(session_id, title, *messages, user_id=TEST_ADMIN_ID, days_ago=0):
        stamp = datetime(2026, 12, 1) - timedelta(days=days_ago)
        with db_factory() as db:
            db.add(ChatSession(id=session_id, user_id=user_id, title=title, created_at=stamp, updated_at=stamp))
            for index, content in enumerate(messages):
                db.add(ChatMessage(
                    id=f"{session_id}-{index}", session_id=session_id, content=content,
                    role="assistant" if index % 2 else "user", created_at=stamp + timedelta(seconds=index)))
            db.commit()

    def find(q):
        return http.get("/api/chat/sessions/search", params={"q": q}).json()

    return http, add, find


def test_a_chat_older_than_the_list_is_found_by_its_title(chats):
    http, add, find = chats
    for number in range(55):
        add(f"s{number}", f"Question {number}", days_ago=number)
    add("old", "Basel leverage ratio", days_ago=400)

    def listed(**params):
        rows = http.get("/api/chat/sessions", params=params).json()
        return [row["id"] for row in rows if row["session_type"] == "chat"]

    assert len(listed()) == 50 and "old" not in listed()
    assert listed(limit=100)[-1] == "old"
    assert [row["id"] for row in find("LEVERAGE basel")] == ["old"]
    assert find("leverage basel")[0]["snippet"] is None


def test_a_chat_is_found_by_what_was_said_in_it(chats):
    _, add, find = chats
    add("a", "First", "hello", "Padding before it. " * 10 + "The **export proceeds** rule is in [[law:x-1|Chapter 12]]. " + "More. " * 60)
    add("b", "Second", "export duty", "nothing on proceeds")  # never both words in one message
    assert [row["id"] for row in find("proceeds export")] == ["a"]
    snippet = find("export proceeds")[0]["snippet"]
    assert "The export proceeds rule is in Chapter 12." in snippet
    assert snippet.startswith("…") and snippet.endswith("…") and len(snippet) < 170


def test_ids_and_chart_code_are_not_what_was_said(chats):
    _, add, find = chats
    add("a", "First", "hi", 'See [[law:deadbeef|The Act]].\n```chart\n{"type": "bar", "title": "T", "checked": true, '
        '"unit": "", "data": [{"label": "A", "value": 1}]}\n```')
    assert find("deadbeef") == [] and find("law") == [] and find("bar") == []
    assert len(find("act")) == 1


def test_wildcards_are_ordinary_characters(chats):
    _, add, find = chats
    add("a", "First", "a rate of 11 percent")
    add("b", "Second", "a rate of 11% now")
    assert [row["id"] for row in find("11%")] == ["b"]
    assert find("___") == [] and find("   ") == []


def test_another_account_is_never_searched(chats):
    _, add, find = chats
    add("theirs", "Secret plan", "secret words", user_id="someone-else")
    assert find("secret") == []


def test_plain_text_keeps_words_with_underscores():
    assert plain_text("## A _quiet_ note on `policy_rate`\n\n| a | b |\n|---|---|") == "A quiet note on policy_rate a b"
