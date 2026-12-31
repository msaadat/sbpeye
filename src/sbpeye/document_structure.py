"""Read a regulation's structure: headings, numbered clauses, paragraphs and tables.

Two readers produce the same `Element` stream. `pdf_elements` takes the regions PyMuPDF
finds on each page; `text_elements` takes text we already hold (a circular's body, an HTML
law). `read_passages` then works out which heading and which clause numbers each piece sits
under. `checklist.py` turns the result into citable `ReferenceUnit`s.

Nothing here reads scanned pages. `unreadable_pages` names them, so a checklist can say
what it did not see; `ocr.py` has a model read them, and `transcribed_elements` takes its answer.
"""

from __future__ import annotations

import html
import re
from collections import Counter
from dataclasses import dataclass, field
from itertools import groupby
from pathlib import Path

from .pdf import open_pdf

PAGE_MARKER_RE = re.compile(r"(?m)^\[\[SBPEYE_PAGE:(\d+)\]\]\s*$")

# Left edges closer than this (points) are the same indent.
INDENT_TOLERANCE = 12.0
# One space of indentation in plain text, in the same unit.
_TEXT_INDENT = 8.0
# Fewer than this and a page has no text to speak of.
MIN_PAGE_CHARACTERS = 20
_TITLE_LEVEL = 9

_ROMAN = r"(?=[ivxl])(?:xl|l?x{0,3})(?:ix|iv|v?i{0,3})"
_MARKER_RE = re.compile(
    r"^("
    r"\d{1,3}(?:\.\d{1,3})*(?:\([A-Za-z0-9]{1,5}\))+"  # 2.3(a)
    r"|\d{1,3}(?:\.\d{1,3})+\.?(?=\s+[A-Z(\"'“‘])"  # 2.3 Title, but not "2.5 percent"
    r"|\d{1,3}(?:\.\d{1,3})*[.)]|\d{1,3}[A-Z]\.|\(\d{1,3}\)"  # 1.  1)  4A.  (1)
    rf"|\((?:[A-Za-z]|([a-z])\2|{_ROMAN}|{_ROMAN.upper()})\)"  # (a)  (aa)  (iv)
    rf"|(?:[A-Za-z]|{_ROMAN}|{_ROMAN.upper()})[.)]"  # a)  iv.
    r")\s+(?=\S)"
    r"|^(\d{1,3}\))(?=[A-Z][a-z])"  # "10)In case", with the space left out
)
# "REGULATION R-2", "Chapter 12": a numbered instrument, which outranks numbered headings.
_NAMED_RE = re.compile(
    r"^(chapter|regulation|section|article)\b[\s:–—-]*(?:[A-Z]{1,2}\s*[–—-]?\s*)?\d+[A-Z]?\b", re.IGNORECASE
)
_BULLET_RE = re.compile(r"^[-*•▪●➢]\s+")
_PART_WORD = r"(?i:appendix|annex(?:ure)?|schedule|part)"
_PART_RE = re.compile(rf"^{_PART_WORD}\b")
# A part label standing alone: "ANNEXURE-A", "Annex II", "Schedule I - Fees".
_PART_LABEL_RE = re.compile(
    rf"^{_PART_WORD}[\s:–—-]*(?:[A-Z0-9]{{1,5}}|[a-z])(?:[-/.]?\(?[A-Za-z0-9]{{1,3}}\)?)?"
    r"\s*(?:[:–—-]\s*\S.*)?$"
)
_OBLIGATION_RE = re.compile(r"\b(?:shall|must|should)\b", re.IGNORECASE)
_DIRECTIVE_RE = re.compile(
    r"\b(?:shall|must|should|may|required|prohibited|ensure)\b", re.IGNORECASE
)
_SENTENCE_RE = re.compile(r"\b(?:shall|must|should|may|will|is|are|be|has|have)\b", re.IGNORECASE)
# A line of a table of contents: dot leaders, then a page number.
_CONTENTS_RE = re.compile(r"(?:\.{5,}|(?:\. ){5,})\s*\d{1,3}\s*\|?\s*$")
_CONTENTS_HEADING_RE = re.compile(r"^(?:table\s+of\s+)?contents$", re.IGNORECASE)
_PAGE_NUMBER_RE = re.compile(r"^(?:page)?[\s|]*\d{1,4}(?:\s*(?:of|/|\|)\s*\d{1,4})?$", re.IGNORECASE)
# Opening pages. What follows them is not part of them.
_FRONT_MATTER_RE = re.compile(r"^(?:preface|foreword|disclaimer|the team|acronyms|abbreviations)\W*$", re.IGNORECASE)
_LETTER_OPENING_RE = re.compile(
    r"^(?:\[?on\s+(?:the\s+)?letter\s*head|dear\s+(?:sir|madam)|regards|yours\s+(?:truly|faithfully))\b",
    re.IGNORECASE,
)


