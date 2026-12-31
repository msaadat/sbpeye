from __future__ import annotations

import hashlib
import json
import os
import re
from collections import Counter
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any

from .document_structure import (
    PAGE_MARKER_RE,
    Passage,
    is_part_heading,
    pdf_elements,
    read_passages,
    text_elements,
    transcribed_elements,
    unreadable_pages,
)
from .documents import document_from_attachment, document_from_circular
from .env import PARSE_CACHE_DIR as _PARSE_CACHE_DIR


DIRECTIVE_RE = re.compile(
    r"\b(shall|must|may|should|required|prohibited|directed|requested|ensure)\b",
    re.IGNORECASE,
)
MAX_UNIT_WORDS = 600
UNIT_PART_WORDS = 450
MAX_BLOCK_WORDS = 1_800


@dataclass(frozen=True)
class ReferenceUnit:
    unit_id: str
    ref: str
    doc_id: str
    doc_type: str
    doc_label: str
    source_text: str
    heading_path: list[str]
    page_start: int | None
    page_end: int | None
    start_offset: int
    end_offset: int
    oversized: bool
    kind: str = "text"

    def payload(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class AnalysisBlock:
    block_id: str
    ref: str
    doc_id: str
    doc_type: str
    doc_label: str
    block_type: str
    source_text: str
    source_unit_ids: list[str]
    heading_path: list[str]
    page_start: int | None
    page_end: int | None

    def payload(self) -> dict[str, Any]:
        return asdict(self)


def automatic_na_reason(source_text: str) -> str | None:
    """Identify extraction artifacts that do not need an LLM classification."""
    text = re.sub(r"\s+", " ", source_text).strip()
    if re.search(r"<\s*MM\s*-\s*YYYY\s*>|_{5,}|\bxx\s+of\s+20\d{2}\b", text, re.I):
        return "template_placeholder"

    format_count = len(re.findall(r"\bformat\b", text, re.I))
    table_terms = sum(
        bool(re.search(pattern, text, re.I))
        for pattern in (
            r"\bgeneral\s+format\b",
            r"\baccounting\s+format\b",
            r"\bISO\s+3166-1\b",
        )
    )
    if (
        not re.search(r"[.!?;:]", text)
        and not DIRECTIVE_RE.search(text)
        and (format_count >= 3 or table_terms >= 2)
    ):
        return "table_header"
    return None


def _unit_id(doc_id: str, source_ref: str, text: str) -> str:
    digest = hashlib.sha256(
        f"{doc_id}\0{source_ref}\0{text}".encode("utf-8")
    ).hexdigest()[:20]
    return f"{doc_id}:{digest}"


def _heading_references(heading_path: list[str]) -> list[str]:
    references: list[str] = []
    structural_index = 0
    for heading in heading_path:
        if is_part_heading(heading):
            references.append(heading)
            continue
        label = "Section" if structural_index == 0 else "Subsection"
        structural_index += 1
        references.append(
            heading if heading.casefold().startswith(label.casefold()) else f"{label} {heading}"
        )
    return references


def _hierarchical_reference(
    heading_path: list[str],
    *,
    markers: list[str] | None = None,
    terminal: str | None = None,
) -> str:
    parts = _heading_references(heading_path)
    marker_labels = ("Para", "Sub-para", "Clause", "Sub-clause", "Item")
    for index, marker in enumerate(markers or []):
        label = marker_labels[index] if index < len(marker_labels) else "Sub-item"
        parts.append(f"{label} {marker}")
    if terminal:
        parts.append(terminal)
    return " > ".join(parts)


def _split_oversized_unit(unit: ReferenceUnit) -> list[ReferenceUnit]:
    words = unit.source_text.split()
    if len(words) <= MAX_UNIT_WORDS or unit.kind in {"form", "table"}:
        return [unit]
    parts: list[ReferenceUnit] = []
    for index, start in enumerate(range(0, len(words), UNIT_PART_WORDS), start=1):
        text = " ".join(words[start:start + UNIT_PART_WORDS])
        ref = f"{unit.ref} (part {index})"
        parts.append(replace(
            unit,
            unit_id=_unit_id(unit.doc_id, f"{unit.unit_id}:{index}", text),
            ref=ref,
            source_text=text,
            oversized=True,
        ))
    return parts


def _read_document(document: dict[str, Any]) -> list[Passage]:
    """Passages from the original PDF when we hold it, else from the extracted text."""
    if local_path := document.get("local_path"):
        path = Path(local_path)
        if not path.is_file():
            raise FileNotFoundError(f"Cached document is missing: {path}")
        ocr_text = document.get("ocr_text") or {}
        elements = pdf_elements(path)
        if ocr_text:
            elements = [element for element in elements if element.page not in ocr_text]
            for page, page_text in ocr_text.items():
                elements += transcribed_elements(page_text, page)
            elements.sort(key=lambda element: element.page)
        return read_passages(elements)
    text = str(document.get("text") or "")
    if not PAGE_MARKER_RE.sub("", text).strip():
        raise ValueError("Document has no content to parse.")
    return read_passages(text_elements(text))


def reference_units(
    document: dict[str, Any], passages: list[Passage]
) -> list[ReferenceUnit]:
    """Give every passage a reference a reader can follow back to the document."""
    numbered_paths = {tuple(p.heading_path) for p in passages if p.markers}
    paragraph_counts: Counter[tuple[str, ...]] = Counter()
    reference_counts: Counter[str] = Counter()
    table_count = 0
    units: list[ReferenceUnit] = []
    for index, passage in enumerate(passages):
        path = passage.heading_path
        if passage.markers:
            ref = _hierarchical_reference(path, markers=passage.markers)
        elif passage.kind == "table":
            table_count += 1
            ref = _hierarchical_reference(path, terminal=f"Table {table_count}")
        else:
            key = tuple(path)
            paragraph_counts[key] += 1
            # "Para 2" has to mean the paragraph SBP numbered 2 wherever it numbers them.
            label = "Unnumbered para" if key in numbered_paths else "Para"
            ref = _hierarchical_reference(path, terminal=f"{label} {paragraph_counts[key]}")
        reference_counts[ref] += 1
        if reference_counts[ref] > 1:
            ref = f"{ref} (occurrence {reference_counts[ref]})"
        units.extend(_split_oversized_unit(ReferenceUnit(
            unit_id=_unit_id(document["doc_id"], str(index), passage.text),
            ref=ref,
            doc_id=document["doc_id"],
            doc_type=document["doc_type"],
            doc_label=document["doc_label"],
            source_text=passage.text,
            heading_path=path,
            page_start=passage.page_start,
            page_end=passage.page_end,
            start_offset=0,
            end_offset=len(passage.text),
            oversized=len(passage.text.split()) > MAX_UNIT_WORDS,
            kind=passage.kind,
        )))
    return units


def scanned_page_gap(document: dict[str, Any]) -> dict[str, Any] | None:
    """The coverage gap for a PDF's image-only pages, or None when all can be read."""
    local_path = document.get("local_path")
    if not local_path:
        return None
    ocr_text = document.get("ocr_text") or {}
    pages = [page for page in unreadable_pages(Path(local_path)) if page not in ocr_text]
    if not pages:
        return None
    ranges: list[list[int]] = []
    for page in pages:
        if ranges and page == ranges[-1][1] + 1:
            ranges[-1][1] = page
        else:
            ranges.append([page, page])
    listed = ", ".join(str(a) if a == b else f"{a}-{b}" for a, b in ranges)
    return {
        "doc_id": document["doc_id"],
        "doc_type": document["doc_type"],
        "doc_label": document["doc_label"],
        "reason": "scanned_pages",
        "error": f"No readable text on page {listed}." if len(pages) == 1 else f"No readable text on pages {listed}.",
        "page_start": pages[0],
        "page_end": pages[-1],
    }


# --------------------------------------------------------------------- parse cache
#
# Laying out a long PDF takes seconds to minutes and holds the lock every other parse waits
# on. The same document is parsed once per feature — twice for a single "generate all" run,
# which does checklist and entities back to back — and a regeneration after a prompt change
# would pay again for a parse that cannot have changed.
#
# The parse is a pure function of (segmentation code, doc_id, input bytes), so it is
# cached on exactly that and never needs invalidating: a re-scraped file whose bytes
# differ hashes differently and simply misses. `doc_id` is in the key because unit ids
# are derived from it — the same bytes under a different id are a different parse.
#
# On disk rather than in SQLite: nothing ever queries these, they are only ever fetched
# whole by exact key, and keeping them out of `sbpeye.db` means a stale cache is fixed
# with `rm -rf files/cache/parses`. Entries are content-keyed, so the directory is bounded
# the corpus rather than by how often analysis is re-run — superseded editions leave an
# orphan each, which is the cost of never having to reason about invalidation.
PARSE_CACHE_DIR = _PARSE_CACHE_DIR
# Bump when a change to `document_structure` or `reference_units` would produce different units for
# the same bytes. Every cached entry then misses and is rebuilt on next use.
PARSE_CACHE_VERSION = 3


def _parse_cache_key(document: dict[str, Any]) -> str | None:
    """Content-derived cache key, or None when the document should not be cached."""
    local_path = document.get("local_path")
    if local_path:
        try:
            payload = Path(local_path).read_bytes()
        except OSError:
            # Missing or unreadable file: let the real parse raise the honest error.
            return None
        if ocr_text := document.get("ocr_text"):
            payload += json.dumps(sorted(ocr_text.items())).encode("utf-8")
    else:
        payload = str(document.get("text") or "").strip().encode("utf-8")
        if not payload:
            return None

    digest = hashlib.sha256()
    for part in (str(PARSE_CACHE_VERSION).encode(), str(document.get("doc_id") or "").encode()):
        digest.update(part)
        digest.update(b"\0")
    digest.update(payload)
    return digest.hexdigest()


def _parse_cache_path(key: str) -> Path:
    # Sharded: a flat directory holding one entry per circular, attachment and law
    # version is tens of thousands of files.
    return PARSE_CACHE_DIR / key[:2] / f"{key}.json"


def _load_cached_units(key: str) -> list[ReferenceUnit] | None:
    path = _parse_cache_path(key)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return [ReferenceUnit(**entry) for entry in raw]
    except FileNotFoundError:
        return None
    except Exception:
        # Truncated or written by an incompatible build: treat as a miss and let the
        # rebuild overwrite it, rather than failing the analysis over a cache artifact.
        return None


def _store_cached_units(key: str, units: list[ReferenceUnit]) -> None:
    path = _parse_cache_path(key)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        # Write-then-rename: a parse takes minutes and can be interrupted, and a
        # half-written entry that later parses as valid JSON would be silent corruption.
        temporary = path.with_suffix(f".{os.getpid()}.tmp")
        temporary.write_text(
            json.dumps([unit.payload() for unit in units]), encoding="utf-8"
        )
        temporary.replace(path)
    except OSError:
        # A cache that cannot be written is a slow pipeline, not a broken one.
        pass


def segment_document(
    document: dict[str, Any], *, use_cache: bool = True
) -> list[ReferenceUnit]:
    key = _parse_cache_key(document) if use_cache else None
    if key is not None:
        cached = _load_cached_units(key)
        if cached is not None:
            return cached

    units = reference_units(document, _read_document(document))
    if key is not None:
        _store_cached_units(key, units)
    return units


def build_checklist_corpus(circular) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    documents: list[dict[str, Any]] = []
    gaps: list[dict[str, Any]] = []
    circular_document = document_from_circular(circular)
    if circular_document["text"].strip():
        documents.append(circular_document)
    else:
        gaps.append({
            "doc_id": circular.id,
            "doc_type": "circular",
            "doc_label": circular_document["doc_label"],
            "reason": "missing_text",
        })

    for attachment in sorted(circular.attachments, key=lambda item: item.filename.lower()):
        if (attachment.file_type or "").lower() != "pdf":
            continue
        document = document_from_attachment(attachment)
        local_path = document.get("local_path")
        if local_path and Path(local_path).is_file():
            documents.append(document)
        else:
            gaps.append({
                "doc_id": attachment.id,
                "doc_type": "attachment",
                "doc_label": attachment.filename,
                "reason": "missing_file",
                "error": attachment.extraction_error,
            })
    return documents, gaps


def segment_corpus(documents: list[dict[str, Any]]) -> list[ReferenceUnit]:
    return [unit for document in documents for unit in segment_document(document)]


def _analysis_block_id(doc_id: str, unit_ids: list[str]) -> str:
    digest = hashlib.sha256(f"{doc_id}\0{'|'.join(unit_ids)}".encode("utf-8")).hexdigest()[:20]
    return f"{doc_id}:block:{digest}"


def _block_source_text(units: list[ReferenceUnit]) -> str:
    sections: list[str] = []
    for unit in units:
        page = unit.page_start if unit.page_start is not None else "HTML"
        sections.append(
            f"[SOURCE_ID: {unit.unit_id}]\n"
            f"Reference: {unit.ref}\n"
            f"Page: {page}\n"
            f"{unit.source_text}"
        )
    return "\n\n".join(sections)


def build_analysis_blocks(units: list[ReferenceUnit]) -> list[AnalysisBlock]:
    """Group provenance-rich atoms into complete sections for checklist extraction."""
    grouped: list[list[ReferenceUnit]] = []
    current: list[ReferenceUnit] = []
    current_key: tuple[Any, ...] | None = None
    current_words = 0

    def flush() -> None:
        nonlocal current, current_key, current_words
        if current:
            if (
                any(unit.kind in {"form", "table"} for unit in current)
                or not all(automatic_na_reason(unit.source_text) for unit in current)
            ):
                grouped.append(current)
        current = []
        current_key = None
        current_words = 0

    for unit in units:
        word_count = len(unit.source_text.split())
        atomic = unit.kind in {"form", "table"}
        key = (
            unit.doc_id,
            tuple(unit.heading_path),
            unit.kind if atomic else "section",
            unit.page_start if not unit.heading_path else None,
        )
        if atomic:
            flush()
            current = [unit]
            flush()
            continue
        if current and (key != current_key or current_words + word_count > MAX_BLOCK_WORDS):
            flush()
        if not current:
            current_key = key
        current.append(unit)
        current_words += word_count
    flush()

    def group_type(block_units: list[ReferenceUnit]) -> str:
        if any(unit.kind == "form" for unit in block_units):
            return "form"
        heading_text = " ".join(block_units[0].heading_path)
        combined_text = " ".join(unit.source_text for unit in block_units)
        form_heading = re.search(
            r"\b(?:application|certificate|proforma|questionnaire|template|form)\b",
            heading_text,
            re.IGNORECASE,
        )
        placeholders = len(re.findall(
            r"_{3,}|(?:\\_){3,}|<[^>]+>|\b20xx\b",
            combined_text,
            re.IGNORECASE,
        ))
        if form_heading or placeholders >= 2:
            return "form"
        if any(unit.kind == "table" for unit in block_units):
            return "table"
        return "regulation"

    merged_groups: list[list[ReferenceUnit]] = []
    for block_units in grouped:
        block_kind = group_type(block_units)
        part = next(
            (heading for heading in block_units[0].heading_path if is_part_heading(heading)),
            None,
        )
        if merged_groups:
            previous = merged_groups[-1]
            previous_kind = group_type(previous)
            previous_part = next(
                (heading for heading in previous[0].heading_path if is_part_heading(heading)),
                None,
            )
            combined_words = sum(len(unit.source_text.split()) for unit in [*previous, *block_units])
            previous_words = sum(len(unit.source_text.split()) for unit in previous)
            compatible_kinds = (
                block_kind in {"form", "table"}
                and (
                    previous_kind in {"form", "table"}
                    or (previous_kind == "regulation" and previous_words <= 60)
                )
            )
            if (
                part is not None
                and part == previous_part
                and compatible_kinds
                and combined_words <= MAX_BLOCK_WORDS
            ):
                previous.extend(block_units)
                continue
        merged_groups.append(block_units)
    grouped = merged_groups

    blocks: list[AnalysisBlock] = []
    ref_counts: dict[str, int] = {}
    for block_units in grouped:
        first = block_units[0]
        heading_path = list(first.heading_path)
        block_type = group_type(block_units)
        base_ref = _hierarchical_reference(heading_path)
        if not base_ref:
            page = first.page_start if first.page_start is not None else "HTML"
            base_ref = f"Page {page}"
        if len(block_units) == 1 and first.kind in {"form", "table"}:
            base_ref = first.ref
        elif block_type in {"form", "table"}:
            base_ref = _hierarchical_reference(heading_path, terminal=block_type.title())
        ref_counts[base_ref] = ref_counts.get(base_ref, 0) + 1
        occurrence = ref_counts[base_ref]
        ref = base_ref if occurrence == 1 else f"{base_ref} (block {occurrence})"
        unit_ids = [unit.unit_id for unit in block_units]
        pages = [
            page
            for unit in block_units
            for page in (unit.page_start, unit.page_end)
            if page is not None
        ]
        blocks.append(AnalysisBlock(
            block_id=_analysis_block_id(first.doc_id, unit_ids),
            ref=ref,
            doc_id=first.doc_id,
            doc_type=first.doc_type,
            doc_label=first.doc_label,
            block_type=block_type,
            source_text=_block_source_text(block_units),
            source_unit_ids=unit_ids,
            heading_path=heading_path,
            page_start=min(pages) if pages else None,
            page_end=max(pages) if pages else None,
        ))
    return blocks


def build_extraction_batches(
    blocks: list[AnalysisBlock],
    budget_tokens: int,
    estimate_fn,
) -> list[list[AnalysisBlock]]:
    """Greedily pack blocks (in document order) into the fewest batches that fit.

    A batch's combined source text is kept under ``budget_tokens`` (estimated via
    ``estimate_fn``). When every block fits in one batch the result is a single
    batch, giving the whole-document fast path for free. A block larger than the
    budget on its own becomes an isolated batch; the caller is responsible for any
    further size handling on that block.
    """
    batches: list[list[AnalysisBlock]] = []
    current: list[AnalysisBlock] = []
    current_tokens = 0
    for block in blocks:
        block_tokens = estimate_fn(block.source_text)
        if current and current_tokens + block_tokens > budget_tokens:
            batches.append(current)
            current = []
            current_tokens = 0
        current.append(block)
        current_tokens += block_tokens
    if current:
        batches.append(current)
    return batches


# Chunk geometry for the semantic index. Measured on the live corpus (section 12.1 of
# docs/INVENTORY_SEARCH_PLAN.md): at 350 words a mean-pooled vector encodes the passage's
# dominant topic, so a circular that carries one AML paragraph inside a document about
# something else scores as if it never mentioned AML. Mention-sized chunks lift deep
# recall — "call centre" R@50 went 73% -> 90% — at ~4x the chunk count.
#
# 130 rather than the 100 that was measured: layer 3 of the inventory search quotes from
# the matched chunk, and it needs enough surrounding text to pick a sensible span.
INDEX_CHUNK_MAX_WORDS = 130
INDEX_CHUNK_OVERLAP_WORDS = 30


def prepare_index_chunks(document: dict[str, Any]) -> list[dict[str, Any]]:
    """Chunks as written to the vector store. The one canonical geometry.

    Every path that writes embeddings and every path that predicts how many chunks a
    source *should* have must go through here, or the ledger's `expected_chunks` will
    disagree with reality for reasons no one can reconstruct.
    """
    return prepare_reference_chunks(
        document,
        max_words=INDEX_CHUNK_MAX_WORDS,
        overlap_words=INDEX_CHUNK_OVERLAP_WORDS,
    )


def prepare_reference_chunks(
    document: dict[str, Any], max_words: int = 350, overlap_words: int = 75
) -> list[dict[str, Any]]:
    """Prepare lightweight retrieval chunks without invoking the PDF pipeline."""
    chunks: list[dict[str, Any]] = []
    text = str(document.get("text") or "").strip()
    page_matches = list(PAGE_MARKER_RE.finditer(text))
    pages: list[tuple[int | None, str]] = []
    if page_matches:
        for index, match in enumerate(page_matches):
            end = page_matches[index + 1].start() if index + 1 < len(page_matches) else len(text)
            pages.append((int(match.group(1)), text[match.end():end].strip()))
    elif text:
        pages.append((None, text))

    chunk_index = 0
    source_cursor = 0
    for page_number, page_text in pages:
        words = page_text.split()
        step = max(1, max_words - overlap_words)
        starts = [0] if len(words) <= max_words else list(range(0, len(words), step))
        for page_chunk_index, start in enumerate(starts):
            body = " ".join(words[start:start + max_words])
            if not body:
                continue
            chunk_index += 1
            ref = f"Page {page_number}" if page_number is not None else f"Chunk {chunk_index}"
            unit_id = _unit_id(document["doc_id"], f"{page_number}:{page_chunk_index}", body)
            chunks.append({
                "text": f"{document['doc_label']}. {ref}. {body}",
                # Same span without the label/ref prefix. The prefix is useful context
                # for a reader or an LLM, but embedding it puts a constant, correlated
                # component in every chunk of a document — see section 12.2 of
                # docs/INVENTORY_SEARCH_PLAN.md. Vector writes use this; chat and
                # checklist keep `text`.
                "embed_text": body,
                "ref": ref,
                "unit_id": unit_id,
                "page_start": page_number,
                "page_end": page_number,
                "source_start": source_cursor,
                "source_end": source_cursor + len(body),
                "unit_chunk_index": page_chunk_index,
            })
            source_cursor += len(body)
            if start + max_words >= len(words):
                break
    return chunks


def compact_required_checklist(value: str | dict[str, Any] | None) -> list[dict[str, Any]]:
    if not value:
        return []
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            return []
    if not isinstance(value, dict):
        return []

    checklist_items = value.get("checklist_items")
    if isinstance(checklist_items, list):
        return [
            {
                "ref": item.get("ref"),
                "doc_label": item.get("doc_label"),
                "requirement": item.get("requirement"),
            }
            for item in checklist_items
            if isinstance(item, dict) and item.get("classification") == "required"
        ]

    return [
        {
            "ref": unit.get("ref"),
            "doc_label": unit.get("doc_label"),
            "requirement": unit.get("source_text"),
        }
        for unit in value.get("source_units", [])
        if isinstance(unit, dict) and unit.get("classification") == "required"
    ]
