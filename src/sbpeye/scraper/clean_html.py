import re

from bs4 import BeautifulSoup, Comment, NavigableString, Tag
from urllib.parse import urljoin


NAV_PATTERNS = [
    "home", "what's new", "site map", "contact us", "faqs", "home page",
    "feedback", "careers", "tenders", "rti", "sitemap",
    "disclaimer", "copyright  ", "all rights reserved",
    "back to", "previous page", "next page", "last updated",
    "state bank of pakistan", "sbp logo",
    "i. i. chundrigar road", "phone:", "fax:",
]

_TEXT_BLOCKS = {
    "address", "article", "blockquote", "dd", "div", "dl", "dt", "figcaption",
    "footer", "h1", "h2", "h3", "h4", "h5", "h6", "header", "li", "main",
    "ol", "p", "pre", "section", "table", "tbody", "thead", "tfoot", "tr", "ul",
}

_ROW_NAV_PATTERNS = {
    "back to circular page",
    "back to main circular page",
    "home page",
    "back to home page",
}

# On the redesigned site (July 2026) a circular's content lives in a dedicated
# container; the surrounding chrome is plain <div>s, so scoping to this container is
# what removes navigation rather than the legacy table heuristics. Archive pages lack
# these containers and fall back to <body> + the legacy cleaning below.
#
# Inside div.pdfcontenttodownload the actual letter (body + signature) is wrapped in
# div.border-box, while the <h2> heading and <h5> date sit in sibling chrome divs
# *outside* it. SBP inconsistently tags those chrome divs `no-print` (see
# NOISE_SELECTORS), so scoping to pdfcontenttodownload leaked the heading+date into the
# extracted text for whichever circulars happened not to be tagged. Scoping to the
# border-box instead drops that heading/date chrome deterministically, regardless of the
# no-print tagging — the heading and date are already stored as Circular.title /
# Circular.date. div.circular-body would be too narrow: the signature (div.bottom) is a
# sibling of circular-body, not a child. The descendant selector keeps this scoped to the
# new-site container so archive pages (which have no border-box) are untouched.
CONTENT_CONTAINER_SELECTORS = (
    "div.pdfcontenttodownload div.border-box",
    "div.pdfcontenttodownload",
    "div.circular-body",
)
# Print-only buttons, hidden holders, and white-on-white tracking numbers on detail pages.
NOISE_SELECTORS = (".no-print", "#automationPathHolder", 'font[color="#fff"]')


def _content_root(soup: BeautifulSoup):
    """Return (root, is_new_site).

    ``root`` is the circular's content container when the new site emits one (in which
    case ``is_new_site`` is True and the legacy chrome-stripping can be skipped), else
    the page ``<body>`` for archived table-based pages.
    """
    for selector in CONTENT_CONTAINER_SELECTORS:
        node = soup.select_one(selector)
        if node is not None:
            return node, True
    return (soup.find("body") or soup), False


_LIST_PAGER = re.compile(r"/circulars/P\d+/?$")


def is_circular_list(soup: BeautifulSoup) -> bool:
    """Whether this is SBP's list of circulars rather than one of them.

    SBP answers a circular address it does not know with the list, and a 200. The list is
    told by the links to its other pages; a page that has a letter is never one.
    """
    _, has_letter = _content_root(soup)
    return not has_letter and any(
        _LIST_PAGER.search(anchor["href"]) for anchor in soup.find_all("a", href=True)
    )


def _normalize_text(value: str) -> str:
    return re.sub(r"\s+", " ", value.replace("\xa0", " ")).strip().lower()


def _is_navigation_row(row: Tag) -> bool:
    row_text = _normalize_text(row.get_text(" ", strip=True))
    if not row_text or len(row_text) > 160:
        return False

    if any(pattern in row_text for pattern in _ROW_NAV_PATTERNS):
        return True

    links = row.find_all("a")
    if not links or len(links) > 4:
        return False

    link_texts = {_normalize_text(link.get_text(" ", strip=True)) for link in links}
    link_hrefs = {link.get("href", "").strip().lower() for link in links}

    has_home_link = (
        any(text in {"home", "home page"} for text in link_texts)
        or any(href.endswith(("/index.asp", "/index.htm", "/index.html")) for href in link_hrefs)
    )
    has_circular_link = (
        any("circular page" in text for text in link_texts)
        or any("circulars/index" in href for href in link_hrefs)
    )
    return has_home_link and has_circular_link


