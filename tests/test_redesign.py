"""Tests for the July-2026 SBP site-redesign scraper rebuild.

Covers reference-based identity, the new listing/detail/ecodata/news parsers, anchor
harvesting, and the LLM-preservation migration. All offline (inline HTML, in-memory DB).
"""

from datetime import datetime

import pytest
from bs4 import BeautifulSoup

from sbpeye.link_routing import normalize_reference, harvest_reference_links
from sbpeye.scraper.clean_html import extract_sbp_text
from sbpeye.scraper import circulars as circulars_module
from sbpeye.scraper.circulars import parse_circular_listing, circular_identity, discover_circulars
from sbpeye.scraper import ecodata as ecodata_module
from sbpeye.scraper.ecodata import EcoDataUnavailable, extract_repo_rates
from sbpeye.scraper.ecodata_index import parse_ecodata_index
from sbpeye.scraper.news import parse_news_cards
from sbpeye.migration import snapshot_llm_data, apply_llm_snapshot
from sbpeye.models import Circular, CircularEntity, CircularRelationship, EcoDataSeries

from conftest import make_circular


# --- reference normalization + identity -------------------------------------------------

def test_normalize_reference_is_site_independent():
    assert normalize_reference("BPRD Circular No. 04 of 2025") == "BPRD CIRCULAR NO 4 OF 2025"
    assert normalize_reference(" bprd  circular no 4 of 2025 ") == "BPRD CIRCULAR NO 4 OF 2025"
    assert normalize_reference("DMMD Circular Letter No. 03 of 2023") == "DMMD CIRCULAR LETTER NO 3 OF 2023"
    assert normalize_reference("Just a title") is None


def test_circular_identity_stable_across_urls():
    old = circular_identity("BPRD Circular No. 04 of 2025", "https://www.sbp.org.pk/bprd/2025/C4.htm")
    new = circular_identity("BPRD Circular No. 4 of 2025", "https://www.sbp.org.pk/circulars/bprd-circular-no-4-of-2025")
    assert old == new


def test_circular_identity_falls_back_to_url_when_unreferenced():
    a = circular_identity("", "https://www.sbp.org.pk/circulars/notice-a")
    b = circular_identity("", "https://www.sbp.org.pk/circulars/notice-b")
    assert a != b


# --- listing parser ---------------------------------------------------------------------

LISTING_HTML = """
<div class="publication-box-new">
  <h4 class="mb-2"><a href="https://www.sbp.org.pk/circulars/bprd-circular-no-4-of-2025">Prudential Regulations</a></h4>
  <p class="mb-3 date"> BPRD Circular No. 04 of 2025</p>
  <p class="date">January 15 2025 | <span class="dept">BPRD</span> | <span class="cat">Banking</span> | <span class="type">Circulars</span></p>
</div>
"""


def test_parse_circular_listing_extracts_all_fields():
    items = parse_circular_listing(BeautifulSoup(LISTING_HTML, "html.parser"))
    assert len(items) == 1
    item = items[0]
    assert item["reference"] == "BPRD Circular No. 04 of 2025"
    assert item["date"] == "January 15 2025"
    assert item["department"] == "BPRD"
    assert item["category"] == "Banking"
    assert item["doc_type"] == "Circulars"
    assert item["year"] == "2025"
    assert item["url"] == "https://www.sbp.org.pk/circulars/bprd-circular-no-4-of-2025"


def _listing_page(*items: tuple[str, str, str], total_pages: int = 1) -> BeautifulSoup:
    boxes = []
    for slug, reference, date_text in items:
        boxes.append(f"""
        <div class="publication-box-new">
          <h4 class="mb-2"><a href="/circulars/{slug}">{slug}</a></h4>
          <p class="mb-3 date">{reference}</p>
          <p class="date">{date_text} | <span class="dept">BPRD</span> | <span class="cat">Banking</span> | <span class="type">Circulars</span></p>
        </div>
        """)
    html = f"""
    <div class="pagination-custom" data-total-pages="{total_pages}"></div>
    {''.join(boxes)}
    """
    return BeautifulSoup(html, "html.parser")


