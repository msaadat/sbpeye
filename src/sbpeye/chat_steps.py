"""Deterministic digests of the tool calls behind one chat answer.

The chat view lists the research steps a turn took, but until now a step was only a
label: what the tool actually returned lived for the length of the request and was
gone. This module turns a tool's JSON response into a small, renderable record —
which documents it found, and the passage that made each one a match — so a reader
can open a step afterwards and see the evidence the answer was built on.

Nothing here asks a model anything. Every tool response has a known shape, built a
few hundred lines away in `AIClient._execute_tool`, so the digest is a parse rather
than a summary: the same call on the same payload always produces the same record.

Two size rules, because these are persisted per assistant message rather than held
for the length of a request. A step keeps at most `_MAX_HITS` documents and reports
how many it dropped, and each passage is clipped to `_SNIPPET_CHARS` — enough to
recognise why a document matched, which is all a step needs to be worth opening.
Anyone who wants the untruncated payload is looking for the trace inspector, which
records it in full and is admin-only for that reason.

Digests are built *before* `CitationHandles.to_handles` rewrites the payload, so the
citation tokens here are the real ones the frontend already knows how to resolve.
"""

from __future__ import annotations

import json
import re
from typing import Any

from .citation_handles import HANDLE_PATTERN, TOKEN_PATTERN

# Bumped when the shape below changes in a way a stored row cannot be read as. The
# reader tolerates an unknown version by refusing to render rather than guessing.
STEP_SCHEMA_VERSION = 1

_MAX_HITS = 20
_SNIPPET_CHARS = 280
_ARGUMENT_CHARS = 200
_SECTION_CHARS = 80
# How the readers say the corpus holds nothing by that name (`corpus/readers.py`). Every
# other error is about the call, not the document.
_NOT_FOUND = ("Circular not found:", "No law, Act or regulation found")
_MAX_SECTIONS = 12
# Ranked arms of one `search_corpus` response, in the order the tool builds them.
# A document can place in several; it is listed once, with every arm that found it.
_SEARCH_ARMS = (
    ("reference_matches", "reference"),
    ("lexical_results", "keyword"),
    ("semantic_results", "meaning"),
    ("results", "match"),
)


def _clip(value: Any, limit: int) -> str | None:
    """One line of `value`, clipped to `limit` characters with an ellipsis."""
    if value is None:
        return None
    text = " ".join(str(value).split())
    if not text:
        return None
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _hit(**fields: Any) -> dict:
    """A hit with its empty fields dropped, so the view can test for presence."""
    return {key: value for key, value in fields.items() if value not in (None, "", [])}


def _snippet(row: dict) -> str | None:
    """The best passage a result row carries, in descending order of directness.

    A located chunk beats a term-density window, which beats the circular's own
    summary — the last of which is not evidence of a match at all, and is used only
    because a row with no text at all reads as a document that could not be opened.
    """
    passages = row.get("matching_passages")
    if isinstance(passages, list) and passages:
        first = passages[0]
        if isinstance(first, dict) and first.get("passage"):
            return _clip(first["passage"], _SNIPPET_CHARS)
    for key in ("matching_passage_excerpt", "passage", "context", "summary"):
        text = _clip(row.get(key), _SNIPPET_CHARS)
        if text:
            return text
    return None


def _note(row: dict) -> str | None:
    """What the row says about itself beyond the match: repeats, amendment, withdrawal."""
    parts: list[str] = []
    if row.get("duplicate_of_earlier_entry"):
        parts.append("Text shown in an earlier step")
    for key, prefix in (
        ("amended_by", "Amended by"),
        ("replaced_by", "Replaced by"),
        ("superseded_by", "Superseded by"),
    ):
        value = row.get(key)
        if isinstance(value, list) and value:
            parts.append(prefix + " " + ", ".join(str(item) for item in value[:2]))
        elif isinstance(value, str) and value:
            parts.append(prefix + " " + value)
    return _clip(" · ".join(parts), _SNIPPET_CHARS) if parts else None