@dataclass
class Element:
    """One region of a document, in reading order."""

    kind: str  # heading | text | table
    text: str
    page: int | None = None
    left: float = 0.0
    level: int = 1


@dataclass
class Passage:
    """A paragraph, clause or table with the headings and clause numbers above it."""

    text: str
    kind: str
    heading_path: list[str]
    markers: list[str]
    page_start: int | None
    page_end: int | None


@dataclass
class _Heading:
    style: str
    level: int
    text: str
    page: int | None
    value: str = ""
    used: bool = False


@dataclass
class _Marker:
    style: str
    value: str
    left: float


@dataclass
class _Reader:
    headings: list[_Heading] = field(default_factory=list)
    markers: list[_Marker] = field(default_factory=list)
    passages: list[Passage] = field(default_factory=list)
    # The paragraph still being read, if the next element might continue it.
    open: Passage | None = None


def _marker_of(match: re.Match) -> str:
    return match.group(1) or match.group(match.lastindex)


def is_part_heading(text: str) -> bool:
    """True for a heading that starts an annexure, appendix, schedule or part."""
    return bool(_PART_RE.match(text.strip()))


# ----------------------------------------------------------------------- PDF pages


def _plain(markdown: str) -> str:
    """Markdown from PyMuPDF4LLM as plain text, on one line."""
    text = re.sub(r"<sup>[\s*_]*\d{1,3}[\s*_]*</sup>", "", markdown)  # footnote numbers
    text = re.sub(r"~~\d{1,3}~~", "", text)
    text = re.sub(r"<!--.*?-->|-{3,} (?:Start|End) of picture text -{3,}", " ", text)
    text = re.sub(r"\*\*==>.*?<==\*\*", " ", text)
    text = re.sub(r"<br\s*/?>", " ", text)
    text = re.sub(r"</?(?:u|mark|sup|sub|b|i)>", "", text)
    text = text.replace("**", "")
    text = re.sub(r"(?<!\\)\[([^\[\]]*)\]\((?:https?:|mailto:|www\.)[^\s)]*\)", r"\1", text)
    # Emphasis only: a run of underscores is a blank to fill in on a form.
    text = re.sub(r"(?<![\w_\\])_(?=[^\s_])([^_]+?)(?<=[^\s_])_(?![\w_])", r"\1", text)
    text = re.sub(r"\\([\\_*#|`~\[\]])", r"\1", text)
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def _mend_split_cells(row: list[str], words: set[str]) -> list[str]:
    """Rejoin a heading that spans columns and was cut where they meet.

    "For single obligor" over two columns arrives as "For singl" and "e obligor". The page's
    own word list says which cuts fall inside a word. The spare columns are left empty.
    """
    mended: list[str] = []
    start = 0  # the cell the current run of joins began in
    for index, cell in enumerate(row):
        upper = re.split(r"<br\s*/?>", row[index - 1]) if index else []
        lower = re.split(r"<br\s*/?>", cell)

        def cut(before: str, after: str) -> bool:
            tail, head = re.search(r"[^\W\d_]+$", _plain(before)), re.match(r"[^\W\d_]+", _plain(after))
            if not tail or not head:
                return False
            tail, head = tail.group().casefold(), head.group().casefold()
            return tail + head in words and not (tail in words and head in words)

        if index and len(upper) == len(lower) and any(map(cut, upper, lower)):
            joined = re.split(r"<br\s*/?>", mended[start])
            mended[start] = "<br>".join(
                f"{have}{'' if cut(before, after) else ' '}{after}"
                for have, before, after in zip(joined, upper, lower)
            )
            mended.append("")
        else:
            start = index
            mended.append(cell)
    return mended