def test_discover_circulars_stops_after_page_reaches_latest_db_date(monkeypatch):
    fetched_urls = []
    pages = {
        "https://www.sbp.org.pk/circulars/": _listing_page(
            ("new-1", "BPRD Circular No. 10 of 2026", "July 02 2026"),
            total_pages=3,
        ),
        "https://www.sbp.org.pk/circulars/P30": _listing_page(
            ("same-day", "BPRD Circular No. 09 of 2026", "June 30 2026"),
            total_pages=3,
        ),
        "https://www.sbp.org.pk/circulars/P60": _listing_page(
            ("old", "BPRD Circular No. 08 of 2026", "June 29 2026"),
            total_pages=3,
        ),
    }

    def fake_fetch_page(url):
        fetched_urls.append(url)
        return pages[url]

    monkeypatch.setattr(circulars_module, "fetch_page", fake_fetch_page)

    items = discover_circulars(stop_at_date=datetime(2026, 6, 30))

    assert [item["url"] for item in items] == [
        "https://www.sbp.org.pk/circulars/new-1",
        "https://www.sbp.org.pk/circulars/same-day",
    ]
    assert fetched_urls == [
        "https://www.sbp.org.pk/circulars/",
        "https://www.sbp.org.pk/circulars/P30",
    ]


def test_discover_circulars_full_listing_ignores_latest_db_date(monkeypatch):
    pages = {
        "https://www.sbp.org.pk/circulars/": _listing_page(
            ("new-1", "BPRD Circular No. 10 of 2026", "July 02 2026"),
            total_pages=3,
        ),
        "https://www.sbp.org.pk/circulars/P30": _listing_page(
            ("same-day", "BPRD Circular No. 09 of 2026", "June 30 2026"),
            total_pages=3,
        ),
        "https://www.sbp.org.pk/circulars/P60": _listing_page(
            ("old", "BPRD Circular No. 08 of 2026", "June 29 2026"),
            total_pages=3,
        ),
    }

    monkeypatch.setattr(circulars_module, "fetch_page", lambda url: pages[url])

    items = discover_circulars(
        stop_at_date=datetime(2026, 6, 30),
        full_listing=True,
    )

    assert [item["url"] for item in items] == [
        "https://www.sbp.org.pk/circulars/new-1",
        "https://www.sbp.org.pk/circulars/same-day",
        "https://www.sbp.org.pk/circulars/old",
    ]


def test_scrape_circulars_passes_latest_db_date_cutoff(db_factory, monkeypatch):
    db = db_factory()
    db.add(make_circular("latest", date=datetime(2026, 6, 30)))
    db.commit()
    calls = []

    def fake_discover_circulars(**kwargs):
        calls.append(kwargs)
        return []

    monkeypatch.setattr(circulars_module, "discover_circulars", fake_discover_circulars)

    circulars_module.scrape_circulars(db)
    circulars_module.scrape_circulars(db, full_listing=True)

    assert calls[0]["stop_at_date"].date() == datetime(2026, 6, 30).date()
    assert calls[0]["full_listing"] is False
    assert calls[1]["stop_at_date"] is None
    assert calls[1]["full_listing"] is True


# --- ecodata parser ---------------------------------------------------------------------

ECODATA_HTML = """
<h2 class="sector-heading">Monetary and Financial Sector</h2>
<h5 class="primary-color">Auction Profile And Results</h5>
<table class="table economic-data-table single-column-table"><tbody>
  <tr data-category="auction"><td>
    <div class="data-row-wrapper">
      <div class="left-content">
        <h6>Auction Result of CNY Loan Facility</h6>
        <small class="text-muted"><span class="pill-badge">Occasionally</span><span class="pill-badge">December 04, 2013</span></small>
      </div>
      <div class="right-content"><a href="https://www.sbp.org.pk/assets/document/CNY_1.pdf"><img/></a></div>
    </div>
  </td></tr>
</tbody></table>
"""