def _document_hit(row: dict, *, match: list[str] | None = None) -> dict:
    """Map any of the circular-shaped result rows onto the common hit shape."""
    status = row.get("status")
    title = row.get("title") or row.get("resolved_title") or row.get("source_label")
    return _hit(
        citation=row.get("citation") or row.get("attachment_citation"),
        title=_clip(title, 200) or "Untitled",
        reference=_clip(row.get("reference"), 120),
        date=row.get("date") or row.get("effective_date"),
        department=_clip(row.get("department") or row.get("law_type"), 120),
        # "active" is the default and says nothing; anything else changes how the
        # hit should be read, which is the only reason the field is carried.
        status=status if status and status != "active" else None,
        snippet=_snippet(row),
        note=_note(row),
        match=match,
    )


def _rows(payload: dict, key: str) -> list[dict]:
    value = payload.get(key)
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict)]


def _search_hits(payload: dict) -> list[dict]:
    """Fold the arms of a search response into one list, each document listed once."""
    ordered: list[dict] = []
    by_citation: dict[str, dict] = {}
    for key, label in _SEARCH_ARMS:
        for row in _rows(payload, key):
            citation = row.get("citation")
            existing = by_citation.get(citation) if citation else None
            if existing is not None:
                # A later arm found a document an earlier one already described. It is
                # the same document, so it becomes a label on the existing hit rather
                # than a duplicate row the reader has to work out is one.
                existing.setdefault("match", []).append(label)
                continue
            hit = _document_hit(row, match=[label])
            if citation:
                by_citation[citation] = hit
            ordered.append(hit)
    for row in _rows(payload, "law_results"):
        ordered.append(_document_hit(row, match=["law"]))
    for row in _rows(payload, "withdrawn_matches"):
        ordered.append(_document_hit(row, match=["withdrawn"]))
    return ordered


def _value_label(row: dict) -> str | None:
    """A regulatory value written the way the row states it."""
    if row.get("value_text"):
        return _clip(row["value_text"], 120)
    number = row.get("value")
    if number is None:
        return None
    parts = [str(row.get("comparator") or "").strip(), str(number)]
    if row.get("value_high") is not None:
        parts.append("– " + str(row["value_high"]))
    if row.get("unit"):
        parts.append(str(row["unit"]))
    return _clip(" ".join(part for part in parts if part), 120)


def _value_hits(payload: dict) -> list[dict]:
    hits = []
    for row in _rows(payload, "results"):
        status = row.get("circular_status")
        hits.append(_hit(
            citation=row.get("citation"),
            title=_clip(row.get("metric"), 200) or "Value",
            reference=_clip(row.get("subject"), 120),
            date=row.get("effective_date") or row.get("circular_date"),
            department=_clip(row.get("document"), 120),
            status=status if status and status != "active" else None,
            snippet=_clip(row.get("context"), _SNIPPET_CHARS),
            note=_value_label(row),
        ))
    return hits


def _economic_hits(payload: dict) -> list[dict]:
    """One hit per figure: the value where a document would show its snippet."""
    hits = []
    for row in _rows(payload, "results"):
        history = row.get("history") if isinstance(row.get("history"), dict) else {}
        count = history.get("count")
        note = f"{count} past value{'s' if count != 1 else ''}" if count else None
        if start := history.get("at_start"):
            changes = len(history.get("changes") or [])
            note = (f"{start.get('value')} at the start, then {changes} change{'s' if changes != 1 else ''}"
                    if changes else f"{start.get('value')} throughout")
        hits.append(_hit(
            citation=None,
            title=_clip(row.get("name"), 200) or "Indicator",
            date=row.get("as_of"),
            department=_clip(row.get("source"), 120),
            snippet=_clip(f"{row.get('value')} {row.get('unit') or ''}".strip(), _SNIPPET_CHARS),
            note=note or _clip(row.get("stale_note"), _SNIPPET_CHARS),
        ))
    return hits


