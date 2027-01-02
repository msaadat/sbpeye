"""Shared corpus readers and evidence ledgers for chat and MCP."""

import json
import re
from collections.abc import Collection
from datetime import datetime
from itertools import zip_longest
from typing import Any

from sqlalchemy.orm import Session

from ..checklist import compact_required_checklist
from ..citation_handles import CitationHandles
from ..citation_pages import split_argument
from ..ocr import MACHINE_READ_NOTE, machine_read_pages

# An inventory answer is a list, so per-row cost decides how complete it can be. 240
# characters is enough passage to reject a false match (the measured worst case is a
# street address matching "Centre") without spending the window on prose.
_INVENTORY_PASSAGE_CHARS = 240
# Only a backstop against a pathological corpus; the context budget is the real bound.
_INVENTORY_MAX_ROWS = 1000


def _inventory_locator(evidence) -> str:
    """Human-readable pointer into the source, per plan section 8.2.

    A page number only exists where the chunker found page markers, which is the PDF
    attachment path; circular HTML bodies carry character offsets instead.
    """
    if evidence is None:
        return ""
    if evidence.locator_kind == "page" and evidence.page_start is not None:
        return f"p.{evidence.page_start}"
    if evidence.locator_kind == "offset" and evidence.source_start is not None:
        return f"@{evidence.source_start}"
    return evidence.source_ref or ""


# A search hit whose body is this short is handed over whole rather than as a 25-word
# preview. Most SBP circulars are two-page letters — the corpus median body is ~990
# chars and 4k covers 95% of them — so the preview is usually a lossy summary of
# something that would have fit anyway. It costs a follow-up get_circular_details
# round to recover, and the last tool round of a chat turn has no such round left.
SEARCH_INLINE_BODY_MAX_CHARS = 4_000
# Ceiling on the total body text inlined across one search response, so a limit=50
# call cannot turn a result list into a 100-document dump.
SEARCH_INLINE_BODY_BUDGET_CHARS = 40_000
# Ceiling on the law passages handed over across one search response. Smaller than the
# circular budget on purpose: a law hit is a pointer to open with get_law_details, not a
# reading of the instrument, and the two corpora share one context window.
LAW_SEARCH_PASSAGE_BUDGET_CHARS = 8_000

# A turn hands the model each document's text once. A later row for the same document —
# the other retrieval arm, or a subsequent search — keeps only what says *where it ranked*,
# and points at the row that carried the text.
#
# The duplication is not a rounding error. Measured over the traced turns, across 5,096,863
# characters of search output: 458,376 characters were the same circular serialized twice
# inside one response (both arms read the same `_inline_body_texts` / `_passage_sets`
# lookup, so the copies are byte-identical), and 552,709 more were the same circular
# returning in a later call of the same turn. Law passages repeat at 40.2%. Together,
# 19.8%. A duplicated row costs ~2,714 characters and carries nothing new; reduced to the
# keys below it costs ~260.
#
# These are allowlists rather than a list of things to strip, because the failure mode of
# a denylist here is silent: a field added to the payload later would start being
# duplicated again and nothing would say so.
_REPEAT_ROW_KEYS = (
    "title", "reference", "department", "date", "status", "citation",
    "lexical_rank", "semantic_rank",
)
_REPEAT_LAW_ROW_KEYS = (
    "title", "law_type", "part_label", "citation", "lexical_rank", "semantic_rank",
)
# The keys within those payloads that carry substantive document text, named in the
# pointer so the model can tell what it already has rather than only that it has
# something. `matching_passage_excerpt` is deliberately absent: it is a 25-word window on
# text the pointer already names, so a repeat row drops it like everything else but
# saying "you were given an excerpt" adds nothing to "you were given the letter".
_DOCUMENT_TEXT_KEYS = ("full_circular_text", "matching_passages", "passages")


def _passage_ledger_key(circular_id: str, passage: dict) -> str:
    """The turn-ledger identity of one search passage — `chat_retrieval.passage_key`.

    Imported lazily: `chat_retrieval` reaches `search`, which is fine, but this module
    is imported by the checklist and inventory paths that `chat_retrieval` also touches,
    and a module-level import here would close that loop.
    """
    from ..chat_retrieval import passage_key

    return passage_key(
        passage.get("attachment_id") or circular_id,
        passage.get("chunk_index"),
        passage.get("text") or "",
    )


# Annexures named on one evidence card. 695 of the 950 circulars with attachments have one,
# and 96% have four or fewer; the tail (18 on one circular) is a schedule of forms, where the
# listing past the eighth entry is not what tells the model which annexure to open.
MAX_CARD_ANNEXURES = 8
# Acts named on one card. 589 of the 691 circulars with a law link name exactly one.
MAX_CARD_REFERENCED_LAWS = 3
# `listing` means the circular *is* the listing row for that document (`RegDocument.
# circular_id`) — a statement about the laws page, not something the circular refers to.
# The rest are ordered by how much they assert: an AI-typed `amends` says more than a name
# match, and 791 of the 814 edges are name matches.
_CARD_LAW_LINK_ORDER = {"amends": 0, "implements": 1, "clarifies": 2, "references": 3}


def _machine_read(row: Any) -> dict:
    """The document's scanned pages that a model read, for whoever quotes from them."""
    pages = machine_read_pages(row)
    return {"machine_read_pages": pages, "machine_read_note": MACHINE_READ_NOTE} if pages else {}


def _card_annexures(
    circular,
    passages: list[dict],
    excerpt_attachment_id: str | None,
    provided_earlier: set[str] = frozenset(),
) -> dict:
    """The card's ANNEXURES line: each attachment, its size, and whether this row carries it.

    `attachment_text_chars` used to report one total, which said *that* a circular has text
    beyond its letter but not *which* annexure it is or whether the passages shown came from
    it. On a circular with a framework and a reporting format, a passage from the format
    would make the framework look read. Named per attachment, the model can see the one it has not
    opened and hand its citation to `read_attachment`.

    `in_this_result` is `passages`, `excerpt`, `provided_earlier` (a `read_attachment` or
    `get_circular_details` call this turn already sent some of it — keyed off the turn's
    passage ledger, whose keys are ``{attachment_id}__chunk_N``) or `no`. Without the third
    state an annexure the model had just read would be announced as unread.

    An attachment with no extracted text (141 of 1,469, mostly scans) cannot be opened by
    any tool, so it is counted rather than listed — the model needs to know the annexure
    exists to say the terms are not available, not a handle that leads nowhere.
    """
    carried = {item.get("attachment_id") for item in passages if item.get("attachment_id")}
    readable, unreadable = [], 0
    for attachment in circular.attachments:
        chars = len((attachment.content_text or "").strip())
        if not chars:
            unreadable += 1
            continue
        if attachment.id in carried:
            state = "passages"
        elif attachment.id == excerpt_attachment_id:
            state = "excerpt"
        elif attachment.id in provided_earlier:
            state = "provided_earlier"
        else:
            state = "no"
        readable.append((state == "no", attachment.filename or "", attachment, chars, state))
    # What the row carries first, so a cap never hides the annexure a passage came from.
    readable.sort(key=lambda item: (item[0], item[1]))
    section: dict = {}
    if readable:
        section["annexures"] = [
            {
                "citation": f"[[attachment:{attachment.id}|{attachment.filename}]]",
                "chars": chars,
                "in_this_result": state,
                **_machine_read(attachment),
            }
            for _, _, attachment, chars, state in readable[:MAX_CARD_ANNEXURES]
        ]
        if len(readable) > MAX_CARD_ANNEXURES:
            section["annexures_not_listed"] = len(readable) - MAX_CARD_ANNEXURES
    if unreadable:
        section["annexures_without_text"] = unreadable
    return section


def _card_referenced_laws(circular) -> dict:
    """The card's REFERENCES line: the Acts and regulations this circular names.

    Read from `reg_document_links`, so routing a circular question to the statute behind it
    is a join rather than something the model has to notice in the prose. Called
    *references* because that is what the edges are — name and URL matches, with a
    handful typed by the AI pass — and a card that said "implements" would be asserting a
    judgement nobody made (`AGENTS.md`, laws conventions). A non-`references` edge carries
    its type. Delisted documents are left off: `get_law_details` would not open them.
    """
    best: dict[str, tuple] = {}
    for link in getattr(circular, "reg_links", None) or []:
        document = link.document
        if (
            document is None
            or link.link_type == "listing"
            or document.delisted_at is not None
        ):
            continue
        rank = (
            _CARD_LAW_LINK_ORDER.get(link.link_type or "references", 3),
            -(link.confidence or 0.0),
            document.title or "",
        )
        if document.id not in best or rank < best[document.id][0]:
            best[document.id] = (rank, document, link.link_type or "references")
    if not best:
        return {}
    ordered = sorted(best.values(), key=lambda item: item[0])
    section: dict = {
        "references_laws": [
            {
                "citation": f"[[law:{document.id}|{document.title}]]",
                "title": document.title,
                **({"link": link_type} if link_type != "references" else {}),
            }
            for _, document, link_type in ordered[:MAX_CARD_REFERENCED_LAWS]
        ]
    }
    if len(ordered) > MAX_CARD_REFERENCED_LAWS:
        section["references_laws_not_listed"] = len(ordered) - MAX_CARD_REFERENCED_LAWS
    return section

def _title_words(text: str | None) -> list[str]:
    """A law title as a comparable word sequence: case, punctuation and brackets ignored.

    "(AML/CFT/CPF) Regulations" and "AML/CFT/CPF Regulations" are the same four words,
    and "&" is "and" — a model writes titles the way a person says them.
    """
    return re.findall(r"[a-z0-9]+", (text or "").casefold().replace("&", " and "))


def _word_run_at(words: list[str], run: list[str]) -> int | None:
    """Where `run` occurs in `words` as consecutive whole words, or None."""
    width = len(run)
    for start in range(len(words) - width + 1):
        if words[start:start + width] == run:
            return start
    return None


# "<parent> - <subtitle>": the listing's convention for a document that accompanies
# another rather than being it — "AML/CFT/CPF Regulations - Guidelines on Targeted
# Financial Sanctions", "FAQs - Prudential Regulations for SME Financing".
_TITLE_SEGMENT_SPLIT = re.compile(r"\s+[-–—]\s+")


def _law_title_names(document: Any) -> list[list[str]]:
    """The word sequences a request may use to name `document`.

    Its title, version suffix stripped — and, for a part, the name a reader gives it:
    the FE Manual's chapters are titled with their subject alone ("EXPORTS", with
    "Chapter 12" in `part_label`), so "Foreign Exchange Manual Chapter 12" appeared in no
    title and resolved by search to the whole Manual.
    """
    names = [_title_words(document.normalized_title or document.title)]
    if document.parent is not None:
        names.append(_title_words(
            f"{document.parent.title} {document.part_label or ''} {document.title}"
        ))
        names.append(_title_words(f"{document.parent.title} {document.title}"))
    return names


