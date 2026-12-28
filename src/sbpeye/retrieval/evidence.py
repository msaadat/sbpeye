"""Search evidence and supporting helpers."""

import re
from dataclasses import dataclass
from functools import lru_cache

# ---------------------------------------------------------------------------
# Document chunking utilities (used by scraper + reindex)
# ---------------------------------------------------------------------------

_BOILERPLATE_RE = re.compile(
    r"^State Bank of Pakistan\s+Circulars?/?Notifications?\s*/?",
    re.IGNORECASE,
)


def strip_boilerplate(text: str) -> str:
    """Remove common SBP boilerplate from the start of circular text."""
    return _BOILERPLATE_RE.sub("", text).strip()


def prepare_chunks(
    title: str,
    content: str,
    max_words: int = 350,
    overlap_words: int = 75,
) -> list[str]:
    """Split content into overlapping chunks, each prefixed with the title.

    Designed for BAAI/bge-base-en-v1.5 with a 512-token context window.
    350 words ≈ 420 tokens, leaving room for title + special tokens.
    """
    content = strip_boilerplate(content or "")
    words = content.split()

    if not words:
        return [title] if title else []

    if len(words) <= max_words:
        return [f"{title}. {content}"]

    chunks: list[str] = []
    start = 0
    while start < len(words):
        end = min(start + max_words, len(words))
        chunk_body = " ".join(words[start:end])
        chunks.append(f"{title}. {chunk_body}")
        if end >= len(words):
            break
        start += max_words - overlap_words

    return chunks


# ---------------------------------------------------------------------------
# Passage primitives and match evidence
# ---------------------------------------------------------------------------

# Words in the preview window cut out of a passage.
SNIPPET_WINDOW = 25


def best_window(text: str, query_tokens: set[str], window: int = SNIPPET_WINDOW) -> str:
    """The densest `window`-word run of `text`, by count of query-matching words.

    Only ever call this on a *passage* — one retrieved chunk, or a short circular
    body (the corpus median is 164 words). Term density picks a readable line out
    of a passage; run over a whole document it reliably prefers prose *about* a
    subject to the table that states the value, because prose repeats the subject's
    words and a table states them once. Which passage matched is retrieval's answer
    to give (see `MatchEvidence`), not something to re-derive here.
    """
    if not text or not query_tokens:
        return ""
    words = text.split()
    if not words:
        return ""
    if len(words) <= window:
        return text

    # Each word is tested against the query once, then the window score *rolls*: add the
    # word entering on the right, subtract the one leaving on the left. Scoring each
    # window from scratch re-tested all 25 words at every one of the N positions, so a
    # word was examined 25 times over — O(N·window·tokens) to compute something that is
    # O(N·tokens) plus a running total.
    #
    # It read as a detail because the docstring above promises this only ever sees a
    # passage. `_scan_documents` does not keep that promise: on the lexical-only fallback
    # it previews *whole attachments*, and the largest in the corpus is 99,321 words. That
    # made this single function 87% of a search — 17.3 million inner comparisons for three
    # queries, half a second for one document. Same snippet, verified byte-for-byte
    # against the previous implementation across the attachment corpus.
    strip_punctuation = re.compile(r"[^\w]").sub
    hits = [
        1 if any(qt in w for qt in query_tokens) else 0
        for w in (strip_punctuation("", word).lower() for word in words)
    ]

    score = sum(hits[:window])
    best_score = score
    best_pos = 0
    for i in range(1, len(words) - window + 1):
        score += hits[i + window - 1] - hits[i - 1]
        if score > best_score:
            best_score = score
            best_pos = i

    end = min(len(words), best_pos + window)
    snippet = " ".join(words[best_pos:end])
    if best_pos > 0:
        snippet = "…" + snippet
    if end < len(words):
        snippet += "…"
    return snippet


def highlight_terms(text: str, query_tokens: set[str]) -> str:
    """Wrap query matches in ``<mark>`` for the search UI. Presentation only."""
    if not text or not query_tokens:
        return text or ""
    for token in query_tokens:
        if token.isalpha():
            # Matches dotted acronyms like T.T. or T.T as well as plain prefixes.
            dotted = r'\.?'.join(re.escape(c) for c in token) + r'\.?(?!\w)'
            pattern = rf"(?i)\b({dotted}|{re.escape(token)}\w*)"
        else:
            pattern = rf"(?i)\b({re.escape(token)}\w*)"
        text = re.sub(pattern, r"<mark>\1</mark>", text)
    return text


# Characters of document kept around the densest run of query terms, before the
# word-level window is cut out of it. Roughly 300 words — an order of magnitude more
# context than the 25-word window needs, so the fine pass still has room to choose.
PREVIEW_REGION_CHARS = 2000