def _economic_analysis_hits(payload: dict) -> list[dict]:
    """One hit per analysis result so the research-steps panel summarizes the stats."""
    op = payload.get("operation")
    alignment = payload.get("alignment") if isinstance(payload.get("alignment"), dict) else {}
    span = (f"{alignment.get('start')} to {alignment.get('end')}"
            if alignment.get("start") and alignment.get("end") else None)
    if op == "regression":
        r2 = payload.get("r_squared")
        n = payload.get("n")
        return [_hit(
            citation=None,
            title=_clip(payload.get("equation") or "OLS regression", 200),
            date=span,
            department=_clip(alignment.get("source"), 120),
            snippet=_clip(f"R² = {r2}, n = {n}, freq = {alignment.get('frequency')}", _SNIPPET_CHARS),
            note=_clip("; ".join(payload.get("notes") or []), _SNIPPET_CHARS) if payload.get("notes") else None,
        )]
    if op == "correlation":
        hits = []
        for pair in _rows(payload, "pairs"):
            a = (pair.get("series_a") or {}).get("name", "")
            b = (pair.get("series_b") or {}).get("name", "")
            hits.append(_hit(
                citation=None,
                title=_clip(f"{a} vs {b}", 200) or "Correlation",
                date=span,
                department=_clip(alignment.get("source"), 120),
                snippet=_clip(f"r = {pair.get('pearson_r')}, rho = {pair.get('spearman_rho')} (n = {pair.get('n')})", _SNIPPET_CHARS),
            ))
        return hits
    if op == "cross_correlation":
        best = payload.get("best_lag") or {}
        y_name = (payload.get("y") or {}).get("name", "")
        x_name = (payload.get("x") or {}).get("name", "")
        return [_hit(
            citation=None,
            title=_clip(f"Cross-correlation: {y_name} vs {x_name}", 200),
            date=span,
            department=_clip(alignment.get("source"), 120),
            snippet=_clip(f"Strongest lag = {best.get('lag')} (r = {best.get('pearson_r')}, n = {best.get('n')})", _SNIPPET_CHARS),
        )]
    if op == "derived":
        hits = []
        for row in _rows(payload, "series"):
            first = (row.get("first") or {}).get("date")
            last = (row.get("last") or {}).get("date")
            hits.append(_hit(
                citation=None,
                title=_clip(row.get("label") or payload.get("title"), 200) or "Derived series",
                date=f"{first} to {last}" if first and last else None,
                department=_clip(payload.get("source"), 120),
                snippet=_clip(f"mean = {row.get('mean')}, last = {(row.get('last') or {}).get('value')} {row.get('unit') or ''}".strip(), _SNIPPET_CHARS),
                note=f"{row.get('count')} values ({payload.get('frequency')})" if row.get("count") else None,
            ))
        return hits
    if op == "summary":
        hits = []
        for row in _rows(payload, "results"):
            hits.append(_hit(
                citation=None,
                title=_clip(row.get("name"), 200) or "Indicator",
                date=f"{row.get('start')} to {row.get('end')}" if row.get("start") and row.get("end") else None,
                department=_clip(row.get("source"), 120),
                snippet=_clip(f"mean = {row.get('mean')}, std = {row.get('std')}, n = {row.get('count')}", _SNIPPET_CHARS),
                note=_clip(row.get("note") or "; ".join(row.get("notes") or []), _SNIPPET_CHARS),
            ))
        return hits
    return []


def _law_hits(payload: dict) -> list[dict]:
    """One hit per passage returned from inside a single law."""
    citation = payload.get("citation")
    title = _clip(payload.get("resolved_title") or payload.get("requested"), 200) or "Law"
    passages = _rows(payload, "passages")
    if not passages:
        return [_document_hit(payload)]
    return [
        _hit(
            citation=citation,
            title=title,
            reference=_clip(row.get("locator"), 120),
            department=_clip(payload.get("law_type"), 120),
            snippet=_clip(row.get("passage"), _SNIPPET_CHARS),
            note=("Page " + str(row["page"])) if row.get("page") is not None else None,
        )
        for row in passages
    ]