def _table_elements(
    markdown: str, page: int | None, left: float, words: set[str] | None = None
) -> list[Element]:
    rows = [line.strip() for line in markdown.splitlines() if line.strip()]
    if sum(bool(_CONTENTS_RE.search(row)) for row in rows) * 2 > len(rows):
        return []
    # One pipe off each end: an empty first cell is a column, and a row that continues the
    # one above has several.
    cells = [re.split(r"(?<!\\)\|", row.removeprefix("|").removesuffix("|")) for row in rows]
    if words:
        cells = [_mend_split_cells(row, words) for row in cells]
    cells = [[_plain(cell) for cell in row] for row in cells]
    content = [row for row in cells if not all(re.fullmatch(r":?-+:?|", c) for c in row)]
    if not content:
        return []
    width = max(map(len, content))
    filled = [i for i in range(width) if any(i < len(row) and row[i] for row in content)]
    content = [[row[i] for i in filled if i < len(row)] for row in content]
    if all(len(row) == 1 for row in content):
        # One column is a box drawn round ordinary text.
        return [Element("text", row[0], page, left) for row in content]
    lines = ["| " + " | ".join(row) + " |" for row in content]
    lines.insert(1, "|" + " --- |" * len(content[0]))
    return [Element("table", "\n".join(lines), page, left)]


def _split_run_on_items(text: str) -> list[str]:
    """Separate "as follows: a) First b) Second", which a layout can read as one item."""
    opened = re.search(r":\s(?=(?:\(?a\)|\(?i\))\s+[A-Z])", text)
    if opened:
        return [text[:opened.start() + 1], *_split_run_on_items(text[opened.end():])]
    match = _MARKER_RE.match(text)
    if not match or not _marker_of(match).endswith(")"):
        return [text]
    marker = _marker_of(match)
    following = _successor(marker.strip("()"))
    if not following:
        return [text]
    opening = r"\(" if marker.startswith("(") else ""
    split = re.search(rf"\s(?={opening}{re.escape(following)}\)\s+[A-Z])", text)
    if not split:
        return [text]
    return [text[:split.start()], *_split_run_on_items(text[split.end():])]


def _words(text: str) -> list[str]:
    return re.findall(r"[^\W_]+", text.casefold())


def _missed_blocks(page, markdown: str) -> list[tuple[float, float, str]]:
    """Text on a page that the layout left out, as (top, left, text).

    It happens inside nested tables, and without a word: BPRD Circular 04 of 2025's Key Fact
    Statement lost its "Unclaimed Deposits" paragraph. Three-word runs are compared because
    a table legitimately reorders its lines.
    """
    kept = _words(_plain(markdown))
    runs = set(zip(kept, kept[1:], kept[2:]))
    joined = "".join(kept)

    def missing(text: str, least: int) -> bool:
        words = _words(text)
        if len(words) < least or "".join(words) in joined:
            return False
        text_runs = list(zip(words, words[1:], words[2:]))
        return sum(run in runs for run in text_runs) < len(text_runs) * 0.4

    missed = []
    for left, top, _, _, text, *_ in page.get_text("blocks"):
        # A paragraph can be cut part-way, so a line that imposes something counts alone.
        duties = [line for line in text.splitlines() if _DIRECTIVE_RE.search(line)]
        if missing(text, 6) or any(missing(line, 4) for line in duties):
            missed.append((top, left, re.sub(r"\s+", " ", text).strip()))
    return missed


