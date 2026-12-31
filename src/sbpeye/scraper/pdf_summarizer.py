from datetime import datetime, timedelta
from itertools import islice

import requests
from sqlalchemy.orm import Session
from markdown_it import MarkdownIt
from ..models import EcoDataCache
from ..pdf import open_pdf, page_tables, page_text

md = MarkdownIt().enable("table")

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
}

# On the redesigned site, economic-data documents live under the shared /assets store
# instead of /ecodata/*.pdf, so summarizability is decided by path + type, not an
# exact-URL allowlist.
ECODATA_DOC_PREFIXES = (
    "https://www.sbp.org.pk/assets/document/",
    "https://www.sbp.org.pk/assets/documents/",
)
# Filename keyword -> specialized parser; every other economic-data PDF uses the generic one.
SUMMARY_KINDS = {
    "gdp_table": "gdp",
    "qgdp": "qgdp",
}


_SUMMARY_PAGES = 3
# SBP replaces these files in place, some of them daily.
_CACHE_LIFETIME = timedelta(days=1)


def _summary_kind(url: str) -> str:
    name = url.rsplit("/", 1)[-1].lower()
    for keyword, kind in SUMMARY_KINDS.items():
        if keyword in name:
            return kind
    return "generic"


def is_summarizable(url: str) -> bool:
    lowered = (url or "").lower()
    return lowered.endswith(".pdf") and lowered.startswith(ECODATA_DOC_PREFIXES)

def _download_pdf(url: str) -> bytes:
    resp = requests.get(url, headers=HEADERS, timeout=30)
    resp.raise_for_status()
    return resp.content

def _table_to_markdown(table: list[list]) -> str:
    if not table or len(table) < 2:
        return ""

    cleaned = []
    for row in table:
        cleaned_row = []
        for cell in row:
            if cell is None:
                cleaned_row.append("")
            else:
                cleaned_row.append(str(cell).replace("\n", " ").strip())
        cleaned.append(cleaned_row)

    if not any(any(cell for cell in row) for row in cleaned):
        return ""

    max_cols = max(len(row) for row in cleaned)
    for row in cleaned:
        while len(row) < max_cols:
            row.append("")

    header = cleaned[0]
    md_lines = []
    md_lines.append("| " + " | ".join(header) + " |")
    md_lines.append("| " + " | ".join(["---"] * max_cols) + " |")

    for row in cleaned[1:]:
        md_lines.append("| " + " | ".join(row) + " |")

    return "\n".join(md_lines)

def _generic_summarize(url: str) -> str:
    sections = []
    with open_pdf(_download_pdf(url)) as pdf:
        for number, page in enumerate(islice(pdf, _SUMMARY_PAGES), start=1):
            tables = page_tables(page)
            if tables:
                for index, table in enumerate(tables, start=1):
                    md_table = _table_to_markdown(table)
                    if md_table:
                        sections.append(f"### Page {number} - Table {index}\n\n{md_table}")
            elif text := page_text(page).strip():
                sections.append(f"### Page {number}\n\n" + "\n".join(text.split("\n")[:20]))

    if not sections:
        return "No extractable content found in this PDF."
    return "\n\n".join(sections)


def _titled_tables(url: str) -> str:
    """Each page's first line as a heading, then its tables. For the GDP releases."""
    sections = []
    with open_pdf(_download_pdf(url)) as pdf:
        for page in islice(pdf, _SUMMARY_PAGES):
            if text := page_text(page).strip():
                sections.append(f"### {text.splitlines()[0]}\n")
            for table in page_tables(page):
                if md_table := _table_to_markdown(table):
                    sections += [md_table, ""]

    return "\n".join(sections) if sections else _generic_summarize(url)


SPECIALIZED_PARSERS = {
    "gdp": _titled_tables,
    "qgdp": _titled_tables,
}

def summarize_pdf(url: str, db: Session) -> str:
    if not is_summarizable(url):
        return "This document is not configured for summarization."

    cached = db.query(EcoDataCache).filter(EcoDataCache.url == url).first()
    if cached and datetime.now() - cached.created_at < _CACHE_LIFETIME:
        return md.render(cached.summary_markdown)

    parser_type = _summary_kind(url)

    try:
        summary = SPECIALIZED_PARSERS.get(parser_type, _generic_summarize)(url)
    except Exception:
        if cached:
            return md.render(cached.summary_markdown)  # SBP is down; last known is better
        raise

    if cached is None:
        cached = EcoDataCache(url=url)
        db.add(cached)
    cached.summary_markdown = summary
    cached.created_at = datetime.now()
    db.commit()

    return md.render(summary)