@lru_cache(maxsize=128)
def _token_scan_pattern(tokens: frozenset[str]):
    """One compiled alternation matching any query token as a substring.

    Mirrors `best_window`'s test (`qt in word`, case-folded) rather than
    `highlight_terms`'s word-boundary one: this decides *where to look*, so being stricter
    than the scorer that follows would hide a region the scorer would have picked.

    It is still very slightly stricter in one case, and deliberately so. `best_window`
    strips punctuation *inside* a word before testing, so it matches "sme" in "S.M.E";
    this pattern does not. Allowing `[\\W_]*` between characters closes that gap and opens
    a worse one — the loose form matches letters scattered across unrelated words, which
    sent the preview to a region containing no whole query term at all. Measured over the
    corpus, the loose pattern turned 3 such misses into 192. The strict form's 3 misses
    fall back to the opening of the document, which is a reasonable preview; the loose
    form's 192 land on noise.
    """
    terms = sorted((t for t in tokens if t), key=len, reverse=True)
    if not terms:
        return None
    return re.compile("|".join(re.escape(term) for term in terms), re.IGNORECASE)


def _preview_region(
    text: str, query_tokens: set[str], span: int = PREVIEW_REGION_CHARS
) -> tuple[str, bool, bool]:
    """The `span` characters around the first query match, and whether text was cut off.

    A coarse pass in front of the fine one, and the reason previews stopped being the most
    expensive thing a search does.

    `best_window` scores every word position in Python. That is linear, but the constant is
    a Python-level loop and the input was a whole document: law editions average 45 KB and
    the largest attachment in the corpus is 99,321 words. Running it over the full text
    made it 87% of a law search. `best_window`'s own docstring says never to do this — not
    for speed, but because density across a whole document prefers prose *about* a subject
    to the table that states it — so no quality argument was holding the old behaviour up.

    **First match rather than densest**, which is a deliberate retreat from an earlier
    version of this function. Locating *every* match to pick the densest region costs 3×
    against 12×, and the reason is the opposite of the intuition: `finditer` is cheap when
    a document is full of matches and expensive when it is nearly empty of them, because it
    has to reach the end to prove there are no more. `search` stops at the first hit. The
    documents that dominate the bill are the weak matches, and those are exactly the ones
    where the densest window was never meaningful anyway.

    Measured over the corpus (five token sets, every law version and attachment):

        strategy              laws          attachments   snippet unchanged
        densest, all hits     3.1x          2.5x          44% / 79%
        first hit  (this)     12.5x         4.8x          36% / 76%

    Returns the region and whether text was dropped before and after it, so the caller can
    keep the ellipses honest.
    """
    if len(text) <= span:
        return text, False, False

    pattern = _token_scan_pattern(frozenset(query_tokens))
    match = pattern.search(text) if pattern else None
    if match is None:
        # Nothing matches, so every window scores zero and `best_window` takes the first.
        # Handing it the opening of the document reaches the same answer without the scan.
        return text[:span], False, True

    # A little lead-in, so the window is not forced to begin mid-sentence on the match.
    start = max(0, match.start() - 40)
    end = min(len(text), start + span)
    return text[start:end], start > 0, end < len(text)


def make_preview(
    text: str, query_tokens: set[str], window: int = SNIPPET_WINDOW
) -> str:
    """A short highlighted blurb for the search UI: locate a window, then mark it up.

    Only ever called on whole documents — the two fallback paths that have no retrieved
    chunk to quote (`_law_result`, `_scan_documents`). Callers holding a real passage go
    straight to `best_window`, which is what it is documented for.
    """
    region, cut_before, cut_after = _preview_region(text, query_tokens)
    snippet = best_window(region, query_tokens, window)
    # `best_window` marks its own edges, but it only sees the region — so a window sitting
    # flush against a cut looks like the start or end of the document unless said here.
    if snippet:
        if cut_before and not snippet.startswith("…"):
            snippet = "…" + snippet
        if cut_after and not snippet.endswith("…"):
            snippet = snippet + "…"
    return highlight_terms(snippet, query_tokens)


def _window_density(window_text: str, query_tokens: set[str]) -> int:
    """How many words of a preview window match the query. Used only to choose
    between passages retrieval already ranked as comparable."""
    return sum(
        1
        for word in window_text.split()
        if any(qt in re.sub(r"[^\w]", "", word).lower() for qt in query_tokens)
    )