def pdf_elements(path: Path) -> list[Element]:
    """Regions of a PDF with a text layer. Image-only pages contribute nothing."""
    import pymupdf4llm

    with open_pdf(path) as pdf:
        pages = pymupdf4llm.to_markdown(
            pdf, page_chunks=True, use_ocr=False, show_progress=False
        )
        missed = [_missed_blocks(page, chunk["text"]) for page, chunk in zip(pdf, pages)]
        page_words = [set(_words(page.get_text())) for page in pdf]

    regions: list[tuple[int, str, str, float]] = []
    for index, page in enumerate(pages, start=1):
        number = int(page["metadata"].get("page_number") or index)
        boxes = page.get("page_boxes") or []
        if not boxes and page["text"].strip():
            raise ValueError(f"No layout was returned for page {number}.")
        found = []
        for box in boxes:
            start, end = box["pos"]
            left, top = float(box["bbox"][0]), float(box["bbox"][1])
            found.append((top, (number, box["class"], page["text"][start:end], left)))
        for top, left, text in missed[index - 1]:
            after = [i for i, (region_top, _) in enumerate(found) if region_top <= top]
            found.insert(after[-1] + 1 if after else 0, (top, (number, "text", text, left)))
        regions.extend(region for _, region in found)

    margin_classes = {"page-header", "page-footer", "footnote", "caption"}
    margin_counts = Counter(
        _plain(text).casefold() for _, kind, text, _ in regions if kind in margin_classes
    )
    elements: list[Element] = []
    for index, (number, kind, markdown, left) in enumerate(regions):
        if kind == "table":
            elements.extend(_table_elements(markdown, number, left, page_words[number - 1]))
            continue
        text = _plain(re.sub(r"^\s*#+\s*", "", markdown))
        if not text:
            continue
        if kind in margin_classes:
            if _PART_LABEL_RE.match(text):
                # SBP prints "ANNEXURE-A" in the header of the annexure's own pages.
                elements.append(Element("heading", text, number, left, 0))
            elif kind == "page-header" and margin_counts[text.casefold()] == 1 and (
                _NAMED_RE.match(text)
                or (index and regions[index - 1][:2] == (number, kind) and elements
                    and elements[-1].kind == "heading" and _NAMED_RE.match(elements[-1].text))
            ):
                # "REGULATION R-8" and its title, taken for a running head at the top of a page.
                elements.append(Element("heading", text, number, left, 1))
            elif _DIRECTIVE_RE.search(text) and margin_counts[text.casefold()] == 1:
                # A footnote that imposes something, or body text read as a margin.
                elements.append(Element("text", text, number, left))
            continue
        if kind == "title":
            # The document's own name. Every citation already carries it, so it sits below
            # any real heading instead of heading them all.
            elements.append(Element("heading", text, number, left, _TITLE_LEVEL))
            continue
        if kind == "section-header":
            hashes = re.match(r"\s*(#+)", markdown)
            elements.append(Element("heading", text, number, left, len(hashes.group(1)) if hashes else 1))
            continue
        # Hard breaks inside a region are separate lines of a form or address block.
        text = _BULLET_RE.sub("", text)
        elements.extend(
            Element("text", item, number, left) for item in _split_run_on_items(text)
        )
    return elements


def unreadable_pages(path: Path) -> list[int]:
    """Pages that show something but hold no text: scans, mostly."""
    unreadable = []
    with open_pdf(path) as pdf:
        for number, page in enumerate(pdf, start=1):
            characters = len(re.findall(r"\w", page.get_text()))
            # A divider page is a word and a border; a scan is a picture, or outlines alone.
            if (characters < MIN_PAGE_CHARACTERS and page.get_images()) or (
                not characters and page.get_drawings()
            ):
                unreadable.append(number)
    return unreadable


