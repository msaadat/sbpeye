"""Text of scanned pages, read by a vision model and kept.

A scanned page has no text layer, so extraction leaves its page marker with nothing under it.
`read_scans` sends a picture of each such page to the model chosen in Settings and puts the
answer under that marker in `content_text`, where search, chat and the checklist find it like
any other text. The answers are kept in `ocr_pages` by the file's hash: extracting the same
file again puts them back (`with_stored_pages`) and pays for nothing.

`ocr_state` on the document says which pages were read this way. A model can misread a figure,
so whatever shows the text can say where it came from.
"""

import hashlib
import json
import logging
import re
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor, as_completed
from itertools import islice
from pathlib import Path
from typing import Any

from .document_structure import MIN_PAGE_CHARACTERS, PAGE_MARKER_RE
from .models import OcrPage
from .pdf import open_pdf

_WORKERS = 4
_DPI = 150
# Longest side of the picture. An A3 page fits at full resolution; a poster is scaled down.
_MAX_PIXELS = 2500

MACHINE_READ_NOTE = (
    "Read from a scan by an AI model, which can misread figures. "
    "Say so if you rely on a figure or date from it."
)
NO_MODEL = "Choose a model for scanned pages in Settings, under AI provider, first."


class ProviderRefused(RuntimeError):
    """The provider turned the request down, and would turn down the next one too."""


# ------------------------------------------------------------------- page markers


def _split(text: str | None) -> tuple[str, dict[int, str]]:
    pieces = PAGE_MARKER_RE.split(text or "")
    return pieces[0], {int(pieces[i]): pieces[i + 1] for i in range(1, len(pieces), 2)}


def _wordless(body: str) -> bool:
    return sum(1 for _ in islice(re.finditer(r"\w", body), MIN_PAGE_CHARACTERS)) < MIN_PAGE_CHARACTERS


def _wordless_pages(text: str | None) -> list[int]:
    return [number for number, body in _split(text)[1].items() if _wordless(body)]


def _with_pages(text: str, readings: dict[int, str]) -> str:
    before, pages = _split(text)
    parts = [before.strip()] if before.strip() else []
    parts += [f"[[SBPEYE_PAGE:{number}]]\n{readings.get(number, body).strip()}"
              for number, body in pages.items()]
    return "\n\n".join(parts)


# ------------------------------------------------------------------ what a row says


def _state(row: Any) -> dict[str, list[int]]:
    raw = getattr(row, "ocr_state", None)
    return json.loads(raw) if raw else {}


def _dump(read: Iterable[int], blank: Iterable[int]) -> str | None:
    read, blank = sorted(read), sorted(blank)
    return json.dumps({"read": read, "blank": blank}) if read or blank else None


def machine_read_pages(row: Any) -> list[int]:
    """Pages of this attachment or law version whose text came from the model."""
    return _state(row).get("read", [])


def machine_read_text(row: Any) -> dict[int, str]:
    """The model's text, by page."""
    read = machine_read_pages(row)
    if not read:
        return {}
    pages = _split(row.content_text)[1]
    return {number: pages[number].strip() for number in read if number in pages}


def unread_pages(row: Any) -> list[int]:
    """Pages with no words that nobody has looked at yet."""
    if (row.file_type or "").lower() != "pdf" or row.extraction_status not in {"extracted", "scanned"}:
        return []
    state = _state(row)
    settled = {*state.get("read", []), *state.get("blank", [])}
    return [number for number in _wordless_pages(row.content_text) if number not in settled]


# ------------------------------------------------------------------------ the file


def _file_hash(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _pictured(path: Path, numbers: Iterable[int]) -> set[int]:
    """Which of these wordless pages show anything. The rest really are blank."""
    pictured = set()
    with open_pdf(path) as pdf:
        for number in numbers:
            page = pdf[number - 1]
            # As `unreadable_pages` has it: a word inside a border is a divider, not a scan.
            if page.get_images() or (page.get_drawings() and not re.search(r"\w", page.get_text())):
                pictured.add(number)
    return pictured


def _page_image(path: Path, number: int) -> bytes:
    import pymupdf

    with open_pdf(path) as pdf:
        page = pdf[number - 1]
        zoom = min(_DPI / 72, _MAX_PIXELS / max(page.rect.width, page.rect.height))
        return page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=False).tobytes("jpeg", jpg_quality=85)


def _stored(db, digest: str) -> dict[int, str]:
    return dict(db.query(OcrPage.page, OcrPage.text).filter(OcrPage.content_hash == digest).all())


def _merged(text: str, status: str, scans: set[int], blank: set[int], stored: dict[int, str]):
    """`(text, status, state)` with the stored pages in place."""
    known = {number: stored[number] for number in scans if number in stored}
    read = {number: value for number, value in known.items() if value}
    if read:
        text, status = _with_pages(text, read), "extracted"
    return text, status, _dump(read, blank | (known.keys() - read.keys()))


def with_stored_pages(db, path: Path, text: str | None, status: str) -> tuple[str | None, str, str | None]:
    """Freshly extracted text with whatever was already read from this file: (text, status, ocr_state).

    Every path that extracts a PDF for either corpus goes through here, or extracting a file
    again would throw its scanned pages away. It never calls a model.
    """
    wordless = _wordless_pages(text)
    if not wordless:
        return text, status, None
    scans = _pictured(path, wordless)
    return _merged(text, status, scans, set(wordless) - scans, _stored(db, _file_hash(path)))