def test_parse_ecodata_index():
    entries = parse_ecodata_index(BeautifulSoup(ECODATA_HTML, "html.parser"))
    assert len(entries) == 1
    e = entries[0]
    assert e["section"] == "Monetary and Financial Sector"
    assert e["subsection"] == "Auction Profile And Results"
    assert e["description"] == "Auction Result of CNY Loan Facility"
    assert e["frequency"] == "Occasionally"
    assert e["last_update"] == "December 04, 2013"
    assert e["format_type"] == "pdf"
    assert e["format_url"].endswith("/assets/document/CNY_1.pdf")


# --- overnight repo rate parser ---------------------------------------------------------

# The daily report: one two-column table, one row, SBP's "20-AUG-26" date style.
DAILY_REPO_TABLES = [[["As on (Date)", "Repo Rate (%)"], ["20-AUG-26", "11.68"]]]

# The archive: the table finder can return each of the three side-by-side date/rate pairs as its
# own table, and the date column's format drifts year by year.
ARCHIVE_REPO_TABLES = [
    [["As on (Date)", "Rate (%)"], ["25-May, 2015", "6.58"], ["9-October, 2015", "6.18"]],
    [["As on Date", "Rate (%)"], ["4-April, 2016", "6.30"], ["11 April, 2016", "6.06"]],
    [["As on (Date)", "Rate (%)"], ["2 March 2026", "10.71"], ["", ""]],
]


def test_extract_repo_rates_handles_both_report_layouts():
    assert extract_repo_rates(DAILY_REPO_TABLES) == [(datetime(2026, 8, 20), 11.68)]
    assert extract_repo_rates(ARCHIVE_REPO_TABLES) == [
        (datetime(2015, 5, 25), 6.58),
        (datetime(2015, 10, 9), 6.18),
        (datetime(2016, 4, 4), 6.30),
        (datetime(2016, 4, 11), 6.06),
        (datetime(2026, 3, 2), 10.71),
    ]


def test_extract_repo_rates_drops_unpaired_and_malformed_cells():
    assert extract_repo_rates([
        [["As on (Date)", "Rate (%)"]],          # header only
        [["30-February, 2016", "6.00"]],         # not a real date
        [["25-May, 2015", ""]],                  # date with no rate
        [["", "6.58"]],                          # rate with no date
    ]) == []


def test_repo_rate_url_lives_in_the_redesigned_asset_store():
    # /ecodata/*.pdf now answers 200 with the generic site HTML, not a PDF.
    assert ecodata_module.REPO_RATE_URL.startswith("https://www.sbp.org.pk/assets/document/")
    assert ecodata_module.REPO_RATE_ARCHIVE_URL.startswith("https://www.sbp.org.pk/assets/document/")


def test_download_pdf_fails_loudly_when_sbp_serves_html(monkeypatch):
    class HtmlResponse:
        status_code = 200
        headers = {"content-type": "text/html; charset=UTF-8"}
        content = b"\n\n<!DOCTYPE html><html>State Bank of Pakistan</html>"

        def raise_for_status(self):
            pass

    monkeypatch.setattr(ecodata_module.requests, "get", lambda *a, **kw: HtmlResponse())

    with pytest.raises(EcoDataUnavailable) as excinfo:
        ecodata_module._download_pdf(ecodata_module.REPO_RATE_URL)
    assert "%PDF" in str(excinfo.value)