def _attachment_hits(payload: dict) -> list[dict]:
    """One hit per passage read from inside a single attachment."""
    citation = payload.get("attachment_citation") or payload.get("citation")
    title = _clip(payload.get("filename"), 200) or "Attachment"
    passages = _rows(payload, "passages")
    if not passages:
        return [_document_hit({**payload, "title": title, "citation": citation})]
    return [
        _hit(
            citation=citation,
            title=title,
            reference=_clip(payload.get("circular"), 120),
            snippet=_clip(row.get("passage"), _SNIPPET_CHARS),
            note=("Page " + str(row["page"])) if row.get("page") is not None else None,
        )
        for row in passages
    ]


def _inventory_hits(payload: dict) -> list[dict]:
    hits = []
    for row in _rows(payload, "results"):
        terms = row.get("matched_terms")
        note = None
        if isinstance(terms, list) and terms:
            note = _clip("Matched: " + ", ".join(str(term) for term in terms), 160)
        hits.append(_hit(
            citation=row.get("citation") or row.get("attachment_citation"),
            title=_clip(row.get("title"), 200) or "Untitled",
            reference=_clip(row.get("reference") or row.get("locator"), 120),
            date=row.get("date"),
            department=_clip(row.get("department") or row.get("law_type"), 120),
            snippet=_clip(row.get("passage"), _SNIPPET_CHARS),
            note=note,
        ))
    return hits


# One source inside `document_context`, the only payload that hands passages over as prose
# (`chat_retrieval.build_chat_context`).
_CONTEXT_SOURCE = re.compile(
    rf"^Source: (?P<citation>{TOKEN_PATTERN.pattern})\n"
    r"(?P<form>Full extracted text|Passage):\n(?P<opening>[^\n]{0,300})",
    re.MULTILINE,
)


def _reads(kind: str, payload: dict) -> list[dict]:
    """Which documents' *text* this call delivered, and the pages and sections it was.

    Not the same as the hits: a search lists documents it found without handing any of
    them over. `chat_memory` tells a follow-up question where earlier answers read, so a
    row that carried only a title or a match window must not be recorded as read. Pointer
    lists (`list_documents`, inventory) and value rows are never a reading.
    """
    found: dict[str, dict[str, Any]] = {}

    def add(citation: Any, page: Any = None, section: Any = None, whole: bool = False,
            circular: Any = None) -> None:
        if not isinstance(citation, str) or not citation:
            return
        entry = found.setdefault(citation, {"citation": citation})
        # "C6-Annex-A.pdf" means nothing without the circular it came with.
        if circular and citation.startswith("[[attachment:"):
            entry["circular"] = _clip(circular, 120)
        if whole:
            entry["whole"] = True
        if isinstance(page, int):
            pages = entry.setdefault("pages", [])
            if page not in pages:
                pages.append(page)
        section = _clip(section, _SECTION_CHARS)
        # A locator that is only the page number says nothing the page does not.
        if section and not re.fullmatch(r"(?i)page \d+", section):
            sections = entry.setdefault("sections", [])
            if section not in sections and len(sections) < _MAX_SECTIONS:
                sections.append(section)

    if kind == "search_corpus":
        for key in ("reference_matches", "lexical_results", "semantic_results", "results",
                    "law_results"):
            for row in _rows(payload, key):
                if row.get("full_circular_text"):
                    add(row.get("citation"), whole=True)
                for item in _rows(row, "matching_passages") + _rows(row, "passages"):
                    add(item.get("attachment_citation") or row.get("citation"),
                        item.get("page"), item.get("locator"),
                        circular=row.get("reference"))
    elif kind == "search_selected_documents":
        for row in _rows(payload, "results"):
            if row.get("passage"):
                add(row.get("citation"), row.get("page"))
    elif kind in ("get_law_details", "read_attachment"):
        citation = payload.get("attachment_citation") or payload.get("citation")
        for item in _rows(payload, "passages"):
            add(citation, item.get("page"), item.get("locator"), circular=payload.get("circular"))
    elif kind == "get_circular_details":
        if payload.get("content_preview"):
            add(payload.get("citation"))
        for match in _CONTEXT_SOURCE.finditer(str(payload.get("document_context") or "")):
            # A chunk opens with its own reference: "C6-Annex-A.pdf. Page 8. …".
            page = re.match(
                rf"{re.escape((match.group(4) or '').strip())}\W*Page (\d+)\b", match["opening"]
            )
            whole = match["form"] != "Passage"
            add(match["citation"], int(page[1]) if page and not whole else None,
                whole=whole, circular=payload.get("reference"))
    return list(found.values())[:_MAX_HITS]