@dataclass(frozen=True)
class MatchEvidence:
    """Where a hit actually came from, carried out of the retriever.

    The vector arm knows which chunk matched. Collapsing that to a document rank for
    RRF is right for *ranking* and lossy for everything else, so the chunk rides along
    here instead of being reconstructed downstream by guesswork. `doc_type` and
    `source_id` mirror the chunk metadata written at index time: an attachment chunk
    carries its attachment id, a circular-body chunk carries none, a law chunk carries
    the version whose text is in force.
    """

    text: str
    doc_type: str                    # "circular" | "attachment" | "law"
    source_id: str | None = None     # attachment id, or law version id
    source_label: str | None = None  # attachment filename
    page: int | None = None
    source_ref: str | None = None
    distance: float | None = None
    chunk_index: int | None = None
    # Fetched for its position next to a hit, not because it matched. It travels with
    # the hit so a paragraph split across a chunk boundary arrives whole; it never
    # decides the snippet or the page a result cites.
    is_neighbour: bool = False


def _evidence_from_chunk(
    meta: dict, text: str, distance: float | None
) -> MatchEvidence:
    """Build evidence from one Chroma chunk's metadata, for either corpus."""
    doc_type = meta.get("doc_type") or "circular"
    if doc_type == "law":
        source_id = meta.get("version_id")
        source_label = meta.get("part_label") or meta.get("title") or None
    else:
        source_id = meta.get("attachment_id")
        source_label = meta.get("filename") if source_id else None
    return MatchEvidence(
        text=text or "",
        doc_type=doc_type,
        source_id=source_id,
        source_label=source_label,
        page=meta.get("page_start"),
        source_ref=meta.get("ref"),
        distance=distance,
        chunk_index=meta.get("chunk_index"),
    )


def choose_evidence(
    evidence: list[MatchEvidence], query_tokens: set[str]
) -> tuple[MatchEvidence, str] | None:
    """Pick which matched passage to show, and its preview.

    Retrieval decides *which passages are candidates*; this only decides which of
    those to put in front of the reader. Nearest-by-embedding is not automatically
    the most informative: the top two chunks of a document are routinely separated
    by a rounding error in distance while one holds a heading and the other holds
    the table the question is about. Among passages retrieval already scored as
    comparable, term density is a fair way to break the tie — the failure mode it
    has over a whole document (preferring prose about a subject to the figure
    itself) needs a large field of unmatched text to bite, and there isn't one here.

    Ties keep the retrieval order, so the nearest chunk wins when nothing separates
    them on density.
    """
    matched = [item for item in evidence if item.text and not item.is_neighbour]
    scored = [
        (item, best_window(item.text, query_tokens))
        for item in (matched or evidence)
        if item.text
    ]
    if not scored:
        return None
    item, window = max(
        scored, key=lambda pair: _window_density(pair[1], query_tokens)
    )
    return item, highlight_terms(window, query_tokens)


# Any numbered provision heading, used only to measure how many a chunk holds. A table
# of contents is heading-shaped by construction and lists every topic of the document,
# so it out-scores the provision itself on any term-density measure. Shared with
# `chat_retrieval.IndexedDocumentRetriever.section`, which found the same failure on
# the SBP Act's contents page and settles it the same way: count the headings.
_HEADING_SCAN = re.compile(r"(?:^|[^0-9A-Za-z])\d{1,3}[A-Z]{0,2}\s*[.:)]\s*[-–—]*\s*[A-Z]")
# A chunk holding this many headings, or this many dotted leaders, is a listing of the
# document rather than a part of it. Measured on the Basel III liquidity annexure: the
# contents page carries 30+ headings and 40 leaders, the densest real provision 6 and 0.
_LISTING_HEADINGS = 10
_LISTING_LEADERS = 3


def is_listing_chunk(text: str) -> bool:
    """Whether a chunk is a contents page or index rather than provision text."""
    return (
        text.count(".....") >= _LISTING_LEADERS
        or len(_HEADING_SCAN.findall(text)) >= _LISTING_HEADINGS
    )


def _passage_density(item: MatchEvidence, query_tokens: set[str]) -> int:
    # A listing chunk ranks below every real passage: it names the answer's heading
    # and holds none of its text, which is the one way density misleads badly.
    if is_listing_chunk(item.text):
        return -1
    return _window_density(best_window(item.text, query_tokens), query_tokens)


