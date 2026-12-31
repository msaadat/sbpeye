"""What a follow-up question is told about the reading behind earlier answers.

A chat turn replays the conversation as message text only. The tool results an earlier
answer was written from are gone by the next question, so the model knew what it had said
and not where it had read it: a follow-up about the same annexure began with a fresh
search, and an annexure cited earlier could not be reopened by its handle at all, because
handles are minted per turn and `_resolve_document` refuses an attachment slug it did not
mint.

The research steps stored with each answer (`chat_steps.py`) already record what every
call returned. This module folds them into a short note for the system prompt: each
document whose text was read, with the pages and sections, and what was looked for and not
found. It is a parse of stored records, so it costs no model call.

**Pointers, never text.** The note says where to look and carries none of what was there.
A clipped excerpt would invite quoting from it, and would escape both the machine-read
label on scanned pages and the grounding check, which asks whether a cited document's text
was read *this* turn. So nothing here is written to the turn's ledgers either: a passage
the model no longer has must still be sent when it asks.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from .citation_handles import HANDLE_PATTERN, TOKEN_PATTERN

# Answers looked back over, and the note's ceiling. A document line is 100-250 characters,
# so the ceiling holds the reading of several well-researched answers.
MAX_EARLIER_ANSWERS = 8
MAX_NOTE_CHARS = 6_000
# Below this a note is its own instructions and nothing else.
MIN_NOTE_CHARS = 900

_MAX_SECTIONS = 8
_MAX_QUERIES = 3
_MAX_MISSES = 6

# Tools that open one document. A step stored before steps recorded `read` is still
# evidence that these handed over text; a search from then is not, since its hits do not
# say which rows carried any.
_OPENING_TOOLS = frozenset({
    "open_document", "get_circular_details", "get_law_details", "read_attachment",
})

_HEADER = """EARLIER IN THIS CONVERSATION
Your earlier answers in this conversation were written from the documents below. This lists
where you read, not what was there: their text is no longer in front of you.
- If the follow-up turns on one of them, open it by its handle at the page or section given,
or with a new `query`. Do not search for it again first.
- Before you quote one, or state anything about it that your earlier answer did not, open it.
- Search as usual when the question is about something these do not cover."""


def _page_ranges(pages: Sequence[int]) -> str:
    """``[3, 8, 9, 10]`` as ``"3, 8-10"``."""
    spans: list[list[int]] = []
    for page in sorted(set(pages)):
        if spans and page == spans[-1][1] + 1:
            spans[-1][1] = page
        else:
            spans.append([page, page])
    return ", ".join(str(a) if a == b else f"{a}-{b}" for a, b in spans)


def _legacy_reads(step: dict) -> list[dict]:
    """`read` for a step stored before the field existed, from its hits."""
    if step.get("tool") not in _OPENING_TOOLS or step.get("error"):
        return []
    reads = []
    for hit in step.get("hits") or []:
        if not hit.get("citation"):
            continue
        note = str(hit.get("note") or "")
        page = note.removeprefix("Page ")
        reads.append({
            "citation": hit["citation"],
            "pages": [int(page)] if note.startswith("Page ") and page.isdigit() else [],
        })
    return reads


def _key(row: dict) -> tuple[str, str] | None:
    """The document a stored row cites, whatever label its citation carries."""
    match = TOKEN_PATTERN.fullmatch(str(row.get("citation") or ""))
    return (match.group(1), match.group(2).strip()) if match else None


def _asked(step: dict) -> str:
    """What the call was looking for, without any handle: one means nothing next turn."""
    arguments = step.get("arguments") if isinstance(step.get("arguments"), dict) else {}
    text = str(arguments.get("query") or "")
    return " ".join(HANDLE_PATTERN.sub("", TOKEN_PATTERN.sub("", text)).split())


def _missed(step: dict) -> str | None:
    """A lookup that found nothing, as the words that were looked for."""
    if step.get("unmatched"):
        return str(step["unmatched"])
    if step.get("tool") == "search_corpus" and not step.get("error") and not step.get("hits"):
        return _asked(step) or None
    return None


def _line(entry: dict[str, Any]) -> str:
    parts = [entry["citation"]]
    if entry["title"]:
        parts.append(f" {entry['title']}")
    where = []
    if entry["whole"]:
        # A circular's own text is its covering letter; the annexures are listed apart.
        where.append("letter read in full" if entry["kind"] == "circular" else "read in full")
    if entry["pages"]:
        where.append(f"page{'s' if len(entry['pages']) > 1 else ''} {_page_ranges(entry['pages'])}")
    if entry["sections"]:
        where.append("at " + "; ".join(entry["sections"][:_MAX_SECTIONS]))
    if entry["queries"]:
        where.append("for " + "; ".join(f'"{query}"' for query in entry["queries"][:_MAX_QUERIES]))
    return "- " + "".join(parts) + (" — " + ", ".join(where) if where else "")


def research_note(answers: Sequence[Sequence[dict]], max_chars: int = MAX_NOTE_CHARS) -> str:
    """The note for the system prompt, or ``""`` when there is nothing worth saying.

    `answers` holds the steps of each earlier answer, oldest first. Documents are listed
    newest reading first and the oldest are left out when `max_chars` is reached, which the
    note says. Citations are real tokens; the caller rewrites them to this turn's handles.
    """
    max_chars = min(max_chars, MAX_NOTE_CHARS)
    if max_chars < MIN_NOTE_CHARS:
        return ""
    documents: dict[tuple[str, str], dict[str, Any]] = {}
    misses: list[str] = []
    for steps in list(reversed(answers))[:MAX_EARLIER_ANSWERS]:
        for step in reversed(steps):
            if not isinstance(step, dict):
                continue
            missed = _missed(step)
            if missed and missed not in misses:
                misses.append(missed)
            hits = {
                _key(hit): hit for hit in step.get("hits") or [] if isinstance(hit, dict)
            }
            for read in step["read"] if "read" in step else _legacy_reads(step):
                key = _key(read)
                if key is None:
                    continue
                # A hit's citation carries the document's display name; inside a circular's
                # text the same document is labelled "BPRD - BPRD Circular …".
                hit = hits.get(key) or {}
                entry = documents.setdefault(key, {
                    "kind": key[0],
                    "citation": hit.get("citation") or read["citation"], "title": "",
                    "whole": False, "pages": [], "sections": [], "queries": [],
                })
                # A law's or an annexure's citation already is its title.
                if key[0] == "circular" and not entry["title"]:
                    entry["title"] = hit.get("title") or ""
                elif key[0] == "attachment" and read.get("circular"):
                    entry["title"] = f"(attached to {read['circular']})"
                entry["whole"] = entry["whole"] or bool(read.get("whole"))
                entry["pages"].extend(read.get("pages") or [])
                for section in read.get("sections") or []:
                    if section not in entry["sections"]:
                        entry["sections"].append(section)
                query = _asked(step)
                if query and query not in entry["queries"]:
                    entry["queries"].append(query)
    if not documents and not misses:
        return ""

    missed_line = (
        "Looked for and not found: " + "; ".join(f'"{item}"' for item in misses[:_MAX_MISSES])
        if misses else ""
    )
    # Room kept for the line that says something was left out.
    room = max_chars - len(_HEADER) - len(missed_line) - 80
    lines: list[str] = []
    for entry in documents.values():
        line = _line(entry)
        if len(line) + 1 > room:
            break
        room -= len(line) + 1
        lines.append(line)
    if not lines and not missed_line:
        return ""
    omitted = len(documents) - len(lines)
    if omitted:
        lines.append(f"({omitted} more read earlier, not listed.)")
    if missed_line:
        lines.append(missed_line)
    note = _HEADER + "\n" + "\n".join(lines)
    return note if len(note) <= max_chars else ""
