"""Opening PDFs. PyMuPDF is imported on use, because it is slow to load."""

import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

# PyMuPDF is not thread-safe, even across separate documents, and downloads, checklist jobs
# and requests share this process. Every use of it belongs inside `open_pdf`.
_LOCK = threading.Lock()


@contextmanager
def open_pdf(source: Path | bytes) -> Iterator:
    """A `pymupdf.Document`, from a path or from bytes."""
    import pymupdf

    with _LOCK:
        document = (
            pymupdf.open(stream=source, filetype="pdf")
            if isinstance(source, bytes)
            else pymupdf.open(str(source))
        )
        with document:
            if not document.is_pdf:
                # PyMuPDF goes by content and reads web pages and images as well. SBP's
                # error pages arrive under .pdf names, and are not the document.
                raise ValueError("The file is not a PDF.")
            yield document


def page_text(page) -> str:
    """A page's text in reading order, one printed line per line."""
    return page.get_text(sort=True)


def page_tables(page) -> list[list[list[str | None]]]:
    """The ruled tables on a page, top to bottom, as rows of cells."""
    tables = sorted(page.find_tables().tables, key=lambda table: (table.bbox[1], table.bbox[0]))
    return [table.extract() for table in tables]
