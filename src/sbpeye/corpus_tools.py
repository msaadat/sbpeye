"""The corpus, read by an outside agent: what the MCP server calls (`mcp_server.py`).

Two halves, both provider-free and read-only (`docs/MCP_SERVER_PLAN.md`):

* `CorpusSession` — the chat's own retrieval tools (`ai.CorpusTools`), one instance per MCP
  session so the passage ledger spans that session the way it spans a chat turn. The
  caller sets the budget per call (`max_chars`), where the chat derives it from its own
  model's window.
* Plain functions over stored analysis — summaries, tags, checklists, entities,
  relationships, chain consolidations, facets and original files. Each reports what was
  never generated as ``"not_generated"`` rather than generating it: nothing here calls a
  model.

Every function takes a SQLAlchemy session and returns JSON-ready data. Nothing commits,
with one exception the routes already make: fetching a file that is not yet on disk caches
it, exactly as `/api/documents/{id}/content` does.
"""

from __future__ import annotations

import copy
import heapq
import json
import re
import threading
import time
from collections import OrderedDict
from datetime import datetime
from typing import Any, Callable

from sqlalchemy import extract, func, or_
from sqlalchemy.orm import Session, defer, joinedload, selectinload

from .corpus.readers import CorpusTools
from .corpus.values import VALUES_TOOL_MIN_COVERAGE, values_coverage
from .citation_handles import TOKEN_PATTERN, CitationHandles
from .ocr import machine_read_pages

# What a caller may ask for. Below the floor a search row is a title and nothing else;
# the ceiling is the largest `search_corpus` response measured (~75k) with headroom.
MCP_MIN_CHARS = 2_000
MCP_DEFAULT_CHARS = 20_000
MCP_MAX_CHARS = 120_000
# The readers spend their budget on passages; the envelope around them (titles, ranks,
# notes) is not counted by them, so they are handed this fraction and the rest is left
# for it. `fit_to_budget` is the guarantee either way.
_READER_SHARE = 0.85

# Sessions are held in memory, keyed by (token, MCP session id). Bounded both ways: an
# agent that never closes its session must not grow the process forever.
SESSION_IDLE_SECONDS = 60 * 60
MAX_SESSIONS = 500

ANALYSIS_PARTS = ("summary", "tags", "checklist", "entities")
FACET_KINDS = ("departments", "tags", "years", "law_types")

NOT_GENERATED = "not_generated"

_UUID_PATTERN = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE
)


class CorpusToolError(ValueError):
    """A request the caller can fix: an unknown document, a bad argument."""


def clamp_max_chars(value: int | None) -> int:
    if value is None:
        return MCP_DEFAULT_CHARS
    try:
        value = int(value)
    except (TypeError, ValueError):
        return MCP_DEFAULT_CHARS
    return max(MCP_MIN_CHARS, min(MCP_MAX_CHARS, value))


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _day(value: datetime | None) -> str | None:
    return value.strftime("%Y-%m-%d") if value else None