def order_evidence(
    evidence: list[MatchEvidence], query_tokens: set[str], *, radius: int = 1
) -> list[MatchEvidence]:
    """Order a document's evidence for a reader: best run first, each run in page order.

    Retrieval order is distance order, and within one document distance is a poor
    guide to which chunk holds the answer — on the Basel III liquidity annexure the
    query "stable deposits … run-off rates" ranked the LCR scope paragraph and a
    reporting template above the paragraph that defines stable deposits, because
    those repeat "LCR" and the definition does not. Term density, the tie-break
    `choose_evidence` already applies to pick a snippet, separates them: the
    definition carries "stable", "retail deposits", "insured" and "run-off"; the
    template carries "LCR" three times.

    Neighbours (`is_neighbour`) complicate a plain sort. A hit and the chunk before it
    are one passage split by the chunker, and a reader that gets them apart, or
    reversed, reads a rule that was never written. So each hit is taken with the chunks
    within `radius` of it as one passage; passages that *overlap* — two hits a chunk
    apart share a neighbour — are one passage and merge; passages that are merely
    adjacent do not, because a hit on page 7 and a hit on page 8 are two findings
    even when the chunker numbered them consecutively, and merging them would let one
    long stretch of a document crowd out a better hit further in. Passages are ranked
    by their densest hit, ties by retrieval order, and read in document order inside.
    """
    if not evidence:
        return []
    position = {id(item): index for index, item in enumerate(evidence)}
    by_key: dict[tuple[str | None, int], MatchEvidence] = {}
    loose: list[MatchEvidence] = []
    for item in evidence:
        if item.chunk_index is None:
            loose.append(item)
        else:
            by_key.setdefault((item.source_id, item.chunk_index), item)
    hits = sorted(
        (item for item in by_key.values() if not item.is_neighbour),
        key=lambda item: (-_passage_density(item, query_tokens), position[id(item)]),
    )
    # Neighbours whose hit was dropped by `_collect_evidence`'s cap have no passage to
    # join; they are hits of their own, ranked last, rather than lost.
    orphans = sorted(
        (item for item in by_key.values() if item.is_neighbour),
        key=lambda item: position[id(item)],
    )
    passages: list[set[tuple[str | None, int]]] = []
    for hit in hits + orphans:
        window = {
            (hit.source_id, index)
            for index in range(hit.chunk_index - radius, hit.chunk_index + radius + 1)
            if (hit.source_id, index) in by_key
        }
        if hit.is_neighbour:
            window = {(hit.source_id, hit.chunk_index)}
        joined = next((run for run in passages if run & window), None)
        if joined is None:
            passages.append(window)
        else:
            joined |= window
    ordered = [
        by_key[key] for run in passages for key in sorted(run, key=lambda key: key[1])
    ]
    return ordered + sorted(loose, key=lambda item: position[id(item)])


def _collect_evidence(
    results: dict, owner_key: str, keep: int, attachment_keep: int | None = None
) -> tuple[dict[str, int], dict[str, list[MatchEvidence]]]:
    """Split one Chroma response into per-owner ranks and per-owner evidence.

    `owner_key` is the metadata field that names the thing being ranked —
    ``circular_id`` for circulars, ``document_id`` for laws. Ranks are unchanged
    from the old de-duplicating loop, so RRF fusion behaves exactly as before; the
    evidence is the part that used to be dropped on the floor.

    `keep` bounds the body chunks retained per owner and `attachment_keep` (default:
    the same) the attachment chunks — counted separately, because a covering letter
    and its annexure are different sizes of thing. Three chunks covers a two-page
    letter; on a 222-chunk annexure it is the whole of what the model will ever see
    of the document, chosen by global distance rank. Measured on the Basel III
    liquidity question, the defining paragraph was the annexure's 4th and 5th nearest
    chunk — retrieved, then discarded here at a cap of 3.
    """
    ranks: dict[str, int] = {}
    evidence: dict[str, list[MatchEvidence]] = {}
    attachment_keep = keep if attachment_keep is None else attachment_keep
    retained: dict[tuple[str, bool], int] = {}
    ids = results["ids"][0] if results.get("ids") else []
    metas = results["metadatas"][0] if results.get("metadatas") else []
    documents = results["documents"][0] if results.get("documents") else []
    distances = results["distances"][0] if results.get("distances") else []

    for index, chunk_id in enumerate(ids):
        meta = metas[index] if index < len(metas) else {}
        owner_id = meta.get(owner_key, chunk_id)
        if owner_id not in ranks:
            ranks[owner_id] = len(ranks) + 1
        chunk_text = documents[index] if index < len(documents) else ""
        # Ranking never depends on the stored text, but quoting does. A chunk whose
        # text did not come back is still a legitimate rank and a useless quote, so
        # it is left out of the evidence and the caller falls back to scanning.
        if not chunk_text:
            continue
        is_attachment = meta.get("doc_type") == "attachment"
        slot = (owner_id, is_attachment)
        if retained.get(slot, 0) >= (attachment_keep if is_attachment else keep):
            continue
        retained[slot] = retained.get(slot, 0) + 1
        evidence.setdefault(owner_id, []).append(
            _evidence_from_chunk(
                meta,
                chunk_text,
                distances[index] if index < len(distances) else None,
            )
        )
    return ranks, evidence
