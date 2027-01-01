"""SBPEye's corpus as an MCP server, at `/mcp` (`docs/MCP_SERVER_PLAN.md`).

Read-only primitives for an outside agent: search, the three readers, inventory, stored
analysis, relationships, chain consolidations, facets and original files. No tool calls a
model, syncs, or generates — what was never generated is reported as ``not_generated``.

Mounted into the FastAPI app as one route (`MCP_ROUTE`), so it shares the database, the
vector store and the authentication middleware: a request reaches a tool only with a live
bearer token (`api_tokens`). Streamable HTTP with JSON responses, stateful, so the passage
ledger can live on the MCP session (`corpus_tools.CorpusSession`).

The SDK runs these synchronous tool functions in a worker thread
(`anyio.to_thread.run_sync`), which is what the ORM needs: the event loop never waits on
a query (`tests/test_mcp_server.py` pins it, as `test_route_concurrency` does for routes).
"""

from __future__ import annotations

import base64
import json
import logging
import os
import threading
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from typing import Annotated, Any, Callable

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import (
    BlobResourceContents,
    CallToolResult,
    EmbeddedResource,
    ResourceLink,
    TextContent,
    ToolAnnotations,
)
from pydantic import Field
from starlette.responses import JSONResponse
from starlette.routing import Route

from . import corpus_tools
from .intelligence.prompts import (
    _ANALYZE_ECONOMIC_DATA_TOOL,
    _ECONOMIC_DATA_TOOL,
    _LIST_DOCUMENTS_TOOL,
    _QUERY_VALUES_TOOL,
    _SEARCH_CORPUS_DESCRIPTION,
)
from .corpus_tools import (
    ANALYSIS_PARTS,
    FACET_KINDS,
    MCP_DEFAULT_CHARS,
    MCP_MAX_CHARS,
    MCP_MIN_CHARS,
    CorpusToolError,
    SessionRegistry,
)
from .database import DebugSessionLocal, SessionLocal

logger = logging.getLogger(__name__)

MCP_PATH = "/mcp"
# Over this, `get_file(inline=true)` refuses and returns the link instead.
MCP_INLINE_FILE_MAX_BYTES = int(os.environ.get("MCP_INLINE_FILE_MAX_BYTES", 5 * 1024 * 1024))
# A runaway agent loop is the realistic failure; `search_corpus` is a Chroma query, an
# FTS query and a neighbour expansion each time.
MCP_RATE_PER_MINUTE = int(os.environ.get("MCP_RATE_PER_MINUTE", 60))
MCP_MAX_CONCURRENT = int(os.environ.get("MCP_MAX_CONCURRENT", 10))
# Values the audit row keeps of each argument: query text is the point of an audit, but a
# pathological argument should not become a pathological row.
_AUDIT_ARGUMENT_CHARS = 2_000

INSTRUCTIONS = (
    "SBPEye indexes State Bank of Pakistan (SBP) circulars (with their annexures) and "
    "SBP's laws, Acts, regulations and guidelines. Every tool is read-only.\n"
    "Typical flow: search_corpus for a subject → open_document to read a result (its "
    "letter, an annexure page or section, or a law's provision) → get_analysis / "
    "get_relationships / get_consolidation for what SBPEye has already worked out → "
    "get_file for the original PDF. list_facets gives valid department, tag and year "
    "filter values; use them rather than guessing.\n"
    "Documents are named by `id` (stable; returned on every row) or by reference "
    "('BPRD Circular No. 08 of 2016') or title. Every circular row carries `status`; a "
    "row with `replaced_by` is no longer in force and one with `amended_by` has been "
    "changed — read the later circular before quoting a figure.\n"
    "Every text tool takes `max_chars`: the most characters of JSON you want back "
    f"({MCP_MIN_CHARS:,}–{MCP_MAX_CHARS:,}, default {MCP_DEFAULT_CHARS:,}). Set it from "
    "your own context budget. A response that had to be cut says `truncated: true` and "
    "names what in `clipped`.\n"
    "Within one MCP session, passages already sent are not sent again (`provided_earlier`, "
    "`passages_not_provided_earlier`). If you no longer have them, repeat the call with "
    "`fresh: true`.\n"
    "For the level of a market rate or statistic (KIBOR, policy rate, USD/PKR, reserves, "
    "inflation), use get_economic_data and state the date each figure is for. For statistical "
    "analysis (regression, correlation, lag analysis, spreads, rolling stats) over the full "
    "stored series, use analyze_economic_data.\n"
    "Cite SBP documents by reference and `sbp_url`."
)

READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False)

MaxChars = Annotated[
    int | None,
    Field(
        default=None,
        description=(
            f"Most characters of JSON to return ({MCP_MIN_CHARS}–{MCP_MAX_CHARS}, default "
            f"{MCP_DEFAULT_CHARS}). Set from your own remaining context budget."
        ),
    ),
]
Fresh = Annotated[
    bool,
    Field(
        default=False,
        description=(
            "Ignore what this session has already been sent and return it in full. Use "
            "only if you no longer have a passage marked provided_earlier."
        ),
    ),
]


# --------------------------------------------------------------------------- limits


class RateLimiter:
    """Per-token calls per minute and calls in flight, in process."""

    def __init__(self, per_minute: int = MCP_RATE_PER_MINUTE, concurrent: int = MCP_MAX_CONCURRENT):
        self.per_minute = per_minute
        self.concurrent = concurrent
        self._calls: dict[str, deque] = defaultdict(deque)
        self._active: dict[str, int] = defaultdict(int)
        self._lock = threading.Lock()

    def acquire(self, key: str) -> str | None:
        """``None`` when the call may proceed (and must later `release`), else the reason."""
        now = time.monotonic()
        with self._lock:
            window = self._calls[key]
            while window and now - window[0] > 60:
                window.popleft()
            if len(window) >= self.per_minute:
                retry = int(60 - (now - window[0])) + 1
                return f"Rate limit: {self.per_minute} calls per minute for this token. Retry in about {retry}s."
            if self._active[key] >= self.concurrent:
                return f"Rate limit: at most {self.concurrent} calls in flight for this token."
            window.append(now)
            self._active[key] += 1
            return None

    def release(self, key: str) -> None:
        with self._lock:
            self._active[key] = max(0, self._active[key] - 1)


sessions = SessionRegistry()
limiter = RateLimiter()


# --------------------------------------------------------------------------- plumbing


def _identity(ctx: Context | None) -> tuple[str | None, str | None, str | None]:
    """``(token_id, user_id, mcp_session_id)`` for the call, from what the middleware set."""
    request = getattr(getattr(ctx, "request_context", None), "request", None) if ctx else None
    token = getattr(getattr(request, "state", None), "api_token", None)
    headers = getattr(request, "headers", None)
    session_id = headers.get("mcp-session-id") if headers is not None else None
    if token is None:
        return None, None, session_id
    return token.token_id, token.user.id, session_id


def _audit_arguments(arguments: dict) -> str:
    kept = {}
    for key, value in arguments.items():
        if value is None:
            continue
        if isinstance(value, str) and len(value) > _AUDIT_ARGUMENT_CHARS:
            value = value[:_AUDIT_ARGUMENT_CHARS] + "…"
        kept[key] = value
    return json.dumps(kept, default=str)


def _record(row: dict) -> None:
    from .models import McpToolCall

    try:
        db = DebugSessionLocal()
        try:
            db.add(McpToolCall(**row))
            db.commit()
        finally:
            db.close()
    except Exception:  # the audit log must never fail the call it records
        logger.exception("Could not record an MCP tool call")