# ---------------------------------------------------------------------- plain text


def _looks_like_heading(line: str) -> bool:
    """Judge a line on its own, for text that carries no layout."""
    if len(line) > 90 or line[-1] in ".;,:" or _OBLIGATION_RE.search(line):
        return False
    marker = _MARKER_RE.match(line)
    body = line[marker.end():] if marker else line
    words = re.findall(r"[^\W\d_][\w'’-]*", body)
    if not words or len(words) > 12 or re.search(r"_{3,}|\d{3}", body):
        return False
    if marker:
        # "4.4.3 Internal Controls" is a heading; "a) Scrutiny of documents" is an item.
        long_words = [word for word in words if len(word) > 3]
        return bool(re.match(r"[\dIVXA-Z]", line)) and bool(long_words) and all(
            word[0].isupper() for word in long_words
        )
    return len(words) > 1 and body == body.upper() and sum(map(len, words)) > 5


def text_elements(text: str) -> list[Element]:
    """Paragraphs of text held without its layout, page-aware when it carries markers."""
    pieces = PAGE_MARKER_RE.split(text)
    pages: list[tuple[int | None, str]] = [(None, pieces[0])]
    pages += [(int(pieces[i]), pieces[i + 1]) for i in range(1, len(pieces), 2)]

    elements: list[Element] = []
    for number, page in pages:
        lines = page.splitlines()
        width = max((len(line.strip()) for line in lines), default=0)
        paragraph: Element | None = None
        previous = ""
        for raw in lines:
            line = re.sub(r"\s+", " ", raw).strip()
            if not line:
                paragraph = None
                continue
            if number is not None and _PAGE_NUMBER_RE.match(line) or _CONTENTS_RE.search(line):
                continue
            left = (len(raw) - len(raw.lstrip())) * _TEXT_INDENT
            hashes = re.match(r"(#+)\s+(?=\S)", line)
            if hashes or _PART_LABEL_RE.match(line) or _looks_like_heading(line):
                level = len(hashes.group(1)) if hashes else 1
                elements.append(Element("heading", line[hashes.end():] if hashes else line, number, left, level))
                paragraph = None
                continue
            bullet = _BULLET_RE.match(line)
            line = _BULLET_RE.sub("", line)
            # Extracted PDF text has no blank lines: a short line that ends a sentence
            # is the end of its paragraph.
            ended = paragraph is not None and number is not None and (
                paragraph.text[-1] in ".:;" and len(previous) < width * 0.75
            )
            if paragraph is None or ended or bullet or _MARKER_RE.match(line):
                paragraph = Element("text", line, number, left)
                elements.append(paragraph)
            else:
                paragraph.text += f" {line}"
            previous = line
    return elements


def transcribed_elements(text: str, page: int) -> list[Element]:
    """Regions of one scanned page as a model wrote it down: plain lines and Markdown tables."""
    elements: list[Element] = []
    for is_table, lines in groupby(text.splitlines(), key=lambda line: line.lstrip().startswith("|")):
        block = "\n".join(lines)
        elements += (_table_elements(block, page, 0.0) if is_table
                     else text_elements(f"[[SBPEYE_PAGE:{page}]]\n{block}"))
    return elements


# ------------------------------------------------------------------ clause numbers


def _roman_value(value: str) -> int:
    digits = {"i": 1, "v": 5, "x": 10, "l": 50}
    total = 0
    for char, following in zip(value.lower(), value.lower()[1:] + " "):
        amount = digits[char]
        total += -amount if digits.get(following, 0) > amount else amount
    return total


