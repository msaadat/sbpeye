"""Reading PDFs: text for search, tables for economic data, and the preview."""

import base64
import subprocess
from datetime import datetime, timedelta
from pathlib import Path

import pymupdf
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from sbpeye.models import Base, EcoDataCache
from sbpeye.pdf import open_pdf, page_tables
from sbpeye.scraper import pdf_summarizer
from sbpeye.scraper.circulars import extract_pdf_text
from sbpeye.scraper.ecodata import parse_repo_rate_pdf


def _pdf(*pages):
    """Each page is a list of lines, or of (top, rows) ruled tables."""
    document = pymupdf.open()
    for content in pages:
        page = document.new_page()
        for number, entry in enumerate(content):
            if isinstance(entry, str):
                page.insert_text((72, 90 + number * 26), entry, fontsize=11)
                continue
            top, rows = entry
            for r, row in enumerate(rows):
                for c, cell in enumerate(row):
                    box = pymupdf.Rect(72 + c * 120, top + r * 24, 192 + c * 120, top + 24 + r * 24)
                    page.draw_rect(box)
                    page.insert_text((box.x0 + 6, box.y0 + 16), cell, fontsize=10)
    return document.tobytes()


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine)() as session:
        yield session


def test_search_text_keeps_page_numbers_and_printed_lines(tmp_path):
    path = tmp_path / "annex.pdf"
    path.write_bytes(_pdf(
        ["1. Banks shall report every month to the State Bank of Pakistan."],
        ["2. Banks shall keep the record of each report for five years."],
    ))
    text, status, error = extract_pdf_text(path)
    assert (status, error) == ("extracted", None)
    assert text == (
        "[[SBPEYE_PAGE:1]]\n1. Banks shall report every month to the State Bank of Pakistan.\n\n"
        "[[SBPEYE_PAGE:2]]\n2. Banks shall keep the record of each report for five years."
    )


@pytest.mark.parametrize("content", [b"<!DOCTYPE html><html><p>State Bank of Pakistan</p></html>", b"junk"])
def test_a_web_page_saved_as_a_pdf_is_an_error_and_not_its_text(tmp_path, content):
    path = tmp_path / "annex.pdf"
    path.write_bytes(content)
    text, status, error = extract_pdf_text(path)
    assert (text, status) == ("", "error")
    assert error


def test_repo_rates_are_read_from_side_by_side_tables():
    content = _pdf([(90, [["As on (Date)", "Rate (%)"], ["25-May, 2015", "6.58"], ["20-AUG-26", "11.68"]])])
    assert parse_repo_rate_pdf(content) == [(datetime(2015, 5, 25), 6.58), (datetime(2026, 8, 20), 11.68)]


def test_tables_come_in_page_order():
    def rates(name):
        return [[name, "Volume", "Yield (%)"], ["O/N", "250,000.00", "11.70"], ["1W", "18,000.00", "11.50"]]

    with open_pdf(_pdf([(400, rates("Second")), (90, rates("First"))])) as pdf:
        assert [table[0][0] for table in page_tables(pdf[0])] == ["First", "Second"]


GDP_URL = "https://www.sbp.org.pk/assets/document/GDP_table.pdf"


def test_a_gdp_summary_is_titled_and_refreshed_after_a_day(db, monkeypatch):
    served = [_pdf(["Gross Domestic Product", (150, [["Sector", "2026"], ["Agriculture", "148,301"]])])]
    monkeypatch.setattr(pdf_summarizer, "_download_pdf", lambda url: served[0])

    assert "148,301" in pdf_summarizer.summarize_pdf(GDP_URL, db)
    cached = db.query(EcoDataCache).one()
    assert cached.summary_markdown.startswith("### Gross Domestic Product")

    served[0] = _pdf(["Gross Domestic Product", (150, [["Sector", "2026"], ["Agriculture", "150,000"]])])
    assert "148,301" in pdf_summarizer.summarize_pdf(GDP_URL, db)

    cached.created_at = datetime.now() - timedelta(days=2)
    db.commit()
    assert "150,000" in pdf_summarizer.summarize_pdf(GDP_URL, db)
    assert db.query(EcoDataCache).count() == 1


def test_an_old_summary_is_served_when_sbp_is_down(db, monkeypatch):
    db.add(EcoDataCache(url=GDP_URL, summary_markdown="Last known", created_at=datetime(2026, 6, 6)))
    db.commit()

    def down(url):
        raise ConnectionError("SBP is down")

    monkeypatch.setattr(pdf_summarizer, "_download_pdf", down)
    assert "Last known" in pdf_summarizer.summarize_pdf(GDP_URL, db)


def test_the_preview_is_text_for_one_page_and_a_picture_for_more(monkeypatch):
    from sbpeye.api import documents

    served = [None]

    class Response:
        def raise_for_status(self):
            pass

        @property
        def content(self):
            return served[0]

    monkeypatch.setattr(documents.requests, "get", lambda *a, **k: Response())
    url = "https://www.sbp.org.pk/assets/document/x.pdf"

    served[0] = _pdf(["Only page"])
    assert documents.pdf_preview(url) == {"type": "text", "content": "Only page", "pages": 1}
    served[0] = _pdf(["One"], ["Two"])
    preview = documents.pdf_preview(url)
    assert (preview["type"], preview["pages"]) == ("image", 2)
    assert base64.b64decode(preview["content"]).startswith(b"\x89PNG")


def test_pymupdf_is_opened_in_one_place():
    """It is not thread-safe, and the lock lives in `pdf.open_pdf`."""
    source = Path(__file__).parents[1] / "src" / "sbpeye"
    found = subprocess.run(
        ["grep", "-rlE", r"pymupdf\.open|fitz\.open|import pdfplumber", "--include=*.py", str(source)],
        capture_output=True, text=True,
    ).stdout.split()
    assert [Path(name).name for name in found] == ["pdf.py"]