def _call(ctx: Context | None, tool: str, arguments: dict, body: Callable[[Any, Any], Any]) -> Any:
    """Run one tool body: identity, rate limit, a corpus session, the audit row."""
    token_id, user_id, session_id = _identity(ctx)
    limit_key = token_id or "anonymous"
    refused = limiter.acquire(limit_key)
    if refused:
        _record({"token_id": token_id, "user_id": user_id, "session_id": session_id, "tool": tool,
                 "arguments_json": _audit_arguments(arguments), "error": refused})
        raise ToolError(refused)
    started = time.monotonic()
    error = None
    result: Any = None
    db = SessionLocal()
    try:
        session = sessions.get((token_id, session_id))
        result = body(db, session)
        return result
    except CorpusToolError as exc:
        error = str(exc)
        raise ToolError(error) from exc
    except ToolError as exc:
        error = str(exc)
        raise
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
        logger.exception("MCP tool %s failed", tool)
        raise ToolError(f"{tool} failed: {exc}") from exc
    finally:
        # Read-only by contract: nothing a tool did is committed (a file fetched for
        # `get_file` is committed by the cache helper itself, as the HTTP route does).
        db.rollback()
        db.close()
        limiter.release(limit_key)
        payload = result.structured_content if isinstance(result, CallToolResult) else result
        _record({
            "token_id": token_id,
            "user_id": user_id,
            "session_id": session_id,
            "tool": tool,
            "arguments_json": _audit_arguments(arguments),
            "result_chars": len(json.dumps(payload, ensure_ascii=False, default=str)) if payload is not None else None,
            "max_chars_used": payload.get("max_chars_used") if isinstance(payload, dict) else None,
            "truncated": 1 if isinstance(payload, dict) and payload.get("truncated") else 0,
            "latency_ms": int((time.monotonic() - started) * 1000),
            "error": error,
        })


def _chat_tool(ctx, name: str, arguments: dict, max_chars, fresh: bool = False) -> dict:
    return _call(
        ctx, name, {**arguments, "max_chars": max_chars, "fresh": fresh},
        lambda db, session: session.run_tool(name, arguments, db, max_chars=max_chars, fresh=fresh),
    )


# --------------------------------------------------------------------------- server


class SBPEyeMCPServer(MCPServer):
    """Hides `query_regulatory_values` while its table covers too little of the corpus.

    The same gate as `ai.tools_for_turn`: below `VALUES_TOOL_MIN_COVERAGE`, most
    quantitative questions get nothing back, or one circular's figure presented as the
    corpus's. Re-checked on every listing, so it appears once extraction has run.
    """

    async def list_tools(self):
        tools = await super().list_tools()
        if await _values_available():
            return tools
        return [tool for tool in tools if tool.name != "query_regulatory_values"]


async def _values_available() -> bool:
    import anyio

    def check() -> bool:
        db = SessionLocal()
        try:
            return corpus_tools.values_tool_available(db)
        finally:
            db.close()

    return await anyio.to_thread.run_sync(check)


server = SBPEyeMCPServer(
    name="sbpeye",
    title="SBPEye",
    description="Search and read State Bank of Pakistan circulars, laws and regulations.",
    instructions=INSTRUCTIONS,
    version="1.0",
)


_ID_NOTE = (
    "\n\nMCP: name documents by the `id` any row returns, or by reference or title. "
    "Rows carry `{kind, id, label}` citations."
)


@server.tool(name="search_corpus", annotations=READ_ONLY, description=_SEARCH_CORPUS_DESCRIPTION + _ID_NOTE)
def search_corpus(
    query: Annotated[str, Field(description="Search terms, e.g. 'TT remittance', 'AML guidelines', 'minimum capital requirement microfinance banks'")],
    department: Annotated[str | None, Field(default=None, description="Department filter (circulars only); valid values from list_facets('departments')")] = None,
    tag: Annotated[str | None, Field(default=None, description="Tag filter (circulars only); valid values from list_facets('tags')")] = None,
    start_year: Annotated[int | None, Field(default=None, description="Earliest circular year")] = None,
    end_year: Annotated[int | None, Field(default=None, description="Latest circular year")] = None,
    limit: Annotated[int, Field(default=10, ge=1, le=50, description="Max results per list")] = 10,
    max_chars: MaxChars = None,
    fresh: Fresh = False,
    ctx: Context | None = None,
) -> dict[str, Any]:
    arguments = {"query": query, "department": department, "tag": tag,
                 "start_year": start_year, "end_year": end_year, "limit": limit}
    return _chat_tool(ctx, "search_corpus", arguments, max_chars, fresh)