def test_scrape_ecodata_writes_parsed_rows_and_is_idempotent(db_factory, monkeypatch):
    db = db_factory()
    monkeypatch.setattr(ecodata_module, "fetch_repo_rates", lambda include_archive=True: [
        (datetime(2026, 8, 19), 11.69),
        (datetime(2026, 8, 20), 11.68),
    ])

    assert ecodata_module.scrape_ecodata(db) == 2
    assert ecodata_module.scrape_ecodata(db) == 0

    rows = (
        db.query(EcoDataSeries)
        .filter(EcoDataSeries.name == ecodata_module.REPO_RATE_SERIES)
        .order_by(EcoDataSeries.date)
        .all()
    )
    assert [(r.date, r.value) for r in rows] == [
        (datetime(2026, 8, 19), 11.69),
        (datetime(2026, 8, 20), 11.68),
    ]


# --- news parser ------------------------------------------------------------------------

NEWS_HTML = """
<div class="what-new">
  <div class="news-card"><a href="https://www.sbp.org.pk/assets/documents/press-release/Pr-1.pdf">
    <p class="date">June 30 2026</p><p class="title">SBP Unveils New Website</p></a></div>
  <div class="news-card"><a href="https://www.sbp.org.pk/circulars/bprd-circular-no-4-of-2025">
    <p class="date">June 24 2026</p><p class="title">Prudential Regulations</p></a></div>
</div>
"""


def test_parse_news_cards():
    cards = parse_news_cards(BeautifulSoup(NEWS_HTML, "html.parser"))
    assert [c["title"] for c in cards] == ["SBP Unveils New Website", "Prudential Regulations"]
    assert cards[0]["date"] == "June 30 2026"
    press = [c for c in cards if "press-release" in c["href"].lower()]
    assert len(press) == 1


# --- anchor harvesting ------------------------------------------------------------------

def test_harvest_reference_links_resolves_anchors(db_factory):
    db = db_factory()
    source = make_circular("src", reference="DMMD Circular Letter No. 9 of 2026",
                           url="https://www.sbp.org.pk/circulars/dmmd-circular-letter-no-9-of-2026",
                           new_url="https://www.sbp.org.pk/circulars/dmmd-circular-letter-no-9-of-2026")
    target = make_circular("tgt", reference="BSD Circular No. 18 of 2001",
                           url="https://www.sbp.org.pk/circulars/bsd-circular-no-18",
                           new_url="https://www.sbp.org.pk/circulars/bsd-circular-no-18")
    db.add_all([source, target])
    db.commit()

    html = (
        '<div class="circular-body">See '
        '<a href="https://www.sbp.org.pk/circulars/bsd-circular-no-18">BSD Circular No. 18</a> and '
        '<a href="https://www.sbp.org.pk/index.php?/circulars/P30">next</a>.</div>'
    )
    targets = harvest_reference_links(html, db, source)
    assert [t.id for t in targets] == ["tgt"]


# --- migration roundtrip ----------------------------------------------------------------

def test_snapshot_and_reattach_preserves_llm_data(db_factory):
    db = db_factory()
    a = make_circular("old-a", reference="BPRD Circular No. 4 of 2025",
                      url="https://www.sbp.org.pk/bprd/2025/C4.htm", summary="Summary A")
    b = make_circular("old-b", reference="BSD Circular No. 18 of 2001",
                      url="https://www.sbp.org.pk/bsd/2001/C18.htm")
    db.add_all([a, b])
    db.flush()
    db.add(CircularRelationship(source_id=a.id, target_id=b.id,
                                target_reference="BSD Circular No. 18 of 2001",
                                type="amends", confidence=0.9))
    db.add(CircularEntity(circular_id=a.id, entity_type="ratio", metric="CAR",
                          value_numeric=8.0, unit="%"))
    db.commit()

    snapshot = snapshot_llm_data(db)
    assert set(snapshot["circulars"]) == {"BPRD CIRCULAR NO 4 OF 2025", "BSD CIRCULAR NO 18 OF 2001"}

    # Simulate the from-scratch rebuild: drop old rows, re-add with reference-based ids.
    db.query(CircularRelationship).delete()
    db.query(CircularEntity).delete()
    db.query(Circular).delete()
    db.commit()
    na = make_circular(circular_identity("BPRD Circular No. 04 of 2025", "u1"),
                       reference="BPRD Circular No. 04 of 2025",
                       url="https://www.sbp.org.pk/circulars/bprd-circular-no-04-of-2025",
                       new_url="https://www.sbp.org.pk/circulars/bprd-circular-no-04-of-2025",
                       summary=None)
    nb = make_circular(circular_identity("BSD Circular No. 18 of 2001", "u2"),
                       reference="BSD Circular No. 18 of 2001",
                       url="https://www.sbp.org.pk/circulars/bsd-circular-no-18-of-2001",
                       new_url="https://www.sbp.org.pk/circulars/bsd-circular-no-18-of-2001")
    db.add_all([na, nb])
    db.commit()

    stats = apply_llm_snapshot(db, snapshot)
    assert stats["matched"] == 2
    assert stats["unmatched_snapshot"] == []

    na = db.query(Circular).filter(Circular.id == na.id).first()
    assert na.summary == "Summary A"
    assert na.old_url == "https://www.sbp.org.pk/bprd/2025/C4.htm"
    assert db.query(CircularEntity).count() == 1

    rel = db.query(CircularRelationship).one()
    assert rel.type == "amends"
    assert rel.target_id == nb.id
    assert rel.confidence == 0.9
    assert db.query(Circular).filter(Circular.id == nb.id).one().status == "amended"


