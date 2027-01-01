"""Which page of a document a citation means, so its link can open there.

Every passage a turn hands the model says which page it is from. The model writes that number
on the handle (``[[a:C8-Annex#15]]``), and it is kept only if this turn, or an earlier answer,
really had that page: a page the model made up would send a reader to the wrong place with
more confidence than no page at all. Where it writes none, `complete` finds the page whose text
the sentence repeats, and leaves the citation alone when that is not clear.

The page travels in the citation's label ("C8-Annex.pdf, p. 15"). The reader sees it, a copied
answer and an export carry it, and the token keeps its form for everything else that reads it.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Iterator
from typing import Any

from .document_structure import PAGE_MARKER_RE

TOKEN = re.compile(r"\[\[(circular|attachment|law):([^\]|\n]*)(?:\|([^\]\n]*))?\]\]")
_LABEL_PAGE = re.compile(r",? p\. (\d{1,4})$")
# A handle as the model writes it with a page: "C8-Annex#15", and near misses ("#p. 15",
# "#<15>", ", page 15"). A slug is letters, digits and hyphens, so anything else ends it.
_SLUG_PAGE = re.compile(r"([A-Za-z0-9-]+)[^A-Za-z0-9-]+(?:p[a-z]*[^A-Za-z0-9]*)?(\d{1,4})(?:\D.*)?", re.IGNORECASE)
_ARGUMENT_PAGE = re.compile(r"(\[\[)?\s*((?:[cal]\s*:\s*)?[A-Za-z0-9-]+)\s*#\D{0,3}(\d{1,4})\D*", re.IGNORECASE)

# One document inside text handed over as prose (`chat_retrieval.build_chat_context`).
_SOURCE = re.compile(rf"^Source: (?P<token>{TOKEN.pattern})\n(?:Full extracted text|Passage):\n", re.MULTILINE)
_CHUNK_PAGE = re.compile(r"\bPage (\d{1,4})\. ")

_SENTENCE_END = re.compile(r"(?<=[.;!?])\s+(?=[A-Z\[(*])|\n+")
_TERM = re.compile(r"[a-z]{4,}|\d[\d.,]*\d|\d")
_WORD = re.compile(r"[a-z0-9]+")
_COMMON = frozenset(
    "that this with from shall must will have been which their these those such under other "
    "than into upon also each when where were they more only very said them there here bank "
    "banks circular regulation regulations page section paragraph annexure attachment".split()
)
# A sentence names a page when it repeats at least this many of the words that tell the
# document's pages apart, and no other page comes near.
_MIN_TERMS = 3
_MARGIN = 1.5
_MIN_SHARE = 0.4


def split_label(label: str) -> tuple[str, int | None]:
    """``"C8-Annex.pdf, p. 15"`` as the document's name and the page."""
    match = _LABEL_PAGE.search(label or "")
    return (label[: match.start()], int(match[1])) if match else (label or "", None)


def split_slug(written: str) -> tuple[str, int | None]:
    """A handle's slug and the page written after it, or the text as it was."""
    match = _SLUG_PAGE.fullmatch(written.strip())
    return (match[1], int(match[2])) if match else (written, None)


def split_argument(written: str) -> tuple[str, int | None]:
    """A handle given to a tool with a page on it, as the handle and the page."""
    match = _ARGUMENT_PAGE.fullmatch(written.strip())
    if not match:
        return written, None
    return (f"[[{match[2]}]]" if match[1] else match[2]), int(match[3])


def _terms(text: str) -> set[str]:
    """The telling words and numbers, and each pair of neighbouring words.

    Pages of one section share its vocabulary, so what tells them apart is how the words
    are put together: "grade c" is on one page where "grade" is on three.
    """
    words = _WORD.findall(text.lower())
    telling = {term.strip(".,") for term in _TERM.findall(text.lower())} - _COMMON
    return telling | {f"{first} {second}" for first, second in zip(words, words[1:])}