def _to_roman(number: int) -> str:
    result = ""
    for amount, numeral in ((50, "l"), (40, "xl"), (10, "x"), (9, "ix"), (5, "v"), (4, "iv"), (1, "i")):
        while number >= amount:
            result, number = result + numeral, number - amount
    return result


def _is_roman(value: str) -> bool:
    return bool(value) and bool(re.fullmatch(_ROMAN, value.lower()))


def _follows(previous: str, value: str, roman: bool = False) -> bool:
    """Whether `value` is the next number after `previous`: 11, 11A, 12."""
    before = re.fullmatch(r"(\d+)([A-Z]?)", previous)
    after = re.fullmatch(r"(\d+)([A-Z]?)", value)
    if before and after:
        step = int(after.group(1)) - int(before.group(1))
        return step == 1 or (step == 0 and after.group(2) > before.group(2))
    return _successor(previous, roman) == value


def _successor(value: str, roman: bool = False) -> str:
    if value.isdigit():
        return str(int(value) + 1)
    if roman or (len(value) > 1 and _is_roman(value)):
        following = _to_roman(_roman_value(value) + 1)
        return following.upper() if value.isupper() else following
    if len(value) == 1 and value.lower() not in {"z", ""}:
        return chr(ord(value) + 1)
    return ""


def clean_marker(marker: str) -> str:
    value = marker.strip()
    # "(a)" and "2.3(a)" keep their brackets; "a)" and "2." lose their punctuation.
    return value if "(" in value else value.rstrip(".):")


def expand_marker(marker: str) -> list[str]:
    """Split a compound clause number: "2.3(a)" is clause 2, sub-clause 3, item (a)."""
    if re.fullmatch(r"\d+(?:\.\d+)+", marker):
        return marker.split(".")
    match = re.fullmatch(r"(\d+(?:\.\d+)*)((?:\([A-Za-z0-9]+\))+)", marker)
    if match:
        return [*_marker_of(match).split("."), *re.findall(r"\([^)]+\)", match.group(2))]
    return [marker]


def _marker_style(marker: str, left: float, stack: list[_Marker]) -> str:
    """Which list a number belongs to: "(a)", "a)" and "(i)" are three different ones."""
    core = marker.strip("().")
    wrapping = "(" if marker.startswith("(") else marker[-1] if marker[-1] in ".)" else "."
    if core[0].isdigit():
        return f"{wrapping}1"
    letter, roman = (("A", "I") if core.isupper() else ("a", "i"))
    if not _is_roman(core):
        return wrapping + letter
    if len(core) > 1:
        return wrapping + roman
    # A lone i, v or x is a letter only when it carries on a lettered list: (h), (i).
    continues = any(
        entry.style == wrapping + letter
        and _successor(entry.value.strip("()")) == core
        and left <= entry.left + INDENT_TOLERANCE
        for entry in stack
    )
    return wrapping + (letter if continues else roman)


def _place_marker(marker: str, left: float, stack: list[_Marker]) -> None:
    """Update `stack` so it reads as the path down to `marker`."""
    parts = expand_marker(clean_marker(marker))
    if len(parts) > 1:
        # The number states its own path, whatever came before it.
        stack[:] = [
            _Marker(f"#{depth}", part, left) for depth, part in enumerate(parts)
        ]
        return

    value = parts[0]
    style = _marker_style(marker, left, stack)
    same_list = [i for i in range(len(stack) - 1, -1, -1) if stack[i].style == style]
    follows = [
        i for i in same_list
        if _follows(stack[i].value.strip("()"), value.strip("()"), roman=style[-1] in "iI")
    ]
    # The next number at the same indent, else the next number anywhere (a page's margin
    # can move), else a list starting again no deeper than before.
    index = next(
        (i for i in follows if abs(stack[i].left - left) <= INDENT_TOLERANCE),
        follows[0] if follows else next(
            (i for i in same_list if left <= stack[i].left + INDENT_TOLERANCE), None
        ),
    )
    if index is not None:
        del stack[index:]
        stack.append(_Marker(style, value, left))
        return
    while stack and (
        stack[-1].left > left + INDENT_TOLERANCE
        # A plain number no deeper than a lettered item is not part of it.
        or (style[-1] == "1" and stack[-1].style[-1] in "ai" and left <= stack[-1].left + INDENT_TOLERANCE)
    ):
        stack.pop()
    stack.append(_Marker(style, value, left))