def _is_navigation_link_group(tag: Tag) -> bool:
    text = _normalize_text(tag.get_text(" ", strip=True))
    if not text or len(text) > 120:
        return False
    return "home page" in text and "circular page" in text


def extract_sbp_text(html_content: bytes) -> str:
    """Extract readable text while preserving structural block boundaries.

    Empty for SBP's list of circulars: its menus and rows are no circular's text.
    """
    soup = BeautifulSoup(html_content, "html.parser")
    if is_circular_list(soup):
        return ""
    for tag in soup.find_all(["head", "script", "style", "noscript", "template"]):
        tag.decompose()

    root, _is_new = _content_root(soup)
    for selector in NOISE_SELECTORS:
        for tag in root.select(selector):
            tag.decompose()
    parts: list[str] = []

    def boundary() -> None:
        if parts and not parts[-1].endswith("\n\n"):
            parts.append("\n\n")

    def append_text(value: str) -> None:
        value = value.replace("\xa0", " ")
        if not value:
            return
        if (
            parts
            and parts[-1]
            and not parts[-1][-1].isspace()
            and not value[0].isspace()
            and parts[-1][-1] not in "([{/-"
            and value[0] not in ").,;:]}"
        ):
            parts.append(" ")
        parts.append(value)

    def walk(node) -> None:
        if isinstance(node, Comment):
            return
        if isinstance(node, NavigableString):
            append_text(str(node))
            return
        if not isinstance(node, Tag):
            return
        if node.name == "br":
            parts.append("\n")
            return

        is_block = node.name in _TEXT_BLOCKS
        if is_block:
            boundary()
        for child in node.children:
            walk(child)
            if node.name in {"td", "th"} and child is not list(node.children)[-1]:
                append_text(" ")
        if node.name in {"td", "th"}:
            append_text(" | ")
        if is_block:
            boundary()

    walk(root)
    raw_text = "".join(parts)
    lines: list[str] = []
    blank = False
    for raw_line in raw_text.splitlines():
        line = re.sub(r"[ \t]+", " ", raw_line).strip(" |	")
        if line:
            lines.append(line)
            blank = False
        elif lines and not blank:
            lines.append("")
            blank = True
    text = "\n".join(lines).strip()
    text = re.sub(
        r"(?is)\bhome\s+about\s+sbp\s+publications\s+economic\s+data\s+"
        r"press\s+releases\s+circulars/notifications\b.*$",
        "",
        text,
    )
    return re.sub(
        r"(?is)\bbest\s+view\s+screen\s+resolution\s*:.*$", "", text
    ).strip()


# Flat asset store the redesigned site consolidated most circular attachments into.
# Defined here rather than in `circulars` because that module already imports this one.
ASSET_BASE_URL = "https://www.sbp.org.pk/assets/documents/circulars/"
ATTACHMENT_EXTENSIONS = (".pdf", ".doc", ".docx", ".xls", ".xlsx")


def extract_automation_path(soup: BeautifulSoup) -> str | None:
    """Return the legacy department/year path from the hidden automationPathHolder span.

    Archived-era circular pages carry `<span id="automationPathHolder">/psd/2016/
    index.htm</span>` — a leftover of the pre-redesign URL structure. SBP's own
    front-end (`circular-inner.js`) uses it to reconstruct download links for the
    bare relative hrefs those pages emit (e.g. `href="C3-Annexure-A.pdf"`); we mirror
    that logic since it's the only source of the original per-department/year path.
    """
    holder = soup.find(id="automationPathHolder")
    if holder is None:
        return None
    text = holder.get_text().strip()
    if not text:
        return None
    text = re.sub(r"^https?://(?:www\.)?sbp\.org\.pk", "", text, flags=re.IGNORECASE)
    text = text.split("?")[0].split("#")[0]
    text = text.replace("\\", "/")
    text = re.sub(r"/[^/]*$", "/", text)
    return text.strip("/") or None