class CitationPages:
    """The pages a turn has had in front of it, and the text that was on each."""

    def __init__(self) -> None:
        self._text: dict[tuple[str, str], dict[int, str]] = {}
        # An annexure's circular, for a citation that names the letter but means the annexure.
        self._annexures: dict[str, dict[str, str]] = {}

    def add(self, kind: str, identifier: str, page: Any, text: str = "") -> None:
        if isinstance(page, int) and not isinstance(page, bool):
            pages = self._text.setdefault((kind, identifier), {})
            pages[page] = f"{pages.get(page, '')} {text}".strip()

    def has(self, kind: str, identifier: str, page: int) -> bool:
        return page in self._text.get((kind, identifier), {})

    def annexure(self, circular_id: str, page: int) -> tuple[str, str] | None:
        """The one annexure of a circular that this page was read from: its id and name."""
        found = [
            (identifier, name) for identifier, name in self._annexures.get(circular_id, {}).items()
            if self.has("attachment", identifier, page)
        ]
        return found[0] if len(found) == 1 else None

    # -- reading what the model was given --------------------------------------

    def read(self, given: str | None) -> None:
        """Take the pages from a tool result, or from context handed over as prose."""
        try:
            payload = json.loads(given or "")
        except (TypeError, ValueError):
            self._read_prose(given or "")
        else:
            self._read_payload(payload, None, None)

    def _read_payload(self, node: Any, cited: tuple | None, circular: str | None) -> None:
        if isinstance(node, list):
            for item in node:
                self._read_payload(item, cited, circular)
            return
        if not isinstance(node, dict):
            return
        own = TOKEN.fullmatch(str(node.get("citation") or ""))
        if own:
            cited = own.groups()
            if own[1] == "circular":
                circular = own[2]
        annexure = TOKEN.fullmatch(str(node.get("attachment_citation") or ""))
        if annexure:
            cited = annexure.groups()
        if isinstance(node.get("passage"), str) and cited:
            self._read_source(cited, node["passage"], node.get("page"), circular)
        for key, value in node.items():
            if isinstance(value, (dict, list)):
                self._read_payload(value, cited, circular)
            elif key == "document_context" and isinstance(value, str):
                self._read_prose(value, circular)

    def _read_prose(self, text: str, circular: str | None = None) -> None:
        starts = list(_SOURCE.finditer(text))
        for index, match in enumerate(starts):
            end = starts[index + 1].start() if index + 1 < len(starts) else len(text)
            body = text[match.end() : end]
            token = TOKEN.fullmatch(match["token"]).groups()
            pieces = PAGE_MARKER_RE.split(body)
            if len(pieces) > 1:  # A whole document, with a marker above each page.
                for number, page_text in zip(pieces[1::2], pieces[2::2]):
                    self._read_source(token, page_text, int(number), circular)
            else:
                page = _CHUNK_PAGE.search(body[:300])
                self._read_source(token, body, int(page[1]) if page else None, circular)

    def _read_source(self, token: tuple, text: str, page: Any, circular: str | None) -> None:
        kind, identifier, label = token[0], token[1].strip(), (token[2] or "").strip()
        self.add(kind, identifier, page, text)
        if kind == "attachment" and circular:
            self._annexures.setdefault(circular, {})[identifier] = label

    # -- citations the model gave no page --------------------------------------

    def complete(self, answer: str) -> str:
        """Add the page to each citation of an annexure or law that lacks one, where it is clear."""
        pieces, cursor = [], 0
        for match in TOKEN.finditer(answer or ""):
            kind, identifier, label = match[1], match[2].strip(), (match[3] or "").strip()
            pages = self._text.get((kind, identifier))
            if kind == "circular" or not pages or not label or split_label(label)[1]:
                continue
            page = self.page_for(pages, _claims(answer, match.start(), match.end()))
            if page:
                pieces += [answer[cursor : match.start()], f"[[{kind}:{identifier}|{label}, p. {page}]]"]
                cursor = match.end()
        return "".join([*pieces, (answer or "")[cursor:]])

    @staticmethod
    def page_for(pages: dict[int, str], claims: Iterator[str]) -> int | None:
        """The page a sentence repeats, trying the sentence before asking a wider one."""
        if len(pages) == 1:
            return next(iter(pages))
        on_page = {page: _terms(text) for page, text in pages.items()}
        for claim in claims:
            scores: list[tuple[float, int, int]] = []
            said = _terms(claim)
            wanted = {
                term: math.log(len(pages) / found) for term in said
                if (found := sum(term in terms for terms in on_page.values()))
            }
            for page, terms in on_page.items():
                shared = [weight for term, weight in wanted.items() if weight and term in terms]
                scores.append((sum(shared), len(shared), page))
            scores.sort(reverse=True)
            (best, count, page), (second, _, _) = scores[0], scores[1]
            repeated = len(said & on_page[page]) / max(1, len(said))
            if count >= _MIN_TERMS and best >= _MARGIN * second and repeated >= _MIN_SHARE:
                return page
        return None


def _claims(answer: str, start: int, end: int) -> Iterator[str]:
    """The sentence a citation stands in, then that sentence with the one before it."""
    bounds = [0, *(match.end() for match in _SENTENCE_END.finditer(answer)), len(answer)]
    index = max(i for i, bound in enumerate(bounds[:-1]) if bound <= start)
    stop = next(bound for bound in bounds[index + 1 :] if bound >= end)
    yield TOKEN.sub(" ", answer[bounds[index] : stop])
    yield TOKEN.sub(" ", answer[bounds[max(0, index - 1)] : stop])