# ------------------------------------------------------------------------ headings


def _heading_style(text: str, headings: list[_Heading]) -> tuple[str, str]:
    """The series a heading belongs to, and its number in that series."""
    if is_part_heading(text):
        return "part", ""
    if named := _NAMED_RE.match(text):
        return ("chapter" if named.group(1).lower() == "chapter" else "named"), ""
    match = _MARKER_RE.match(text)
    if not match:
        return "plain", ""
    marker = _marker_of(match)
    value = marker.strip("().")
    if "." in value:
        return f"decimal{value.count('.')}", value
    numbered = [_Marker(h.style, h.value, 0) for h in headings if h.value]
    return _marker_style(marker, 0, numbered), value


def _first_displaced(headings: list[_Heading], style: str, value: str, level: int) -> int:
    """Index of the first open heading that a new one closes."""
    if style != "plain":
        # The next in a series ends the last one, and stays under whatever headed both.
        for index, heading in enumerate(headings):
            if heading.style == style:
                return index
    last = len(headings) - 1
    for index, heading in enumerate(headings):
        if heading.style in {"part", "title"}:
            continue
        if style == "chapter" or heading.style == style != "plain":
            return index
        if heading.style == "plain":
            introduces = (
                # "GENERAL CONDITIONS" set directly above "1. Scope" heads that series.
                index == last and not heading.used and level < _TITLE_LEVEL
                and heading.level < _TITLE_LEVEL and style != "plain"
                and (style == "named" or value in {"1", "A", "a", "I", "i"})
            )
            if heading.level >= level and not introduces:
                return index
        elif heading.style in {"chapter", "named"}:
            if (style == "plain" and heading.level > level) or (style == "named" and heading.style == "named"):
                return index
        elif style in {"plain", "named"}:
            if style == "named" and index == last and not heading.used:
                continue  # "C) REGULATIONS" set directly above "REGULATION 1"
            if style == "named" or heading.level >= level:
                return index
        elif heading.style.startswith("decimal") and (
            (style.startswith("decimal") and heading.style > style) or style[-1] == "1"
        ):
            return index
        elif heading.style[-1] in "ai" and style[-1] not in "ai":
            return index  # "13." after "12. > ii)" is not inside ii)
    return len(headings)


def _path(reader: _Reader) -> list[str]:
    return [heading.text for heading in reader.headings]


def _close(reader: _Reader) -> None:
    if reader.open is not None and re.search(r"\w", reader.open.text):
        reader.passages.append(reader.open)
        for heading in reader.headings:
            heading.used = True
    reader.open = None


def _drop_headings(reader: _Reader, start: int) -> None:
    """Leave the headings from `start` down, keeping the text of any that led nowhere.

    A "heading" with nothing under it was a list entry or a line of a form.
    """
    dropped = reader.headings[start:]
    del reader.headings[start:]
    for heading in dropped:
        if not heading.used:
            reader.open = Passage(heading.text, "text", _path(reader), [], heading.page, heading.page)
            _close(reader)