def _law_title_rank(document: Any, wanted: list[str]) -> tuple | None:
    """How well `document` answers a request for `wanted` — lower is better — or None
    when none of its names contains the requested words.

    The substring cascade this replaces took the first row whose title contained the
    request, so "AML/CFT/CPF Regulations" resolved to *AML/CFT/CPF Regulations -
    Guidelines on Targeted Financial Sanctions*: the Regulations themselves are titled
    "… (AML/CFT/CPF) Regulations", which the bracket kept the substring from matching,
    and the companion document's title begins with the phrase. A model asking for the
    Regulations read the sanctions guidelines as them, with no note — it was a title
    match. In order:

    1. the title, version suffix stripped (`normalized_title`), *is* the request;
    2. not a companion — a "<parent> - <subtitle>" title whose match lies wholly inside
       one segment is a document *about* what was asked for, not the thing itself;
    3. a top-level document over a part (the FE Manual over its chapters);
    4. the request names the title — it starts or ends it — rather than being mentioned
       inside it ("… under Section 17G of the State Bank of Pakistan Act, 1956");
    5. the shorter title, then the title, for a stable order.

    A part is ranked by the best of its names (`_law_title_names`).
    """
    segments = _TITLE_SEGMENT_SPLIT.split(document.title or "")
    companion = len(segments) > 1 and any(
        _word_run_at(_title_words(segment), wanted) is not None for segment in segments
    )
    ranks = []
    for words in _law_title_names(document):
        at = _word_run_at(words, wanted)
        if at is None:
            continue
        names_it = at == 0 or at + len(wanted) == len(words)
        ranks.append((
            words != wanted,
            companion,
            document.parent_id is not None,
            not names_it,
            len(words),
            document.title or "",
        ))
    return min(ranks) if ranks else None


def _chunk_ranges(indexes: list[int]) -> str:
    """``[45, 46, 47, 49]`` → ``"45-47, 49"`` — chunk indexes as a reader would write them."""
    runs: list[list[int]] = []
    for index in sorted(set(indexes)):
        if runs and index == runs[-1][-1] + 1:
            runs[-1].append(index)
        else:
            runs.append([index])
    return ", ".join(
        f"{run[0]}-{run[-1]}" if len(run) > 1 else str(run[0]) for run in runs
    )


def _page_span(pages: list[int]) -> dict | None:
    """The pages a document's text covers, or None for one published without pages."""
    return {"first": pages[0], "last": pages[-1], "count": len(pages)} if pages else None


def _nothing_read_note(retriever: Any, noun: str) -> str:
    """What a drill-in reader says when it returns no passage.

    "Nothing matched" is a finding about the document, and only true when there was text to
    match against. With none (scanned pages nobody has read), it would tell the reader that
    a rule does not exist because we could not look.
    """
    if not retriever.chunk_count:
        return (
            f"This {noun} is held, but no text could be read from it, so nothing was "
            "searched. Say it could not be read here; do not say or imply that it is "
            "silent on the subject."
        )
    return (
        f"Nothing in this {noun} matched. Do not infer its contents — say what you could "
        "not find."
    )


def _provided_earlier_section(withheld: list[int], returned_any: bool) -> dict:
    """What a drill-in call matched but did not re-send, for the payload (C5).

    A bare "duplicate" tells the model nothing about how to make progress, and a model
    that cannot make progress spends the rest of the loop finding that out — so the
    pointer names the chunks, says they are above rather than missing, and, when nothing
    new came back at all, says what to do instead of asking again.
    """
    if not withheld:
        return {}
    chunks = _chunk_ranges(withheld)
    if returned_any:
        return {"provided_earlier": {
            "chunks": chunks,
            "note": (
                "These matching chunks were already returned earlier in this conversation "
                "and are not repeated; read them above alongside the passages here."
            ),
        }}
    return {"provided_earlier": {
        "chunks": chunks,
        "note": (
            f"Everything this request matched (chunks {chunks}) was already returned "
            "earlier in this conversation — it is above, not missing. Asking again will "
            "not return anything new: ask for a different section or page, a query aimed "
            "at a different provision, or answer from what you have."
        ),
    }}


# Said once per response, not once per pointer. There can be a dozen withdrawn matches and
# the instruction is the same for all of them; repeating it is the pattern `_dedupe_repeat_row`
# exists to remove. Measured, the pointers themselves are ~190 characters against 2,814 for
# the full entries they replace.
_WITHDRAWN_MATCHES_NOTE = (
    "These matched the query but are no longer in force, so they are listed without their "
    "text. Do not answer from them. Open one with open_document only if the question "
    "is about what a rule used to say; otherwise use `superseded_by` to find what replaced it."
)


def _withdrawn_section(pointers: list[dict]) -> dict:
    """The `withdrawn_matches` block, or nothing at all when there is none."""
    if not pointers:
        return {}
    return {
        "withdrawn_matches": pointers,
        "withdrawn_matches_note": _WITHDRAWN_MATCHES_NOTE,
    }
# Ceiling on the matched-chunk text handed over whole across one search response.
# Chunks average ~1.5k chars, so this covers the head of both arms — which is where
# a wrong passage does its damage, because that is what the model reads first.
SEARCH_PASSAGE_BUDGET_CHARS = 24_000
# One result's share of that. `SearchEngine.ATTACHMENT_EVIDENCE_K` plus neighbour
# expansion lets one annexure arrive with a dozen chunks; without a per-result ceiling
# the first result in an arm could spend the whole response on itself. Seven or eight
# index chunks — a hit, its neighbours, and a second run — is what a reader needs from
# one document in a *search* result; more than that is what `read_attachment` is for.
SEARCH_PASSAGES_PER_RESULT_CHARS = 7_000
# Everything one search response may hand back, across both corpora. Named because the
# turn budget below is expressed as a share of it: these three numbers are what a search
# was tuned to be worth reading when the window has room for all of it.
_SEARCH_RESPONSE_BUDGET_CHARS = (
    SEARCH_INLINE_BODY_BUDGET_CHARS
    + SEARCH_PASSAGE_BUDGET_CHARS
    + LAW_SEARCH_PASSAGE_BUDGET_CHARS
)