@server.tool(
    name="open_document",
    annotations=READ_ONLY,
    description=(
        "Read inside one document: a circular, one of its attachments (an annexure, "
        "framework or guidelines PDF behind a covering letter), or a law, Act or "
        "regulation. Name it in `document` by id, by reference ('BPRD Circular No. 08 "
        "of 2016') or by title. When the question names the document, open it directly: "
        "no search is needed first.\n"
        "- a circular: its covering letter in full, its attachment list (with ids), and "
        "annexure passages matched to `query`.\n"
        "- an attachment (its id, or a circular with `attachment`, `page` or `section`): "
        "passages from inside it. `page` returns that page whole; `section` finds a "
        "numbered paragraph ('4.11', 'Part 2'); `query` matches by meaning and keyword.\n"
        "- a law: passages from the edition in force matched to `query`, or the "
        "provision numbered `section` ('9D', 'R-6'), or a `page` whole.\n"
        "Matches come with the passage either side. A `resolution_note` means what came "
        "back is not exactly what you named; say so rather than answer from it as if it "
        "were. Passages this session already received are not repeated (`provided_earlier`)."
    ),
)
def open_document(
    document: Annotated[str, Field(description="Document id, circular reference, or law title")],
    query: Annotated[str | None, Field(default=None, description="What you need from inside it")] = None,
    section: Annotated[str | None, Field(default=None, description="A paragraph, section or provision number, e.g. '4.11', '9D'")] = None,
    page: Annotated[int | None, Field(default=None, ge=1, description="A page of an attachment or law to return whole")] = None,
    attachment: Annotated[str | None, Field(default=None, description="Which attachment of a circular: its id or filename. Optional when it has one.")] = None,
    limit: Annotated[int, Field(default=5, ge=1, le=10, description="Matched passages before neighbour expansion")] = 5,
    max_chars: MaxChars = None,
    fresh: Fresh = False,
    ctx: Context | None = None,
) -> dict[str, Any]:
    arguments = {"document": document, "query": query, "section": section, "page": page,
                 "attachment": attachment, "limit": limit}
    return _chat_tool(ctx, "open_document", arguments, max_chars, fresh)


@server.tool(name="list_documents", annotations=READ_ONLY, description=_LIST_DOCUMENTS_TOOL["function"]["description"] + _ID_NOTE)
def list_documents(
    query: Annotated[str | None, Field(default=None, description="The subject to take inventory of. Omit to list circulars by date.")] = None,
    department: Annotated[str | None, Field(default=None, description="Department filter")] = None,
    tag: Annotated[str | None, Field(default=None, description="Tag filter. Only without `query`.")] = None,
    start_year: Annotated[int | None, Field(default=None, description="Earliest circular year")] = None,
    end_year: Annotated[int | None, Field(default=None, description="Latest circular year")] = None,
    sources: Annotated[str, Field(default="all", description="With `query`: 'all', 'circulars' or 'laws'")] = "all",
    limit: Annotated[int | None, Field(default=None, ge=1, description="Without `query`: rows (1-50, default 10). With `query`: omit for every match that fits max_chars.")] = None,
    max_chars: MaxChars = None,
    ctx: Context | None = None,
) -> dict[str, Any]:
    arguments = {"query": query, "department": department, "tag": tag, "start_year": start_year,
                 "end_year": end_year, "sources": sources, "limit": limit}
    return _chat_tool(ctx, "list_documents", arguments, max_chars)