# --------------------------------------------------------------------- the reading


def require_model(client) -> None:
    if not client.config.ocr_model:
        raise ValueError(NO_MODEL)


def read_document(db, client, row: Any, *, force: bool = False) -> tuple[bool, list[str]]:
    """Read one PDF's scanned pages into `row`. Returns (text changed, a message per failed page).

    Each page is saved as it arrives, so a run that stops part-way carries on from there.
    `force` reads pages again that were read before, for trying another model.
    """
    from .database import PROJECT_ROOT
    from .intelligence.providers import provider_refused

    require_model(client)
    wanted = {*unread_pages(row), *(machine_read_pages(row) if force else ())}
    if not wanted:
        return False, []
    path = PROJECT_ROOT / row.local_path
    if not path.is_file():
        return False, ["the file is not on disk"]
    before = row.content_text
    settled = _state(row)
    digest = _file_hash(path)
    scans = _pictured(path, wanted)
    stored = _stored(db, digest)
    todo = sorted(number for number in scans if force or number not in stored)
    failures: dict[int, str] = {}
    refused: list[Exception] = []

    def read(number: int) -> str | None:
        if refused:
            return None  # Nothing more is sent once the provider has turned one down.
        try:
            return client.read_page_image(_page_image(path, number))
        except Exception as exc:
            if provider_refused(exc):
                refused.append(exc)
            raise

    with ThreadPoolExecutor(max_workers=_WORKERS) as pool:
        futures = {pool.submit(read, number): number for number in todo}
        for future in as_completed(futures):
            number = futures[future]
            try:
                answer = future.result()
            except Exception as exc:
                logging.warning("Could not read page %s of %s: %s", number, path, exc)
                failures[number] = str(exc)
                continue
            if answer is None:
                continue
            stored[number] = PAGE_MARKER_RE.sub("", answer).strip()
            page = db.get(OcrPage, (digest, number)) or OcrPage(content_hash=digest, page=number)
            page.text, page.model = stored[number], client.config.ocr_model
            db.add(page)
            db.commit()

    # A page read again may turn out blank, so its old text does not stay by default.
    base = _with_pages(before, {number: "" for number in settled.get("read", []) if number in wanted})
    text, status, state = _merged(base, row.extraction_status, scans, wanted - scans, stored)
    added = json.loads(state) if state else {"read": [], "blank": []}
    # Pages of an earlier run stay as they were; a page read again belongs to this one.
    row.content_text, row.extraction_status = text, status
    row.ocr_state = _dump(
        *({*added[key], *(set(settled.get(key, [])) - {*added["read"], *added["blank"]})} for key in ("read", "blank")))
    changed = text != before
    if changed:
        row.is_vectorized = 0
    db.commit()
    if refused:
        raise ProviderRefused(f"The AI provider refused the request: {refused[0]}") from refused[0]
    return changed, [f"page {number}: {failures[number]}" for number in sorted(failures)]


def read_circular(db, client, circular, *, force: bool = False) -> int:
    """Read every scanned annexure of a circular and make it searchable. Returns files changed."""
    from .scraper.circulars import vectorize_attachments
    from .search import index_circular_fts

    changed, problems = 0, []
    try:
        for attachment in circular.attachments:
            if not attachment.local_path:
                continue
            updated, failed = read_document(db, client, attachment, force=force)
            changed += updated
            problems += [f"{attachment.filename}, {problem}" for problem in failed]
    finally:
        # Whatever was read before a failure is worth finding.
        if any(not attachment.is_vectorized and machine_read_pages(attachment) for attachment in circular.attachments):
            index_circular_fts(db, circular)
            vectorize_attachments(db, circular)
    if any(not attachment.is_vectorized and machine_read_pages(attachment) for attachment in circular.attachments):
        problems.append("the text was saved but could not be added to search")
    if problems:
        raise RuntimeError("; ".join(problems))
    return changed


def read_law(db, client, document, *, force: bool = False) -> int:
    """The same for the edition of a law in force."""
    from .scraper.laws import index_law_document

    version = document.current_version
    if version is None or not version.local_path:
        return 0
    changed, problems = False, []
    try:
        changed, problems = read_document(db, client, version, force=force)
    finally:
        if machine_read_pages(version) and not version.is_vectorized:
            index_law_document(db, document)
            db.commit()
    if machine_read_pages(version) and not version.is_vectorized:
        problems.append("the text was saved but could not be added to search")
    if problems:
        raise RuntimeError("; ".join(problems))
    return int(changed)


def laws_with_unread_pages(db) -> list[str]:
    """Ids of listed laws whose edition in force has scanned pages nobody has read."""
    from .models import RegDocument, RegDocumentVersion

    version = RegDocumentVersion
    rows = db.query(version.document_id, version.file_type, version.extraction_status,
                    version.content_text, version.ocr_state).join(
        RegDocument, RegDocument.id == version.document_id).filter(
        version.is_current == 1, version.file_type == "pdf", version.local_path.isnot(None),
        RegDocument.delisted_at.is_(None)).order_by(RegDocument.title, version.document_id)
    return [row.document_id for row in rows if unread_pages(row)]
