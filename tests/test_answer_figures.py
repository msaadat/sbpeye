"""The figures set large above an answer.

They are read first and often alone, so each must be a figure the turn really read, at the
scale it was read at, and one the answer itself states. Otherwise none are shown.
"""

import json

import pytest

from sbpeye.ai import AIClient, AIConfig
from sbpeye.answer_figures import FIGURES_BLOCK, MAX_FIGURES, resolve_figures, without_figures
from sbpeye.api.chat import _draw_charts
from sbpeye.chat_export import plain_text
from sbpeye.intelligence.prompts import _FIGURE_RULES

SOURCE = "The limit is increased from existing PKR 3 billion to PKR 10 billion with effect from August 1, 2026."
PROSE = "The limit rises from PKR 3 billion to PKR 10 billion [[circular:c-1|BPRD 16]]."


def fence(*figures):
    return "```figures\n" + json.dumps([{"value": value, "label": label} for value, label in figures]) + "\n```"


def shown(answer):
    match = FIGURES_BLOCK.search(answer)
    if not match:
        return []
    saved = json.loads(match.group(1))
    assert saved["checked"] is True
    return [(row["value"], row["label"]) for row in saved["figures"]]


def resolve(*figures, given=(SOURCE,), prose=PROSE):
    return resolve_figures(f"{prose}\n\n{fence(*figures)}", list(given))


def test_figures_that_were_read_and_stated_are_kept_after_the_text():
    answer = resolve(("PKR 10 billion", "Limit from August 1, 2026"), ("PKR 3 billion", "Limit before"))
    assert answer.startswith(PROSE) and shown(answer) == [
        ("PKR 10 billion", "Limit from August 1, 2026"), ("PKR 3 billion", "Limit before")]
    # Saved and replayed next turn, the same figures pass again in the form they were saved in.
    assert resolve_figures(answer, [SOURCE]) == answer


@pytest.mark.parametrize("figure", [
    ("PKR 12 billion", "Limit"),             # never read
    ("PKR 10 million", "Limit"),             # the wrong scale
    ("PKR 9.9 billion", "Limit"),            # not as written
    ("PKR 10 billion", "From 1 July 2025"),  # a date nobody read, in the label
    ("PKR 10 billion", ""),
    ("No limit", "Limit"),
    ("PKR 10 billion " + "x" * 40, "Limit"),
])
def test_one_that_fails_takes_the_others_with_it(figure):
    assert resolve(("PKR 3 billion", "Limit before"), figure) == PROSE


def test_a_figure_the_answer_does_not_state_is_not_shown():
    assert resolve(("PKR 3 billion", "Limit before"), prose="The limit rises to PKR 10 billion.") == \
        "The limit rises to PKR 10 billion."


@pytest.mark.parametrize("source,value,found", [
    ('{"value": 11.2, "unit": "%"}', "11.2%", True),
    ('{"value": 2400, "unit": "USD million"}', "USD 2,400 million", True),
    ('{"value": 2400, "unit": "USD million"}', "USD 2,400 billion", False),
    ("Minimum paid-up capital (Rs. in million)\\n MFB 500", "Rs 500 million", True),
    ("an amount of 10\\nbillion rupees", "PKR 10 billion", True),
    ("Rs.10bn", "PKR 10 billion", True),
    ("50 basis points below the repo rate", "50 bps", True),
    ("50 basis points below the repo rate", "50%", False),
    ("fifteen (15) per cent", "15%", True),
    ("within 7 working days", "7 working days", True),
])
def test_what_counts_as_having_read_it(source, value, found):
    assert bool(shown(resolve((value, "It"), given=[source], prose=f"It is {value}."))) is found


def test_too_many_none_and_a_cut_off_fence_show_nothing():
    assert resolve(*[("PKR 10 billion", "Limit")] * (MAX_FIGURES + 1)) == PROSE
    assert resolve() == PROSE
    for broken in ('```figures\n[{"value": "PKR 10 bil', "```figures\nnot json\n```", '```figures\n{"a": 1}\n```'):
        assert resolve_figures(f"{PROSE}\n\n{broken}", [SOURCE]) == PROSE
    for other in ("Plain.", "```\nfigures\n```"):
        assert resolve_figures(other, []) == other


def test_a_turn_checks_them_against_what_it_was_given():
    client = AIClient(AIConfig(provider="openai", api_key="test", model="test"))
    answer = f"{PROSE}\n\n{fence(('PKR 10 billion', 'Limit'))}"
    client._turn_messages = [{"role": "assistant", "content": SOURCE, "tool_calls": [{"id": "1"}]}]
    assert _draw_charts(client, answer, None) == PROSE
    client._turn_messages.append({"role": "tool", "content": json.dumps({"passages": [SOURCE]})})
    assert shown(_draw_charts(client, answer, None)) == [("PKR 10 billion", "Limit")]
    # None is saved unchecked.
    assert _draw_charts(None, answer, None) == PROSE


def test_the_prompt_asks_for_them_and_vouches_for_none():
    assert not any(character.isdigit() for character in _FIGURE_RULES)
    client = AIClient(AIConfig(provider="openai", api_key="test", model="test"))
    messages = [client._chat_full_messages([{"role": "user", "content": "q"}], context, None)[0]["content"]
                for context in (None, "Some context")]
    messages.append(client._tool_result_synthesis_messages([{"role": "user", "content": "q"}], [], None)[0]["content"])
    assert all(message.count(_FIGURE_RULES) == 1 for message in messages)


def test_a_copy_has_the_sentences_and_not_the_fence():
    answer = resolve(("PKR 10 billion", "Limit"))
    assert without_figures(answer).strip() == PROSE
    assert plain_text(answer) == "The limit rises from PKR 3 billion to PKR 10 billion BPRD 16."
