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

import json
import re
import threading
import time
from collections import OrderedDict
from datetime import datetime
from typing import Any, Callable

from sqlalchemy import extract, func
from sqlalchemy.orm import Session

from .ai import VALUES_TOOL_MIN_COVERAGE, CorpusTools, values_coverage
from .citation_handles import TOKEN_PATTERN, CitationHandles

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


def fit_to_budget(payload: dict, max_chars: int) -> dict:
    """Bring a JSON payload under `max_chars`, saying what was cut.

    The readers budget their passages but not the envelope around them, so this is the
    guarantee the tool schema promises: the response the caller receives is at most
    `max_chars` characters of JSON. The longest string is clipped first — almost always a
    letter or a passage — and only once no string is worth clipping are list tails
    dropped. Every cut is named in ``clipped``, the way the chat's synthesis marks what it
    clipped, so a caller can ask again with more room or a narrower `query`.
    """
    payload = dict(payload)
    payload["max_chars_used"] = max_chars
    if _size(payload) <= max_chars:
        return payload
    # The markers go in before measuring, so what they cost is inside the budget too.
    clipped: list[str] = []
    payload["truncated"] = True
    payload["clipped"] = clipped
    reserved = {"truncated", "clipped", "max_chars_used"}
    for _ in range(400):
        over = _size(payload) - max_chars
        if over <= 0:
            break
        strings = [
            (path, holder, key, item)
            for path, holder, key, item in _leaves(payload)
            if isinstance(item, str) and len(item) > _MIN_STRING
            and path.split(".")[0].split("[")[0] not in reserved
        ]
        if strings:
            path, holder, key, item = max(strings, key=lambda entry: len(entry[3]))
            keep = max(_MIN_STRING, len(item) - over - len(_CLIP_MARK) - 64)
            # Halve at most per step, so several long strings share the cut.
            keep = max(keep, len(item) // 2) if len(strings) > 1 else keep
            holder[key] = item[:keep].rstrip() + _CLIP_MARK
            if path not in clipped:
                clipped.append(path)
            continue
        lists = [
            (path, holder, key, item)
            for path, holder, key, item in _leaves(payload)
            if isinstance(item, list) and item and path not in reserved
        ]
        if not lists:
            break
        path, holder, key, item = max(lists, key=lambda entry: _size(entry[3]))
        # Drop as many trailing items as the overrun needs, judged by the list's
        # average item, rather than one per pass.
        average = max(1, _size(item) // len(item))
        drop = min(len(item), max(1, -(-(over + 64) // average)))
        holder[key] = item[: len(item) - drop]
        label = f"{path} (items dropped)"
        if label not in clipped:
            clipped.append(label)
    if not clipped:
        payload.pop("truncated")
        payload.pop("clipped")
    return payload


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
            saved = None
            if fresh:
                saved = (self._sent_passages, self._sent_text_keys)
                self._sent_passages, self._sent_text_keys = {}, {}
            try:
                raw = self._execute_tool(
                    name, arguments, db, user_query=str(arguments.get("query", "") or "")
                )
            finally:
                self._turn_handles = None
                if saved is not None:
                    passages, text_keys = saved
                    for key, held in passages.items():
                        self._sent_passages.setdefault(key, set()).update(held)
                    for key, held in text_keys.items():
                        merged = self._sent_text_keys.setdefault(key, [])
                        merged.extend(item for item in held if item not in merged)
        try:
            payload = json.loads(raw)
        except (TypeError, ValueError):
            payload = {"text": raw}
        if not isinstance(payload, dict):
            payload = {"results": payload}
        # The tools write real `[[kind:id|label]]` tokens (the chat converts them to
        # handles only on the way to its own model), so no expansion is needed here.
        return fit_to_budget(normalize_citations(payload), max_chars)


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


def get_analysis(
    db: Session, document: str, parts: list[str] | None = None, *, max_chars: int | None = None
) -> dict:
    wanted = [part for part in (parts or ANALYSIS_PARTS) if part in ANALYSIS_PARTS]
    if not wanted:
        raise CorpusToolError(f"`parts` must name some of: {', '.join(ANALYSIS_PARTS)}.")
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
    return fit_to_budget(payload, clamp_max_chars(max_chars))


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


def get_relationships(
    db: Session,
    document: str,
    direction: str = "both",
    types: list[str] | None = None,
    *,
    max_chars: int | None = None,
) -> dict:
    if direction not in RELATIONSHIP_DIRECTIONS:
        raise CorpusToolError("`direction` must be 'out', 'in' or 'both'.")
    wanted = {item.strip().lower() for item in (types or []) if item and item.strip()}
    kind, target, note = resolve_document(db, document)
    if kind == "attachment":
        target, kind = target.circular, "circular"
    payload: dict[str, Any] = (
        _circular_relationships(db, target, direction, wanted)
        if kind == "circular"
        else _law_relationships(target, direction, wanted)
    )
    if note:
        payload["resolution_note"] = note
    return fit_to_budget(payload, clamp_max_chars(max_chars))


def _keep(kind: str | None, wanted: set[str]) -> bool:
    return not wanted or (kind or "").lower() in wanted


def _circular_relationships(db: Session, circular, direction: str, wanted: set[str]) -> dict:
    from .api.serializers import _circular_regulations

    def edge(row, other_id: str | None, other) -> dict:
        return {
            "type": row.type,
            "confidence": row.confidence,
            "document": circular_ref(other) if other is not None else None,
            # Kept when the target never resolved: the raw text is still evidence of a
            # relationship SBP stated, and dropping it would read as "none exists".
            "target_reference": row.target_reference,
            "resolved": other is not None,
        }

    payload: dict[str, Any] = {"document": circular_ref(circular)}
    if direction in ("out", "both"):
        payload["outgoing"] = [
            edge(row, row.target_id, row.target)
            for row in circular.amends
            if _keep(row.type, wanted)
        ]
    if direction in ("in", "both"):
        payload["incoming"] = [
            edge(row, row.source_id, row.source)
            for row in circular.amended_by
            if _keep(row.type, wanted)
        ]
    payload["laws"] = [
        {
            "document": law_ref(_law_from_summary(db, item["document"]["id"])),
            "link_type": item["link_type"],
            "detected_via": item["detected_via"],
            "confidence": item["confidence"],
        }
        for item in _circular_regulations(circular)
        if _keep(item["link_type"], wanted)
    ]
    payload["note"] = (
        "`outgoing`: what this circular does to others (amends, supersedes, cancels, "
        "adds_to, clarifies). `incoming`: what others did to it. `laws`: laws and "
        "regulations it is linked to; `references` links are detected by URL or name, "
        "other link types are a model's judgement. Edges carry the confidence they were "
        "recorded with."
    )
    return payload


def _law_from_summary(db: Session, document_id: str):
    from .models import RegDocument

    return db.get(RegDocument, document_id)


def _law_relationships(document, direction: str, wanted: set[str]) -> dict:
    def edge(row, other) -> dict:
        return {
            "type": row.type or "references",
            "confidence": row.confidence,
            "detected_via": row.detected_via,
            "document": law_ref(other) if other is not None else None,
            "target_reference": row.target_reference,
            "resolved": other is not None,
        }

    payload: dict[str, Any] = {"document": law_ref(document)}
    if direction in ("out", "both"):
        payload["outgoing"] = [
            edge(row, row.target)
            for row in document.outgoing_relationships
            if _keep(row.type or "references", wanted)
        ]
    if direction in ("in", "both"):
        payload["incoming"] = [
            edge(row, row.source)
            for row in document.incoming_relationships
            if _keep(row.type or "references", wanted)
        ]
    payload["circulars"] = [
        {
            "document": circular_ref(link.circular),
            "link_type": link.link_type,
            "detected_via": link.detected_via,
            "confidence": link.confidence,
        }
        for link in document.circular_links
        if link.circular is not None and _keep(link.link_type, wanted)
    ]
    if document.parent is not None:
        payload["part_of"] = law_ref(document.parent)
    if document.children:
        payload["parts"] = [
            law_ref(child)
            for child in sorted(document.children, key=lambda c: (c.part_order is None, c.part_order or 0))
        ]
    payload["note"] = (
        "`outgoing`/`incoming`: law-to-law edges (made_under, amends, repeals, "
        "references). `circulars`: circulars linked to this law; a `references` link was "
        "detected by URL or name, other link types are a model's judgement."
    )
    return payload


# --------------------------------------------------------------------------- consolidation


def get_consolidation(db: Session, circular: str, *, max_chars: int | None = None) -> dict:
    from .consolidation import consolidation_payload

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
        return fit_to_budget(payload, clamp_max_chars(max_chars))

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
    return fit_to_budget(normalize_citations(payload), clamp_max_chars(max_chars))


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
        from .main import _ensure_law_version_cached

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
        from .main import _ensure_document_cached

        refreshed, path = _ensure_document_cached(db, attachment)
        if path is None:
            return None, getattr(refreshed, "extraction_error", None) or "The file could not be cached."
        return path.read_bytes(), None

    return FileTarget(metadata, f"/api/documents/{attachment.id}/content", load)