@server.tool(name="query_regulatory_values", annotations=READ_ONLY, description=_QUERY_VALUES_TOOL["function"]["description"])
def query_regulatory_values(
    metric: Annotated[str | None, Field(default=None, description="Metric name, e.g. 'CAR', 'LCR', 'MCR' (substring match)")] = None,
    subject: Annotated[str | None, Field(default=None, description="Who the value applies to, e.g. 'MFB' (substring match)")] = None,
    entity_type: Annotated[str | None, Field(default=None, description="ratio | monetary_threshold | percentage_limit | numeric_limit | deadline | effective_date")] = None,
    unit: Annotated[str | None, Field(default=None, description="'%', 'PKR', 'USD', 'times', 'days', 'months'")] = None,
    comparator: Annotated[str | None, Field(default=None, description="min, max, exactly or range")] = None,
    min_value: Annotated[float | None, Field(default=None, description="Normalized value >= this")] = None,
    max_value: Annotated[float | None, Field(default=None, description="Normalized value <= this")] = None,
    current_only: Annotated[bool, Field(default=False, description="Exclude superseded/cancelled circulars; latest value per metric+subject")] = False,
    limit: Annotated[int, Field(default=20, ge=1, le=50)] = 20,
    max_chars: MaxChars = None,
    ctx: Context | None = None,
) -> dict[str, Any]:
    arguments = {"metric": metric, "subject": subject, "entity_type": entity_type, "unit": unit,
                 "comparator": comparator, "min_value": min_value, "max_value": max_value,
                 "current_only": current_only, "limit": limit}

    def body(db, session):
        if not corpus_tools.values_tool_available(db):
            raise CorpusToolError(
                "Structured values cover too little of the corpus to answer from yet. "
                "Use search_corpus and open_document instead."
            )
        return session.run_tool("query_regulatory_values", arguments, db, max_chars=max_chars)

    return _call(ctx, "query_regulatory_values", {**arguments, "max_chars": max_chars}, body)


@server.tool(name="get_economic_data", annotations=READ_ONLY, description=_ECONOMIC_DATA_TOOL["function"]["description"])
def get_economic_data(
    query: Annotated[str | None, Field(default=None, description="The indicator, e.g. 'KIBOR', '6 month KIBOR offer', 'policy rate', 'USD/PKR'. Omit to list what is held.")] = None,
    start_date: Annotated[str | None, Field(default=None, description="Start of a period: '2024', '2024-06' or '2024-06-30'. Adds history.")] = None,
    end_date: Annotated[str | None, Field(default=None, description="End of a period, same forms")] = None,
    max_chars: MaxChars = None,
    ctx: Context | None = None,
) -> dict[str, Any]:
    arguments = {"query": query, "start_date": start_date, "end_date": end_date}
    return _chat_tool(ctx, "get_economic_data", arguments, max_chars)