class CorpusTools:
    """The chat's retrieval tools, without a model behind them.

    Everything a tool call needs — search, the three readers, document resolution, the
    inventory sweep — and the per-turn ledgers they write. No provider, no network
    client: `AIClient` inherits these for the chat loop, and `corpus_tools.CorpusSession`
    builds one directly for the MCP server (`docs/MCP_SERVER_PLAN.md` §6), where the
    caller, not a model window, sets the budget.

    Budgets come from two hooks a subclass sets: `config.max_context_tokens` (the readers
    clip against a quarter of it, in tokens) and `_search_allowance_chars()` (one search
    response's characters).
    """

    # The laws attached to the chat, beside the circulars its calls pass in. Set by the chat
    # routes; the MCP server has no selection.
    selected_law_ids: Collection[str] = ()

    def __init__(self) -> None:
        self._sent_text_keys: dict[str, list[str]] = {}
        self._sent_passages: dict[str, set[str]] = {}
        self._turn_handles: CitationHandles | None = None

    def _search_allowance_chars(self) -> int:
        """Characters one `search_corpus` response may spend. Subclasses decide."""
        raise NotImplementedError


    def _search_payload_budgets(self) -> tuple[int, int, int]:
        """One search response's character ceilings: (inline bodies, passages, laws).

        `search_corpus` is the largest single contributor to an oversized chat request:
        a measured ~75,000 characters (~19k tokens) per call, from constants that did
        not know what model they were talking to. That is 2.3x the entire window of an
        8k local model and more than half of a 32k one — five times over in a turn that
        searches five times.

        Below a share the three ceilings scale together, so the arms keep their tuned
        40:24:8 proportions instead of one of them absorbing the whole reduction. At or
        above a share they are handed back untouched: the reasoning behind each number
        does not stop applying because the window got bigger.
        """
        ceilings = (
            SEARCH_INLINE_BODY_BUDGET_CHARS,
            SEARCH_PASSAGE_BUDGET_CHARS,
            LAW_SEARCH_PASSAGE_BUDGET_CHARS,
        )
        allowance = self._search_allowance_chars()
        if allowance >= _SEARCH_RESPONSE_BUDGET_CHARS:
            return ceilings
        scaled = [
            max(1, ceiling * allowance // _SEARCH_RESPONSE_BUDGET_CHARS)
            for ceiling in ceilings
        ]
        return scaled[0], scaled[1], scaled[2]


    @staticmethod
    def _inline_body_texts(
        *result_groups: list[dict],
        budget: int = SEARCH_INLINE_BODY_BUDGET_CHARS,
        sent: dict[str, list[str]] | None = None,
    ) -> dict[str, str]:
        """Pick which hits are short enough to hand over whole, within one budget.

        `matching_passage` is a 25-word window chosen by term density, which on a
        circular reliably prefers the addressee block ("All Authorized Dealers in
        Foreign Exchange… Attention of Authorized Dealers is invited towards…") to the
        one sentence that states the rule — the salutation of an FX circular is denser
        in an FX query's words than the operative clause is. For a two-page letter the
        fix is not a better window but no window: send the letter.

        The groups are consumed round-robin so the arms share the budget evenly; the
        semantic arm is the one that surfaces a circular whose title looks unrelated,
        and it must not starve because the lexical arm was serialized first. A circular
        in both arms is charged once and inlined in both.
        """
        texts: dict[str, str] = {}
        remaining = budget
        for row in zip_longest(*result_groups):
            for result in row:
                if result is None:
                    continue
                circular = result["circular"]
                if circular.id in texts:
                    continue
                body = (circular.content_text or "").strip()
                if not body or len(body) > SEARCH_INLINE_BODY_MAX_CHARS:
                    continue
                # Sent earlier in this turn: recorded so the serializer can mark it as
                # provided-earlier, but not charged, because the bytes are not going out
                # again. Charging would spend the ceiling on a letter that gets stripped
                # and starve the letters after it, which is the one way this change could
                # make an answer worse.
                #
                # Held means the *letter* went out, not merely that the circular did: a
                # circular first seen as an excerpt, or as annexure passages, is owed its
                # letter when a later search can grant it (C1's fidelity ladder).
                if sent is not None and "full_circular_text" in (sent.get(circular.id) or ()):
                    texts[circular.id] = body
                    continue
                if len(body) > remaining:
                    return texts
                texts[circular.id] = body
                remaining -= len(body)
        return texts

    @staticmethod
    def _passage_sets(
        *result_groups: list[dict],
        body_texts: dict[str, str],
        budget: int = SEARCH_PASSAGE_BUDGET_CHARS,
        sent: dict[str, list[str]] | None = None,
        sent_passages: dict[str, set[str]] | None = None,
        per_result: int = SEARCH_PASSAGES_PER_RESULT_CHARS,
    ) -> dict[str, list[dict]]:
        """Pick which hits hand over their matched chunks whole, within one budget.

        A 25-word window is a fair preview of prose and a liar on a table. PDF
        extraction interleaves a table's columns, so the window that is densest in the
        query's words lands mid-row: on the Asaan limits table it renders
        "Max Credit Balance16: PKR 1,000,000 … 2 Asaan Account" and stops before the
        figure belonging to the Asaan row, pairing one row's label with another row's
        number. No window size fixes that — the whole chunk does.

        Budgeted round-robin across the arms, on the same fairness argument as
        `_inline_body_texts`: the semantic arm is the one that surfaces a circular whose
        title looks unrelated, and it must not starve because the lexical arm was
        serialized first.

        A circular in both arms is served in both — the lists are meant to be readable
        independently — so it is charged for both. Charging once would let the budget
        understate what actually goes on the wire by about half.

        `sent_passages` is the turn's passage ledger, ``{circular_id: {passage key}}``
        (`chat_retrieval.passage_key`). A passage already in the model's context is
        skipped here — not charged, not sent — so the budget goes to what is new, and a
        repeat circular whose *new* passages survive is served once (`copies` = 1)
        rather than stripped. `per_result` caps one circular's share: with attachment
        evidence no longer cut at three chunks, one annexure could otherwise take the
        whole response's passage budget from the results after it.
        """
        appearances: dict[str, int] = {}
        for group in result_groups:
            for result in group:
                circular_id = result["circular"].id
                appearances[circular_id] = appearances.get(circular_id, 0) + 1

        chosen: dict[str, list[dict]] = {}
        remaining = budget
        for row in zip_longest(*result_groups):
            for result in row:
                if result is None:
                    continue
                circular = result["circular"]
                if circular.id in chosen:
                    continue
                # How many copies of this text the response will actually carry, which is
                # what the budget is for. Without the turn ledger a circular in both arms
                # is serialized in both, so it costs twice. With the ledger only the first
                # occurrence keeps its passages, so it costs once — and if this turn has
                # already sent them, the entry is stripped downstream and costs nothing.
                copies = appearances.get(circular.id, 1)
                if sent is not None:
                    already = circular.id in sent and sent_passages is None
                    copies = 0 if already else 1
                seen = (sent_passages or {}).get(circular.id) or set()
                kept: list[dict] = []
                spent = 0
                for passage in result.get("passages") or []:
                    text = (passage.get("text") or "").strip()
                    # A body chunk repeats text `full_circular_text` already sent whole.
                    if not text or (
                        passage.get("match_source") != "attachment"
                        and circular.id in body_texts
                    ):
                        continue
                    if sent_passages is not None and (
                        _passage_ledger_key(circular.id, passage) in seen
                    ):
                        continue
                    # The first passage is worth exceeding the per-result share for —
                    # a single table chunk can be long — the ones after it are not.
                    if kept and spent + len(text) > per_result:
                        break
                    if spent + len(text) * copies > remaining:
                        break
                    kept.append({**passage, "text": text})
                    spent += len(text) * copies
                if kept:
                    chosen[circular.id] = kept
                    remaining -= spent
        return chosen

    @staticmethod
    def _dedupe_repeat_row(
        payload: dict,
        document_id: str,
        row_keys: tuple[str, ...],
        sent: dict[str, list[str]] | None,
        fresh_keys: tuple[str, ...] = (),
    ) -> dict:
        """Reduce `payload` to a pointer when this turn already serialized the document.

        Returns the payload to send — the original on a document's first appearance, a
        reduced dict on every later one. A `sent` of ``None`` disables the ledger, which
        is what every caller outside a chat turn gets: "already sent" only means something
        within one conversation, and a serializer reached from anywhere else must not
        withhold on the strength of a turn that is not happening.

        What survives is identity and placement — enough to read the row as *this document
        also ranked here*, which is the whole of what a second row was ever telling the
        model. `duplicate_of_earlier_entry` marks it, and `text_provided_earlier` names
        which text keys the earlier row carried, so the model can tell what it already has
        rather than only that it has something. Without that pointer a stripped row reads
        as a document whose text is unavailable, and the model spends a
        `get_circular_details` round recovering what is already in its context — which
        would cost more than the duplicate did.

        Scope is the turn: `docs/CHAT_CONTEXT_PLAN.md` C1a. A later row *can* upgrade an
        earlier one, through `fresh_keys`: text of the document no earlier row carried —
        new passages (C12), or the letter itself when the first row had only an excerpt
        or annexure passages (C1) — travels on the pointer and is marked as new, and the
        ledger records it.
        """
        if sent is None:
            return payload
        previous = sent.get(document_id)
        if previous is None:
            sent[document_id] = [key for key in _DOCUMENT_TEXT_KEYS if key in payload]
            return payload
        reduced = {key: payload[key] for key in row_keys if key in payload}
        reduced["duplicate_of_earlier_entry"] = True
        if previous:
            reduced["text_provided_earlier"] = previous
        # Passages the row carries that no earlier row did — the passage ledger has
        # already filtered them (`_search_result_payload`), so anything left under the
        # key is new to the model and travels. Without this a second search that ranks
        # the same annexure by a sharper query hands back a pointer to the *first*
        # search's chunks, and no query the model can write ever reaches the rest of the
        # document: measured on the Basel III liquidity question, six successive
        # searches with the answer at rank 8 of the store, all answered "provided
        # earlier". `_DOCUMENT_TEXT_KEYS`' record is raised so the pointer stays honest.
        for key in fresh_keys:
            if key in payload:
                reduced[key] = payload[key]
                reduced[
                    "letter_not_provided_earlier" if key == "full_circular_text"
                    else "passages_not_provided_earlier"
                ] = True
                if key not in sent[document_id]:
                    sent[document_id] = [*sent[document_id], key]
        return reduced

    @staticmethod
    def _search_result_payload(
        result: dict,
        body_texts: dict[str, str] | None = None,
        passage_sets: dict[str, list[dict]] | None = None,
        sent: dict[str, list[str]] | None = None,
        sent_passages: dict[str, set[str]] | None = None,
    ) -> dict:
        """Serialize one search result as its evidence card (`docs/CHAT_REDESIGN.md` §5, R1).

        A card is identity, then lineage, then what else exists, then the evidence:

        - `citation`, `title`, `reference`, `department`, `date`, `status`;
        - `amended_by` / `replaced_by` from C11 — what changed this circular;
        - `references_laws` — the Acts it names, as handles `get_law_details` opens;
        - `annexures` — each attachment, its size, and whether this row carries any of
          it. A letter is not a document, and this is what makes a cover letter
          recognisable as one: the model sees *which* annexure it has not read;
        - `lexical_rank` / `semantic_rank`, where each retriever placed it;
        - `full_circular_text` (the covering letter, when `_inline_body_texts` granted it)
          and `matching_passages` (whole chunks), or failing both an excerpt.

        What the old payload carried and the card does not: `summary` (null for 3,649 of
        3,655 circulars), `url` and `tags` (never used in an answer, ~120 ch a row), and
        `match_source` / a top-level `attachment_citation`, which every passage restates.

        `sent` is the turn's text ledger. Both retrieval arms serialize from the same
        `body_texts`/`passage_sets` lookups, so a circular in both arms produces two
        byte-identical copies; across calls the same circular comes back again. The
        ledger writes the card once and every later row is a pointer — see
        `_dedupe_repeat_row`.
        """
        circular = result["circular"]
        matching_passage = re.sub(r"</?mark>", "", result.get("snippet") or "")
        payload = {
            "citation": f"[[circular:{circular.id}|{circular.display_name}]]",
            "title": circular.title,
            "reference": circular.reference,
            "department": circular.department,
            "date": circular.date.strftime("%Y-%m-%d") if circular.date else None,
            "status": circular.status or "active",
        }
        # Carried straight through from `_relationship_annotation`: what changed this
        # circular, and the instruction to read it. Measured, 64.8% of amended circulars
        # reached the model with no amender anywhere in the result set — this is the
        # field that closes it. See `docs/CHAT_CONTEXT_PLAN.md` C11.
        for key in ("amended_by", "replaced_by", "older_changes_not_shown", "note"):
            if key in result:
                payload[key] = result[key]
        payload.update(_card_referenced_laws(circular))

        passages = (passage_sets or {}).get(circular.id) or []
        # The passage ledger is consulted at the wire, not in `_passage_sets`: both arms
        # read the same `passage_sets` entry, and it is the first row serialized that
        # carries the passages, so recording them there is what makes the second row a
        # pointer to them rather than a second copy.
        seen = sent_passages.setdefault(circular.id, set()) if sent_passages is not None else None
        if seen is not None:
            passages = [
                item for item in passages
                if _passage_ledger_key(circular.id, item) not in seen
            ]
        # An attachment hit that lost its chunks to the budget still shows its window.
        excerpt_attachment = (
            result.get("attachment_id") if matching_passage and not passages else None
        )
        payload.update(_card_annexures(
            circular, passages, excerpt_attachment,
            provided_earlier={key.split("__", 1)[0] for key in seen or ()},
        ))
        for key in ("lexical_rank", "semantic_rank"):
            if key in result:
                payload[key] = result[key]
        if passages:
            scanned = {a.id: set(machine_read_pages(a)) for a in circular.attachments}
            payload["matching_passages"] = [
                {
                    "passage": item["text"],
                    "source": item.get("match_source"),
                    "page": item.get("source_page"),
                    "chunk_index": item.get("chunk_index"),
                    "attachment_citation": (
                        f"[[attachment:{item['attachment_id']}|"
                        f"{item['attachment_filename']}]]"
                        if item.get("attachment_id") and item.get("attachment_filename")
                        else None
                    ),
                    **({"context_for_neighbour": True} if item.get("is_neighbour") else {}),
                    **({"machine_read": True}
                       if item.get("source_page") in scanned.get(item.get("attachment_id"), ()) else {}),
                }
                for item in passages
            ]
            if seen is not None:
                seen.update(_passage_ledger_key(circular.id, item) for item in passages)
        elif matching_passage:
            # Budget spent, or a lexical-only hit with no located chunk. A window is
            # all there is here, so it is labelled as the excerpt it is.
            payload["matching_passage_excerpt"] = matching_passage

        body = (body_texts or {}).get(circular.id)
        if body:
            payload["full_circular_text"] = body
        fresh: list[str] = []
        if sent_passages is not None and passages:
            fresh.append("matching_passages")
        # C1's ladder: a repeat row that can carry the letter, when no earlier row did, is
        # an upgrade and carries it. `_inline_body_texts` charged it for exactly this case.
        if body and sent is not None and "full_circular_text" not in (sent.get(circular.id) or ()):
            fresh.append("full_circular_text")
        return CorpusTools._dedupe_repeat_row(
            payload, circular.id, _REPEAT_ROW_KEYS, sent, fresh_keys=tuple(fresh),
        )

    @staticmethod
    def _law_search_payloads(
        results: list[dict],
        *,
        budget: int = LAW_SEARCH_PASSAGE_BUDGET_CHARS,
        sent: dict[str, list[str]] | None = None,
        sent_passages: dict[str, set[str]] | None = None,
    ) -> list[dict]:
        """Serialize the law arm of a search response, under one shared budget.

        `sent_passages` is the turn's passage ledger, shared with `get_law_details`: a
        chunk either tool sent is held for both (C5), keyed as the index keys it —
        ``{version_id}__chunk_N``, since a new edition is different text. Held chunks
        are dropped before the budget sees them, and a repeat row that still carries a
        chunk no earlier call did hands it over, as a circular row does since C12.

        The law form of the evidence card (`docs/CHAT_REDESIGN.md` §5, R1), and
        deliberately thinner than `_search_result_payload`. A circular's body is inlined
        whole because a two-page letter usually *is* the answer; a law's never is, so
        what a law result owes the reader is enough passage to tell whether this is the
        instrument worth opening, and a citation to open it with. Anything more spends
        the window on a document the model has not yet decided it needs.
        """
        from ..chat_retrieval import passage_key  # lazy: see `_passage_ledger_key`
        from ..search import NON_TEXT_LAW_FILE_TYPES

        payloads: list[dict] = []
        remaining = budget
        for result in results:
            document = result["law"]
            version = result.get("version")
            readable = bool(
                document.delisted_at is None
                and version is not None
                and version.file_type not in NON_TEXT_LAW_FILE_TYPES
                and (version.content_text or "").strip()
            )
            # The same card as a circular's, minus what a law does not have. `source_url`
            # went for the reason `url` did: the model cites with the handle.
            payload = {
                "citation": f"[[law:{document.id}|{document.title}]]",
                "title": document.title,
                "law_type": document.doc_type,
                "part_label": document.part_label or None,
            }
            if readable:
                # What is NOT in this payload, stated as a number, on the same argument
                # `annexures` makes for a circular's attachments: a result that
                # looks complete and is 2% of the instrument is how an Act gets answered
                # from a snippet.
                payload["full_text_chars"] = len(version.content_text)
                payload.update(_machine_read(version))
            passages = [
                item
                for item in (result.get("passages") or [])
                if readable
                and item.get("text")
                and (not item.get("version_id") or item.get("version_id") == version.id)
            ]
            held: set[str] | None = None
            if sent_passages is not None and readable:
                held = sent_passages.setdefault(document.id, set())
                passages = [
                    item for item in passages
                    if passage_key(version.id, item.get("chunk_index"), item["text"]) not in held
                ]
            # Without a passage ledger, a repeat row's passages are serialized as usual
            # and stripped by `_dedupe_repeat_row` below. Not charged, for the reason
            # `_inline_body_texts` gives: budget spent on bytes that never leave starves
            # the laws after it. With the ledger, what is left is new and does leave.
            charged = held is not None or sent is None or document.id not in sent
            kept: list[dict] = []
            for item in passages:
                text = item["text"].strip()
                if charged and len(text) > remaining:
                    break
                kept.append({
                    "passage": text,
                    "locator": item.get("source_ref"),
                    "page": item.get("source_page"),
                    "chunk_index": item.get("chunk_index"),
                })
                if charged:
                    remaining -= len(text)
            if held is not None and kept:
                held.update(
                    passage_key(version.id, item["chunk_index"], item["passage"])
                    for item in kept
                )
            if kept:
                payload["passages"] = kept
            elif readable and result.get("snippet"):
                payload["matching_passage_excerpt"] = re.sub(
                    r"</?mark>", "", result["snippet"]
                )
            for key in ("lexical_rank", "semantic_rank"):
                if key in result:
                    payload[key] = result[key]
            payloads.append(
                CorpusTools._dedupe_repeat_row(
                    payload, document.id, _REPEAT_LAW_ROW_KEYS, sent,
                    fresh_keys=("passages",) if held is not None and kept else (),
                )
            )
        return payloads

    def _execute_tool(
        self,
        name: str,
        arguments: dict,
        db: Session,
        selected_circular_ids: list[str] | None = None,
        user_query: str = "",
    ) -> str:
        """Execute a tool by name and return the result as a JSON string.
        IDs are exposed only inside opaque citation tokens that the UI can resolve.

        Serves the four R5a tools and the nine names they replaced: a conversation
        replayed from before R5a can still prompt a call to an old one."""
        try:
            if (
                name == "search_corpus"
                and str(arguments.get("scope", "") or "").strip().lower() == "selected"
            ):
                name = "search_selected_documents"
            if name == "search_selected_documents":
                from ..chat_retrieval import ScopedChatRetriever

                if not selected_circular_ids and not self.selected_law_ids:
                    return json.dumps({"error": "No documents are selected for this chat"})
                query = str(arguments.get("query", "")).strip()
                if not query:
                    return json.dumps({"error": "No search query provided"})
                limit = max(1, min(int(arguments.get("limit", 5)), 10))
                retriever = ScopedChatRetriever(db, selected_circular_ids or [], self.selected_law_ids)
                # One ledger set across the selection: chunk ids carry their document,
                # so a set per circular buys nothing here.
                sent = set().union(
                    *(self._sent_passages.get(cid, set()) for cid in retriever.owner_ids)
                )
                results = retriever.search(
                    query,
                    limit=limit,
                    token_budget=max(1, self.config.max_context_tokens // 4),
                    sent_chunk_ids=sent,
                )
                by_chunk = {chunk.chunk_id: chunk for chunk in retriever._chunks}
                for chunk_id in retriever.last_sent_chunk_ids:
                    chunk = by_chunk.get(chunk_id)
                    if chunk is not None:
                        self._sent_passages.setdefault(chunk.circular_id, set()).add(chunk_id)
                return json.dumps({"results": results, "count": len(results)})

            if name == "search_corpus":
                from ..chat_retrieval import (
                    FRESHNESS_QUERY_PATTERN,
                    WITHDRAWN_QUERY_PATTERN,
                )
                from ..search import (
                    WITHDRAWN_STATUSES,
                    _relationship_annotation,
                    _withdrawn_pointer,
                    search_engine,
                )
                query = arguments.get("query", "")
                department = arguments.get("department", "")
                tag = arguments.get("tag", "")
                limit = int(arguments.get("limit", 10))
                # Year bounds, which the engine always supported and the tool never took.
                # The 2026-09-27 R5a round passed `start_year` twice (P13, P19) — learned
                # from `list_documents`, which offers it beside the same department and tag
                # filters — and it was dropped without a word.
                years: dict[str, int] = {}
                for key in ("start_year", "end_year"):
                    if arguments.get(key) in (None, ""):
                        continue
                    try:
                        years[key] = int(arguments[key])
                    except (TypeError, ValueError):
                        return json.dumps({"error": f"`{key}` must be a year, got {arguments[key]!r}"})
                # Superseded and cancelled circulars are 13.2% of every result set and
                # are not the rule any more, so they leave the ranked lists unless the
                # question is *about* withdrawal. A circular named outright still
                # arrives via `reference_matches` — see `dual_arm_search`.
                include_withdrawn = bool(WITHDRAWN_QUERY_PATTERN.search(str(query)))

                # "Latest / most recent" questions want date order over relevance, and
                # the fused engine already sorts by date for them. Only ordinary
                # relevance queries go down the dual-arm path.
                if FRESHNESS_QUERY_PATTERN.search(str(query)):
                    results, _ = search_engine.search(
                        query, db, limit=limit,
                        department=department if department else None,
                        tag=tag if tag else None,
                        sort_by="date", **years,
                    )
                    relaxed_department = False
                    if not results and department:
                        results, _ = search_engine.search(
                            query, db, limit=limit,
                            tag=tag if tag else None, sort_by="date", **years,
                        )
                        relaxed_department = bool(results)
                    # The date-sorted branch answers "what is the latest…", which is the
                    # last place a withdrawn circular belongs. `search()` is shared with
                    # the browse UI — where a human *should* be able to find a cancelled
                    # circular — so the rule is applied here rather than in the engine.
                    # Demoted, not dropped, exactly as in the ranked arms.
                    withdrawn_matches = []
                    if not include_withdrawn:
                        kept = []
                        for item in results:
                            if (item["circular"].status or "active") in WITHDRAWN_STATUSES:
                                withdrawn_matches.append(
                                    _withdrawn_pointer(item["circular"])
                                )
                            else:
                                kept.append(item)
                        results = kept
                    for item in results:
                        annotation = _relationship_annotation(item["circular"])
                        if annotation:
                            item.update(annotation)
                    inline_budget, passage_budget, _ = self._search_payload_budgets()
                    sent = self._sent_text_keys
                    sent_passages = self._sent_passages
                    body_texts = self._inline_body_texts(
                        results, budget=inline_budget, sent=sent
                    )
                    passage_sets = self._passage_sets(
                        results, body_texts=body_texts, budget=passage_budget, sent=sent,
                        sent_passages=sent_passages,
                    )
                    return json.dumps({
                        "ranking": "date",
                        **_withdrawn_section(withdrawn_matches),
                        "results": [
                            self._search_result_payload(
                                r, body_texts, passage_sets, sent, sent_passages
                            )
                            for r in results
                        ],
                        "count": len(results),
                        "department_filter_relaxed": relaxed_department,
                    })

                # `department`, `tag` and the years are circular-only concepts, so a
                # filtered call drops the law arm rather than returning laws that never
                # faced the filter beside circulars that did.
                filtered = bool(department or tag or years)
                arms = search_engine.dual_arm_search(
                    query, db, limit=limit,
                    department=department if department else None,
                    tag=tag if tag else None,
                    include_laws=not filtered,
                    include_withdrawn=include_withdrawn,
                    **years,
                )
                relaxed_department = False
                if department and not any(arms.values()):
                    arms = search_engine.dual_arm_search(
                        query, db, limit=limit, tag=tag if tag else None,
                        include_laws=not (tag or years),
                        include_withdrawn=include_withdrawn,
                        **years,
                    )
                    relaxed_department = bool(any(arms.values()))

                law_results = arms.pop("law_results", [])
                withdrawn_matches = arms.pop("withdrawn_matches", [])
                inline_budget, passage_budget, law_budget = self._search_payload_budgets()
                sent = self._sent_text_keys
                sent_passages = self._sent_passages
                body_texts = self._inline_body_texts(
                    *arms.values(), budget=inline_budget, sent=sent
                )
                passage_sets = self._passage_sets(
                    *arms.values(), body_texts=body_texts, budget=passage_budget, sent=sent,
                    sent_passages=sent_passages,
                )
                # `arms` is ordered reference_matches, lexical_results, semantic_results, so
                # the strongest hit is the one that carries the text and the weaker arms
                # point back at it. Which arm wins does not affect what the model reads —
                # every arm serializes the same lookup, so the copies were identical.
                payload = {
                    key: [
                        self._search_result_payload(
                            r, body_texts, passage_sets, sent, sent_passages
                        )
                        for r in results
                    ]
                    for key, results in arms.items()
                }
                law_payload = self._law_search_payloads(
                    law_results, budget=law_budget, sent=sent, sent_passages=sent_passages,
                )
                unique = {
                    item["citation"]
                    for results in payload.values() for item in results
                }
                result = {
                    "ranking": "dual_arm",
                    **payload,
                    **_withdrawn_section(withdrawn_matches),
                    "law_results": law_payload,
                    "count": len(unique) + len(law_payload),
                    "department_filter_relaxed": relaxed_department,
                }
                laws_excluded = bool((department and not relaxed_department) or tag or years)
                if laws_excluded:
                    result["laws_excluded_by_filter"] = (
                        "The laws and regulations corpus was not searched: department, "
                        "tag and year filters apply to circulars only. Repeat the search "
                        "without them to include Acts and regulations."
                    )
                return json.dumps(result)

            elif name == "open_document":
                return self._open_document_tool(arguments, db, user_query)

            elif name == "list_documents":
                return self._list_documents_tool(arguments, db)

            elif name == "get_latest_circulars":
                return self._list_documents_tool({
                    "department": arguments.get("department", ""),
                    "limit": arguments.get("limit", 5),
                }, db)

            elif name == "get_circular_details":
                return self._circular_details_tool(arguments, db, user_query)

            elif name == "read_attachment":
                return self._read_attachment_tool(arguments, db)

            elif name == "get_law_details":
                return self._law_details_tool(arguments, db)

            elif name == "get_circulars_by_tag":
                return self._list_documents_tool({
                    "tag": arguments.get("tag", ""),
                    "limit": arguments.get("limit", 10),
                }, db)

            elif name == "query_regulatory_values":
                from ..laws_links import law_label
                from .values import regulatory_values

                rows, _ = regulatory_values(
                    db,
                    **{key: str(arguments.get(key, "")).strip()
                       for key in ("metric", "subject", "entity_type", "unit", "comparator")},
                    **{key: float(arguments[key]) for key in ("min_value", "max_value")
                       if arguments.get(key) is not None},
                    current_only=arguments.get("current_only"),
                    limit=max(1, min(int(arguments.get("limit", 20)), 50)),
                )
                out = []
                for entity in rows:
                    c = entity.circular
                    d = entity.document
                    row = {
                        "metric": entity.metric,
                        "entity_type": entity.entity_type,
                        "comparator": entity.comparator,
                        "value": entity.value_numeric,
                        "value_high": entity.value_high,
                        "unit": entity.unit,
                        "value_text": entity.value_text,
                        "subject": entity.subject,
                        "effective_date": entity.effective_date.strftime("%Y-%m-%d") if entity.effective_date else None,
                        "context": entity.context_snippet,
                        "source_kind": entity.subject_kind or "circular",
                        "circular_status": (c.status or "active") if c else None,
                        "circular_date": c.date.strftime("%Y-%m-%d") if c and c.date else None,
                        "citation": f"[[circular:{c.id}|{c.display_name}]]" if c else None,
                    }
                    if d is not None:
                        # The instrument that states the value, and whether the edition it
                        # was read from is still the one in force.
                        row["document"] = d.title
                        row["in_force"] = bool(
                            entity.version is not None and entity.version.is_current
                        )
                        row["citation"] = f"[[law:{d.id}|{law_label(d)}]]"
                    out.append(row)
                return json.dumps({"results": out, "count": len(out)})

            elif name == "get_economic_data":
                from .. import economic_data

                try:
                    return json.dumps(economic_data.lookup(
                        db, arguments.get("query", ""),
                        arguments.get("start_date"), arguments.get("end_date")))
                except ValueError as error:
                    return json.dumps({"error": str(error)})

            elif name == "analyze_economic_data":
                from .. import economic_analysis

                try:
                    return json.dumps(economic_analysis.run_tool(db, arguments))
                except ValueError as error:
                    return json.dumps({"error": str(error)})

            elif name == "search_regulatory_inventory":
                return self._inventory_tool(arguments, db)

            else:
                return json.dumps({"error": f"Unknown tool: {name}"})
        except Exception as e:
            return json.dumps({"error": str(e)})

    @staticmethod
    def _resolve_law(db: Session, title: str) -> tuple[Any, bool]:
        """Find the law a title names: ``(document, by_title)``, or ``(None, False)``.

        Exact title, then the title tier (`_law_title_rank`), then the law-only search arm.
        The cascade
        stops at the search arm's *first* result the way `get_circular_details` does,
        with one difference that matters: this reports what it resolved rather than
        presenting it as what was asked for. Handing back a near-match silently is how
        `get_circular_details("State Bank of Pakistan Act, 1956")` answered with a 1999
        cash-reserve circular whose title merely mentions the Act.

        `by_title` is False only for the search arm — the one step that can land on a
        different instrument — so the caller can say so (`_law_resolution_note`).
        """
        from ..search import search_engine

        cleaned = title.strip()
        if not cleaned:
            return None, False
        match = CorpusTools._law_by_title(db, cleaned)
        if match is not None:
            return match, True
        results, _ = search_engine.search(cleaned, db, limit=1, source="laws")
        return (results[0]["law"], False) if results else (None, False)

    @staticmethod
    def _law_by_title(db: Session, title: str) -> Any:
        """The live law a title names — exact, then `_law_title_rank` — or None.

        The half of `_resolve_law` that cannot land on a different instrument, split out
        so `open_document` can ask it before trying circular titles: a request that names
        an Act must reach the Act before a circular whose title merely contains its name.
        """
        from ..models import RegDocument

        cleaned = title.strip()
        if not cleaned:
            return None
        live = db.query(RegDocument).filter(RegDocument.delisted_at.is_(None))
        match = live.filter(RegDocument.title.ilike(cleaned)).first()
        if match is not None:
            return match
        wanted = _title_words(cleaned)
        if not wanted:
            return None
        ranked = [
            (rank, document)
            for document in live.all()
            if (rank := _law_title_rank(document, wanted)) is not None
        ]
        return min(ranked, key=lambda item: item[0])[1] if ranked else None

    @staticmethod
    def _law_resolution_note(requested: str, document: Any) -> str | None:
        """Say plainly when a law request resolved to a different instrument.

        `resolved_title` alone was not enough. In the 2026-09-26 round P01 and P02 asked
        three times for the *Anti-Money Laundering Act, 2010*, which the corpus does not
        hold; the search arm returned the AML/CFT/CPF Regulations each time, the payload
        named them in `resolved_title`, and the model asked again — once with the comma
        dropped — rather than conclude the Act was missing.

        A spelling variant is not a different instrument: P14 wrote "Electronic Fund
        Transfer Act" for "… Transfers Act" and got the right one. So the titles are
        compared as word sets, plural-folded, and a note is written only when the request
        names something the resolved title does not — a different year, or words it
        lacks ("Act, 2010" against "… Regulations").
        """
        def words(text: str) -> set[str]:
            tokens = re.findall(r"[a-z0-9]+", (text or "").casefold())
            return {
                token[:-1] if len(token) > 3 and token.endswith("s") else token
                for token in tokens
                if token not in {"of", "the", "and", "for", "on", "in", "a", "an"}
            }

        asked, found = words(requested), words(document.title)
        if asked and asked <= found:
            return None
        return (
            f"The corpus does not hold a document titled {requested!r}. The closest match "
            f"is {document.title!r}, a different instrument — its passages are below. Use "
            "them only for what they say themselves; do not present them as the text of "
            f"{requested!r}. If the answer needs that instrument, say it is not in the "
            "corpus. Asking for it again will resolve here again."
        )

    @staticmethod
    def _resolve_circular(
        ref: str, db: Session, handles: CitationHandles | None = None,
    ) -> tuple[Any, dict | None, str | None]:
        """One circular for a reference, handle or title, or the error payload to return.

        ``(circular, None, note)`` on success, ``(None, payload, None)`` when the
        reference is ambiguous or nothing matched. Shared by `get_circular_details` and
        `read_attachment`, so the two tools resolve "BPRD Circular No. 08 of 2016"
        to the same document — a reader that opens an annexure by a different
        resolution than the search that named it is how the wrong annexure gets read.

        A handle is an exact address and is resolved before anything is parsed — first
        through the turn's map, then, for a circular handle the map does not hold (one
        from replayed history, or typed from memory), by matching its slug against
        `slugify` of the candidates. Neither path can land on a near-match.

        `note` is set only when the cascade fell through to title or full-text matching:
        the result is then the *closest* circular, not the one named, and the model is
        told so rather than handed it as what it asked for — the property `_resolve_law`
        already has. Found in the 2026-09-26 round, where "BPRD-CL-01-2021" went to
        full-text search and came back as BPRD Circular Letter No. 24 of 2006, unmarked.
        """
        from sqlalchemy import or_

        from ..models import Attachment, Circular
        from ..search import SearchEngine, search_engine

        entry = handles.lookup(ref) if handles is not None else None
        if entry is not None:
            kind, identifier, _label = entry
            if kind == "law":
                return None, {
                    "error": (
                        f"{ref} is a law, Act or regulation, not a circular. Read it with "
                        "open_document."
                    ),
                }, None
            if kind == "attachment":
                attachment = db.get(Attachment, identifier)
                circular = attachment.circular if attachment is not None else None
            else:
                circular = db.get(Circular, identifier)
            if circular is not None:
                return circular, None, None

        by_slug = CorpusTools._circular_by_handle_slug(ref, db)
        if by_slug:
            if len(by_slug) == 1:
                return by_slug[0], None, None
            return None, CorpusTools._ambiguous_reference_payload(by_slug), None

        has_year = bool(re.search(r"\b(?:19\d{2}|20\d{2})\b", ref))
        ref_matches = SearchEngine._search_by_reference(ref, db, limit=5)
        if len(ref_matches) > 1 and not has_year:
            return None, CorpusTools._ambiguous_reference_payload(ref_matches), None

        c = ref_matches[0] if ref_matches else None
        # Try exact reference match, then title ILIKE, when the query is
        # not a parsed circular reference.
        if not c:
            c = db.query(Circular).filter(Circular.reference == ref).first()
        if not c:
            c = db.query(Circular).filter(
                or_(
                    Circular.title.ilike(f"%{ref}%"),
                    Circular.reference.ilike(f"%{ref}%"),
                )
            ).first()
        if c:
            return c, None, None
        results, _ = search_engine.search(ref, db, limit=1)
        if not results:
            return None, {"error": f"Circular not found: {ref}"}, None
        c = results[0]["circular"]
        return c, None, (
            f"No circular has the reference {ref!r}. This is the closest match by "
            f"search, {c.display_name} — check it is the one you meant before using it."
        )

    @staticmethod
    def _ambiguous_reference_payload(candidates: list[Any]) -> dict:
        return {
            "error": (
                "Ambiguous circular reference. Include the year to "
                "retrieve a specific circular."
            ),
            "candidates": [
                {
                    "title": item.title,
                    "reference": item.reference,
                    "department": item.department,
                    "date": item.date.strftime("%Y-%m-%d") if item.date else None,
                    "citation": f"[[circular:{item.id}|{item.display_name}]]",
                }
                for item in candidates
            ],
        }

    @staticmethod
    def _circular_by_handle_slug(ref: str, db: Session) -> list[Any]:
        """The circulars whose handle slug is `ref`, when `ref` is shaped like one.

        The inverse of `citation_handles.slugify`, done by applying it rather than by
        undoing it: "BPRD-CL-01-2021" cannot be parsed back reliably — `slugify` drops
        the ampersand in "SH&SFD" and abbreviates "Circular Letter" — but every candidate
        from that year can be slugified and compared. Exact equality, so a slug that
        names nothing returns nothing rather than a neighbour.

        Only a circular slug qualifies: no spaces, and a four-digit year as one of its
        segments. A bare title or a written reference never takes this path.
        """
        from ..citation_handles import HANDLE_PATTERN, slugify
        from ..models import Circular

        cleaned = ref.strip()
        match = HANDLE_PATTERN.fullmatch(cleaned)
        if match:
            if match.group(1).lower() != "c":
                return []
            cleaned = match.group(2)
        cleaned = re.sub(r"^\s*c\s*:\s*", "", cleaned, flags=re.IGNORECASE)
        if not re.fullmatch(r"[A-Za-z0-9]+(?:-[A-Za-z0-9]+)+", cleaned):
            return []
        years = [part for part in cleaned.split("-") if re.fullmatch(r"(?:19|20)\d{2}", part)]
        if not years:
            return []
        wanted = cleaned.casefold()
        candidates = db.query(Circular).filter(
            Circular.reference.ilike(f"%{years[0]}%")
        ).all()
        return [
            item for item in candidates
            if slugify(item.display_name).casefold() == wanted
        ]

    def _circular_details_tool(self, arguments: dict, db: Session, user_query: str) -> str:
        """One circular: identity, covering letter, and passages from its annexures.

        The passages are retrieved for `query` when the model gives one, else for the
        user's question. Before `query` existed every call retrieved for the original
        question, so a model that had learned from a first read *where* in the annexure
        the answer sat — "Part 1, section 4" — could not act on it: a second call
        returned the same five passages as the first. `read_attachment` is the tool for
        a page or a paragraph by number; this one takes a sharper question.
        """
        ref = str(arguments.get("circular_reference", "")).strip()
        if not ref:
            return json.dumps({"error": "No circular reference provided"})
        c, error, resolution_note = self._resolve_circular(ref, db, self._turn_handles)
        if error is not None:
            return json.dumps(error)
        return self._read_circular(c, resolution_note, arguments, db, user_query or ref)

    def _read_circular(
        self, c: Any, resolution_note: str | None, arguments: dict, db: Session,
        user_query: str,
    ) -> str:
        """The circular reader behind `open_document` and `get_circular_details`."""
        from ..chat_retrieval import build_chat_context
        from ..search import _relationship_annotation

        query = str(arguments.get("query", "") or "").strip() or user_query or c.title
        sent = self._sent_passages.setdefault(c.id, set())
        # C1: the turn's text ledger says whether `search_corpus` already handed this
        # letter over whole. Measured on the 2026-08-26 and 2026-09-26 rounds, five of
        # eleven calls re-sent a letter the same turn's search had inlined.
        text_keys = self._sent_text_keys.get(c.id) or []
        held = {c.id} if "full_circular_text" in text_keys else set()
        document_context, retriever = build_chat_context(
            db,
            [c.id],
            query,
            self.config.max_context_tokens,
            sent_chunk_ids=sent,
            held_document_ids=held,
        )
        sent.update(retriever.last_sent_chunk_ids)
        # Written back, so a later search or read points here instead of re-sending: a
        # document handed over whole counts as every one of its chunks, and the letter
        # counts as `full_circular_text` — the same key a search row would have carried.
        sent.update(retriever.chunk_ids_of(retriever.last_direct_ids))
        letter_here = c.id in retriever.last_direct_ids
        if letter_here or retriever.last_sent_chunk_ids:
            record = self._sent_text_keys.setdefault(c.id, [])
            for key, carried in (
                ("full_circular_text", letter_here),
                ("matching_passages", bool(retriever.last_sent_chunk_ids)),
            ):
                if carried and key not in record:
                    record.append(key)
        letter_held = letter_here or c.id in retriever.held_document_ids
        # C11 rule 1: this path never filters on status — a circular the asker
        # named is returned whatever became of it — so the withdrawal has to be
        # *stated* here instead. Handing over a superseded circular's full text
        # with nothing but a `status` field to mark it is how a withdrawn rule
        # gets quoted as current.
        changed = _relationship_annotation(c) or {}
        checklist = compact_required_checklist(c.compliance_checklist)
        # The same card discipline as `_search_result_payload` (R1): `url`, `tags` and
        # `summary` are gone for the reasons given there, and `content_preview` — the
        # first 2,000 characters of the letter — travels only when the letter is neither
        # in `document_context` nor already held. Measured on the two rounds above, it
        # duplicated text inside `document_context` in all eleven calls.
        return json.dumps({
            **({"resolution_note": resolution_note} if resolution_note else {}),
            "citation": f"[[circular:{c.id}|{c.display_name}]]",
            "title": c.title,
            "reference": c.reference,
            "department": c.department,
            "date": c.date.strftime("%Y-%m-%d") if c.date else None,
            "status": c.status or "active",
            **changed,
            **({"compliance_checklist": checklist} if checklist else {}),
            **({} if letter_held else {"content_preview": (c.content_text or "")[:2000]}),
            "document_context": document_context,
            "attachment_citations": [
                f"[[attachment:{item.id}|{item.filename}]]"
                for item in c.attachments
            ],
        })

    @staticmethod
    def _match_attachment(circular: Any, wanted: str) -> tuple[Any, list[Any]]:
        """The attachment `wanted` names, or the readable candidates when it does not.

        `wanted` may be a filename, a filename without its extension, or the citation
        handle the model was shown (``[[a:C8-Annex]]``, ``[[attachment:…|C8-Annex.pdf]]``).
        An empty `wanted` resolves when the circular has exactly one attachment with
        text, which is the common case: a circular and its annexure.
        """
        readable = [
            item for item in circular.attachments
            if (item.content_text or "").strip()
        ]
        label = wanted.strip()
        if label.startswith("[[") and label.endswith("]]"):
            label = label[2:-2]
            label = label.split("|", 1)[-1] if "|" in label else label.split(":", 1)[-1]
        label = label.strip().casefold()
        if not label:
            return (readable[0] if len(readable) == 1 else None), readable
        slug = re.sub(r"[^a-z0-9]+", "-", label).strip("-")
        for item in readable:
            filename = (item.filename or "").casefold()
            stem = re.sub(r"\.[a-z0-9]{1,5}$", "", filename)
            if label in (filename, stem, item.id.casefold()):
                return item, readable
            if slug and slug == re.sub(r"[^a-z0-9]+", "-", stem).strip("-"):
                return item, readable
        partial = [
            item for item in readable
            if label in (item.filename or "").casefold()
            or (slug and slug in re.sub(r"[^a-z0-9]+", "-", (item.filename or "").casefold()))
        ]
        if len(partial) == 1:
            return partial[0], readable
        return None, readable

    def _read_attachment_tool(self, arguments: dict, db: Session) -> str:
        """Read inside one circular attachment — the annexure analogue of `get_law_details`.

        The gap it closes, from session `15fd3ff1` (2026-09-08): asked what Basel III
        counts as a "stable" deposit, the model read the annexure's contents page,
        named the section holding the answer, and had no way to ask for it. Six
        `search_corpus` calls later it answered that the section was "not available".
        The text was on page 15 of a 63-page attachment the corpus had held for two
        months.
        """
        ref = str(arguments.get("circular_reference", "")).strip()
        if not ref:
            return json.dumps({"error": "No circular reference provided"})
        circular, error, resolution_note = self._resolve_circular(
            ref, db, self._turn_handles
        )
        if error is not None:
            return json.dumps(error)
        return self._read_attachment(circular, resolution_note, arguments)

    def _read_attachment(
        self, circular: Any, resolution_note: str | None, arguments: dict,
    ) -> str:
        """The attachment reader behind `open_document` and `read_attachment`."""
        from ..chat_retrieval import ScopedAttachmentRetriever

        wanted = str(arguments.get("attachment", "") or "")
        attachment, readable = self._match_attachment(circular, wanted)
        citation = f"[[circular:{circular.id}|{circular.display_name}]]"
        if attachment is None:
            if not readable:
                return json.dumps({
                    "error": "This circular has no attachment with extracted text.",
                    "citation": citation,
                    "attachments": [
                        {
                            "attachment_citation": f"[[attachment:{item.id}|{item.filename}]]",
                            "extraction_status": item.extraction_status or "unknown",
                        }
                        for item in circular.attachments
                    ],
                })
            return json.dumps({
                "error": (
                    "Name which attachment to read — this circular has more than one."
                    if not wanted.strip()
                    else "No attachment of this circular matches that name."
                ),
                "citation": citation,
                "attachments": [
                    {
                        "attachment_citation": f"[[attachment:{item.id}|{item.filename}]]",
                        "text_chars": len(item.content_text or ""),
                    }
                    for item in readable
                ],
            })

        budget = max(1, self.config.max_context_tokens // 4)
        retriever = ScopedAttachmentRetriever(attachment)
        # Keyed on the circular, as `search_corpus` and `get_circular_details` key their
        # attachment passages, so a chunk any of the three sent is held for all of them.
        try:
            passages, withheld, notes = self._drill_in(
                retriever, circular.id, arguments, budget=budget, noun="attachment",
                default_query=circular.title or attachment.filename,
            )
        except ValueError as exc:
            return json.dumps({"error": str(exc)})

        payload = {
            **({"resolution_note": resolution_note} if resolution_note else {}),
            "circular": circular.reference or circular.title,
            "citation": citation,
            "attachment_citation": f"[[attachment:{attachment.id}|{attachment.filename}]]",
            "filename": attachment.filename,
            "full_text_chars": len(attachment.content_text or ""),
            **_machine_read(attachment),
            "chunk_count": retriever.chunk_count,
            "pages": _page_span(retriever.pages),
            "passages": passages,
            "passage_count": len(passages),
        }
        if notes:
            payload["note"] = " ".join(notes)
        payload.update(_provided_earlier_section(withheld, bool(passages)))
        return json.dumps(payload)

    def _read_with_ledger(
        self, retriever: Any, owner_id: str, attempts: list,
    ) -> tuple[list[dict], list[int]]:
        """Run a drill-in tool's retrieval attempts against the turn's passage ledger.

        `CHAT_CONTEXT_PLAN.md` C5. Keying a repeat guard on the arguments does not work —
        in the 2026-08-19 worked example four `get_law_details` calls with four different
        queries returned chunks 45-49 twice, byte for byte, and in the 2026-09-26 round
        P14 read one Act six times. What repeats is what the call *resolved to*: the
        chunks. So every attempt excludes the chunks the ledger says the model holds, and
        what it withheld is reported rather than re-sent.

        Attempts are tried in order (section, then query, then a default) and the first
        that returns *or withholds* anything ends it. A section the model already holds
        must come back as "you have this", not fall through to a query that hands it
        something else instead.
        """
        ledger = self._sent_passages.setdefault(owner_id, set())
        held = retriever.sent_indexes(ledger)
        passages: list[dict] = []
        withheld: list[int] = []
        for attempt in attempts:
            passages = attempt(held)
            withheld = retriever.last_provided_earlier
            if passages or withheld:
                break
        ledger.update(retriever.chunk_ids(passages))
        return passages, withheld

    def _drill_in(
        self, retriever: Any, owner_id: str, arguments: dict, *, budget: int, noun: str,
        default_query: str,
    ) -> tuple[list[dict], list[int], list[str]]:
        """Read one long document by `page`, `section` or `query`: passages, held, notes.

        Shared by the attachment and law readers, so an address one accepts the other does
        too. A law's reader once ignored `page` without a word and returned passages
        matched to its title instead. Raises ValueError for a `page` that is not a number.
        """
        query = str(arguments.get("query") or "").strip()
        section = str(arguments.get("section") or "").strip()
        limit = max(1, min(int(arguments.get("limit") or 5), 10))
        page: int | None = None
        raw_page = arguments.get("page")
        if raw_page not in (None, ""):
            try:
                page = int(str(raw_page).strip().lstrip("pP").strip(". "))
            except ValueError:
                raise ValueError(f"`page` must be a number, got {raw_page!r}") from None

        notes: list[str] = []

        def by_page(held):
            found = retriever.page(page, token_budget=budget, exclude=held)
            if not found and not retriever.last_provided_earlier:
                pages = retriever.pages
                span = f"{pages[0]}-{pages[-1]}" if pages else "none"
                notes.append(f"No page {page} in this {noun} (pages with text: {span}).")
            return found

        def by_section(held):
            found = retriever.section(section, token_budget=budget, exclude=held)
            if not found and not retriever.last_provided_earlier:
                notes.append(
                    f"No paragraph or section numbered {section} was located; the "
                    "passages below, if any, come from the query instead."
                )
            return found

        def by_query(held):
            return retriever.search(
                query or default_query, limit=limit, token_budget=budget, exclude=held)

        attempts = []
        if page is not None:
            attempts.append(by_page)
        if section:
            attempts.append(by_section)
        if query or not attempts:
            attempts.append(by_query)
        passages, withheld = self._read_with_ledger(retriever, owner_id, attempts)
        if not passages and not withheld:
            notes.append(_nothing_read_note(retriever, noun))
        return passages, withheld, notes

    def _law_details_tool(self, arguments: dict, db: Session) -> str:
        """Read inside one law — the statute analogue of `get_circular_details`."""
        requested = str(arguments.get("law_title", "")).strip()
        if not requested:
            return json.dumps({"error": "No law title provided"})

        document, by_title = self._resolve_law(db, requested)
        if document is None:
            return json.dumps({
                "error": f"No law, Act or regulation found matching: {requested}",
                "note": (
                    "The corpus does not hold this instrument. Say so rather than "
                    "answering from a circular that mentions it."
                ),
            })
        resolution_note = None if by_title else self._law_resolution_note(requested, document)
        return self._read_law(document, requested, resolution_note, arguments, db)

    def _read_law(
        self, document: Any, requested: str, resolution_note: str | None,
        arguments: dict, db: Session,
    ) -> str:
        """The law reader behind `open_document` and `get_law_details`."""
        from ..chat_retrieval import ScopedLawRetriever
        from ..search import searchable_law_version

        # First in every payload below: it changes how everything after it must be read.
        noted = {"resolution_note": resolution_note} if resolution_note else {}

        version = searchable_law_version(document)
        if version is None or not (version.content_text or "").strip():
            return json.dumps({
                **noted,
                "error": f"No readable text in force for: {document.title}",
                "resolved_title": document.title,
                "citation": f"[[law:{document.id}|{document.title}]]",
            })

        budget = max(1, self.config.max_context_tokens // 4)
        retriever = ScopedLawRetriever(db, document)
        try:
            passages, withheld, notes = self._drill_in(
                retriever, document.id, arguments, budget=budget, noun="document",
                default_query=document.title,
            )
        except ValueError as exc:
            return json.dumps({"error": str(exc)})

        payload = {
            **noted,
            "requested": requested,
            "resolved_title": document.title,
            "law_type": document.doc_type,
            "part_label": document.part_label or None,
            "parent_title": document.parent.title if document.parent else None,
            "source_url": version.file_url or document.source_url,
            "effective_from": (
                version.effective_from.strftime("%Y-%m-%d")
                if version.effective_from else None
            ),
            "full_text_chars": len(version.content_text or ""),
            **_machine_read(version),
            "citation": f"[[law:{document.id}|{document.title}]]",
            "pages": _page_span(retriever.pages),
            "passages": passages,
            "passage_count": len(passages),
        }
        if notes:
            payload["note"] = " ".join(notes)
        payload.update(_provided_earlier_section(withheld, bool(passages)))
        return json.dumps(payload)

    def _open_document_tool(self, arguments: dict, db: Session, user_query: str) -> str:
        """R5a: one reader for a circular, an attachment or a law, chosen by what it is.

        The three readers are the ones `get_circular_details`, `read_attachment` and
        `get_law_details` always ran; this decides which of them a request is for. A
        handle decides by its kind. Free text is resolved by `_resolve_document`, which
        tries the exact addresses before any near-match. The legacy argument names are
        accepted too — a model that learned `circular_reference` from history still
        means the same thing.
        """
        requested = str(
            arguments.get("document")
            or arguments.get("circular_reference")
            or arguments.get("law_title")
            or ""
        ).strip()
        if not requested:
            return json.dumps({"error": "No document named: give its citation, reference or title"})
        # A citation in an earlier answer carries its page, and is handed back with it.
        requested, page = split_argument(requested)
        if page and not any(arguments.get(key) not in (None, "") for key in ("page", "section", "query")):
            arguments = {**arguments, "page": page}
        kind, target, note = self._resolve_document(requested, db)
        if kind is None:
            return json.dumps(target)
        if kind == "law":
            return self._read_law(target, requested, note, arguments, db)
        if kind == "attachment":
            circular, attachment_id = target
            return self._read_attachment(
                circular, note, {**arguments, "attachment": attachment_id}
            )
        inside = arguments.get("page") not in (None, "") or any(
            str(arguments.get(key, "") or "").strip() for key in ("section", "attachment")
        )
        if inside:
            return self._read_attachment(target, note, arguments)
        return self._read_circular(target, note, arguments, db, user_query)

    # Words that make a request that matched nothing exactly worth resolving among laws
    # rather than circulars: the laws search arm reports a different instrument as one
    # (`_law_resolution_note`), where circular full-text search would hand back whichever
    # circular mentions the name most.
    _LAW_WORDS = re.compile(
        r"\b(act|ordinance|regulations?|rules|manual|guidelines?|code|law|statute)\b",
        re.IGNORECASE,
    )

    def _resolve_document(
        self, requested: str, db: Session,
    ) -> tuple[str | None, Any, str | None]:
        """What `open_document` was asked for: ``(kind, target, resolution_note)``.

        `kind` is ``"circular"``, ``"attachment"`` (target ``(circular, attachment_id)``)
        or ``"law"``; ``None`` with an error payload as the target. In order:

        1. a handle this turn minted — an exact address, whatever its kind;
        2. a handle it did not (replayed history, or typed from memory): a circular slug
           goes to `_resolve_circular`, which matches slugs exactly; a law slug is matched
           against law titles; an attachment slug cannot be found without its circular;
        3. a law by title — exact, then `_law_title_rank`. Before any circular match,
           because the failure this prevents is the one that motivated the law reader:
           "State Bank of Pakistan Act, 1956" answered by a 1999 circular whose title
           contains it. Before the reference parser too, which reads any word and number
           as a reference — "Foreign Exchange Manual Chapter 12" parses as "Chapter 12"
           and comes back an ambiguous circular. A real circular reference never forms a
           consecutive run of words inside a law's title, so nothing is lost the other way;
        4. a circular reference the parser recognises ("BPRD Circular No. 08 of 2016");
        5. what is left: among laws if it reads like a law's name, else among circulars,
           each with its own note when the match is not exact.

        A listing row that is really a circular (`RegDocument.circular_id`) has no text of
        its own, so a law resolving to one is opened as that circular.
        """
        from ..citation_handles import _BARE_HANDLE_PATTERN, HANDLE_PATTERN
        from ..models import Attachment, Circular, RegDocument
        from ..search import SearchEngine, search_engine

        def as_law(document: Any, note: str | None):
            if document is not None and document.circular_id:
                circular = db.get(Circular, document.circular_id)
                if circular is not None:
                    return "circular", circular, None
            return "law", document, note

        entry = self._turn_handles.lookup(requested) if self._turn_handles else None
        if entry is not None:
            kind, identifier, _label = entry
            if kind == "law":
                document = db.get(RegDocument, identifier)
                if document is not None:
                    return as_law(document, None)
            elif kind == "attachment":
                attachment = db.get(Attachment, identifier)
                if attachment is not None and attachment.circular is not None:
                    return "attachment", (attachment.circular, attachment.id), None
            else:
                circular = db.get(Circular, identifier)
                if circular is not None:
                    return "circular", circular, None

        shaped = HANDLE_PATTERN.fullmatch(requested) or _BARE_HANDLE_PATTERN.fullmatch(requested)
        if shaped:
            prefix, slug = shaped.group(1).lower(), shaped.group(2).strip()
            if prefix == "a":
                return None, {
                    "error": (
                        f"{requested} is not an attachment citation from this "
                        "conversation. Name the circular in `document` and the attachment "
                        "by its filename in `attachment`."
                    ),
                }, None
            if prefix == "l":
                document = self._law_by_handle_slug(slug, db)
                if document is not None:
                    return as_law(document, None)
                document, by_title = self._resolve_law(db, slug.replace("-", " "))
                if document is None:
                    return None, {"error": f"No law, Act or regulation found matching: {requested}"}, None
                return as_law(
                    document,
                    None if by_title else self._law_resolution_note(slug.replace("-", " "), document),
                )

        if not shaped:
            document = self._law_by_title(db, requested)
            if document is not None:
                return as_law(document, None)
            if SearchEngine._search_by_reference(requested, db, limit=1):
                circular, error, note = self._resolve_circular(
                    requested, db, self._turn_handles
                )
                return ("circular", circular, note) if error is None else (None, error, None)
            if self._LAW_WORDS.search(requested):
                results, _ = search_engine.search(requested, db, limit=1, source="laws")
                if results:
                    document = results[0]["law"]
                    return as_law(document, self._law_resolution_note(requested, document))

        circular, error, note = self._resolve_circular(requested, db, self._turn_handles)
        return ("circular", circular, note) if error is None else (None, error, None)

    @staticmethod
    def _law_by_handle_slug(slug: str, db: Session) -> Any:
        """The live law whose handle slug is `slug`, exactly, or None.

        A law's handle is minted from its title (`citation_handles.slugify`), so the slug
        is compared against each title slugified the same way — the law analogue of
        `_circular_by_handle_slug`, for a handle this turn's map does not hold.
        """
        from ..citation_handles import slugify
        from ..laws_links import law_label
        from ..models import RegDocument

        wanted = slug.casefold()
        matches = [
            document
            for document in db.query(RegDocument).filter(RegDocument.delisted_at.is_(None))
            if wanted in {
                slugify(document.title or "", kind="law").casefold(),
                slugify(law_label(document), kind="law").casefold(),
            }
        ]
        return matches[0] if len(matches) == 1 else None

    def _list_documents_tool(self, arguments: dict, db: Session) -> str:
        """R5a: documents as pointer rows — by date, or by an inventory sweep.

        With `query` this is the inventory sweep `search_regulatory_inventory` always
        was. Without one it is the date listing that `get_latest_circulars` and
        `get_circulars_by_tag` each did half of, now with both filters and a year range,
        and with the card discipline R1 gave search rows: no `summary` (null for 3,649 of
        3,655 circulars), `url` or `tags`.
        """
        from ..models import Circular

        query = str(arguments.get("query", "") or "").strip()
        tag = str(arguments.get("tag", "") or "").strip()
        if query:
            if tag:
                return json.dumps({
                    "error": (
                        "`tag` filters the date listing only and cannot narrow an "
                        "inventory sweep. Drop `tag`, or drop `query` to list tagged "
                        "circulars by date."
                    ),
                })
            return self._inventory_tool(arguments, db)

        if str(arguments.get("sources", "") or "").strip().lower() == "laws":
            return json.dumps({
                "error": (
                    "Without `query` this lists circulars only. Give `query` to sweep "
                    "the laws corpus for a subject."
                ),
            })
        try:
            limit = max(1, min(int(arguments.get("limit") or 10), 50))
        except (TypeError, ValueError):
            limit = 10
        rows = db.query(Circular)
        department = str(arguments.get("department", "") or "").strip()
        if department:
            rows = rows.filter(Circular.department.ilike(f"%{department}%"))
        if tag:
            rows = rows.filter(Circular.tags.like(f'%"{tag}"%'))
        for key, keep in (("start_year", lambda year: Circular.date >= datetime(year, 1, 1)),
                          ("end_year", lambda year: Circular.date < datetime(year + 1, 1, 1))):
            if arguments.get(key) not in (None, ""):
                try:
                    rows = rows.filter(keep(int(arguments[key])))
                except (TypeError, ValueError):
                    return json.dumps({"error": f"`{key}` must be a year, got {arguments[key]!r}"})
        results = [
            {
                "citation": f"[[circular:{c.id}|{c.display_name}]]",
                "title": c.title,
                "reference": c.reference,
                "department": c.department,
                "date": c.date.strftime("%Y-%m-%d") if c.date else None,
                "status": c.status or "active",
            }
            for c in rows.order_by(Circular.date.desc().nullslast()).limit(limit).all()
        ]
        return json.dumps({"ranking": "date", "results": results, "count": len(results)})

    def _inventory_tool(self, arguments: dict, db: Session) -> str:
        """Adapter only — the search semantics live in InventorySearchService.

        Imported lazily: `inventory.llm` reaches back into this module for its client,
        so a module-level import here would close the cycle. It also keeps chat off the
        inventory package's import path when the tool is never called.
        """
        from ..database import collection, embedding_backend, embedding_config
        import time
        from ..llm_debug import emit_event
        from ..inventory.llm import AIClientAdapter
        from ..inventory.schemas import (
            InventoryError,
            InventoryFilters,
            InventorySearchRequest,
        )
        from ..inventory.service import InventorySearchService
        from ..models import Circular

        query = str(arguments.get("query", "")).strip()
        if not query:
            return json.dumps({"error": "No subject provided to take inventory of"})

        source = str(arguments.get("sources", "all")).strip().lower()
        sources = ["circulars", "laws"] if source not in ("circulars", "laws") else [source]
        # No arbitrary row cap: a fixed ceiling turns "every document that mentions X"
        # into "some documents that mention X", which is the one thing this feature
        # exists not to do. What genuinely bounds the answer is the context window, so
        # that is what bounds it — measured and disclosed below, never silently.
        requested = arguments.get("limit")
        limit = max(1, int(requested)) if requested is not None else _INVENTORY_MAX_ROWS

        department = str(arguments.get("department", "")).strip()
        start_year = arguments.get("start_year")
        end_year = arguments.get("end_year")
        filters = InventoryFilters(
            departments=[department] if department else [],
            start_year=int(start_year) if start_year is not None else None,
            end_year=int(end_year) if end_year is not None else None,
        )

        request = InventorySearchRequest(
            query=query,
            sources=sources,
            filters=filters,
            # Adjudication is 60+ s per batch of 12 and a chat turn cannot wait for it.
            # Term generation stays on: it is one call, and it is the recall backbone —
            # without it a question-shaped query retrieves almost nothing. HyDE is off
            # because the dense arm is only a supplement and it costs another call.
            generate_terms=True,
            use_hyde=False,
            skip_adjudication=True,
            extract_spans=False,
            max_results=limit,
            evidence_per_result=1,
        )
        request.max_candidates = max(request.max_candidates, _INVENTORY_MAX_ROWS)

        try:
            response = InventorySearchService(
                collection, embedding_backend, embedding_config,
                llm=AIClientAdapter(self),
            ).search(request, db)
        except InventoryError as exc:
            return json.dumps({"error": f"[{exc.code}] {exc}"})

        started = time.monotonic()
        # Roughly four characters per token, matching `_estimate_tokens` elsewhere. A
        # quarter of the window is the same share `search_selected_documents` takes.
        budget = max(1, self.config.max_context_tokens // 4) * 4
        spent = 0
        omitted_for_size = 0

        results = []
        for result in response.results:
            evidence = result.evidence[0] if result.evidence else None
            item = {
                "title": result.title,
                "matched_terms": result.matched_terms[:6],
                "passage": (evidence.passage[:_INVENTORY_PASSAGE_CHARS] if evidence else ""),
                "locator": _inventory_locator(evidence),
            }
            if result.result_kind == "circular":
                row = db.query(Circular).filter(Circular.id == result.document_id).first()
                item["reference"] = result.reference
                item["date"] = result.date
                item["department"] = result.department
                if row is not None:
                    item["citation"] = f"[[circular:{row.id}|{row.display_name}]]"
                # The passage text opens with the chunk's "{filename}. Page N. " prefix,
                # so withholding the attachment token shows the model a filename it is
                # asked to cite and gives it nothing to cite with. Measured: it invented
                # `[[attachment:C2-AML-CFT-Regulations.pdf|...]]` from exactly that gap.
                if evidence is not None and evidence.source_kind == "attachment":
                    item["attachment_citation"] = (
                        f"[[attachment:{evidence.source_id}|{evidence.source_label}]]"
                    )
            else:
                item["law_type"] = result.law_type
                item["parent_title"] = result.parent_title
                # The laws reader resolves `[[law:<id>]]` and has since the corpus
                # shipped; withholding it left the model naming an Act it had no way to
                # cite, which is the gap it filled by inventing attachment handles.
                item["citation"] = f"[[law:{result.document_id}|{result.title}]]"

            cost = len(json.dumps(item, ensure_ascii=False))
            if results and spent + cost > budget:
                omitted_for_size += 1
                continue
            spent += cost
            results.append(item)

        coverage = response.coverage
        dropped = response.results_truncated + omitted_for_size
        payload = {
            "reviewed": False,
            "note": (
                "Unreviewed candidates: each document contains a search term, but "
                "nothing has judged whether it discusses the subject. Check each "
                "passage before citing it."
            ),
            "search_terms": response.retrieval_policy.term_set,
            "documents_matched": coverage.candidates_union,
            "documents_returned": len(results),
            "complete": not dropped,
            "results": results,
        }
        if dropped:
            # Say it in the payload, not just as a flag: the model has to pass this on
            # or it will present a partial list as an exhaustive one.
            payload["omitted"] = dropped
            payload["note"] += (
                f" This list is INCOMPLETE: {dropped} further matching document(s) "
                "were not included. Tell the user the list was cut short and how many "
                "were left out."
            )
        assembled = time.monotonic()
        result_json = json.dumps(payload)
        emit_event("inventory_output", {
            "assembly_ms": round((assembled - started) * 1000, 3),
            "serialization_ms": round((time.monotonic() - assembled) * 1000, 3),
            "returned_count": len(results), "omitted_count": dropped,
        }, stage="inventory.output")
        return result_json