def resolve_attachment_href(href: str, base_url: str, automation_path: str | None) -> str:
    """Resolve one anchor href the way SBP's own circular page resolves it.

    A bare relative filename (`href="C3-Annex.pdf"`, no directory component) is an
    archived-era enclosure. Joining it to the circular's pretty URL yields a dead
    path like `/circulars/C3-Annex.pdf`; the live page instead rebuilds it against
    the asset store using `automationPathHolder`, giving
    `/assets/documents/circulars/bsrvd/2012/C3-Annex.pdf`. Mirroring that here keeps
    the rendered link pointing at the real file and lets it match the stored
    attachment, which `detect_attachments` resolves the same way.
    """
    if "/" in href or re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", href):
        return urljoin(base_url, href)
    # Only enclosures live in the asset store; a bare "index.htm" is still navigation.
    if not href.split("?")[0].split("#")[0].lower().endswith(ATTACHMENT_EXTENSIONS):
        return urljoin(base_url, href)
    root = f"{ASSET_BASE_URL}{automation_path}/" if automation_path else ASSET_BASE_URL
    return urljoin(root, href)


def clean_sbp_html(html_content: bytes, base_url: str = "") -> str:
    soup = BeautifulSoup(html_content, "html.parser")

    for tag in soup.find_all(["head", "script", "style", "noscript", "link", "meta"]):
        tag.decompose()

    if base_url:
        automation_path = extract_automation_path(soup)
        for img in soup.find_all("img"):
            src = img.get("src", "")
            if src and not src.startswith(("http://", "https://", "data:")):
                img["src"] = urljoin(base_url, src)
        for a in soup.find_all("a"):
            href = a.get("href", "")
            if href and not href.startswith(("http://", "https://", "#", "javascript:", "mailto:")):
                a["href"] = resolve_attachment_href(href, base_url, automation_path)
            a["target"] = "_blank"
            a["rel"] = "noopener noreferrer"

    body, is_new_site = _content_root(soup)
    if not body:
        return "<p>No content found</p>"

    for selector in NOISE_SELECTORS:
        for tag in body.select(selector):
            tag.decompose()

    # Archived (table-based) pages need the legacy navigation-chrome stripping; the new
    # site's content container is already clean, so this whole pass is skipped there.
    if not is_new_site:
        tables = body.find_all("table")
        for table in tables:
            text = table.get_text().strip().lower()
            if not text:
                table.decompose()
                continue

            links = table.find_all("a")
            link_count = len(links)

            if link_count >= 3 and len(text) < 500:
                if any(p in text for p in NAV_PATTERNS):
                    table.decompose()
                    continue

            if len(text) < 200 and any(p in text for p in NAV_PATTERNS):
                table.decompose()

        for table in body.find_all("table"):
            if not table.get_text(strip=True):
                table.decompose()
                continue
            for tr in table.find_all("tr"):
                row_text = _normalize_text(tr.get_text(" ", strip=True))
                if not row_text:
                    tr.decompose()
                    continue
                if _is_navigation_row(tr):
                    tr.decompose()
                    continue
                imgs = tr.find_all("img")
                cells = tr.find_all(["td", "th"])
                if imgs and all(not td.get_text(strip=True) for td in cells):
                    tr.decompose()

        for table in body.find_all("table"):
            if not table.get_text(strip=True):
                table.decompose()

        for tag in body.find_all(["font", "span", "div", "p"]):
            if _is_navigation_link_group(tag):
                tag.decompose()

    for font in soup.find_all("font"):
        font.unwrap()

    for tag in soup.find_all(style=True):
        del tag["style"]

    for tag in soup.find_all(bgcolor=True):
        del tag["bgcolor"]

    for tag in soup.find_all(background=True):
        del tag["background"]

    for tag in soup.find_all(color=True):
        del tag["color"]

    body_tag = soup.find("body")
    if body_tag:
        for attr in ("text", "link", "vlink", "alink"):
            body_tag.attrs.pop(attr, None)

    for img in soup.find_all("img"):
        src = img.get("src", "")
        if any(kw in src.lower() for kw in ["logo", "banner", "header", "footer", "nav", "bg", "background", "back"]):
            img.decompose()

    for br in soup.find_all("br"):
        if br.parent and len(br.parent.get_text(strip=True)) == 0:
            br.decompose()

    result = str(body)
    return result