@server.tool(name="analyze_economic_data", annotations=READ_ONLY, description=_ANALYZE_ECONOMIC_DATA_TOOL["function"]["description"])
def analyze_economic_data(
    operation: Annotated[str, Field(description="One of: regression, correlation, cross_correlation, summary, derived")],
    y: Annotated[str | None, Field(default=None, description="Dependent indicator id or name (for regression or cross_correlation)")] = None,
    x: Annotated[str | list[str] | None, Field(default=None, description="Predictor indicator id/name, or list of predictors for multiple regression")] = None,
    indicators: Annotated[list[str] | None, Field(default=None, description="List of indicator ids or names (for summary, correlation, or derived)")] = None,
    derived_kind: Annotated[str | None, Field(default=None, description="For derived: spread, ratio, index, rolling_mean, rolling_std, or rolling_corr")] = None,
    start_date: Annotated[str | None, Field(default=None, description="Start date: '2020', '2020-06' or '2020-06-30'")] = None,
    end_date: Annotated[str | None, Field(default=None, description="End date, same formats")] = None,
    freq: Annotated[str, Field(default="auto", description="Alignment frequency: auto, D, W, M, Q, or Y")] = "auto",
    agg: Annotated[str, Field(default="mean", description="Aggregation when downsampling: mean, last, or sum")] = "mean",
    transform: Annotated[str, Field(default="level", description="Transform: level, diff, pct_change, yoy_diff, or yoy_pct")] = "level",
    lag: Annotated[int | None, Field(default=None, description="Lag in aligned periods on x (positive k uses x(t-k) against y(t))")] = None,
    lags: Annotated[list[int] | None, Field(default=None, description="Per-predictor lags matching x for multiple regression")] = None,
    max_lag: Annotated[int, Field(default=12, ge=1, le=24, description="Max lag each way for cross_correlation")] = 12,
    window: Annotated[int | None, Field(default=None, ge=2, le=365, description="Rolling window in periods for derived rolling ops")] = None,
    max_chars: MaxChars = None,
    ctx: Context | None = None,
) -> dict[str, Any]:
    arguments = {
        "operation": operation,
        "y": y,
        "x": x,
        "indicators": indicators,
        "derived_kind": derived_kind,
        "start_date": start_date,
        "end_date": end_date,
        "freq": freq,
        "agg": agg,
        "transform": transform,
        "lag": lag,
        "lags": lags,
        "max_lag": max_lag,
        "window": window,
    }
    return _chat_tool(ctx, "analyze_economic_data", arguments, max_chars)


@server.tool(
    name="get_analysis",
    annotations=READ_ONLY,
    description=(
        "What SBPEye has already worked out about one circular or law: its summary, "
        "taxonomy tags, compliance checklist (obligations with action_required flags) and "
        "structured regulatory values (ratios, thresholds, deadlines). Machine-generated "
        "and stored; for a law, of the edition in force. A part that was never produced "
        "says `not_generated` — that means not analysed, not that the document has none. "
        "Quote the document itself (open_document) for wording."
    ),
)
def get_analysis(
    document: Annotated[str, Field(description="Document id, circular reference, or law title")],
    parts: Annotated[list[str] | None, Field(default=None, description=f"Some of {list(ANALYSIS_PARTS)}; default all")] = None,
    offset: Annotated[int, Field(default=0, ge=0, description="Starting row index for paginated checklist/entity lists")] = 0,
    limit: Annotated[int | None, Field(default=None, ge=1, description="Max rows per checklist/entity list; omit to pack as many as fit max_chars")] = None,
    max_chars: MaxChars = None,
    ctx: Context | None = None,
) -> dict[str, Any]:
    return _call(
        ctx, "get_analysis",
        {"document": document, "parts": parts, "offset": offset, "limit": limit, "max_chars": max_chars},
        lambda db, _s: corpus_tools.get_analysis(
            db, document, parts, offset=offset, limit=limit, max_chars=max_chars
        ),
    )


@server.tool(
    name="get_relationships",
    annotations=READ_ONLY,
    description=(
        "How one document relates to others. For a circular: circulars it amends, "
        "supersedes, cancels, adds to or clarifies (`outgoing`), circulars that did that "
        "to it (`incoming`), and the laws it is linked to (`laws`). For a law: law-to-law "
        "edges (made_under, amends, repeals, references), the circulars linked to it, and "
        "its parent or parts. Unresolved targets keep their raw `target_reference`. Use "
        "this to check whether a circular is still the rule before relying on it."
    ),
)
def get_relationships(
    document: Annotated[str, Field(description="Document id, circular reference, or law title")],
    direction: Annotated[str, Field(default="both", description="'out', 'in' or 'both'")] = "both",
    types: Annotated[list[str] | None, Field(default=None, description="Only these edge/link types, e.g. ['amends','supersedes']")] = None,
    offset: Annotated[int, Field(default=0, ge=0, description="Starting row index for paginated edge/link lists")] = 0,
    limit: Annotated[int | None, Field(default=None, ge=1, description="Max rows per edge/link list; omit to pack as many as fit max_chars")] = None,
    max_chars: MaxChars = None,
    ctx: Context | None = None,
) -> dict[str, Any]:
    return _call(
        ctx, "get_relationships",
        {"document": document, "direction": direction, "types": types, "offset": offset, "limit": limit, "max_chars": max_chars},
        lambda db, _s: corpus_tools.get_relationships(
            db, document, direction, types, offset=offset, limit=limit, max_chars=max_chars
        ),
    )