def _json_value(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return default


# --------------------------------------------------------------------------- shaping


def _token_ref(match: re.Match) -> dict:
    kind, identifier, label = match.group(1), match.group(2), match.group(3)
    ref = {"kind": kind, "id": identifier}
    if label:
        ref["label"] = label
    return ref


def _inline_token(match: re.Match) -> str:
    kind, identifier, label = match.group(1), match.group(2), match.group(3)
    return f"{label} ({kind} {identifier})" if label else f"{kind} {identifier}"


def normalize_citations(value: Any) -> Any:
    """Turn the chat's ``[[circular:<id>|label]]`` tokens into data an agent can use.

    The chat's tools write citations as tokens because its UI resolves them. An outside
    agent passes ids back as arguments, so a ``citation`` key holding one token becomes a
    ``{kind, id, label}`` object, and a token inside prose reads as ``label (kind id)``.
    """
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            if isinstance(item, str):
                match = TOKEN_PATTERN.fullmatch(item.strip())
                if match:
                    out[key] = _token_ref(match)
                    continue
            out[key] = normalize_citations(item)
        return out
    if isinstance(value, list):
        return [normalize_citations(item) for item in value]
    if isinstance(value, str) and "[[" in value:
        return TOKEN_PATTERN.sub(_inline_token, value)
    return value


def _size(payload: Any) -> int:
    return len(json.dumps(payload, ensure_ascii=False, default=str))


def _leaves(value: Any, path: str = ""):
    """Yield ``(path, container, key, item)`` for every string and list in a payload."""
    if isinstance(value, dict):
        for key, item in value.items():
            here = f"{path}.{key}" if path else str(key)
            if isinstance(item, (str, list)):
                yield here, value, key, item
            if isinstance(item, (dict, list)):
                yield from _leaves(item, here)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            here = f"{path}[{index}]"
            if isinstance(item, (str, list)):
                yield here, value, index, item
            if isinstance(item, (dict, list)):
                yield from _leaves(item, here)


_CLIP_MARK = " …[clipped]"
_MIN_STRING = 160
_HARD_MIN_STRING = 40
_MAX_CLIPPED_NOTICES = 20

# Top-level keys that `fit_to_budget` owns or must never trim during normal fitting.
_RESERVED_TOP_KEYS = frozenset({
    "truncated",
    "clipped",
    "max_chars_used",
    "truncation_reason",
    "pagination",
})
# Identity, status, and navigation keys preserved ahead of body/row payloads.
_PRIORITY_TOP_KEYS = frozenset({
    "document",
    "citation",
    "resolved_title",
    "resolution_note",
    "ranking",
    "count",
    "department_filter_relaxed",
    "status",
    "stale",
    "stale_warning",
    "as_of_circular_id",
    "generated_at",
    "kind",
})
# Keys inside identity/citation objects that should never be clipped while anything else can give.
_IDENTITY_LEAF_KEYS = frozenset({"id", "kind", "status", "reference", "doc_type", "law_type"})


def _top_key(path: str) -> str:
    return path.split(".", 1)[0].split("[", 1)[0]


def _leaf_key(path: str) -> str:
    tail = path.rsplit(".", 1)[-1]
    return tail.split("[", 1)[0]


class _ClippedTracker:
    """Keep the `clipped` notice list deduplicated and bounded in length."""

    def __init__(self, target: list[str], limit: int = _MAX_CLIPPED_NOTICES) -> None:
        self.target = target
        self.limit = limit
        self._seen: set[str] = set(target)
        self._omitted = 0

    def add(self, label: str) -> int:
        """Record `label` and return the approximate JSON size delta added to `target`."""
        if label in self._seen:
            return 0
        self._seen.add(label)
        before = _size(self.target)
        if len(self.target) < self.limit:
            self.target.append(label)
        else:
            self._omitted += 1
            summary = f"... ({self._omitted} more clipped)"
            if len(self.target) == self.limit:
                self.target.append(summary)
            else:
                self.target[-1] = summary
        return _size(self.target) - before


def _clip_string_strict(
    item: str,
    target_json_size: int,
    min_total_len: int,
    *,
    allow_halving: bool = True,
) -> str | None:
    """Return a strictly shorter clipped copy of `item`, or None if already at the floor.

    The returned string always has:
      - ``len(result) <= min_total_len`` when clipped to the floor (including `_CLIP_MARK`),
        so once at the floor it is never reconsidered by the same pass;
      - ``len(result) < len(item)`` and ``_size(result) < _size(item)``, guaranteeing
        monotone progress even with heavily escaped or Unicode text.
    """
    if len(item) <= min_total_len:
        return None
    old_json_size = _size(item)
    max_content = max(0, min_total_len - len(_CLIP_MARK))
    # Cap keep so len(candidate) is strictly smaller than len(item).
    upper_keep = len(item) - len(_CLIP_MARK) - 1
    if upper_keep < max_content:
        upper_keep = max_content

    over_chars = max(1, old_json_size - target_json_size)
    keep = max(max_content, len(item) - over_chars - len(_CLIP_MARK))
    if allow_halving:
        # Halve at most per step when sharing the cut across several long strings,
        # while still guaranteeing we move strictly downward.
        half_target = max(max_content, (len(item) // 2) - len(_CLIP_MARK))
        keep = max(keep, half_target)
    keep = min(keep, upper_keep)

    candidate = item[:keep].rstrip() + _CLIP_MARK
    # Escaped characters (\n, \", \\) make JSON length larger than Python len().
    # If the encoded size did not reach target (or failed to shrink), binary-search
    # between `max_content` and `keep` so we converge cleanly in O(log len).
    if _size(candidate) > target_json_size and keep > max_content:
        lo, hi = max_content, keep
        best = item[:lo].rstrip() + _CLIP_MARK
        if _size(best) <= target_json_size:
            while lo < hi:
                mid = (lo + hi + 1) // 2
                probe = item[:mid].rstrip() + _CLIP_MARK
                if _size(probe) <= target_json_size:
                    lo = mid
                    best = probe
                else:
                    hi = mid - 1
        candidate = best

    if _size(candidate) >= old_json_size:
        # Rare edge case: stripping trailing whitespace / adding marker did not reduce
        # JSON bytes (e.g. a string barely over `min_total_len`). Shrink below floor
        # just enough to strictly decrease encoded size.
        lo, hi = 0, min(keep, max_content)
        candidate = item[:hi].rstrip() + _CLIP_MARK
        while hi > 0 and _size(candidate) >= old_json_size:
            hi = max(0, hi - max(1, (hi - lo) // 2 + 1))
            candidate = item[:hi].rstrip() + _CLIP_MARK
        if _size(candidate) >= old_json_size:
            return None
    return candidate


def _trim_strings_heap(
    payload: dict,
    *,
    max_chars: int,
    min_total_len: int,
    skip_top: frozenset[str],
    skip_leaf: frozenset[str],
    tracker: _ClippedTracker,
    current_size: int,
) -> int:
    """Clip eligible strings longest-first via a max-heap with incremental sizing."""
    heap: list[tuple[int, int, str, Any, Any]] = []
    seq = 0
    for path, holder, key, item in _leaves(payload):
        if not isinstance(item, str) or len(item) <= min_total_len:
            continue
        if _top_key(path) in skip_top:
            continue
        if skip_leaf and _leaf_key(path) in skip_leaf:
            continue
        heapq.heappush(heap, (-len(item), seq, path, holder, key))
        seq += 1

    while heap and current_size > max_chars:
        _neg_len, _seq, path, holder, key = heapq.heappop(heap)
        item = holder[key]
        if not isinstance(item, str) or len(item) <= min_total_len:
            continue
        over = current_size - max_chars
        old_json_size = _size(item)
        target_json_size = max(min_total_len, old_json_size - over - 32)
        new_item = _clip_string_strict(
            item,
            target_json_size,
            min_total_len,
            allow_halving=len(heap) > 0,
        )
        if new_item is None:
            continue
        holder[key] = new_item
        current_size += _size(new_item) - old_json_size
        current_size += tracker.add(path)
        if len(new_item) > min_total_len:
            heapq.heappush(heap, (-len(new_item), seq, path, holder, key))
            seq += 1

    return _size(payload)


def _trim_lists(
    payload: dict,
    *,
    max_chars: int,
    skip_top: frozenset[str],
    tracker: _ClippedTracker,
    current_size: int,
) -> int:
    """Drop trailing items from the largest eligible lists using exact binary search."""
    while current_size > max_chars:
        lists = [
            (path, holder, key, item)
            for path, holder, key, item in _leaves(payload)
            if isinstance(item, list) and item and _top_key(path) not in skip_top
        ]
        if not lists:
            break
        path, holder, key, item = max(lists, key=lambda entry: _size(entry[3]))
        label = f"{path} (items dropped)"
        tracker.add(label)

        # Binary-search the largest prefix `item[:k]` that fits `max_chars`.
        holder[key] = []
        empty_size = _size(payload)
        if empty_size > max_chars:
            current_size = empty_size
            continue

        lo, hi = 0, len(item) - 1
        best = 0
        while lo <= hi:
            mid = (lo + hi) // 2
            holder[key] = item[:mid]
            if _size(payload) <= max_chars:
                best = mid
                lo = mid + 1
            else:
                hi = mid - 1
        holder[key] = item[:best]
        current_size = _size(payload)
    return current_size


def _compact_document_identity(doc: Any) -> Any:
    if not isinstance(doc, dict):
        return doc
    compact: dict[str, Any] = {}
    for field in ("kind", "id", "reference", "title", "department", "date", "status", "doc_type", "sbp_url"):
        if field in doc and doc[field] is not None:
            val = doc[field]
            if field == "title" and isinstance(val, str) and len(val) > 120:
                val = val[:108].rstrip() + _CLIP_MARK
            compact[field] = val
    return compact


def _minimal_envelope(original: dict, clipped: list[str], max_chars: int) -> dict:
    """Guaranteed-valid fallback envelope when trimming cannot reach `max_chars`."""
    envelope: dict[str, Any] = {
        "max_chars_used": max_chars,
        "truncated": True,
        "truncation_reason": (
            "Response exceeded max_chars after trimming content. Request specific "
            "parts, narrow the query, paginate with offset/limit, or increase max_chars."
        ),
        "clipped": clipped[:5] if clipped else ["response (reduced to minimal envelope)"],
    }
    candidates: list[tuple[str, Any]] = []
    if "document" in original:
        candidates.append(("document", _compact_document_identity(original["document"])))
    for field in ("citation", "resolved_title", "status", "pagination"):
        if field in original and original[field] is not None:
            candidates.append((field, original[field]))
    for key, value in candidates:
        envelope[key] = value
        if _size(envelope) > max_chars:
            envelope.pop(key, None)

    if _size(envelope) > max_chars:
        envelope["clipped"] = ["response (reduced to minimal envelope)"]
    if _size(envelope) > max_chars:
        envelope["truncation_reason"] = "Response exceeded max_chars."
    if _size(envelope) > max_chars:
        envelope.pop("truncation_reason", None)
    if _size(envelope) > max_chars:
        envelope["clipped"] = []
    return envelope


def fit_to_budget(payload: dict, max_chars: int) -> dict:
    """Bring a JSON payload strictly under `max_chars`, saying what was cut.

    The readers budget their passages but not the envelope around them, so this is the
    guarantee the tool schema promises: the response the caller receives is ALWAYS at most
    `max_chars` characters of UTF-8 JSON (``ensure_ascii=False``).

    Preserves identity/status/pagination metadata first, clips non-priority strings with
    guaranteed monotone progress (never reconsidering strings at the floor), drops list
    tails via exact binary search, and enforces a final size check with a minimal valid
    envelope fallback if needed.
    """
    shallow = dict(payload)
    shallow["max_chars_used"] = max_chars
    if _size(shallow) <= max_chars:
        return shallow

    original = payload
    payload = copy.deepcopy(payload)
    payload["max_chars_used"] = max_chars
    existing_clipped = payload.get("clipped")
    clipped: list[str] = list(existing_clipped) if isinstance(existing_clipped, list) else []
    payload["truncated"] = True
    payload["clipped"] = clipped
    tracker = _ClippedTracker(clipped)
    current_size = _size(payload)

    # Phase 1: clip non-priority strings down to `_MIN_STRING` (total length, inclusive of marker).
    if current_size > max_chars:
        current_size = _trim_strings_heap(
            payload,
            max_chars=max_chars,
            min_total_len=_MIN_STRING,
            skip_top=_RESERVED_TOP_KEYS | _PRIORITY_TOP_KEYS,
            skip_leaf=_IDENTITY_LEAF_KEYS,
            tracker=tracker,
            current_size=current_size,
        )

    # Phase 2: drop trailing items from non-priority lists.
    if current_size > max_chars:
        current_size = _trim_lists(
            payload,
            max_chars=max_chars,
            skip_top=_RESERVED_TOP_KEYS | _PRIORITY_TOP_KEYS,
            tracker=tracker,
            current_size=current_size,
        )

    # Phase 3: shrink remaining strings (including long prose in priority fields) and
    # drop optional prose/lists if still over budget.
    if current_size > max_chars:
        current_size = _trim_strings_heap(
            payload,
            max_chars=max_chars,
            min_total_len=_HARD_MIN_STRING,
            skip_top=_RESERVED_TOP_KEYS,
            skip_leaf=_IDENTITY_LEAF_KEYS,
            tracker=tracker,
            current_size=current_size,
        )
    if current_size > max_chars:
        current_size = _trim_lists(
            payload,
            max_chars=max_chars,
            skip_top=_RESERVED_TOP_KEYS,
            tracker=tracker,
            current_size=current_size,
        )
    if current_size > max_chars:
        for droppable in ("note", "laws_excluded_by_filter", "stale_warning", "resolution_note"):
            if droppable in payload and current_size > max_chars:
                payload.pop(droppable, None)
                tracker.add(f"{droppable} (omitted)")
                current_size = _size(payload)

    # Phase 4: final hard size guarantee — minimal valid envelope.
    if _size(payload) > max_chars:
        return _minimal_envelope(original, clipped, max_chars)

    if not clipped and not original.get("truncated"):
        payload.pop("truncated", None)
        payload.pop("clipped", None)
    return payload


def _pack_list(
    items: list[Any],
    *,
    budget_chars: int,
    offset: int = 0,
    limit: int | None = None,
) -> tuple[list[Any], dict[str, Any] | None, bool]:
    """Slice `items` by `offset`/`limit` and keep as many whole rows as fit `budget_chars`.

    Returns ``(kept, page_info, clipped_by_budget)``.
    """
    total = len(items)
    start = max(0, int(offset or 0))
    window = items[start:] if limit is None else items[start : start + max(0, int(limit))]
    kept: list[Any] = []
    used = 2  # "[]"
    clipped_by_budget = False
    for item in window:
        item_size = _size(item) + (2 if kept else 0)
        if used + item_size > budget_chars:
            if not kept and budget_chars >= 256:
                kept.append(item)
                used += item_size
                if len(window) > 1:
                    clipped_by_budget = True
            else:
                clipped_by_budget = True
            break
        kept.append(item)
        used += item_size
    returned = len(kept)
    has_more = (start + returned) < total
    paginated = start > 0 or limit is not None or clipped_by_budget or has_more
    page_info = (
        {
            "total": total,
            "offset": start,
            "returned": returned,
            "has_more": has_more,
            "next_offset": start + returned if has_more else None,
        }
        if paginated
        else None
    )
    return kept, page_info, clipped_by_budget


# --------------------------------------------------------------------------- documents


def sbp_url_for_circular(circular) -> str | None:
    return circular.new_url or circular.url


def circular_ref(circular) -> dict:
    """A circular as every MCP row names it, currency included.

    `status` plus `amended_by` / `replaced_by` on every row, whatever tool produced it:
    an obligation quoted from a cancelled circular is the costliest mistake an outside
    agent can make, and the chat's own warning about it is hidden from chat readers, not
    from the data (`docs/MCP_SERVER_PLAN.md` §2.2).
    """
    from .search import _relationship_annotation

    ref = {
        "kind": "circular",
        "id": circular.id,
        "reference": circular.reference,
        "title": circular.title,
        "department": circular.department,
        "date": _day(circular.date),
        "status": circular.status or "active",
        "sbp_url": sbp_url_for_circular(circular),
    }
    annotation = _relationship_annotation(circular)
    if annotation:
        ref.update(normalize_citations(annotation))
    return ref


def _machine_read(row) -> dict:
    pages = machine_read_pages(row)
    return {"machine_read_pages": pages} if pages else {}


def law_ref(document) -> dict:
    current = document.current_version
    return {
        "kind": "law",
        "id": document.id,
        "title": document.title,
        "doc_type": document.doc_type,
        "part_label": document.part_label,
        "parent_id": document.parent_id,
        "delisted": document.delisted_at is not None,
        "version_in_force": (
            {
                "id": current.id,
                "content_hash": current.content_hash,
                "effective_from": _day(current.effective_from),
                **_machine_read(current),
            }
            if current else None
        ),
        "sbp_url": (current.file_url if current else None) or document.source_url,
    }


def attachment_ref(attachment) -> dict:
    return {
        "kind": "attachment",
        "id": attachment.id,
        "circular_id": attachment.circular_id,
        "filename": attachment.filename,
        "file_type": attachment.file_type,
        "extraction_status": attachment.extraction_status,
        **_machine_read(attachment),
        "sbp_url": attachment.original_url,
    }


def _by_id(db: Session, requested: str) -> tuple[str, Any] | None:
    from .identity_aliases import resolve_id
    from .models import Attachment, Circular, RegDocument

    cleaned = (requested or "").strip()
    if not cleaned:
        return None
    match = TOKEN_PATTERN.fullmatch(cleaned)
    if match:
        cleaned = match.group(2).strip()
    circular = db.get(Circular, resolve_id(db, cleaned, "circular"))
    if circular is not None:
        return "circular", circular
    attachment = db.get(Attachment, resolve_id(db, cleaned, "attachment"))
    if attachment is not None:
        return "attachment", attachment
    document = db.get(RegDocument, cleaned)
    if document is not None:
        return "law", document
    return None


def resolve_document(
    db: Session, requested: str, resolver: CorpusTools | None = None
) -> tuple[str, Any, str | None]:
    """``(kind, object, resolution_note)`` for an id, a reference or a title.

    An id is an exact address. Anything else goes through the chat's own resolver
    (`CorpusTools._resolve_document`) — the cascade of law title before circular
    reference that its docstring argues for — so the two cannot disagree about what a
    name means. Raises `CorpusToolError` when nothing matches.
    """
    found = _by_id(db, requested)
    if found is not None:
        return found[0], found[1], None
    resolver = resolver or CorpusSession()
    kind, target, note = resolver._resolve_document(requested, db)
    if kind is None:
        message = target.get("error") if isinstance(target, dict) else None
        raise CorpusToolError(message or f"No document matches {requested!r}.")
    if kind == "attachment":
        from .models import Attachment

        _circular, attachment_id = target
        target = db.get(Attachment, attachment_id)
    return kind, target, note


# --------------------------------------------------------------------------- session


class _Budget:
    """The one field of `AIConfig` the readers consult, set per call."""

    __slots__ = ("max_context_tokens",)

    def __init__(self, value: int) -> None:
        self.max_context_tokens = value


class CorpusSession(CorpusTools):
    """The chat's retrieval tools for one MCP session.

    Session scope is ledger scope: a passage this session has sent is not sent again —
    `passages_not_provided_earlier` on a repeat search, `provided_earlier` pointers from
    a reader — which is C1/C5's behaviour with the session standing in for the turn.
    `fresh=True` ignores the ledger for one call, for a caller whose own context lost what
    it was sent; afterwards the ledger holds both what it held and what went out.
    """

    def __init__(self) -> None:
        super().__init__()
        self.config = _Budget(MCP_DEFAULT_CHARS)
        self._max_chars = MCP_DEFAULT_CHARS
        self.lock = threading.Lock()
        self.last_used = time.monotonic()

    def _search_allowance_chars(self) -> int:
        return self._max_chars

    def _addressable(self, db: Session, value: str | None, handles: CitationHandles) -> str | None:
        """An id passed as `document`/`attachment` becomes a handle the tools resolve exactly."""
        if not value or not isinstance(value, str):
            return value
        found = _by_id(db, value)
        if found is None:
            return value
        kind, target = found
        label = (
            getattr(target, "reference", None)
            or getattr(target, "filename", None)
            or getattr(target, "title", None)
            or target.id
        )
        return handles.mint(kind, target.id, label)

    @staticmethod
    def _surviving_ledger_entries(
        normalized: dict,
        fitted: dict,
        added_passages: dict[str, set[str]],
        added_text_keys: dict[str, list[str]],
    ) -> tuple[dict[str, set[str]], dict[str, list[str]]]:
        """Filter newly staged ledger entries down to evidence that survived `fit_to_budget`.

        If `fit_to_budget` clipped a letter/passage or dropped a row, the caller never
        received that text — committing it would falsely suppress it on follow-up calls.
        """
        from .chat_retrieval import passage_key

        keep_passages: dict[str, set[str]] = {}
        keep_text_keys: dict[str, list[str]] = {}

        def _unclipped_str(fitted_val: Any, orig_val: Any) -> bool:
            return (
                isinstance(fitted_val, str)
                and isinstance(orig_val, str)
                and fitted_val == orig_val
                and not fitted_val.endswith(_CLIP_MARK)
            )

        def _cit_id(obj: Any) -> str | None:
            if isinstance(obj, dict):
                cit = obj.get("citation")
                if isinstance(cit, dict) and isinstance(cit.get("id"), str):
                    return cit["id"]
            return None

        def _add_key(owner: str, key: str) -> None:
            if key in added_text_keys.get(owner, ()):
                bucket = keep_text_keys.setdefault(owner, [])
                if key not in bucket:
                    bucket.append(key)

        def _match_chunk_keys(owner: str, chunk_index: Any, doc_id: str | None = None, text: str | None = None) -> set[str]:
            candidates = added_passages.get(owner)
            if not candidates:
                return set()
            if doc_id is not None:
                exact = passage_key(doc_id, chunk_index, text or "")
                if exact in candidates:
                    return {exact}
            if chunk_index is not None:
                suffix = f"__chunk_{chunk_index}"
                return {k for k in candidates if k.endswith(suffix)}
            return set()

        # 1. Search responses (`search_corpus` dual_arm or date-ranked)
        search_circular_lists = ("reference_matches", "lexical_results", "semantic_results", "results")
        if any(key in normalized for key in search_circular_lists) or "law_results" in normalized:
            orig_body: dict[str, str] = {}
            orig_excerpt: dict[str, str] = {}
            orig_circ_passages: dict[str, set[str]] = {}
            for list_name in search_circular_lists:
                rows = normalized.get(list_name)
                if not isinstance(rows, list):
                    continue
                for row in rows:
                    cid = _cit_id(row)
                    if not cid:
                        continue
                    if isinstance(row.get("full_circular_text"), str):
                        orig_body.setdefault(cid, row["full_circular_text"])
                    if isinstance(row.get("matching_passage_excerpt"), str):
                        orig_excerpt.setdefault(cid, row["matching_passage_excerpt"])
                    for p in row.get("matching_passages") or ():
                        if isinstance(p, dict) and isinstance(p.get("passage"), str):
                            orig_circ_passages.setdefault(cid, set()).add(p["passage"])

            for list_name in search_circular_lists:
                rows = fitted.get(list_name)
                if not isinstance(rows, list):
                    continue
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    cid = _cit_id(row)
                    if not cid:
                        continue
                    if _unclipped_str(row.get("full_circular_text"), orig_body.get(cid)):
                        _add_key(cid, "full_circular_text")
                    if _unclipped_str(row.get("matching_passage_excerpt"), orig_excerpt.get(cid)):
                        _add_key(cid, "matching_passage_excerpt")
                    # `search_selected_documents` rows carry `passage` directly on the row.
                    if (
                        isinstance(row.get("passage"), str)
                        and not row["passage"].endswith(_CLIP_MARK)
                        and list_name == "results"
                    ):
                        orig_sel = {
                            r.get("passage")
                            for r in (normalized.get("results") or ())
                            if isinstance(r, dict) and isinstance(r.get("passage"), str)
                        }
                        if row["passage"] in orig_sel:
                            chunk_idx = row.get("chunk_index")
                            for owner, keys in added_passages.items():
                                matched = (
                                    {k for k in keys if chunk_idx is not None and k.endswith(f"__chunk_{chunk_idx}")}
                                    if chunk_idx is not None
                                    else set()
                                )
                                if matched:
                                    keep_passages.setdefault(owner, set()).update(matched)
                    surviving_p = 0
                    for p in row.get("matching_passages") or ():
                        if not isinstance(p, dict):
                            continue
                        p_text = p.get("passage")
                        if (
                            not isinstance(p_text, str)
                            or p_text.endswith(_CLIP_MARK)
                            or p_text not in orig_circ_passages.get(cid, ())
                        ):
                            continue
                        att_cit = p.get("attachment_citation")
                        doc_id = (
                            att_cit["id"]
                            if isinstance(att_cit, dict) and isinstance(att_cit.get("id"), str)
                            else cid
                        )
                        matched = _match_chunk_keys(cid, p.get("chunk_index"), doc_id=doc_id, text=p_text)
                        if matched:
                            keep_passages.setdefault(cid, set()).update(matched)
                            surviving_p += 1
                    if surviving_p:
                        _add_key(cid, "matching_passages")

            orig_law_excerpt: dict[str, str] = {}
            orig_law_passages: dict[str, set[str]] = {}
            for row in normalized.get("law_results") or ():
                if not isinstance(row, dict):
                    continue
                lid = _cit_id(row)
                if not lid:
                    continue
                if isinstance(row.get("matching_passage_excerpt"), str):
                    orig_law_excerpt.setdefault(lid, row["matching_passage_excerpt"])
                for p in row.get("passages") or ():
                    if isinstance(p, dict) and isinstance(p.get("passage"), str):
                        orig_law_passages.setdefault(lid, set()).add(p["passage"])

            for row in fitted.get("law_results") or ():
                if not isinstance(row, dict):
                    continue
                lid = _cit_id(row)
                if not lid:
                    continue
                if _unclipped_str(row.get("matching_passage_excerpt"), orig_law_excerpt.get(lid)):
                    _add_key(lid, "matching_passage_excerpt")
                surviving_p = 0
                for p in row.get("passages") or ():
                    if not isinstance(p, dict):
                        continue
                    p_text = p.get("passage")
                    if (
                        not isinstance(p_text, str)
                        or p_text.endswith(_CLIP_MARK)
                        or p_text not in orig_law_passages.get(lid, ())
                    ):
                        continue
                    matched = _match_chunk_keys(lid, p.get("chunk_index"), text=p_text)
                    if matched:
                        keep_passages.setdefault(lid, set()).update(matched)
                        surviving_p += 1
                if surviving_p:
                    _add_key(lid, "passages")

            return keep_passages, keep_text_keys

        # 2. Circular reader (`open_document` / `get_circular_details`)
        owner = _cit_id(normalized)
        if owner and "document_context" in normalized:
            if _unclipped_str(fitted.get("document_context"), normalized.get("document_context")):
                if owner in added_passages:
                    keep_passages[owner] = set(added_passages[owner])
                if owner in added_text_keys:
                    keep_text_keys[owner] = list(added_text_keys[owner])
            return keep_passages, keep_text_keys

        # 3. Passage readers (`open_document` law/attachment, `read_attachment`, `get_law_details`)
        if owner and isinstance(normalized.get("passages"), list):
            orig_texts = {
                p.get("passage")
                for p in normalized["passages"]
                if isinstance(p, dict) and isinstance(p.get("passage"), str)
            }
            for p in fitted.get("passages") or ():
                if not isinstance(p, dict):
                    continue
                p_text = p.get("passage")
                if not isinstance(p_text, str) or p_text.endswith(_CLIP_MARK) or p_text not in orig_texts:
                    continue
                matched = _match_chunk_keys(owner, p.get("chunk_index"), text=p_text)
                if matched:
                    keep_passages.setdefault(owner, set()).update(matched)
            return keep_passages, keep_text_keys

        return keep_passages, keep_text_keys

    def run_tool(
        self,
        name: str,
        arguments: dict,
        db: Session,
        *,
        max_chars: int | None = None,
        fresh: bool = False,
    ) -> dict:
        max_chars = clamp_max_chars(max_chars)
        arguments = {key: value for key, value in arguments.items() if value is not None}
        with self.lock:
            self.last_used = time.monotonic()
            self._max_chars = int(max_chars * _READER_SHARE)
            self.config.max_context_tokens = int(max_chars * _READER_SHARE)
            handles = CitationHandles()
            self._turn_handles = handles
            for key in ("document", "attachment"):
                if key in arguments:
                    arguments[key] = self._addressable(db, arguments[key], handles)

            # Stage ledger changes so that anything clipped or dropped by `fit_to_budget`
            # is never falsely marked as already sent to this session.
            prior_passages = {k: set(v) for k, v in self._sent_passages.items()}
            prior_text_keys = {k: list(v) for k, v in self._sent_text_keys.items()}
            if fresh:
                self._sent_passages, self._sent_text_keys = {}, {}
            else:
                self._sent_passages = {k: set(v) for k, v in prior_passages.items()}
                self._sent_text_keys = {k: list(v) for k, v in prior_text_keys.items()}
            try:
                raw = self._execute_tool(
                    name, arguments, db, user_query=str(arguments.get("query", "") or "")
                )
            except Exception:
                self._sent_passages = prior_passages
                self._sent_text_keys = prior_text_keys
                raise
            finally:
                self._turn_handles = None

            staged_passages = self._sent_passages
            staged_text_keys = self._sent_text_keys
            # Restore prior state before final serialization; only surviving evidence commits below.
            self._sent_passages = prior_passages
            self._sent_text_keys = prior_text_keys

            try:
                payload = json.loads(raw)
            except (TypeError, ValueError):
                payload = {"text": raw}
            if not isinstance(payload, dict):
                payload = {"results": payload}

            # The tools write real `[[kind:id|label]]` tokens (the chat converts them to
            # handles only on the way to its own model), so no expansion is needed here.
            normalized = normalize_citations(payload)
            fitted = fit_to_budget(normalized, max_chars)

            added_passages = {
                owner: keys - prior_passages.get(owner, set())
                for owner, keys in staged_passages.items()
                if keys - prior_passages.get(owner, set())
            }
            added_text_keys = {
                owner: [k for k in keys if k not in prior_text_keys.get(owner, ())]
                for owner, keys in staged_text_keys.items()
                if any(k not in prior_text_keys.get(owner, ()) for k in keys)
            }
            if fitted.get("truncated"):
                commit_passages, commit_text_keys = self._surviving_ledger_entries(
                    normalized, fitted, added_passages, added_text_keys
                )
            else:
                commit_passages, commit_text_keys = added_passages, added_text_keys

            for owner, keys in commit_passages.items():
                self._sent_passages.setdefault(owner, set()).update(keys)
            for owner, keys in commit_text_keys.items():
                merged = self._sent_text_keys.setdefault(owner, [])
                merged.extend(item for item in keys if item not in merged)

            return fitted


class SessionRegistry:
    """`CorpusSession`s by key, evicted when idle or when there are too many."""

    def __init__(self, idle_seconds: float = SESSION_IDLE_SECONDS, limit: int = MAX_SESSIONS):
        self._sessions: OrderedDict[Any, CorpusSession] = OrderedDict()
        self._lock = threading.Lock()
        self.idle_seconds = idle_seconds
        self.limit = limit

    def get(self, key: Any) -> CorpusSession:
        now = time.monotonic()
        with self._lock:
            for stale in [k for k, s in self._sessions.items() if now - s.last_used > self.idle_seconds]:
                del self._sessions[stale]
            session = self._sessions.pop(key, None) or CorpusSession()
            self._sessions[key] = session
            while len(self._sessions) > self.limit:
                self._sessions.popitem(last=False)
            return session

    def __len__(self) -> int:
        return len(self._sessions)


def values_tool_available(db: Session) -> bool:
    return values_coverage(db) >= VALUES_TOOL_MIN_COVERAGE


# --------------------------------------------------------------------------- analysis


def _budget_analysis_sections(
    payload: dict[str, Any],
    *,
    budget: int,
    offset: int,
    limit: int | None,
) -> dict[str, Any]:
    """Pack checklist/entities rows incrementally so large analyses fit without mangling."""
    analysis = payload.get("analysis")
    if not isinstance(analysis, dict):
        return payload

    # Measure fixed overhead first (document identity, summary, tags, edition, note, markers).
    checklist_part = analysis.get("checklist")
    entities_part = analysis.get("entities")
    has_checklist_items = (
        isinstance(checklist_part, dict)
        and checklist_part.get("status") == "available"
        and (
            isinstance(checklist_part.get("value"), list)
            or (
                isinstance(checklist_part.get("value"), dict)
                and isinstance(checklist_part["value"].get("checklist_items"), list)
            )
        )
    )
    has_entities_list = (
        isinstance(entities_part, dict)
        and entities_part.get("status") == "available"
        and isinstance(entities_part.get("value"), list)
    )
    if not (has_checklist_items or has_entities_list):
        return payload

    # Reserve envelope space before allocating row budgets.
    skeleton = copy.deepcopy(payload)
    sk_analysis = skeleton["analysis"]
    if has_checklist_items:
        val = sk_analysis["checklist"]["value"]
        if isinstance(val, list):
            sk_analysis["checklist"]["value"] = []
        else:
            sk_val = {
                k: ([] if k in ("checklist_items", "analysis_blocks", "source_units", "coverage_gaps") else v)
                for k, v in val.items()
            }
            sk_analysis["checklist"]["value"] = sk_val
    if has_entities_list:
        sk_analysis["entities"]["value"] = []

    headroom = 360  # room for max_chars_used, truncated, clipped, pagination
    remaining = max(0, budget - _size(skeleton) - headroom)
    sections_to_pack = int(has_checklist_items) + int(has_entities_list)
    pagination: dict[str, Any] = {}
    clipped: list[str] = []

    if has_checklist_items:
        share = remaining // sections_to_pack if sections_to_pack > 1 else remaining
        raw_val = checklist_part["value"]
        if isinstance(raw_val, list):
            kept, page_info, was_clipped = _pack_list(
                raw_val, budget_chars=share, offset=offset, limit=limit
            )
            checklist_part["value"] = kept
            used = _size(kept)
            if page_info is not None:
                pagination["checklist"] = page_info
            if was_clipped:
                clipped.append("analysis.checklist.value (items dropped)")
        else:
            raw_items = raw_val.get("checklist_items") or []
            kept_items, page_info, was_clipped = _pack_list(
                raw_items, budget_chars=share, offset=offset, limit=limit
            )
            new_val = dict(raw_val)
            new_val["checklist_items"] = kept_items
            used = _size(kept_items)
            # Only keep secondary checklist bookkeeping blobs if they fit in remaining share.
            for aux_key in ("coverage_gaps", "analysis_blocks", "source_units"):
                aux = new_val.get(aux_key)
                if isinstance(aux, list) and aux:
                    aux_budget = max(0, share - used)
                    if _size(aux) <= aux_budget and not was_clipped and offset == 0 and limit is None:
                        used += _size(aux)
                    else:
                        new_val[aux_key] = []
                        clipped.append(f"analysis.checklist.value.{aux_key} (items dropped)")
            checklist_part["value"] = new_val
            if page_info is not None:
                pagination["checklist"] = page_info
            if was_clipped:
                clipped.append("analysis.checklist.value.checklist_items (items dropped)")
        remaining = max(0, remaining - used)

    if has_entities_list:
        raw_entities = entities_part["value"]
        kept_e, page_info, was_clipped = _pack_list(
            raw_entities, budget_chars=remaining, offset=offset, limit=limit
        )
        entities_part["value"] = kept_e
        if page_info is not None:
            pagination["entities"] = page_info
        if was_clipped:
            clipped.append("analysis.entities.value (items dropped)")

    if pagination:
        payload["pagination"] = pagination
    if clipped:
        payload["truncated"] = True
        payload["clipped"] = clipped
    return payload


def get_analysis(
    db: Session,
    document: str,
    parts: list[str] | None = None,
    *,
    offset: int = 0,
    limit: int | None = None,
    max_chars: int | None = None,
) -> dict:
    wanted = [part for part in (parts or ANALYSIS_PARTS) if part in ANALYSIS_PARTS]
    if not wanted:
        raise CorpusToolError(f"`parts` must name some of: {', '.join(ANALYSIS_PARTS)}.")
    budget = clamp_max_chars(max_chars)
    kind, target, note = resolve_document(db, document)
    if kind == "attachment":
        target, kind = target.circular, "circular"
        note = note or "An attachment has no analysis of its own; this is its circular's."
    payload: dict[str, Any] = {}
    if kind == "circular":
        payload["document"] = circular_ref(target)
        analysis = _circular_analysis(target, wanted)
    else:
        payload["document"] = law_ref(target)
        analysis = _law_analysis(target, wanted)
    if note:
        payload["resolution_note"] = note
    payload["analysis"] = analysis
    payload["note"] = (
        "Analysis is machine-generated from the document text and stored; it was not "
        "written by SBP. `not_generated` means it has not been produced, not that the "
        "document has none. Quote the document itself (open_document) for wording."
    )
    payload = _budget_analysis_sections(payload, budget=budget, offset=offset, limit=limit)
    return fit_to_budget(payload, budget)


def _part(value: Any, generated_at: datetime | None) -> dict:
    if value in (None, "", [], {}) and generated_at is None:
        return {"status": NOT_GENERATED}
    return {"status": "available", "generated_at": _iso(generated_at), "value": value}


def _entity_payload(entity) -> dict:
    return {
        "entity_type": entity.entity_type,
        "metric": entity.metric,
        "comparator": entity.comparator,
        "value_numeric": entity.value_numeric,
        "value_high": entity.value_high,
        "unit": entity.unit,
        "value_text": entity.value_text,
        "subject": entity.subject,
        "effective_date": _day(entity.effective_date),
        "context_snippet": entity.context_snippet,
        "page_start": entity.page_start,
        "confidence": entity.confidence,
    }


def _circular_analysis(circular, parts: list[str]) -> dict:
    out: dict[str, Any] = {}
    if "summary" in parts:
        out["summary"] = _part(circular.summary, circular.summary_generated_at)
    if "tags" in parts:
        out["tags"] = _part(_json_value(circular.tags, []), circular.tags_generated_at)
    if "checklist" in parts:
        out["checklist"] = _part(
            _json_value(circular.compliance_checklist, None), circular.checklist_generated_at
        )
    if "entities" in parts:
        out["entities"] = _part(
            [_entity_payload(entity) for entity in circular.entities] or None,
            circular.entities_generated_at,
        )
    return out


def _law_analysis(document, parts: list[str]) -> dict:
    from .api.serializers import _analysis_row

    row = _analysis_row(document)
    current = document.current_version
    out: dict[str, Any] = {
        "edition": (
            {
                "version_id": current.id,
                "effective_from": _day(current.effective_from),
                "note": "Analysis of the edition in force; earlier editions are not described.",
            }
            if current else None
        ),
    }
    if "summary" in parts:
        out["summary"] = _part(row.summary, row.summary_generated_at)
    if "tags" in parts:
        out["tags"] = _part(_json_value(row.tags, []), row.tags_generated_at)
    if "checklist" in parts:
        out["checklist"] = _part(
            _json_value(current.compliance_checklist, None) if current else None,
            current.checklist_generated_at if current else None,
        )
    if "entities" in parts:
        entities = [
            _entity_payload(entity)
            for entity in document.entities
            if current and entity.version_id == current.id
        ]
        out["entities"] = _part(
            entities or None, current.entities_generated_at if current else None
        )
    return out


# --------------------------------------------------------------------------- relationships


RELATIONSHIP_DIRECTIONS = ("out", "in", "both")


def _budget_named_lists(
    payload: dict[str, Any],
    list_keys: tuple[str, ...],
    *,
    budget: int,
    offset: int,
    limit: int | None,
) -> dict[str, Any]:
    """Fair-share row budgeting and pagination over top-level list fields."""
    active_keys = [
        k for k in list_keys if isinstance(payload.get(k), list) and (payload[k] or offset > 0 or limit is not None)
    ]
    if not active_keys:
        return payload

    skeleton = {k: ([] if k in active_keys else v) for k, v in payload.items()}
    headroom = 360
    remaining = max(0, budget - _size(skeleton) - headroom)
    pagination: dict[str, Any] = {}
    clipped: list[str] = []

    # Pack smaller lists first so high-degree lists (e.g. 315 circular links) cannot
    # starve small ones (e.g. 3 outgoing law edges), while rolling unused share forward.
    ordered_keys = sorted(active_keys, key=lambda k: len(payload[k]))
    for idx, key in enumerate(ordered_keys):
        slots_left = len(ordered_keys) - idx
        share = remaining // slots_left if slots_left > 1 else remaining
        kept, page_info, was_clipped = _pack_list(
            payload[key], budget_chars=share, offset=offset, limit=limit
        )
        payload[key] = kept
        remaining = max(0, remaining - _size(kept))
        if page_info is not None:
            pagination[key] = page_info
        if was_clipped:
            clipped.append(f"{key} (items dropped)")

    if pagination:
        payload["pagination"] = pagination
    if clipped:
        payload["truncated"] = True
        payload["clipped"] = clipped
    return payload


def _preload_circular_refs(db: Session, circular_ids: set[str]) -> dict[str, dict]:
    """Batch-load `circular_ref` dicts (including currency annotations) for `circular_ids`.

    Replaces per-row lazy loads of `Circular`, `Circular.amended_by`, and
    `CircularRelationship.source` with two SQL statements per batch of 500 IDs.
    """
    from .models import Circular, CircularRelationship

    if not circular_ids:
        return {}
    ordered_ids = sorted(circular_ids)
    refs: dict[str, dict] = {}
    for start in range(0, len(ordered_ids), 500):
        batch = ordered_ids[start : start + 500]
        rows = (
            db.query(Circular)
            .options(
                defer(Circular.content_text),
                defer(Circular.compliance_checklist),
                selectinload(Circular.amended_by)
                .joinedload(CircularRelationship.source)
                .defer(Circular.content_text)
                .defer(Circular.compliance_checklist),
            )
            .filter(Circular.id.in_(batch))
            .all()
        )
        for item in rows:
            refs[item.id] = circular_ref(item)
    return refs


def _preload_law_refs(db: Session, document_ids: set[str]) -> dict[str, dict]:
    """Batch-load `law_ref` dicts for `document_ids` without reading version text blobs."""
    from .models import RegDocument, RegDocumentVersion

    if not document_ids:
        return {}
    ordered_ids = sorted(document_ids)
    refs: dict[str, dict] = {}
    for start in range(0, len(ordered_ids), 500):
        batch = ordered_ids[start : start + 500]
        rows = (
            db.query(RegDocument)
            .options(
                selectinload(RegDocument.versions)
                .defer(RegDocumentVersion.content_text)
                .defer(RegDocumentVersion.compliance_checklist),
            )
            .filter(RegDocument.id.in_(batch))
            .all()
        )
        for doc in rows:
            refs[doc.id] = law_ref(doc)
    return refs


def get_relationships(
    db: Session,
    document: str,
    direction: str = "both",
    types: list[str] | None = None,
    *,
    offset: int = 0,
    limit: int | None = None,
    max_chars: int | None = None,
) -> dict:
    if direction not in RELATIONSHIP_DIRECTIONS:
        raise CorpusToolError("`direction` must be 'out', 'in' or 'both'.")
    budget = clamp_max_chars(max_chars)
    wanted = {item.strip().lower() for item in (types or []) if item and item.strip()}
    kind, target, note = resolve_document(db, document)
    if kind == "attachment":
        target, kind = target.circular, "circular"
    payload: dict[str, Any] = (
        _circular_relationships(db, target, direction, wanted)
        if kind == "circular"
        else _law_relationships(db, target, direction, wanted)
    )
    if note:
        payload["resolution_note"] = note
    payload = _budget_named_lists(
        payload,
        ("outgoing", "incoming", "laws", "circulars", "parts"),
        budget=budget,
        offset=offset,
        limit=limit,
    )
    return fit_to_budget(payload, budget)


def _keep(kind: str | None, wanted: set[str]) -> bool:
    return not wanted or (kind or "").lower() in wanted


def _circular_relationships(db: Session, circular, direction: str, wanted: set[str]) -> dict:
    from .api.serializers import _link_strength, _regulation_sort_key, law_summary_load_options
    from .models import CircularRelationship, RegDocumentLink

    edges = (
        db.query(CircularRelationship)
        .filter(
            or_(
                CircularRelationship.source_id == circular.id,
                CircularRelationship.target_id == circular.id,
            )
        )
        .all()
    )
    outgoing_rows = (
        [row for row in edges if row.source_id == circular.id and _keep(row.type, wanted)]
        if direction in ("out", "both")
        else []
    )
    incoming_rows = (
        [row for row in edges if row.target_id == circular.id and _keep(row.type, wanted)]
        if direction in ("in", "both")
        else []
    )

    circular_ids = {circular.id}
    for row in outgoing_rows:
        if row.target_id:
            circular_ids.add(row.target_id)
    for row in incoming_rows:
        if row.source_id:
            circular_ids.add(row.source_id)
    circular_refs = _preload_circular_refs(db, circular_ids)

    def edge(row, other_id: str | None) -> dict:
        other = circular_refs.get(other_id) if other_id else None
        return {
            "type": row.type,
            "confidence": row.confidence,
            "document": copy.deepcopy(other) if other is not None else None,
            # Kept when the target never resolved: the raw text is still evidence of a
            # relationship SBP stated, and dropping it would read as "none exists".
            "target_reference": row.target_reference,
            "resolved": other is not None,
        }

    reg_links = (
        db.query(RegDocumentLink)
        .options(joinedload(RegDocumentLink.document).options(*law_summary_load_options()))
        .filter(RegDocumentLink.circular_id == circular.id)
        .all()
    )
    best_links: dict[str, RegDocumentLink] = {}
    for link in reg_links:
        if link.document is None:
            continue
        seen = best_links.get(link.document_id)
        if seen is None or _link_strength(link) > _link_strength(seen):
            best_links[link.document_id] = link

    payload: dict[str, Any] = {
        "document": copy.deepcopy(circular_refs.get(circular.id)) or circular_ref(circular)
    }
    if direction in ("out", "both"):
        payload["outgoing"] = [edge(row, row.target_id) for row in outgoing_rows]
    if direction in ("in", "both"):
        payload["incoming"] = [edge(row, row.source_id) for row in incoming_rows]
    payload["laws"] = [
        {
            "document": law_ref(link.document),
            "link_type": link.link_type,
            "detected_via": link.detected_via,
            "confidence": link.confidence,
        }
        for link in sorted(best_links.values(), key=_regulation_sort_key)
        if _keep(link.link_type, wanted)
    ]
    payload["note"] = (
        "`outgoing`: what this circular does to others (amends, supersedes, cancels, "
        "adds_to, clarifies). `incoming`: what others did to it. `laws`: laws and "
        "regulations it is linked to; `references` links are detected by URL or name, "
        "other link types are a model's judgement. Edges carry the confidence they were "
        "recorded with."
    )
    return payload


def _law_relationships(db: Session, document, direction: str, wanted: set[str]) -> dict:
    from .models import RegDocument, RegDocumentLink, RegDocumentRelationship

    rel_edges = (
        db.query(RegDocumentRelationship)
        .filter(
            or_(
                RegDocumentRelationship.source_document_id == document.id,
                RegDocumentRelationship.target_document_id == document.id,
            )
        )
        .all()
    )
    outgoing_rows = (
        [
            row
            for row in rel_edges
            if row.source_document_id == document.id and _keep(row.type or "references", wanted)
        ]
        if direction in ("out", "both")
        else []
    )
    incoming_rows = (
        [
            row
            for row in rel_edges
            if row.target_document_id == document.id and _keep(row.type or "references", wanted)
        ]
        if direction in ("in", "both")
        else []
    )

    child_rows = (
        db.query(RegDocument.id, RegDocument.part_order)
        .filter(RegDocument.parent_id == document.id)
        .all()
    )
    child_ids_ordered = [
        row.id
        for row in sorted(child_rows, key=lambda r: (r.part_order is None, r.part_order or 0))
    ]

    law_ids = {document.id}
    if document.parent_id:
        law_ids.add(document.parent_id)
    law_ids.update(child_ids_ordered)
    for row in outgoing_rows:
        if row.target_document_id:
            law_ids.add(row.target_document_id)
    for row in incoming_rows:
        if row.source_document_id:
            law_ids.add(row.source_document_id)
    law_refs = _preload_law_refs(db, law_ids)

    circular_links = (
        db.query(RegDocumentLink)
        .filter(RegDocumentLink.document_id == document.id)
        .all()
    )
    kept_links = [link for link in circular_links if _keep(link.link_type, wanted)]
    circular_refs = _preload_circular_refs(
        db, {link.circular_id for link in kept_links if link.circular_id}
    )

    def edge(row, other_id: str | None) -> dict:
        other = law_refs.get(other_id) if other_id else None
        return {
            "type": row.type or "references",
            "confidence": row.confidence,
            "detected_via": row.detected_via,
            "document": copy.deepcopy(other) if other is not None else None,
            "target_reference": row.target_reference,
            "resolved": other is not None,
        }

    payload: dict[str, Any] = {
        "document": copy.deepcopy(law_refs.get(document.id)) or law_ref(document)
    }
    if direction in ("out", "both"):
        payload["outgoing"] = [edge(row, row.target_document_id) for row in outgoing_rows]
    if direction in ("in", "both"):
        payload["incoming"] = [edge(row, row.source_document_id) for row in incoming_rows]
    payload["circulars"] = [
        {
            "document": copy.deepcopy(circular_refs[link.circular_id]),
            "link_type": link.link_type,
            "detected_via": link.detected_via,
            "confidence": link.confidence,
        }
        for link in kept_links
        if link.circular_id in circular_refs
    ]
    if document.parent_id and document.parent_id in law_refs:
        payload["part_of"] = copy.deepcopy(law_refs[document.parent_id])
    if child_ids_ordered:
        payload["parts"] = [
            copy.deepcopy(law_refs[cid]) for cid in child_ids_ordered if cid in law_refs
        ]
    payload["note"] = (
        "`outgoing`/`incoming`: law-to-law edges (made_under, amends, repeals, "
        "references). `circulars`: circulars linked to this law; a `references` link was "
        "detected by URL or name, other link types are a model's judgement."
    )
    return payload


# --------------------------------------------------------------------------- consolidation


def get_consolidation(
    db: Session,
    circular: str,
    *,
    offset: int = 0,
    limit: int | None = None,
    max_chars: int | None = None,
) -> dict:
    from .consolidation import consolidation_payload

    budget = clamp_max_chars(max_chars)
    kind, target, note = resolve_document(db, circular)
    if kind == "attachment":
        target, kind = target.circular, "circular"
    if kind != "circular":
        raise CorpusToolError("Consolidation is built over circular amendment chains; this is a law.")
    raw = consolidation_payload(db, target)
    payload: dict[str, Any] = {"document": circular_ref(target)}
    if note:
        payload["resolution_note"] = note
    if not raw.get("available"):
        payload["status"] = "no_chain"
        payload["note"] = "No other circular amends this one or is amended by it, so there is no chain to consolidate."
        return fit_to_budget(payload, budget)

    from .models import Circular

    members = {item.id: item for item in db.query(Circular).filter(
        Circular.id.in_([member["id"] for member in raw["chain"]])
    )}
    payload["chain"] = [
        circular_ref(members[member["id"]]) for member in raw["chain"] if member["id"] in members
    ]
    stored = raw.get("consolidation")
    if stored is None:
        payload["status"] = NOT_GENERATED
        payload["note"] = "The chain exists but its consolidated view has not been generated. Read the members with open_document."
    else:
        payload["status"] = "stale" if stored["stale"] else "available"
        payload["stale"] = stored["stale"]
        if stored["stale"]:
            payload["stale_warning"] = (
                "STALE: the chain has changed since this consolidation was generated "
                "(a member was added or its relationships were re-extracted). The "
                "requirements below may miss the latest amendment; check the newest "
                "chain member directly."
            )
        payload["as_of_circular_id"] = stored["as_of_circular_id"]
        payload["generated_at"] = stored["generated_at"]
        payload["requirements"] = stored["requirements"]
    normalized = normalize_citations(payload)
    normalized = _budget_named_lists(
        normalized, ("requirements",), budget=budget, offset=offset, limit=limit
    )
    return fit_to_budget(normalized, budget)


# --------------------------------------------------------------------------- facets


def list_facets(db: Session, kind: str) -> dict:
    from .models import Circular, RegDocument

    if kind == "departments":
        rows = (
            db.query(Circular.department, func.count(Circular.id))
            .group_by(Circular.department)
            .order_by(Circular.department.asc())
            .all()
        )
        values = [{"value": name, "count": count} for name, count in rows if name]
    elif kind == "tags":
        counts: dict[str, int] = {}
        for (raw,) in db.query(Circular.tags).filter(Circular.tags.isnot(None), Circular.tags != ""):
            for tag in _json_value(raw, []):
                counts[tag] = counts.get(tag, 0) + 1
        values = [{"value": tag, "count": count} for tag, count in sorted(counts.items(), key=lambda kv: -kv[1])]
    elif kind == "years":
        year = extract("year", Circular.date)
        rows = db.query(year, func.count(Circular.id)).filter(Circular.date.isnot(None)).group_by(year).order_by(year.desc()).all()
        values = [{"value": int(value), "count": count} for value, count in rows if value]
    elif kind == "law_types":
        rows = (
            db.query(RegDocument.doc_type, func.count(RegDocument.id))
            .filter(RegDocument.delisted_at.is_(None))
            .group_by(RegDocument.doc_type)
            .all()
        )
        values = [{"value": name, "count": count} for name, count in sorted(rows, key=lambda r: -r[1]) if name]
    else:
        raise CorpusToolError(f"`kind` must be one of: {', '.join(FACET_KINDS)}.")
    return {"kind": kind, "values": values}


# --------------------------------------------------------------------------- files


class FileTarget:
    """One original file: metadata now, bytes on demand.

    `route` is the existing HTTP route that serves the file, which a bearer token may
    reach (`auth_routes.BEARER_PATHS`). `load` fetches the bytes the same way that route
    does — from disk, caching from SBP first if needed — and returns ``(bytes, error)``.
    """

    def __init__(self, metadata: dict, route: str | None, load: Callable[[], tuple[bytes | None, str | None]] | None, text: str | None = None):
        self.metadata = metadata
        self.route = route
        self.load = load
        self.text = text


def file_target(
    db: Session, document: str, attachment: str | None = None, version: str | None = None
) -> FileTarget:
    from .models import Attachment, RegDocumentVersion

    kind, target, note = resolve_document(db, document)
    if attachment:
        if kind == "attachment":
            target = target.circular
        if kind == "law":
            raise CorpusToolError("`attachment` applies to a circular; a law has versions, not attachments.")
        found = _by_id(db, attachment)
        if found and found[0] == "attachment" and found[1].circular_id == target.id:
            target, kind = found[1], "attachment"
        else:
            wanted = attachment.strip().lower()
            matches = [item for item in target.attachments if item.filename.lower() == wanted or wanted in item.filename.lower()]
            if len(matches) != 1:
                raise CorpusToolError(
                    f"{target.display_name} has no single attachment matching {attachment!r}. "
                    f"Its attachments: {', '.join(item.filename for item in target.attachments) or 'none'}."
                )
            target, kind = matches[0], "attachment"

    if kind == "circular":
        return _circular_file(target, note)
    if kind == "attachment":
        return _attachment_file(db, target, note)

    query = db.query(RegDocumentVersion).filter(RegDocumentVersion.document_id == target.id)
    chosen = (
        query.filter(RegDocumentVersion.id == version).first()
        if version else query.filter(RegDocumentVersion.is_current == 1).first()
    )
    metadata: dict[str, Any] = {"document": law_ref(target)}
    if note:
        metadata["resolution_note"] = note
    if chosen is None:
        if target.children:
            metadata["error"] = "This is a collection with no file of its own. Request one of its parts."
            metadata["parts"] = [law_ref(child) for child in target.children]
            return FileTarget(metadata, None, None)
        raise CorpusToolError(f"No {'such version' if version else 'version in force'} for {target.title}.")
    if chosen.file_type == "manifest":
        metadata["error"] = "This version is a manifest over the document's parts, not a file. Request a part."
        metadata["parts"] = [law_ref(child) for child in target.children]
        return FileTarget(metadata, None, None)
    metadata.update({
        "version": {
            "id": chosen.id,
            "content_hash": chosen.content_hash,
            "effective_from": _day(chosen.effective_from),
            "is_current": bool(chosen.is_current),
            "immutable": True,
        },
        "file_type": chosen.file_type,
        "mime_type": "application/pdf" if (chosen.file_type or "").lower() == "pdf" else "application/octet-stream",
        "sbp_url": chosen.file_url,
    })

    def load() -> tuple[bytes | None, str | None]:
        from .corpus.files import _ensure_law_version_cached

        path, error = _ensure_law_version_cached(db, chosen)
        if path is None:
            return None, error or "Archived file is missing"
        return path.read_bytes(), None

    return FileTarget(metadata, f"/api/laws/{target.id}/file?version_id={chosen.id}", load)


def _circular_file(circular, note: str | None) -> FileTarget:
    metadata: dict[str, Any] = {"document": circular_ref(circular)}
    if note:
        metadata["resolution_note"] = note
    metadata["attachments"] = [attachment_ref(item) for item in sorted(circular.attachments, key=lambda a: a.filename)]
    url = circular.url or ""
    if not url.lower().split("?", 1)[0].endswith(".pdf"):
        # SBP published this letter as a web page: there is no file, and the text is what
        # the indexer extracted from it.
        metadata.update({"format": "html", "mime_type": "text/plain", "sbp_url": sbp_url_for_circular(circular)})
        return FileTarget(metadata, None, None, text=circular.content_text or "")

    metadata.update({"format": "pdf", "mime_type": "application/pdf", "file_type": "pdf", "sbp_url": url})

    def load() -> tuple[bytes | None, str | None]:
        from .scraper.circulars import fetch_page_cached

        try:
            content = fetch_page_cached(url)
        except Exception as exc:  # network or SBP failure, reported to the caller
            return None, f"SBP could not be reached for this file: {exc}"
        if not content.startswith(b"%PDF"):
            return None, "The cached source is not a PDF."
        return content, None

    return FileTarget(metadata, f"/api/circulars/{circular.id}/document", load)


def _attachment_file(db: Session, attachment, note: str | None) -> FileTarget:
    metadata: dict[str, Any] = {
        "document": attachment_ref(attachment),
        "circular": circular_ref(attachment.circular) if attachment.circular else None,
    }
    if note:
        metadata["resolution_note"] = note
    file_type = (attachment.file_type or "").lower()
    metadata["mime_type"] = "application/pdf" if file_type == "pdf" else "application/octet-stream"

    def load() -> tuple[bytes | None, str | None]:
        from .corpus.files import _ensure_document_cached

        refreshed, path = _ensure_document_cached(db, attachment)
        if path is None:
            return None, getattr(refreshed, "extraction_error", None) or "The file could not be cached."
        return path.read_bytes(), None

    return FileTarget(metadata, f"/api/documents/{attachment.id}/content", load)