def _payload_kind(name: str, arguments: Any, payload: dict) -> str:
    """Which of the pre-R5a tools a call's payload came from, for digesting it.

    R5a folded nine tools into four names, but not their payloads: `open_document` hands
    back what the circular, attachment or law reader built, `list_documents` a date
    listing or an inventory, and `search_corpus` with `scope: "selected"` the selection
    search's passages. The digest is a parse of a known shape, so it is chosen by the
    shape — or, for the scope, by the argument that chose it. Stored steps keep the name
    that ran; old names pass through unchanged.
    """
    if name == "open_document":
        if "resolved_title" in payload or "requested" in payload:
            return "get_law_details"
        if "attachment_citation" in payload or "filename" in payload:
            return "read_attachment"
        return "get_circular_details"
    if name == "list_documents":
        if "documents_matched" in payload or "search_terms" in payload:
            return "search_regulatory_inventory"
        return "get_latest_circulars"
    if (
        name == "search_corpus"
        and isinstance(arguments, dict)
        and str(arguments.get("scope", "") or "").strip().lower() == "selected"
    ):
        return "search_selected_documents"
    return name


def _hits_for(name: str, payload: dict) -> list[dict]:
    if name == "search_corpus":
        return _search_hits(payload)
    if name == "query_regulatory_values":
        return _value_hits(payload)
    if name == "get_economic_data":
        return _economic_hits(payload)
    if name == "analyze_economic_data":
        return _economic_analysis_hits(payload)
    if name == "get_law_details":
        return _law_hits(payload)
    if name == "read_attachment":
        return _attachment_hits(payload)
    if name == "search_regulatory_inventory":
        return _inventory_hits(payload)
    if name == "get_circular_details":
        # The ambiguous-reference branch answers with candidates instead of a document.
        candidates = _rows(payload, "candidates")
        if candidates:
            return [_document_hit(row) for row in candidates]
        return [_document_hit(payload)]
    # `search_selected_documents`, `get_latest_circulars`, `get_circulars_by_tag`, and
    # any tool added later that answers with a `results` list of document-shaped rows.
    return [_document_hit(row) for row in _rows(payload, "results")]


def _summary(name: str, payload: dict, hits: list[dict], omitted: int) -> str:
    """One line naming what the step found, phrased for the tool that ran."""
    if name == "get_circular_details" and not _rows(payload, "candidates"):
        return hits[0].get("title", "Circular") if hits else "Nothing found"
    if name in ("get_law_details", "read_attachment"):
        count = payload.get("passage_count")
        if isinstance(count, int) and count:
            title = (
                payload.get("resolved_title") or payload.get("filename")
                or ("the law" if name == "get_law_details" else "the attachment")
            )
            return f"{count} passage{'s' if count != 1 else ''} from {title}"
    if name == "search_regulatory_inventory":
        matched = payload.get("documents_matched")
        returned = payload.get("documents_returned", len(hits))
        if isinstance(matched, int) and isinstance(returned, int) and matched > returned:
            return f"{returned} of {matched} matching documents"
    total = len(hits) + omitted
    if not total:
        return "Nothing found"
    if name == "search_selected_documents":
        noun = "passage"
    elif name in ("query_regulatory_values", "get_economic_data"):
        noun = "value"
    elif name == "analyze_economic_data":
        noun = "result"
    else:
        noun = "document"
    line = f"{total} {noun}{'s' if total != 1 else ''}"
    return f"{line} ({omitted} not shown)" if omitted else line


