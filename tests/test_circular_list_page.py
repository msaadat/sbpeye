"""SBP's list of circulars is never stored as a circular.

SBP answers a circular address it does not know with its list and a 200. Its addresses are
case-sensitive, and its own list links DFIs & ECID Circular No. 1 of 2011 in the wrong case,
so for months that circular's text was SBP's menus and the thirty newest circulars.
"""

import uuid
from datetime import datetime

import pytest

from sbpeye.models import Circular
from sbpeye.scraper import circulars as scraper
from sbpeye.scraper.clean_html import extract_sbp_text

SITE = "https://www.sbp.org.pk/circulars/"
URL = SITE + "DFIs-and-ecid-circular-no-1-of-2011"
LOWERCASE = URL.replace("DFIs", "dfis")

LIST_PAGE = f"""<html><head><title>State Bank of Pakistan</title></head><body>
<ul><li>Careers</li><li>Museum</li></ul>
<div class="publication-box-new"><h4><a href="{SITE}bprd-circular-letter-no-26-of-2026">Newest</a></h4></div>
<div class="ee-pagination"><a href="https://www.sbp.org.pk/index.php?/circulars/P30">2</a></div>
</body></html>""".encode()

LETTER = b"""<html><head><title>State Bank of Pakistan</title></head><body>
<ul><li>Careers</li></ul><div class="pdfcontenttodownload"><h5 class="pdf-date">April 29, 2011</h5>
<div class="border-box"><div class="circular-body">A new Director has assumed charge.</div></div></div>
</body></html>"""


class Response:
    def __init__(self, content):
        self.content = content

    def raise_for_status(self):
        pass

    def close(self):
        pass


@pytest.fixture
def site(monkeypatch, tmp_path):
    """Address -> page, with the list for any address not given, as SBP does it."""
    pages, asked = {}, []

    def get(url, **kwargs):
        asked.append(url)
        return Response(pages.get(url, LIST_PAGE))

    monkeypatch.setattr(scraper, "HTML_CACHE_DIR", tmp_path)
    monkeypatch.setattr(scraper, "_get_sbp", get)
    return pages, asked, tmp_path / f"{uuid.uuid5(uuid.NAMESPACE_URL, URL)}.html"


def test_a_wrong_case_address_finds_the_letter(site):
    pages, asked, saved = site
    pages[LOWERCASE] = LETTER

    assert scraper.fetch_page_cached(URL) == LETTER
    assert asked == [URL, LOWERCASE]
    # Saved under the address SBP publishes, which is the one the circular is known by.
    assert saved.read_bytes() == LETTER
    assert scraper.fetch_page_cached(URL) == LETTER
    assert len(asked) == 2


@pytest.mark.parametrize("url, requests", [(URL, 2), (LOWERCASE, 1)])
def test_a_circular_that_is_nowhere_fails_and_saves_nothing(site, tmp_path, url, requests):
    _, asked, _ = site

    with pytest.raises(scraper.EmptyCircularContent, match="list of circulars"):
        scraper.fetch_page_cached(url)

    assert len(asked) == requests
    assert list(tmp_path.iterdir()) == []


def test_a_list_saved_before_this_was_checked_is_fetched_again(site):
    pages, _, saved = site
    pages[LOWERCASE] = LETTER
    saved.write_bytes(LIST_PAGE)

    assert scraper.fetch_page_cached(URL) == LETTER
    assert saved.read_bytes() == LETTER


def test_the_list_has_no_text_and_a_letter_linking_to_it_does():
    assert extract_sbp_text(LIST_PAGE) == ""
    linking = LETTER.replace(b"assumed charge.", b'assumed charge. <a href="/circulars/P30">More</a>')
    assert "assumed charge" in extract_sbp_text(linking)


def test_rows_of_circulars_without_the_list_pager_are_still_read():
    """SBP's laws pages use the same boxes and name circulars in them."""
    laws = LIST_PAGE.replace(b"/circulars/P30", b"/laws-regulations/P30")
    assert "Newest" in extract_sbp_text(laws)


def test_processing_replaces_text_taken_from_the_list(site, db_factory, monkeypatch):
    pages, _, saved = site
    pages[LOWERCASE] = LETTER
    saved.write_bytes(LIST_PAGE)
    reference = "DFIs & ECID Circular No. 1 of 2011"
    circular_id = scraper.circular_identity(reference, URL)
    monkeypatch.setattr("sbpeye.identity_migration.identity_preflight", lambda connection: None)
    monkeypatch.setattr(scraper, "_index_circular", lambda *args, **kwargs: True)
    db = db_factory()
    db.add(Circular(id=circular_id, reference=reference, title="Title", url=URL, department="BSD",
                    date=datetime(2011, 4, 29), content_text="Careers\n\nMuseum"))
    db.commit()

    scraper.process_circular(db, title="Title", url=URL, department="BSD", reference=reference)

    circular = db.query(Circular).one()
    assert circular.content_text == "A new Director has assumed charge."
    assert (circular.url, circular.date) == (URL, datetime(2011, 4, 29))
