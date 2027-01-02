"""What an answer cites: each document once, with the sentence in it that bears the answer out.

Read from the answer and the corpus when someone looks, never stored and never written by a
model. So it works on every saved answer, and a quotation is always the document's own words.
The sentence is found by the words it shares with the sentence that cites it. Where none shares
enough, the document is listed without one: a wrong quotation is worse than no quotation.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterator
from typing import Any

from sqlalchemy.orm import Session

from .citation_pages import _COMMON, TOKEN, _claims, split_label
from .document_structure import PAGE_MARKER_RE
from .identity_aliases import resolve_id
from .models import Attachment, Circular, RegDocument, RegDocumentVersion
from .ocr import machine_read_pages

QUOTE_CHARS = 190
_MIN_TERMS = 3
# Of the claim's words, each counted by how rare it is in the document.
_MIN_SHARE = 0.4

_TERM = re.compile(r"[a-z]{4,}|\d[\d.,]*\d|\d")
_PARAGRAPH = re.compile(r"\n\s*\n")
_SENTENCE = re.compile(r"(?<=[.;:?!])\s+(?=[A-Z(\[“\"])")
_NUMBER_CUT = re.compile(r"\d\W*$|^(?:PKR|USD|US|Rs\.?|No\.?|section|hundred|thousand|million)$", re.IGNORECASE)
# A footnote's number stuck to the start of a clause: "47(6) The quorum".
_NOTE_NUMBER = re.compile(r"^\d{1,3}(?=[(\[])")
# The next item's number left at the end of a clause: "opening of account ii."
_NEXT_ITEM = re.compile(r"\s+(?:[ivx]{1,5}|[a-z]|\d{1,2})[.)]$")
_LEADERS = re.compile(r"\.{5,}|_{5,}")


def _terms(text: str) -> set[str]:
    found = (term.replace(",", "").strip(".") for term in _TERM.findall(text.lower()))
    return {term.rstrip("s") if term.isalpha() else term for term in found if term not in _COMMON}


def _sentences(text: str) -> Iterator[str]:
    for paragraph in _PARAGRAPH.split(text):
        for sentence in _SENTENCE.split(" ".join(paragraph.split())):
            if len(sentence) > 30 and not _LEADERS.search(sentence):
                yield sentence


def _pages(text: str) -> list[tuple[int | None, str]]:
    pieces = PAGE_MARKER_RE.split(text)
    if len(pieces) == 1:
        return [(None, text)]
    return [(int(number), body) for number, body in zip(pieces[1::2], pieces[2::2])]


def _clip(sentence: str, weights: dict[str, float]) -> str:
    """The stretch of a long sentence that holds most of what was looked for."""
    if len(sentence) <= QUOTE_CHARS:
        return sentence
    words = sentence.split(" ")
    best, chosen = -1.0, (0, len(words))
    for start in range(len(words)):
        end, size = start, 0
        while end < len(words) and size + len(words[end]) < QUOTE_CHARS:
            size += len(words[end]) + 1
            end += 1
        score = sum(weights.get(term, 0) for term in _terms(" ".join(words[start:end])))
        if score > best:
            best, chosen = score, (start, end)
        if end == len(words):
            break
    start, end = chosen
    # A cut beside a number would change it: "PKR 10…" for "PKR 10 billion".
    while end < len(words) and _NUMBER_CUT.search(words[end - 1]):
        end += 1
    while start and _NUMBER_CUT.search(words[start - 1]):
        start -= 1
    kept = " ".join(words[start:end])
    return f"{'…' if start else ''}{kept.rstrip(' ,;:-–(') + '…' if end < len(words) else kept}"


def find_quote(text: str, claims: list[str], title: str = "", page: int | None = None) -> dict[str, Any] | None:
    """``{"quote", "page"}`` for the sentence that says what one of the claims says, or None."""
    pages = _pages(text or "")
    if page is not None and any(number == page for number, _ in pages):
        pages = [item for item in pages if item[0] == page]
    heading = _terms(title)
    passages = [
        (number, sentence, terms) for number, body in pages for sentence in _sentences(body)
        # The subject line repeats the title and says nothing more.
        if (terms := _terms(sentence)) - heading
    ]
    best: tuple[float, int | None, str, dict[str, float]] | None = None
    for claim in claims:
        said = _terms(claim)
        weights = {
            term: math.log(1 + len(passages) / max(0.5, sum(term in terms for _, _, terms in passages)))
            for term in said
        }
        total = sum(weights.values())
        for number, sentence, terms in passages:
            shared = said & terms
            weight = sum(weights[term] for term in shared)
            if len(shared) < _MIN_TERMS or weight < _MIN_SHARE * total:
                continue
            # A page-long sentence shares words with everything.
            score = weight / math.sqrt(1 + len(terms) / 25)
            if best is None or score > best[0]:
                best = (score, number, sentence, weights)
    if best is None:
        return None
    _, number, sentence, weights = best
    return {"quote": _clip(_NEXT_ITEM.sub("", _NOTE_NUMBER.sub("", sentence)), weights), "page": number}


def answer_sources(db: Session, answer: str) -> list[dict[str, Any]]:
    """Every document an answer cites, in the order it first cites them."""
    cited: dict[tuple[str, str], dict[str, Any]] = {}
    for match in TOKEN.finditer(answer or ""):
        kind, identifier = match[1], match[2].strip()
        if kind == "circular":
            identifier = resolve_id(db, identifier)
        label, page = split_label((match[3] or "").strip())
        entry = cited.setdefault((kind, identifier), {"label": label, "pages": [], "claims": []})
        if page and page not in entry["pages"]:
            entry["pages"].append(page)
        entry["claims"] += [claim for claim in _claims(answer, match.start(), match.end())
                            if claim not in entry["claims"]]
    described = (_describe(db, kind, identifier, entry) for (kind, identifier), entry in cited.items())
    return [source for source in described if source]


def _describe(db: Session, kind: str, identifier: str, entry: dict[str, Any]) -> dict[str, Any] | None:
    """One source as the page shows it, or None for a document we no longer hold."""
    source: dict[str, Any] = {"kind": kind, "id": identifier, "status": None}
    readable: Any = None
    if kind == "circular":
        circular = db.get(Circular, identifier)
        if circular is None:
            return None
        text, title = circular.content_text, circular.title
        source |= {"label": circular.reference or title, "title": title, "status": circular.status}
    elif kind == "attachment":
        readable = db.get(Attachment, identifier)
        if readable is None:
            return None
        circular = db.get(Circular, readable.circular_id)
        text, title = readable.content_text, circular.title if circular else ""
        source |= {
            "label": readable.filename,
            "title": (circular.reference or title) if circular else None,
            "status": circular.status if circular else None,
        }
    else:
        law = db.get(RegDocument, identifier)
        if law is None:
            return None
        readable = db.query(RegDocumentVersion).filter(
            RegDocumentVersion.document_id == identifier, RegDocumentVersion.is_current == 1,
            RegDocumentVersion.file_type != "manifest",
        ).first()
        text, title = readable.content_text if readable else None, law.title
        source |= {"label": entry["label"] or title, "title": None}

    pages = entry["pages"] or [None]
    found = next(filter(None, (find_quote(text or "", entry["claims"], title or "", page) for page in pages)), None)
    page = found["page"] if found else pages[0]
    return {
        **source,
        "quote": found["quote"] if found else None,
        "page": page,
        # Whatever shows text a model read from a scan says so.
        "machine_read": bool(found and readable and page in machine_read_pages(readable)),
    }