def _compact_arguments(arguments: Any) -> dict:
    if not isinstance(arguments, dict):
        return {}
    compact: dict[str, Any] = {}
    for key, value in arguments.items():
        if value in (None, "", [], {}):
            continue
        compact[str(key)] = _clip(value, _ARGUMENT_CHARS) if isinstance(value, str) else value
    return compact


def _requested_document(arguments: dict) -> str | None:
    """The document a call named, unless it named it by handle: one lasts a single turn."""
    for key in ("document", "circular_reference", "reference", "title"):
        value = arguments.get(key)
        if isinstance(value, str) and value:
            return None if HANDLE_PATTERN.search(value) or TOKEN_PATTERN.search(value) else value
    return None


def build_step(
    name: str,
    arguments: Any,
    result: str,
    *,
    label: str,
    elapsed_ms: int | None = None,
) -> dict:
    """Digest one completed tool call into the record a research step renders from.

    `result` is the tool's own JSON string, taken before citation handles are
    substituted in, so the tokens it carries are the ones the reader can resolve.
    A payload this module cannot parse is not an error: the step still records what
    ran and with which arguments, which is the part a reader needs most.
    """
    step: dict[str, Any] = {
        "v": STEP_SCHEMA_VERSION,
        "tool": name,
        "label": label,
        "arguments": _compact_arguments(arguments),
    }
    if elapsed_ms is not None:
        step["elapsed_ms"] = elapsed_ms

    try:
        payload = json.loads(result)
    except (TypeError, ValueError):
        payload = None
    if not isinstance(payload, dict):
        step["summary"] = "Result could not be read"
        return step

    # An `error` alongside `candidates` is the ambiguous-reference branch, which is a
    # result worth showing rather than a failure.
    error = payload.get("error")
    if error and not payload.get("candidates"):
        step["error"] = _clip(error, _SNIPPET_CHARS)
        step["summary"] = step["error"]
        if str(error).startswith(_NOT_FOUND):
            asked = _requested_document(step["arguments"])
            if asked:
                step["unmatched"] = asked
        return step

    kind = _payload_kind(name, arguments, payload)
    hits = _hits_for(kind, payload)
    omitted = max(0, len(hits) - _MAX_HITS)
    step["hits"] = hits[:_MAX_HITS]
    if omitted:
        step["omitted"] = omitted
    step["summary"] = _summary(kind, payload, step["hits"], omitted)
    # Written even when empty: `chat_memory` reads its absence as a step from before the
    # field, and guesses from the hits.
    step["read"] = [] if error else _reads(kind, payload)
    # The tool opened the closest thing it had, or nothing: the name asked for is not one
    # the corpus knows, which is worth not asking again.
    if payload.get("resolution_note"):
        asked = _requested_document(step["arguments"])
        if asked:
            step["unmatched"] = asked
    if error:
        step["error"] = _clip(error, _SNIPPET_CHARS)
    # The tool says outright when its own list was cut short, and that outranks
    # anything inferred here: it counts documents this process never saw.
    if payload.get("complete") is False or payload.get("omitted"):
        step["incomplete"] = True
    return step


def failed_step(
    name: str,
    arguments: Any,
    *,
    label: str,
    error: str,
    elapsed_ms: int | None = None,
) -> dict:
    """A step for a tool that raised instead of returning a payload."""
    step: dict[str, Any] = {
        "v": STEP_SCHEMA_VERSION,
        "tool": name,
        "label": label,
        "arguments": _compact_arguments(arguments),
        "error": _clip(error, _SNIPPET_CHARS) or "The tool failed",
    }
    step["summary"] = step["error"]
    if elapsed_ms is not None:
        step["elapsed_ms"] = elapsed_ms
    return step