@server.tool(
    name="get_consolidation",
    annotations=READ_ONLY,
    description=(
        "The consolidated view of a circular's amendment chain: the base circular and "
        "every circular amending it, date-ordered, and the merged requirement list with "
        "per-item provenance and old/new values. Give any member of the chain. "
        "`status` is available, stale (the chain changed after it was generated — check "
        "the newest member), not_generated, or no_chain."
    ),
)
def get_consolidation(
    circular: Annotated[str, Field(description="Any circular in the chain: id or reference")],
    offset: Annotated[int, Field(default=0, ge=0, description="Starting row index for paginated requirements")] = 0,
    limit: Annotated[int | None, Field(default=None, ge=1, description="Max requirements; omit to pack as many as fit max_chars")] = None,
    max_chars: MaxChars = None,
    ctx: Context | None = None,
) -> dict[str, Any]:
    return _call(
        ctx, "get_consolidation",
        {"circular": circular, "offset": offset, "limit": limit, "max_chars": max_chars},
        lambda db, _s: corpus_tools.get_consolidation(
            db, circular, offset=offset, limit=limit, max_chars=max_chars
        ),
    )


@server.tool(
    name="list_facets",
    annotations=READ_ONLY,
    description=(
        "Valid filter values with counts: 'departments', 'tags' and 'years' for "
        "circulars, 'law_types' for laws. Use these values in search_corpus and "
        "list_documents filters; a guessed value silently matches nothing."
    ),
)
def list_facets(
    kind: Annotated[str, Field(description=f"One of {list(FACET_KINDS)}")],
    ctx: Context | None = None,
) -> dict[str, Any]:
    return _call(ctx, "list_facets", {"kind": kind}, lambda db, _s: corpus_tools.list_facets(db, kind))


@server.tool(
    name="get_file",
    annotations=ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=True),
    description=(
        "The original file of a circular, one of its attachments, or a law edition, to "
        "keep or forward. To READ a document use open_document with `page`, `section` or "
        "`query` instead — do not pull a whole PDF into context to find one paragraph.\n"
        "Returns metadata and, by default, a link to download the file with the same "
        "bearer token. `inline: true` embeds the bytes (base64) up to "
        f"{MCP_INLINE_FILE_MAX_BYTES // (1024 * 1024)} MB. A circular SBP published as a "
        "web page has no file: its extracted text is returned instead. A law edition's "
        "file is immutable, so `version.content_hash` is a safe cache key. The first "
        "request for a circular PDF not yet cached may fetch it from sbp.org.pk."
    ),
)
def get_file(
    document: Annotated[str, Field(description="Circular, attachment or law: id, reference or title")],
    attachment: Annotated[str | None, Field(default=None, description="For a circular: which attachment, by id or filename")] = None,
    version: Annotated[str | None, Field(default=None, description="For a law: a version id; default the edition in force")] = None,
    inline: Annotated[bool, Field(default=False, description="Embed the bytes instead of returning a link")] = False,
    max_chars: MaxChars = None,
    ctx: Context | None = None,
) -> CallToolResult:
    base_url = _base_url(ctx)
    return _call(
        ctx, "get_file",
        {"document": document, "attachment": attachment, "version": version, "inline": inline},
        lambda db, _s: _file_result(db, document, attachment, version, inline, max_chars, base_url),
    )