# --- detail-page text extraction --------------------------------------------------------

def _detail_html(*, chrome_no_print: bool) -> bytes:
    """A new-site circular detail page.

    Mirrors the real structure: the <h2> heading and <h5> date sit in sibling chrome divs
    outside div.border-box, and SBP inconsistently tags those chrome divs `no-print`. The
    letter body + signature live inside div.border-box regardless.
    """
    chrome_cls = " no-print" if chrome_no_print else ""
    return f"""
    <div class="pdfcontenttodownload">
      <div class="col-12 mb-5{chrome_cls}"><h2>Discontinuation of the Scheme</h2></div>
      <div class="col-12 d-flex{chrome_cls}">
        <h5 class="mb-0">July 02, 2026</h5>
        <div class="text-end no-print"><button id="downloadPdfBtn">Download PDF</button></div>
      </div>
      <div class="col-12">
        <div class="border-box bg-white p-3">
          <span id="automationPathHolder" style="display:none;"></span><font color="#fff">38894</font>
          <div class="circular-body">
            <div class="row"><div class="col-lg-12 mx-auto">
              <p><b>The Presidents/Chief Executives</b></p>
              <p>Dear Sir/Madam,</p>
              <p><b><u>Discontinuation of the Scheme</u></b></p>
              <p>Attention is invited to the subject scheme.</p>
            </div></div>
          </div>
          <div class="bottom mt-2 text-end"><div class="row"><div class="col-12"><div class="w-max ms-auto">
            <p>Yours sincerely,</p>
            <p>Dr. Asif Ali Director</p>
          </div></div></div></div>
        </div>
      </div>
    </div>
    """.encode()


def test_extract_sbp_text_excludes_heading_and_date_regardless_of_no_print():
    tagged = extract_sbp_text(_detail_html(chrome_no_print=True))
    untagged = extract_sbp_text(_detail_html(chrome_no_print=False))

    # The `no-print` tagging on the heading/date chrome is inconsistent upstream, but
    # scoping to div.border-box makes extraction identical either way.
    assert tagged == untagged

    # Body-only: starts at the salutation, keeps the signature, drops the <h2> heading and
    # <h5> date (both stored separately as Circular.title / Circular.date). The in-body
    # subject line survives — only the leading heading/date chrome is removed.
    assert tagged.startswith("The Presidents/Chief Executives")
    assert "Yours sincerely," in tagged
    assert "Dr. Asif Ali" in tagged
    assert not tagged.startswith("Discontinuation of the Scheme")
    assert "July 02, 2026" not in tagged
    assert "Download PDF" not in tagged
    assert "38894" not in tagged