def _add_heading(reader: _Reader, element: Element) -> None:
    text = element.text
    headings = reader.headings
    style, value = _heading_style(text, headings)
    if style == "part":
        if headings and headings[0].text.casefold() == text.casefold():
            return  # the same annexure's label, repeated on its next page
        _close(reader)
        _drop_headings(reader, 0)
        reader.markers.clear()
        headings.append(_Heading("part", 0, text, element.page))
        return

    _close(reader)
    reader.markers.clear()
    if style == "plain" and headings and not headings[-1].used:
        last = headings[-1]
        if last.style == "part":
            # Directly under "ANNEXURE-A": the annexure's own title. It governs all of it,
            # so only the next part ends it.
            headings.append(_Heading("title", 0, text, element.page))
            return
        bare = _NAMED_RE.match(last.text)
        if len(last.text) + len(text) < 200 and (
            last.style == "title"
            or (last.style == "plain" and last.level == element.level)
            or (bare and not re.search(r"\w", last.text[bare.end():]))  # "REGULATION R-1"
        ):
            last.text = f"{last.text} {text}"  # one heading set on two lines
            return

    start = _first_displaced(headings, style, value, element.level)
    _drop_headings(reader, start)
    headings.append(_Heading(style, element.level, text, element.page, value))


def _continues_clauses(reader: _Reader, marker: str) -> bool:
    value = marker.strip("().")
    return any(
        _follows(entry.value.strip("()"), value, roman=entry.style[-1] in "iI")
        for entry in reader.markers
    )


def _resumes_headings(reader: _Reader, marker: str) -> bool:
    """Close the headings that a numbered clause comes after.

    Regulations mix the two: "1." and "2." are headed sections and "3." is a paragraph. It is
    clause 3 of the regulation, not a clause of section 2.
    """
    style, value = _heading_style(f"{marker} x", reader.headings)
    for index, heading in enumerate(reader.headings):
        if value and heading.style == style and heading.used and _follows(
            heading.value, value, roman=style[-1] in "iI"
        ):
            _drop_headings(reader, index)
            reader.markers.clear()
            return True
    return False


# ------------------------------------------------------------------------- reading


def _continues(previous: Passage, element: Element) -> bool:
    """Whether `element` is the rest of a sentence a page or column break cut."""
    if previous.kind != "text" or previous.text[-1] in ".:;!?":
        return False
    return element.text[0].islower() or (
        element.page != previous.page_end and previous.text[-1] in ",&-"
    )


def read_passages(elements: list[Element]) -> list[Passage]:
    reader = _Reader()
    for element in elements:
        text = element.text.strip()
        if element.kind == "heading":
            text = text.lstrip(": ")
        if not text or _CONTENTS_HEADING_RE.match(text):
            continue
        kind = element.kind
        if kind == "text" and _PART_LABEL_RE.match(text) and len(text) <= 90 and not _OBLIGATION_RE.search(text):
            kind = "heading"
        elif kind == "heading" and (
            _OBLIGATION_RE.search(text) or len(text.split()) > 25 or _LETTER_OPENING_RE.match(text)
        ):
            kind = "text"  # bold or centred, but it says something

        if kind == "heading":
            level = _TITLE_LEVEL if _FRONT_MATTER_RE.match(text) else element.level
            _add_heading(reader, Element("heading", text, element.page, element.left, level))
            continue
        if kind == "table":
            _close(reader)
            reader.open = Passage(text, "table", _path(reader), [], element.page, element.page)
            _close(reader)
            continue

        marker = _MARKER_RE.match(text)
        if marker is None and reader.open is not None and _continues(reader.open, element):
            reader.open.text = f"{reader.open.text} {text}"
            reader.open.page_end = element.page
            continue
        _close(reader)
        markers: list[str] = []
        if (
            marker
            and not _continues_clauses(reader, _marker_of(marker))
            and _resumes_headings(reader, _marker_of(marker))
        ):
            if len(text.split()) <= 25 and not _SENTENCE_RE.search(text):
                _add_heading(reader, Element("heading", text, element.page, element.left, element.level))
                continue
        if marker:
            _place_marker(_marker_of(marker), element.left, reader.markers)
            markers = [entry.value for entry in reader.markers]
        reader.open = Passage(text, "text", _path(reader), markers, element.page, element.page)
    _close(reader)
    _drop_headings(reader, 0)
    return reader.passages