def _base_url(ctx: Context | None) -> str:
    """Where download links point. `SBPEYE_PUBLIC_URL` wins: behind a TLS-terminating
    proxy the request's own base URL is the internal `http://` one."""
    configured = os.environ.get("SBPEYE_PUBLIC_URL", "").strip()
    if configured:
        return configured.rstrip("/")
    request = getattr(getattr(ctx, "request_context", None), "request", None) if ctx else None
    base = str(getattr(request, "base_url", "") or "")
    return base.rstrip("/") or "http://localhost:8000"


def _file_result(db, document, attachment, version, inline, max_chars, base_url) -> CallToolResult:
    target = corpus_tools.file_target(db, document, attachment, version)
    metadata = dict(target.metadata)
    filename = _filename(metadata)
    content: list = []

    if target.text is not None:
        metadata["text"] = target.text
        metadata["note"] = "SBP published this letter as a web page, so there is no file; this is its extracted text."
        metadata = corpus_tools.fit_to_budget(metadata, corpus_tools.clamp_max_chars(max_chars))
    elif target.route is None:
        pass  # a collection or manifest: metadata already says why
    else:
        url = base_url + target.route
        metadata["download_url"] = url
        metadata["download_auth"] = "Send the same Authorization: Bearer token."
        content_bytes = None
        if inline:
            content_bytes, error = target.load()
            if content_bytes is None:
                raise CorpusToolError(error or "The file could not be read.")
            metadata["size"] = len(content_bytes)
            if len(content_bytes) > MCP_INLINE_FILE_MAX_BYTES:
                metadata["inline_refused"] = (
                    f"{len(content_bytes):,} bytes is over the {MCP_INLINE_FILE_MAX_BYTES:,}-byte "
                    "inline limit; download it from `download_url`."
                )
                content_bytes = None
        if content_bytes is not None:
            content.append(EmbeddedResource(
                type="resource",
                resource=BlobResourceContents(
                    uri=url, mime_type=metadata.get("mime_type"),
                    blob=base64.b64encode(content_bytes).decode("ascii"),
                ),
            ))
        else:
            content.append(ResourceLink(
                type="resource_link", uri=url, name=filename, mime_type=metadata.get("mime_type"),
                description="Original file; fetch with the same bearer token.",
            ))
    content.insert(0, TextContent(type="text", text=json.dumps(metadata, default=str)))
    return CallToolResult(content=content, structured_content=metadata)


def _filename(metadata: dict) -> str:
    document = metadata.get("document") or {}
    name = document.get("filename") or document.get("reference") or document.get("title") or document.get("id") or "document"
    if "." not in name[-6:] and metadata.get("mime_type") == "application/pdf":
        name += ".pdf"
    return name


# --------------------------------------------------------------------------- mounting


class _MCPEndpoint:
    """The ASGI app behind `/mcp`, delegating to the session manager of the running app.

    A session manager can be `run()` once, and the FastAPI lifespan can run more than
    once in one process (every `TestClient` context does), so each lifespan builds its own
    and this endpoint follows whichever is current.
    """

    def __init__(self) -> None:
        self.manager: StreamableHTTPSessionManager | None = None

    async def __call__(self, scope, receive, send) -> None:
        if self.manager is None:
            response = JSONResponse({"error": "The MCP server is not running."}, status_code=503)
            await response(scope, receive, send)
            return
        await self.manager.handle_request(scope, receive, send)


endpoint = _MCPEndpoint()
MCP_ROUTE = Route(MCP_PATH, endpoint=endpoint, methods=["GET", "POST", "DELETE"])


@asynccontextmanager
async def mcp_lifespan():
    manager = StreamableHTTPSessionManager(
        app=server._lowlevel_server,
        json_response=True,
        stateless=False,
        # DNS-rebinding protection guards unauthenticated local servers whose callers
        # are browsers. Every request here needs a bearer token, which a rebound page
        # does not have, and the deployment is reached by its public host name.
        security_settings=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    async with manager.run():
        endpoint.manager = manager
        try:
            yield
        finally:
            endpoint.manager = None
