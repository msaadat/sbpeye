from fastapi import FastAPI, Depends, Request, BackgroundTasks, File, Form, Body, HTTPException, UploadFile
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import (
    FileResponse,
    JSONResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException
from sqlalchemy.orm import Session, aliased, defer, selectinload
from sqlalchemy import func, extract, and_, or_, text
from typing import Any
from urllib.parse import quote, urljoin, urlparse, urlencode
from pathlib import Path
from collections import OrderedDict
from contextlib import asynccontextmanager
import hashlib
import time
import requests
from bs4 import BeautifulSoup
import re as _re
import logging
import os
import json
import uuid
import tempfile
import threading

from .database import PROJECT_ROOT, AppSessionLocal, engine, Base, checkpoint_sqlite, get_app_db, get_db, SessionLocal, has_vector_store_data
from .models import AIGenerationJob, Attachment, CachedDocument, SyncStatus, circular_sync_only, Circular, CircularEntity, CircularRelationship, EcoDataSeries, EcoDataEntry, RegDocument, RegDocumentLink, RegDocumentVersion, Settings, ChatSession, ChatMessage, ResearchWorkspace, User, WorkspaceCircular, upsert_settings
from .api.admin import router as admin_router
from .api.mirror_migration import router as migration_router
from . import migration_console
from .maintenance import maintenance, MaintenanceMiddleware, web_process_lease
from .api.debug import router as debug_router
from .llm_debug import (
    bind_context,
    emit_event,
    fail_interrupted_traces,
    trace_operation,
)
from .search import backfill_fts, backfill_laws_fts, index_circular_fts, resolve_metric_terms, search_engine
from .ai import AIClient, AIConfig, MissingUserAIConfig, classify_provider_state, friendly_chat_error, get_ai_client, get_ai_client_for_user, get_provider_api_key, get_provider_definition, normalize_provider
from .circular_ai import (
    GENERATION_ACTIONS, SYNC_GENERATION_FEATURES, generation_job_payload,
    run_generation_job, run_sync_generation,
)
from .laws_ai import (
    CONTAINER_FEATURES,
    GAP_MANIFEST,
    LAW_GENERATION_ACTIONS,
    STRUCTURAL_GAPS,
    gap_message,
    is_container,
    law_corpus,
    rollup_sources,
    run_law_generation_job,
)
from .checklist_export import build_checklist_workbook, circular_subject, law_subject
from .chat_export import render_session_markdown, session_filename
from .chat_steps import STEP_SCHEMA_VERSION
from .embeddings import EmbeddingConfig, create_embedding_backend
from .env import managed_env_path, set_managed_env_value, unset_managed_env_value
from .link_routing import (
    DOCUMENT_EXTENSIONS,
    attachment_info as _attachment_info,
    is_allowed_sbp_url as _is_allowed_sbp_url,
    normalize_sbp_url as _normalize_sbp_url,
    rewrite_document_links as _rewrite_document_links,
)

from .scraper.circulars import (
    CIRCULARS_LISTING_URL_FIRST,
    HEADERS,
    attachment_id,
    circular_identity,
    download_attachment,
    fetch_page,
    fetch_page_cached,
    parse_circular_listing,
    process_attachment,
    process_circular,
    scrape_circulars,
)
from .auth_routes import (
    bootstrap_admin,
    current_user,
    is_public_path,
    admin_only,
    require_admin,
    resolve_request_user,
    router as auth_router,
    verify_auth_configuration,
)
from .api_tokens import (
    bearer_path_allowed,
    bearer_secret,
    is_mcp_path,
    resolve_request_token,
)
from . import laws_upload
from .mcp_server import MCP_ROUTE, mcp_lifespan
from .env import CIRCULAR_FILES_DIR, LAWS_ARCHIVE_DIR
from .scraper.laws import download_law_file
from .scraper.clean_html import clean_sbp_html, extract_sbp_text
from .scraper.ecodata_index import scrape_ecodata_index
from .scraper.pdf_summarizer import summarize_pdf, is_summarizable
from datetime import datetime, timedelta


from .api.serializers import (
    DEFAULT_WORKSPACE_ID,
    DEFAULT_WORKSPACE_NAME,
    WORKSPACE_CHAT_SESSION_PREFIX,
    _chat_session_payload,
    _circular_regulations,
    _circular_summary,
    _document_payload,
    _ensure_default_workspace,
    _format_timestamp,
    _get_workspace_for_chat_session,
    _isoformat,
    _law_detail,
    _law_summary,
    law_detail_load_options,
    law_summary_load_options,
    load_circular_relationships,
    _law_version_payload,
    _load_workspace_circulars,
    split_law_title,
    _normalize_circular_ids,
    _parse_year,
    _safe_json_list,
    _safe_json_object,
    _save_ai_secret,
    _save_embedding_secret,
    _settings_payload,
    _sorted_workspace_pinned_links,
    _summary_preview,
    _workspace_chat_session_id,
    _workspace_chat_session_payload,
    _workspace_circular_ids,
    _workspace_circular_summaries,
    _workspace_id_from_chat_session,
    _workspace_payload,
    _workspace_search_state,
)
from .scraper.news import scrape_sbp_news


def _lazy_index_circular(circular_id: str) -> None:
    db = SessionLocal()
    try:
        circular = db.query(Circular).filter(Circular.id == circular_id).first()
        if not circular:
            return
        process_circular(
            db,
            title=circular.title,
            url=circular.url,
            department=circular.department or "Discovered from link",
            reference=circular.reference or "",
            include_attachments=True,
        )
        # process_circular already upserts the FTS row; keep this explicit call
        # in case the circular row existed but its content changed here.
        index_circular_fts(db, circular)
    finally:
        db.close()



def fail_interrupted_ai_jobs() -> None:
    """Release jobs left active when the previous server process stopped."""
    db = SessionLocal()
    try:
        interrupted = db.query(AIGenerationJob).filter(
            AIGenerationJob.status.in_(("queued", "running"))
        ).all()
        for job in interrupted:
            job.status = "failed"
            job.error = "Generation was interrupted by a server restart."
            job.completed_at = datetime.utcnow()
        if interrupted:
            db.commit()
    finally:
        db.close()


def fail_interrupted_sync_jobs() -> None:
    """Mark a previous process' in-flight sync as failed, whichever corpus it scraped.

    Deliberately *not* filtered through `circular_sync_only()`. Laws runs share this
    table, and excluding them meant a killed `laws sync` left its row reading "running"
    with no completion for ever — two such rows accumulated in the local corpus before
    the admin console started displaying run history and made them visible.

    The one case this could mislabel is a CLI laws sync in flight on the same corpus
    while the server boots. It self-corrects: `_run_laws_sync` writes the terminal status
    from its own session when it finishes, and that UPDATE lands after this one.
    """
    db = SessionLocal()
    try:
        interrupted = db.query(SyncStatus).filter(
            SyncStatus.status.in_(("queued", "running")),
        ).all()
        for job in interrupted:
            job.status = "failed"
            job.error = "Sync was interrupted by a server restart."
            # `completed_at` stays NULL: the run has no known end. Stamping it with the
            # restart time made run history report a sync killed two days ago as having
            # taken 38 hours, which is a duration nothing measured.
        if interrupted:
            db.commit()
    finally:
        db.close()


def _warm_up_search_index() -> None:
    db = SessionLocal()
    try:
        # Build the persistent FTS5 indexes once if empty; a no-op thereafter.
        backfill_fts(db)
        backfill_laws_fts(db)
    finally:
        db.close()


def _document_download_info(document: Attachment | CachedDocument) -> dict:
    return {
        "url": document.original_url,
        "filename": document.filename,
        "file_type": document.file_type,
    }


def _cached_document_path(document: Attachment | CachedDocument) -> Path | None:
    if not document.local_path:
        return None
    path = (PROJECT_ROOT / document.local_path).resolve()
    if CIRCULAR_FILES_DIR.resolve() not in path.parents:
        return None
    return path if path.is_file() else None


def _ensure_document_cached(
    db: Session,
    document: Attachment | CachedDocument,
    *,
    refresh: bool = False,
) -> tuple[Attachment | CachedDocument, Path | None]:
    cached_path = _cached_document_path(document)
    if cached_path is not None and not refresh:
        return document, cached_path

    info = _document_download_info(document)
    if isinstance(document, Attachment):
        circular = document.circular
        if circular is None:
            document.extraction_status = "error"
            document.extraction_error = "Attachment is not linked to a circular."
            db.commit()
            return document, None
        info["id"] = document.id
        if refresh:
            # An explicit refresh is a re-ingest and is meant to rewrite the row:
            # re-download, re-extract, and mark the attachment for re-embedding.
            document = process_attachment(
                db,
                circular,
                info,
                force_download=True,
            )
            return document, _cached_document_path(document)

        # A cache miss on an ordinary view is not a re-ingest. Fetch the bytes, record
        # where they landed, and touch nothing else.
        #
        # `process_attachment` used to run here too, which committed seven columns for
        # what the caller asked to be a read: it re-extracted `content_text` and reset
        # `is_vectorized` to 0. That flag is a ledger — `index_pending_attachments`
        # skips on it, the CLI selects work by it, the API reports it, and
        # `chat_retrieval` states it to the model as `indexed=yes/no`. Resetting it does
        # not touch the vector store, whose chunks stay in place and stay correct; it
        # just makes the ledger claim "unindexed" for a row that is indexed, and buys a
        # redundant re-embed on the next index run. On a deployment `attachments/` starts
        # empty, so every one of the 1368 rows with a path is a guaranteed miss and any
        # tester opening any PDF would flip it.
        local_path, _, download_error, _ = download_attachment(
            circular.id, info, force=True
        )
        if local_path is None:
            # Left uncommitted deliberately: a failed fetch is not corpus state. The
            # attribute carries the reason back to the route, which reads it to build
            # the 502, and is discarded when the request's session closes.
            document.extraction_error = (
                download_error or "Attachment could not be downloaded."
            )
            return document, None
        document.local_path = local_path.relative_to(PROJECT_ROOT).as_posix()
        db.commit()
        return document, _cached_document_path(document)

    path, _, error, _ = download_attachment("standalone", info, force=True)
    document.local_path = path.relative_to(PROJECT_ROOT).as_posix() if path else None
    document.error = error
    db.commit()
    return document, _cached_document_path(document)


def _law_archive_path(version: RegDocumentVersion) -> Path | None:
    """The archived file for a law version, if it is on disk and inside the archive."""
    if not version.local_path:
        return None
    candidate = (PROJECT_ROOT / version.local_path).resolve()
    # Guarded against the archive specifically. Before the trees were split these two
    # guards shared one root, so an attachment path satisfied the law guard and vice
    # versa; they now each admit only their own tree.
    if LAWS_ARCHIVE_DIR.resolve() not in candidate.parents:
        return None
    return candidate if candidate.is_file() else None


def _ensure_law_version_cached(
    db: Session, version: RegDocumentVersion
) -> tuple[Path | None, str | None]:
    """The archived file for a law version, fetching it once if it is not on disk.

    Refetching a law file is not the same operation as refetching a circular attachment.
    An attachment's bytes are reproducible: `file_url` serves the same document tomorrow.
    SBP replaces law PDFs in place and keeps no history, so a law's URL always serves
    whichever edition is current — for a superseded version that is different bytes by
    definition, and serving them would answer a request for the historical record with
    today's text.

    The content hash is what makes fetching safe. Bytes are accepted for this version
    only if they hash to the hash this version is identified by. Returns (path, error).
    """
    path = _law_archive_path(version)
    if path is not None:
        return path, None
    if not version.file_url:
        if version.source == "upload":
            # There is no URL to retry, and there never was: an upload's bytes are the
            # least reproducible in the system (LAWS_UPLOADS_PLAN.md §3.4). Say that
            # rather than implying a sync will fix it.
            return None, "The uploaded file is missing from the archive."
        return None, "This version has no source file to download."

    local_path, content_hash, error = download_law_file(
        version.document_id, version.file_url
    )
    if local_path is None:
        return None, error or "The archived file could not be downloaded."

    # `download_law_file` names the destination from the hash of what it actually
    # fetched (`_archive_name`), so a replaced edition lands under a different filename
    # than the archived one and cannot overwrite it. Whatever arrived is safely on disk;
    # the only open question is which version those bytes belong to.
    owner = (
        db.query(RegDocumentVersion)
        .filter(
            RegDocumentVersion.document_id == version.document_id,
            RegDocumentVersion.content_hash == content_hash,
        )
        .first()
    )
    if owner is not None:
        relative = local_path.relative_to(PROJECT_ROOT).as_posix()
        if owner.local_path != relative:
            owner.local_path = relative
            db.commit()
        if owner.id == version.id:
            return _law_archive_path(version), None

    # The bytes are a different edition than the one asked for. Leave every version row
    # otherwise untouched: creating a version and deciding `is_current` across its
    # siblings is sync's job (`capture_document_version`), it is admin-gated under the
    # corpus write policy, and an unsynced edition sitting in the archive is exactly what
    # `download_law_file` expects to find on the next run.
    return None, (
        "SBP no longer serves this edition at its source URL - the file there is now a "
        "different version. The archived copy is not available on this deployment."
    )


@asynccontextmanager
async def app_lifespan(_app: FastAPI):
    with web_process_lease(PROJECT_ROOT / "maintenance"):
        migration_console.console.recover()
        async with _serving_lifespan(_app):
            yield


@asynccontextmanager
async def _serving_lifespan(_app: FastAPI):
    # Before anything else: a deployment that cannot sign cookies cannot authenticate
    # anyone, and finding that out at boot beats finding it out when a tester tries to
    # sign in. Raising here fails the container rather than serving an open door.
    verify_auth_configuration()
    bootstrap_admin()
    if not maintenance.paused:
        fail_interrupted_traces()
        fail_interrupted_ai_jobs()
        from .circular_jobs import recover_jobs
        from .admin_maintenance import recover as recover_maintenance
        with SessionLocal() as mirror_db:
            recover_jobs(mirror_db)
            recover_maintenance(mirror_db)
        fail_interrupted_sync_jobs()
        maintenance.start_thread(_warm_up_search_index)
    # Started here rather than run here: the first scrape is a live HTTP round-trip to
    # sbp.org.pk, and doing it inside the lifespan would hold the container short of
    # ready for as long as SBP takes to answer.
    _ecodata_stop.clear()
    # The MCP session manager's task group lives exactly as long as the app.
    mcp_context = mcp_lifespan()
    await mcp_context.__aenter__()
    ecodata_thread = threading.Thread(
        target=_ecodata_refresh_loop, name="ecodata-refresh", daemon=True
    )
    ecodata_thread.start()
    try:
        yield
    finally:
        # Signalled rather than left to the daemon flag, so a reload in development does
        # not leave a scraper running against a database the next process owns.
        _ecodata_stop.set()
        ecodata_thread.join(timeout=5)
        await mcp_context.__aexit__(None, None, None)
        if migration_console.console.worker and migration_console.console.worker.is_alive():
            # Keep the process lease until a clean shutdown finishes migration. A
            # forced container stop is recovered from its durable journal at boot.
            await run_in_threadpool(migration_console.console.worker.join)
        # Last, and after the scraper has stopped: under WAL the recent commits live in a
        # `-wal` sidecar until something folds them back, and the corpus is moved between
        # machines by copying `sbpeye.db`. Without this a clean stop can still leave the
        # bulk of a sync outside the file the upload picks up.
        checkpoint_sqlite()


# Create all tables
Base.metadata.create_all(bind=engine)

app = FastAPI(
    title="SBPEye",
    description="Independent SBP Circulars & EcoData Indexer",
    lifespan=app_lifespan,
)
# Keep routes flat in the application router. The FastAPI version used by this
# project defers ``app.include_router`` behind an internal placeholder, which would
# make literal-route shadow checks see the placeholder instead of the API routes.
# First, ahead of the SPA's catch-all: `/mcp` is the MCP server (MCP_SERVER_PLAN.md).
app.router.routes.insert(0, MCP_ROUTE)
app.router.routes.extend(admin_router.routes)
app.router.routes.extend(migration_router.routes)
app.router.routes.extend(debug_router.routes)
app.router.routes.extend(auth_router.routes)
app.router._mark_routes_changed()


def _bind_dependency_overrides(routes) -> None:
    """Let `app.dependency_overrides` reach routes that were extended in, not included.

    `include_router` passes its `dependency_overrides_provider` down to each route, and
    `APIRoute` captures it in the request handler it builds during `__init__`. Routes
    copied off a bare `APIRouter` never got one, so overriding `get_db` or `get_app_db`
    silently missed them and they went on using the process-wide session factories.

    That is not only a test-harness inconvenience: it is why the suite was writing live
    rows into the developer's real `sbpeye_app.db`. The handler has to be rebuilt after
    the attribute is set, because it closes over the value it had at construction.
    """
    from fastapi.routing import APIRoute, request_response

    for route in routes:
        if isinstance(route, APIRoute):
            route.dependency_overrides_provider = app
            route.app = request_response(route.get_route_handler())


_bind_dependency_overrides(admin_router.routes)
_bind_dependency_overrides(migration_router.routes)
_bind_dependency_overrides(debug_router.routes)
_bind_dependency_overrides(auth_router.routes)


@app.exception_handler(StarletteHTTPException)
async def http_exception_as_error(request: Request, exc: StarletteHTTPException):
    """Report raised exceptions in the shape the rest of the application uses.

    Everything that answers with a failure here writes `{"error": ...}` — the auth
    middleware, and every route that returns a `JSONResponse` itself — and the browser
    client reads that key. FastAPI's own handler writes `{"detail": ...}` instead, so an
    `HTTPException` arrived at the SPA as an object it could not read, and a carefully
    worded refusal ("Indexing a new circular from a link is limited to administrators…
    Ask an admin to add it") was displayed as "Request failed with 403". One shape, so
    the message a route bothers to write is the message the user gets.
    """
    detail = exc.detail
    payload = (
        {"error": detail} if isinstance(detail, str)
        # A non-string detail is structured data — FastAPI's validation errors are the
        # usual case. It is kept intact under its own key rather than stringified, with
        # a readable sentence alongside for the client that only knows how to show one.
        else {"error": "The request could not be completed.", "detail": detail}
    )
    return JSONResponse(payload, status_code=exc.status_code, headers=exc.headers)


# Registered *before* the authentication middleware below, which puts it inside it: the
# request reaches auth first, and compression wraps only what the router produces.
#
# The order is load-bearing, and the obvious one is wrong. `@app.middleware("http")`
# builds a `BaseHTTPMiddleware`, which re-emits every response as a stream — so a GZip
# layer sitting *outside* it never sees a single-shot body, and `minimum_size` can never
# fire. An 85-byte `/healthz` was being run through the compressor to save one byte.
# Inside, the short-circuit works and small JSON goes out untouched.
#
# What this gives up is compression of the two responses auth returns itself, the 401 and
# the login redirect. Both are under 100 bytes.
#
# It still covers the SPA bundle: middleware wraps `app.router`, and the `/spa/assets`
# mount is a route on it. That is the 804 KB → 206 KB the landing route was waiting for.
#
# `compresslevel=6` rather than the library's 9: on the 485 KB entry chunk 9 buys 565
# bytes (0.5%) for 22% more CPU, and this compresses on every cache miss.
#
# Streaming is safe by construction — Starlette excludes `text/event-stream`, so
# `/api/chat/stream` still arrives token by token rather than sitting in the compressor's
# buffer. That exclusion is the library's, so re-check it on a Starlette upgrade.
app.add_middleware(GZipMiddleware, minimum_size=1000, compresslevel=6)


@app.middleware("http")
async def require_authentication(request: Request, call_next):
    """The authentication boundary for the whole application.

    Everything is closed unless `auth_routes.is_public_path` opens it. Doing this as
    middleware rather than a `Depends` on each route means a route added later is private
    by default: the cost of forgetting is a login prompt somebody notices immediately,
    not a public endpoint nobody does.
    """
    if is_public_path(request.url.path):
        return await call_next(request)

    # A bearer token (`api_tokens`, MCP_SERVER_PLAN.md §4) stands in for the cookie, but
    # only on the MCP endpoint and the file routes `get_file` links to. Checked before the
    # cookie so a request carrying both is judged as the token it presents.
    path = request.url.path
    authorization = request.headers.get("authorization")
    if bearer_secret(authorization) is not None:
        identity = await run_in_threadpool(resolve_request_token, authorization)
        if identity is None:
            return JSONResponse(
                {"error": "Invalid or revoked token."},
                status_code=401,
                headers={"WWW-Authenticate": 'Bearer error="invalid_token"'},
            )
        if not bearer_path_allowed(path):
            return JSONResponse(
                {"error": "This token grants read access to the MCP server and its files only."},
                status_code=403,
            )
        request.state.user = identity.user
        request.state.api_token = identity
        return await call_next(request)
    if is_mcp_path(path):
        # No cookie fallback: every MCP call is attributable to a token in the audit log.
        return JSONResponse(
            {"error": "The MCP server needs an API token: Authorization: Bearer <token>."},
            status_code=401,
            headers={"WWW-Authenticate": "Bearer"},
        )

    # Off the event loop, because `resolve_request_user` opens a session and queries the
    # user table — and unlike a route, this runs on *every* authenticated request. A
    # middleware cannot drop its `async` the way the handlers below it did (Starlette
    # requires the coroutine), so the blocking call is handed to the same threadpool
    # FastAPI would have used for a plain `def` handler.
    user = await run_in_threadpool(resolve_request_user, request)
    if user is None:
        if request.url.path.startswith("/api/"):
            return JSONResponse({"error": "Sign in to continue."}, status_code=401)
        # A browser navigation, so send them somewhere useful and bring them back after.
        target = request.url.path
        if request.url.query:
            target = f"{target}?{request.url.query}"
        return RedirectResponse(f"/login?next={quote(target, safe='')}", status_code=303)

    request.state.user = user
    return await call_next(request)

# Outermost: count complete ASGI requests, including streaming/background cleanup.
app.add_middleware(MaintenanceMiddleware)

# Setup SPA static files
STATIC_DIR = Path(__file__).resolve().parent / "static"
os.makedirs(STATIC_DIR, exist_ok=True)

SPA_DIR = STATIC_DIR / "spa"
SPA_INDEX = SPA_DIR / "index.html"
SPA_ASSETS_DIR = SPA_DIR / "assets"
ABOUT_ASSETS_DIR = SPA_DIR / "about_assets"


class ImmutableStaticFiles(StaticFiles):
    """`StaticFiles` that tells the browser these files never change.

    Vite content-hashes every filename under `/spa/assets`, so a given URL's bytes are
    fixed for all time — a new build produces new names, it does not rewrite old ones.
    Starlette sends `etag` and `last-modified` but no `Cache-Control`, so a browser
    re-validated all 14 files on every load: 14 conditional requests, each a full round
    trip, all of them answered 304, before the landing route could paint. Uvicorn speaks
    HTTP/1.1 with no server push, so those cost real time on a high-latency link.

    Only for the hashed directory. `index.html` is the file that names the new hashes
    after a deploy, and caching it for a year would pin testers to the old build.
    """

    def file_response(self, *args, **kwargs) -> Response:
        response = super().file_response(*args, **kwargs)
        # Set on whatever came back, including the 304: a `NotModifiedResponse` that
        # carries no freshness information asks to be re-validated again next time.
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return response


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
if SPA_ASSETS_DIR.exists():
    app.mount(
        "/spa/assets",
        ImmutableStaticFiles(directory=SPA_ASSETS_DIR),
        name="spa-assets",
    )
if ABOUT_ASSETS_DIR.exists():
    # about.html references these with a plain relative src, so the browser resolves
    # them against /about_assets/ — nothing served that path until this mount, so the
    # images rendered fine from the file on disk but 404'd once /about.html was served
    # by the app.
    app.mount(
        "/about_assets",
        StaticFiles(directory=ABOUT_ASSETS_DIR),
        name="about-assets",
    )


from .circular_jobs import CIRCULAR_JOB_LOCK as _CIRCULAR_SYNC_LOCK
ACTIVE_SYNC_STATUSES = {"queued", "running"}
REMOTE_CIRCULAR_CHECK_TTL = timedelta(minutes=30)
_REMOTE_CIRCULAR_CHECK_LOCK = threading.Lock()
_REMOTE_CIRCULAR_CHECK_CACHE: dict | None = None
_REMOTE_CIRCULAR_CHECK_RUNNING = False


def _latest_sync_status(db: Session) -> SyncStatus | None:
    return (
        db.query(SyncStatus)
        .filter(circular_sync_only())
        .order_by(SyncStatus.id.desc())
        .first()
    )


def _remote_circular_availability_payload(db: Session) -> dict:
    """Fetch the first SBP circular listing page and compare it with local rows."""
    checked_at = datetime.utcnow()
    items = parse_circular_listing(fetch_page(CIRCULARS_LISTING_URL_FIRST))
    listing_rows = [
        {
            **item,
            "id": circular_identity(item.get("reference"), item["url"]),
        }
        for item in items
        if item.get("url")
    ]
    listing_ids = [item["id"] for item in listing_rows]
    existing_ids: set[str] = set()
    if listing_ids:
        existing_ids = {
            row[0]
            for row in db.query(Circular.id).filter(Circular.id.in_(listing_ids)).all()
        }
    missing = [item for item in listing_rows if item["id"] not in existing_ids]
    newest = missing[0] if missing else None

    return {
        "remote_check_status": "new_available" if missing else "fresh",
        "remote_checked_at": checked_at.isoformat(),
        "remote_new_count": len(missing),
        "remote_newest": (
            {
                "id": newest["id"],
                "title": newest.get("title") or "",
                "reference": newest.get("reference") or None,
                "department": newest.get("department") or None,
                "date": newest.get("date") or None,
                "url": newest.get("url") or None,
            }
            if newest
            else None
        ),
        "remote_error": None,
    }


def _set_remote_circular_check_cache(payload: dict) -> None:
    global _REMOTE_CIRCULAR_CHECK_CACHE
    _REMOTE_CIRCULAR_CHECK_CACHE = {
        **payload,
        "_expires_at": datetime.utcnow() + REMOTE_CIRCULAR_CHECK_TTL,
    }


def _clear_remote_circular_check_cache() -> None:
    global _REMOTE_CIRCULAR_CHECK_CACHE
    with _REMOTE_CIRCULAR_CHECK_LOCK:
        _REMOTE_CIRCULAR_CHECK_CACHE = None


def _run_remote_circular_check() -> None:
    global _REMOTE_CIRCULAR_CHECK_RUNNING
    db = SessionLocal()
    try:
        payload = _remote_circular_availability_payload(db)
    except Exception as exc:
        payload = {
            "remote_check_status": "error",
            "remote_checked_at": datetime.utcnow().isoformat(),
            "remote_new_count": 0,
            "remote_newest": None,
            "remote_error": str(exc),
        }
    finally:
        db.close()

    with _REMOTE_CIRCULAR_CHECK_LOCK:
        _set_remote_circular_check_cache(payload)
        _REMOTE_CIRCULAR_CHECK_RUNNING = False


def _remote_circular_check_status() -> dict:
    """Return cached remote availability and refresh it asynchronously when stale."""
    global _REMOTE_CIRCULAR_CHECK_RUNNING
    now = datetime.utcnow()
    with _REMOTE_CIRCULAR_CHECK_LOCK:
        cache = _REMOTE_CIRCULAR_CHECK_CACHE
        if cache and cache.get("_expires_at") and cache["_expires_at"] > now:
            return {key: value for key, value in cache.items() if not key.startswith("_")}

        if not _REMOTE_CIRCULAR_CHECK_RUNNING:
            _REMOTE_CIRCULAR_CHECK_RUNNING = True
            if not maintenance.start_thread(_run_remote_circular_check):
                _REMOTE_CIRCULAR_CHECK_RUNNING = False

    return {
        "remote_check_status": "checking",
        "remote_checked_at": None,
        "remote_new_count": None,
        "remote_newest": None,
        "remote_error": None,
    }


def _latest_successful_sync(db: Session) -> SyncStatus | None:
    return (
        db.query(SyncStatus)
        .filter(
            SyncStatus.status == "success",
            SyncStatus.last_sync_date.isnot(None),
            circular_sync_only(),
        )
        .order_by(SyncStatus.last_sync_date.desc())
        .first()
    )


def _parse_sync_parameters(raw: str | None) -> dict:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _sync_status_payload(sync_status: SyncStatus | None, last_success: SyncStatus | None = None) -> dict:
    last_sync_dt = None
    if last_success and isinstance(last_success.last_sync_date, datetime):
        last_sync_dt = last_success.last_sync_date
    elif sync_status and isinstance(sync_status.last_sync_date, datetime):
        last_sync_dt = sync_status.last_sync_date

    status = sync_status.status if sync_status and sync_status.status else "idle"
    return {
        "job_id": sync_status.job_id if sync_status else None,
        "status": status,
        "live_status": status.upper(),
        "running": status in ACTIVE_SYNC_STATUSES,
        "started_at": _isoformat(sync_status.started_at) if sync_status else None,
        "completed_at": _isoformat(sync_status.completed_at) if sync_status else None,
        "last_sync_display": _format_timestamp(last_sync_dt),
        "last_sync": _format_timestamp(last_sync_dt),
        "last_sync_dt": last_sync_dt.isoformat() if isinstance(last_sync_dt, datetime) else None,
        "last_sync_raw": last_sync_dt.isoformat() if isinstance(last_sync_dt, datetime) else None,
        "error": sync_status.error if sync_status else None,
        "parameters": _parse_sync_parameters(sync_status.parameters if sync_status else None),
        "generation": _parse_sync_parameters(
            sync_status.parameters if sync_status else None
        ).get("generation_result"),
        "processed_count": sync_status.processed_count if sync_status else None,
        "skipped_count": sync_status.skipped_count if sync_status else None,
        "error_count": sync_status.error_count if sync_status else None,
    }


def _as_string_list(value) -> list[str]:
    if value is None or value == "":
        return []
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    return [str(value).strip()]


def _sync_options_from_payload(data: dict) -> dict:
    departments = _as_string_list(data.get("departments", data.get("department")))
    years = _as_string_list(data.get("years", data.get("year")))
    invalid_years = [year for year in years if not (year.isdigit() and len(year) == 4)]
    if invalid_years:
        raise ValueError("Years must be four-digit values.")

    try:
        limit = int(data.get("limit") or 0)
        workers = int(data.get("workers") or 1)
    except (TypeError, ValueError):
        raise ValueError("Limit and workers must be integers.") from None

    if limit < 0:
        raise ValueError("Limit cannot be negative.")
    if workers < 1 or workers > 8:
        raise ValueError("Workers must be between 1 and 8.")
    try:
        delay = float(data.get("delay", 0.5))
    except (TypeError, ValueError):
        raise ValueError("Delay must be a number between 0 and 10 seconds.") from None
    if not 0 <= delay <= 10:
        raise ValueError("Delay must be between 0 and 10 seconds.")

    include_attachments = bool(data.get("include_attachments", not data.get("no_attachments", False)))
    llm_features = data.get("llm_features", [])
    if not isinstance(llm_features, list) or any(
        not isinstance(feature, str) or feature not in SYNC_GENERATION_FEATURES
        for feature in llm_features
    ):
        raise ValueError(
            f"LLM features must be a list containing only: {', '.join(SYNC_GENERATION_FEATURES)}."
        )
    return {
        "departments": departments or None,
        "years": years or None,
        "limit": limit,
        # Explicit feature selection is the only way sync opts into model calls.
        "skip_llm": not bool(llm_features),
        "verbose": bool(data.get("verbose", False)),
        "force_fetch": bool(data.get("force_fetch", False)),
        "force_download": bool(data.get("force_download", False)),
        "include_attachments": include_attachments,
        "workers": workers,
        "delay": delay,
        "full_listing": bool(data.get("full_listing", False)),
        "llm_features": [feature for feature in SYNC_GENERATION_FEATURES if feature in llm_features],
    }


def _run_circular_sync(job_id: str, options: dict) -> None:
    db = SessionLocal()
    try:
        job = db.query(SyncStatus).filter(SyncStatus.job_id == job_id).first()
        if not job:
            return
        job.status = "running"
        job.started_at = datetime.utcnow()
        db.commit()

        scrape_options = dict(options)
        llm_features = scrape_options.pop("llm_features", [])
        result = scrape_circulars(db, run_id=job_id, **scrape_options) or {}
        # End the scraper session's read transaction before generation opens its own.
        db.rollback()
        generation = run_sync_generation(result.get("circular_ids", []), llm_features) if llm_features else None

        job = db.query(SyncStatus).filter(SyncStatus.job_id == job_id).first()
        if not job:
            return
        job.status = "success"
        job.completed_at = datetime.utcnow()
        job.last_sync_date = job.completed_at
        job.error = (
            "Some selected AI analyses failed. " + "; ".join(generation["error_details"])
            if generation and generation["errors"] else None
        )
        if generation is not None:
            job.parameters = json.dumps({
                **_parse_sync_parameters(job.parameters), "generation_result": generation,
            })
        job.processed_count = int(result.get("processed") or 0)
        job.skipped_count = int(result.get("skipped") or 0)
        job.error_count = int(result.get("errors") or 0) + (generation["errors"] if generation else 0)
        db.commit()
        _clear_remote_circular_check_cache()
    except Exception as exc:
        db.rollback()
        job = db.query(SyncStatus).filter(SyncStatus.job_id == job_id).first()
        if job:
            job.status = "failed"
            job.completed_at = datetime.utcnow()
            job.error = str(exc)
            db.commit()
        _clear_remote_circular_check_cache()
    finally:
        db.close()
        _CIRCULAR_SYNC_LOCK.release()


def spa_index_response() -> FileResponse:
    # `no-cache` is "revalidate every time", not "don't store": a reload costs one 304
    # against the etag. Sent with no Cache-Control at all, browsers cached this file
    # heuristically — for hours after a build — and kept loading the old hashes.
    return FileResponse(SPA_INDEX, headers={"Cache-Control": "no-cache"})


@app.get("/")
async def read_root():
    return spa_index_response()


@app.get("/circulars")
async def circulars_spa():
    return spa_index_response()


@app.get("/circulars/{path:path}")
async def circulars_spa_fallback(path: str):
    return spa_index_response()


@app.get("/documents/{path:path}")
async def documents_spa_fallback(path: str):
    return spa_index_response()


@app.get("/laws")
async def laws_spa():
    return spa_index_response()


@app.get("/laws/{path:path}")
async def laws_spa_fallback(path: str):
    return spa_index_response()


@app.get("/values")
async def values_spa():
    return spa_index_response()


@app.get("/about.html")
async def about_page():
    return FileResponse(SPA_DIR / "about.html")



# How often the scheduler re-scrapes SBP's EcoData index. `0` disables the refresh
# entirely, which is what a deployment wants if it would rather the index stay put.
ECODATA_REFRESH_DEFAULT_SECONDS = 3600

# Upload size cap, overridable with LAWS_UPLOAD_MAX_BYTES. Sized for a consolidated Act:
# SBP's largest law PDF is well under this, and the point of the cap is to refuse a
# mistake, not to police legitimate statutes.
LAWS_UPLOAD_MAX_BYTES_DEFAULT = 50 * 1024 * 1024
# The first scrape waits this long after boot. Not zero: the container has to answer its
# health check before spending a live HTTP round-trip to sbp.org.pk, or a slow scrape
# looks like a slow start and the platform rolls a deploy that was fine.
ECODATA_FIRST_REFRESH_DELAY_SECONDS = 30

# One refresh at a time. The scheduler is the only caller in normal operation, but the
# admin route can trigger one alongside it.
_ECODATA_REFRESH_LOCK = threading.Lock()
_ecodata_stop = threading.Event()

@app.get("/ecodata")
async def ecodata_page():
    return spa_index_response()


@app.get("/healthz")
def healthz():
    """Readiness probe for the platform health check.

    Green when both databases open and the vector store answers. Deliberately does
    **not** probe the LLM provider: chat would degrade during a provider outage, but
    search, browsing and the rest of the corpus keep working, and wiring the provider
    into this endpoint would let someone else's outage roll the container.

    Failures report the exception class, not its message. This endpoint is unauthenticated
    and a SQLAlchemy error carries the database path in its text.
    """
    checks: dict[str, str] = {}
    healthy = True

    for name, factory in (("corpus_db", SessionLocal), ("app_db", AppSessionLocal)):
        session = None
        try:
            session = factory()
            session.execute(text("SELECT 1"))
            checks[name] = "ok"
        except Exception as exc:
            logging.exception("Health check failed for %s", name)
            checks[name] = f"error: {type(exc).__name__}"
            healthy = False
        finally:
            if session is not None:
                session.close()

    # Responding is the check, not holding data: a store that opens but is empty is a
    # deployment that has not been seeded yet, which is a legible state rather than a
    # broken one. It is reported so the distinction is visible.
    try:
        checks["vector_store"] = "ok" if has_vector_store_data() else "ok (empty)"
    except Exception as exc:
        logging.exception("Health check failed for the vector store")
        checks["vector_store"] = f"error: {type(exc).__name__}"
        healthy = False

    return JSONResponse(
        {"status": "ok" if healthy else "unhealthy", "checks": checks},
        status_code=200 if healthy else 503,
    )


@app.get("/api/app/status")
def get_app_status(db: Session = Depends(get_db)):
    sync_status = _latest_sync_status(db)
    sync_payload = _sync_status_payload(sync_status, _latest_successful_sync(db))
    remote_payload = _remote_circular_check_status()
    sync_payload = {**sync_payload, **remote_payload}
    total_circulars = db.query(func.count(Circular.id)).scalar() or 0
    department_count = db.query(func.count(func.distinct(Circular.department))).filter(Circular.department.isnot(None)).scalar() or 0
    indexed_today = db.query(func.count(Circular.id)).filter(func.date(Circular.indexed_at) == datetime.utcnow().date()).scalar() or 0
    vector_db_ready = has_vector_store_data()

    return {
        "sync_status": sync_payload["status"],
        "live_status": sync_payload["live_status"],
        "sync": sync_payload,
        "total_circulars": total_circulars,
        "department_count": department_count,
        "indexed_today": indexed_today,
        "vector_db_state": "READY" if vector_db_ready else "NOT_INDEXED",
        "last_sync_display": sync_payload["last_sync_display"],
        "last_sync": sync_payload["last_sync"],
        "last_sync_dt": sync_payload["last_sync_dt"],
        "last_sync_raw": sync_payload["last_sync_raw"],
        **remote_payload,
    }


@app.get("/api/llm/status")
def get_llm_status(user: User = Depends(current_user)):
    """Probe the availability of *this user's* LLM backend.

    Scoped to the caller, not to the deployment. Chat resolves credentials per user and
    refuses to fall back (`get_ai_client_for_user`), so probing the deployment config
    here showed a tester a green light for a backend they will never reach: the badge
    said online, the next chat turn said "add your own API key". Reading the same config
    chat reads is what makes the indicator worth looking at — and it keeps the admin's
    provider and model out of a response every signed-in account can fetch.

    Checked on demand (e.g. on page refresh) rather than on a schedule, since a
    local or free-tier backend can go offline or get rate-limited at any time.
    """
    try:
        client = get_ai_client_for_user(user)
    except MissingUserAIConfig as exc:
        # A state of its own, not an error: nothing is broken and retrying will not help
        # until this user sets a key, so the sidebar sends them to Settings instead of
        # to a network problem they do not have.
        return {
            "available": False,
            "state": "not_configured",
            "detail": str(exc),
            "provider": None,
            "model": None,
        }
    except Exception as exc:
        return {
            "available": False,
            "state": "error",
            "detail": "AI backend is not configured",
            "provider": None,
            "model": None,
            "error": str(exc),
        }
    return client.check_availability()


def _ecodata_refresh_interval_seconds() -> int:
    raw = os.getenv("SBPEYE_ECODATA_REFRESH_SECONDS")
    if raw is None or not raw.strip():
        return ECODATA_REFRESH_DEFAULT_SECONDS
    try:
        return max(0, int(raw))
    except ValueError:
        logging.warning(
            "SBPEYE_ECODATA_REFRESH_SECONDS=%r is not a number; using the %ds default.",
            raw, ECODATA_REFRESH_DEFAULT_SECONDS,
        )
        return ECODATA_REFRESH_DEFAULT_SECONDS


def refresh_ecodata_index(db: Session) -> bool:
    """Re-scrape SBP's EcoData index and record when it happened.

    This writes the corpus. It used to run from whichever `GET /api/ecodata/entries`
    request happened to find the data stale, which meant an arbitrary user's page load
    blocked on a live scrape of sbp.org.pk and wrote the corpus with no identity to
    attribute the write to — the one corpus writer the admin gate in 1.3 could not reach.
    It is now the application refreshing its own scraped index on a schedule, which is a
    thing the application does rather than a thing a user did.

    Returns whether the scrape ran; `False` means another one was already in progress.
    """
    if not _ECODATA_REFRESH_LOCK.acquire(blocking=False):
        return False
    try:
        scrape_ecodata_index(db)
        sync_status = (
            db.query(SyncStatus)
            .filter(circular_sync_only())
            .order_by(SyncStatus.id.desc())
            .first()
        )
        if sync_status:
            sync_status.ecodata_index_time = datetime.now()
        else:
            db.add(SyncStatus(
                last_sync_date=datetime.now(),
                status="success",
                ecodata_index_time=datetime.now(),
            ))
        db.commit()
        return True
    finally:
        _ECODATA_REFRESH_LOCK.release()


def _ecodata_refresh_loop() -> None:
    """The scheduler. Owns every routine EcoData refresh."""
    interval = _ecodata_refresh_interval_seconds()
    if interval <= 0:
        logging.info("EcoData scheduled refresh is disabled.")
        return

    if _ecodata_stop.wait(ECODATA_FIRST_REFRESH_DELAY_SECONDS):
        return
    while True:
        with maintenance.background() as allowed:
            if allowed:
                session = SessionLocal()
                try:
                    refresh_ecodata_index(session)
                except Exception:
                    # A scrape failure must not kill the scheduler.
                    logging.exception("Scheduled EcoData refresh failed")
                finally:
                    session.close()
        if _ecodata_stop.wait(interval):
            return


def _get_ecodata_entries(db: Session) -> list[dict]:
    """A pure read. Never scrapes — see `refresh_ecodata_index`."""
    entries = db.query(EcoDataEntry).order_by(EcoDataEntry.sort_order).all()
    return [
        {
            "id": e.id,
            "section": e.section,
            "subsection": e.subsection,
            "description": e.description,
            "url": e.url,
            "frequency": e.frequency,
            "format_url": e.format_url,
            "format_type": e.format_type,
            "last_update": e.last_update,
            "archive_url": e.archive_url,
            "archive_updated": e.archive_updated,
            "is_quick_link": e.is_quick_link,
            "can_summarize": is_summarizable(e.url) if e.url else False,
        }
        for e in entries
    ]


@app.get("/api/ecodata/entries")
def get_ecodata_entries(db: Session = Depends(get_db)):
    return _get_ecodata_entries(db)


@app.post("/api/ecodata/refresh", dependencies=[Depends(require_admin)])
def force_ecodata_refresh(db: Session = Depends(get_db)):
    """Re-scrape now instead of waiting for the next scheduled tick.

    Admin-only, because it writes the corpus and calls out to SBP. The scheduler covers
    the routine case; this exists so an admin does not have to wait an hour to see a
    change SBP published five minutes ago.
    """
    ran = refresh_ecodata_index(db)
    if not ran:
        return JSONResponse(
            {"error": "A refresh is already running; try again shortly."},
            status_code=409,
        )
    return {"ok": True, "entries": db.query(EcoDataEntry).count()}


@app.get("/api/ecodata/pdf_summary")
def get_pdf_summary(url: str, db: Session = Depends(get_db)):
    if not is_summarizable(url):
        return {"error": "This document is not configured for summarization."}
    try:
        summary = summarize_pdf(url, db)
        return {"summary": summary, "url": url}
    except Exception as e:
        return {"error": str(e), "url": url}




@app.get("/api/circulars/tags")
def get_tags(db: Session = Depends(get_db)):
    from sqlalchemy import distinct
    rows = db.query(Circular.tags).filter(Circular.tags != None, Circular.tags != "").all()
    tag_counts = {}
    for row in rows:
        for t in _safe_json_list(row[0]):
            tag_counts[t] = tag_counts.get(t, 0) + 1
    sorted_tags = sorted(tag_counts.items(), key=lambda x: -x[1])
    return [{"tag": t, "count": c} for t, c in sorted_tags]


@app.get("/api/circulars/sync/status")
def get_circular_sync_status(db: Session = Depends(get_db)):
    return _sync_status_payload(_latest_sync_status(db), _latest_successful_sync(db))


@app.post("/api/circulars/sync", dependencies=[Depends(require_admin)])
def start_circular_sync(data: dict | None = Body(default=None), db: Session = Depends(get_db)):
    try:
        options = _sync_options_from_payload(data or {})
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)

    if not _CIRCULAR_SYNC_LOCK.acquire(blocking=False):
        active = _latest_sync_status(db)
        return JSONResponse(
            {
                "error": "A circular sync is already running.",
                "sync": _sync_status_payload(active, _latest_successful_sync(db)),
            },
            status_code=409,
        )

    job = SyncStatus(
        job_id=str(uuid.uuid4()),
        kind="circulars",
        status="queued",
        started_at=datetime.utcnow(),
        parameters=json.dumps(options),
    )
    try:
        mirror_jobs.preflight(db)
        db.add(job)
        db.commit()
        db.refresh(job)
        job_id = job.job_id
        response_payload = _sync_status_payload(job, _latest_successful_sync(db))
        db.close()
    except Exception as exc:
        db.rollback()
        _CIRCULAR_SYNC_LOCK.release()
        return JSONResponse({"error": str(exc)}, status_code=500)

    try:
        threading.Thread(target=_run_circular_sync, args=(job_id, options), daemon=True).start()
    except Exception as exc:
        try:
            with SessionLocal() as session:
                failed = session.query(SyncStatus).filter_by(job_id=job_id).one()
                failed.status, failed.error, failed.completed_at = "failed", str(exc), datetime.utcnow()
                session.commit()
        finally:
            _CIRCULAR_SYNC_LOCK.release()
        raise
    return JSONResponse(
        response_payload,
        status_code=202,
    )


@app.get("/api/ecodata")
def get_ecodata(series: str = "KIBOR_6M", db: Session = Depends(get_db)):
    # Retrieve ecodata for charts
    data = db.query(EcoDataSeries).filter(EcoDataSeries.name == series).order_by(EcoDataSeries.date.asc()).all()
    return [{"date": d.date.strftime("%Y-%m-%d"), "value": d.value} for d in data]


from . import circular_jobs as mirror_jobs
from .mirror import now as mirror_now, dumps as mirror_dumps
from .mirror_types import AuditRequest, BackfillRequest, SkipRequest
from .identity_aliases import resolve_id as resolve_identity_id, resolve_ids as resolve_identity_ids
from .mirror_models import MirrorAudit, MirrorGap
from .mirror_reads import payload as mirror_payload


def _mirror_busy():
    with SessionLocal() as session:
        job = session.query(SyncStatus).filter(SyncStatus.status.in_(["queued", "running"]), circular_sync_only()).order_by(SyncStatus.id.desc()).first()
        audit = session.query(MirrorAudit).filter(MirrorAudit.status.in_(["queued", "running"])).order_by(MirrorAudit.started_at.desc()).first()
        detail = {"code": "circular_job_busy", "message": "A circular job is already running.",
                  "job_id": job.job_id if job else None, "audit_id": audit.id if audit else None}
    return HTTPException(409, detail)


def _mirror_dispatch(target, args, record_id, audit=False):
    def worker():
        try:
            target(*args)
        finally:
            _CIRCULAR_SYNC_LOCK.release()
    try:
        threading.Thread(target=worker, daemon=True).start()
    except Exception as exc:
        try:
            with SessionLocal() as session:
                row = session.get(MirrorAudit, record_id) if audit else session.query(SyncStatus).filter_by(job_id=record_id).one()
                row.status, row.error, row.completed_at = "failed", str(exc), mirror_now()
                session.commit()
        finally:
            _CIRCULAR_SYNC_LOCK.release()
        raise


@app.post("/api/circulars/mirror/audit", dependencies=[Depends(require_admin)], status_code=202)
def start_mirror_audit(data: AuditRequest, db: Session = Depends(get_db)):
    if not _CIRCULAR_SYNC_LOCK.acquire(blocking=False):
        raise _mirror_busy()
    try:
        mirror_jobs.preflight(db)
        audit_id = str(uuid.uuid4())
        db.add(MirrorAudit(id=audit_id, status="queued", started_at=mirror_now(), parameters=mirror_dumps(data.model_dump())))
        db.commit()
    except Exception as exc:
        db.rollback()
        _CIRCULAR_SYNC_LOCK.release()
        raise HTTPException(409, {"code": "identity_preflight", "message": str(exc)}) from exc
    _mirror_dispatch(mirror_jobs.run_audit, (audit_id, data, SessionLocal), audit_id, audit=True)
    return {"audit_id": audit_id, "status": "queued"}


@app.post("/api/circulars/mirror/backfill", dependencies=[Depends(require_admin)])
def start_mirror_backfill(data: BackfillRequest, db: Session = Depends(get_db)):
    if not _CIRCULAR_SYNC_LOCK.acquire(blocking=False):
        raise _mirror_busy()
    try:
        job_id, count = mirror_jobs.create_backfill(db, data)
    except Exception as exc:
        db.rollback()
        _CIRCULAR_SYNC_LOCK.release()
        raise HTTPException(409, {"code": "identity_preflight", "message": str(exc)}) from exc
    if not job_id:
        _CIRCULAR_SYNC_LOCK.release()
        return {"job_id": None, "status": "empty", "selected_total": 0}
    _mirror_dispatch(mirror_jobs.run_backfill, (job_id, data, SessionLocal), job_id)
    return JSONResponse({"job_id": job_id, "status": "queued", "selected_total": count}, status_code=202)


@app.post("/api/circulars/mirror/backfill/{job_id}/cancel", dependencies=[Depends(require_admin)])
def cancel_mirror_backfill(job_id: str, db: Session = Depends(get_db)):
    from .api.admin import _mirror_job
    row = _mirror_job(db, job_id)
    active = row.status in {"queued", "running"}
    if active:
        mirror_jobs.cancel_job(job_id)
    return JSONResponse({"job_id": job_id, "status": "cancelling" if active else row.status}, status_code=202 if active else 200)


def _mirror_transition(db, gap_id, action, reason=None):
    if not _CIRCULAR_SYNC_LOCK.acquire(blocking=False):
        raise _mirror_busy()
    try:
        try:
            mirror_jobs.preflight(db)
        except ValueError as exc:
            raise HTTPException(409, {"code": "identity_preflight", "message": str(exc)}) from exc
        row = db.get(MirrorGap, gap_id)
        if row is None:
            raise HTTPException(404, "Unknown gap")
        allowed = {"pending", "failed"} if action == "skip" else {"failed", "skipped"}
        if row.active_attempt_id or row.status not in allowed:
            raise HTTPException(409, {"code": "invalid_transition", "message": "Gap is claimed or not in an eligible state."})
        if action == "skip":
            if not reason or not reason.strip():
                raise HTTPException(422, "A skip reason is required")
            row.status, row.skip_reason = "skipped", reason.strip()
        else:
            row.status, row.failures_since_requeue = "pending", 0
        db.commit()
        return mirror_payload(row)
    finally:
        _CIRCULAR_SYNC_LOCK.release()


@app.post("/api/circulars/mirror/gaps/{gap_id}/skip", dependencies=[Depends(require_admin)])
def skip_mirror_gap(gap_id: str, data: SkipRequest, db: Session = Depends(get_db)):
    return _mirror_transition(db, gap_id, "skip", data.reason)


from . import admin_maintenance as corpus_maintenance


@app.post("/api/circulars/maintenance/jobs", dependencies=[Depends(require_admin)], status_code=202)
def start_maintenance_job(data: corpus_maintenance.BatchRequest, db: Session = Depends(get_db)):
    if not _CIRCULAR_SYNC_LOCK.acquire(blocking=False):
        raise _mirror_busy()
    job = None
    try:
        job = corpus_maintenance.create_job(db, data)
        job_id = job.job_id
        def worker():
            try:
                corpus_maintenance.run_job(job_id, SessionLocal)
            finally:
                _CIRCULAR_SYNC_LOCK.release()
        if not maintenance.start_thread(worker):
            raise ValueError("The application is in maintenance mode")
    except Exception as exc:
        db.rollback()
        if job is not None:
            job.status, job.error, job.completed_at = "failed", str(exc), mirror_now()
            db.commit()
        _CIRCULAR_SYNC_LOCK.release()
        raise HTTPException(409, str(exc)) from exc
    return {"job_id": job_id, "status": "queued"}


@app.post("/api/circulars/maintenance/jobs/{job_id}/cancel", dependencies=[Depends(require_admin)])
def cancel_maintenance_job(job_id: str, db: Session = Depends(get_db)):
    job = db.query(SyncStatus).filter_by(job_id=job_id).first()
    if job is None or json.loads(job.parameters or "{}").get("operation") != "maintenance":
        raise HTTPException(404, "Unknown maintenance job")
    if job.status in {"queued", "running"}:
        corpus_maintenance.cancel_job(job_id)
        job.progress = mirror_dumps({**json.loads(job.progress), "cancel_requested": True})
        db.commit()
    return {"job_id": job_id, "status": job.status}


@app.post("/api/circulars/mirror/gaps/{gap_id}/requeue", dependencies=[Depends(require_admin)])
def requeue_mirror_gap(gap_id: str, db: Session = Depends(get_db)):
    return _mirror_transition(db, gap_id, "requeue")


@app.get("/api/circulars/search")
def search_circulars(
    q: str = "",
    start_year: str | None = None,
    end_year: str | None = None,
    department: str | None = None,
    sort_by: str = "relevance",
    tag: str | None = None,
    source: str = "circulars",
    doc_type: str | None = None,
    page: int = 1,
    per_page: int = 20,
    db: Session = Depends(get_db)
):
    """Hybrid search. `source` is circulars (default) | laws | all.

    The default keeps this endpoint circular-only, because law results carry a different
    shape and the SPA has no way to render them yet; a caller that opts in gets mixed
    items discriminated by `result_kind`.
    """
    page = max(page, 1)
    per_page = min(max(per_page, 1), 100)
    offset = (page - 1) * per_page
    try:
        results, total = search_engine.search(
            q, db,
            offset=offset,
            limit=per_page,
            start_year=_parse_year(start_year),
            end_year=_parse_year(end_year),
            department=department,
            sort_by=sort_by,
            tag=tag,
            source=source,
            doc_type=doc_type,
        )
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    total_pages = max(1, (total + per_page - 1) // per_page)
    return {
        "items": [
            _law_summary(r["law"], r.get("snippet"))
            if r.get("result_kind") == "law"
            else _circular_summary(
                r["circular"],
                r.get("snippet"),
                r.get("match_source", "circular"),
                r.get("attachment_id"),
                r.get("attachment_filename"),
                r.get("source_ref"),
                r.get("source_page"),
            )
            for r in results
        ],
        "total": total,
        "page": page,
        "per_page": per_page,
        "total_pages": total_pages,
    }


@app.get("/api/circulars/departments")
def get_departments(db: Session = Depends(get_db)):
    from sqlalchemy import func
    results = db.query(
        Circular.department,
        func.count(Circular.id).label("count")
    ).group_by(Circular.department).order_by(Circular.department.asc()).all()
    return [{"department": r.department, "count": r.count} for r in results]


@app.get("/api/circulars/years")
def get_years(department: str, db: Session = Depends(get_db)):
    from sqlalchemy import func, extract
    results = db.query(
        extract("year", Circular.date).label("year"),
        func.count(Circular.id).label("count")
    ).filter(
        Circular.department == department
    ).group_by(
        extract("year", Circular.date)
    ).order_by(
        extract("year", Circular.date).desc()
    ).all()
    return [{"year": int(r.year), "count": r.count} for r in results]


@app.get("/api/circulars/browse")
def browse_circulars(department: str, year: int, db: Session = Depends(get_db)):
    q_obj = (
        db.query(Circular)
        .options(
            defer(Circular.content_text),
            defer(Circular.compliance_checklist),
        )
        .filter(Circular.department == department)
    )
    if 1 <= year <= 9998:
        q_obj = q_obj.filter(
            Circular.date >= datetime(year, 1, 1),
            Circular.date < datetime(year + 1, 1, 1),
        )
    else:
        q_obj = q_obj.filter(extract("year", Circular.date) == year)
    circulars = q_obj.order_by(Circular.date.desc(), Circular.id.asc()).all()
    return [_circular_summary(c) for c in circulars]


@app.get("/api/circulars/browse_recent")
def browse_recent_circulars(limit: int = 100, db: Session = Depends(get_db)):
    limit = min(max(limit, 1), 500)
    circulars = (
        db.query(Circular)
        .options(
            defer(Circular.content_text),
            defer(Circular.compliance_checklist),
        )
        .order_by(Circular.date.desc(), Circular.id.asc())
        .limit(limit)
        .all()
    )
    return [
        _circular_summary(c)
        for c in circulars
    ]


@app.get("/api/circulars/by_url")
def get_circular_by_url(url: str, db: Session = Depends(get_db)):
    c = db.query(Circular).filter(Circular.url == url).first()
    if not c:
        normalized = url.rstrip("/")
        c = db.query(Circular).filter(Circular.url == normalized).first()
    if not c:
        c = db.query(Circular).filter(func.lower(Circular.url) == url.lower()).first()
    if not c:
        return JSONResponse({"error": "Circular not found"}, status_code=404)
    return _circular_summary(c)


@app.post(
    "/api/circulars/open",
    dependencies=[Depends(admin_only(
        "Indexing a new circular from a link is limited to administrators on this "
        "deployment, because it writes to the shared corpus. Ask an admin to add it."
    ))],
)
def open_circular_by_url(
    url: str,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
):
    try:
        url = _normalize_sbp_url(url)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)

    circular = db.query(Circular).filter(func.lower(Circular.url) == url.lower()).first()
    if circular:
        return _circular_summary(circular)

    if Path(urlparse(url).path).suffix.lower() in DOCUMENT_EXTENSIONS:
        return JSONResponse({"error": "Document URLs must be opened through the document route."}, status_code=400)

    try:
        raw_html = fetch_page_cached(url)
        soup = BeautifulSoup(raw_html, "html.parser")
        content_text = extract_sbp_text(raw_html)
        if not content_text:
            raise ValueError("The SBP page did not contain readable content.")
        heading = soup.find(["h1", "h2"])
        title_tag = soup.find("title")
        title = (
            heading.get_text(" ", strip=True) if heading else ""
        ) or (
            title_tag.get_text(" ", strip=True) if title_tag else ""
        ) or Path(urlparse(url).path).name or "SBP circular"
        circular = Circular(
            id=str(uuid.uuid5(uuid.NAMESPACE_URL, url)),
            title=_re.sub(r"\s+", " ", title)[:500],
            department="Discovered from link",
            date=datetime.now(),
            indexed_at=datetime.utcnow(),
            url=url,
            content_text=content_text,
            status="active",
        )
        db.add(circular)
        db.commit()
        db.refresh(circular)
    except Exception as exc:
        db.rollback()
        return JSONResponse({"error": str(exc), "original_url": url}, status_code=502)

    background_tasks.add_task(_lazy_index_circular, circular.id)
    return _circular_summary(circular)


_SOURCE_CACHE_LOCK = threading.Lock()
_CLEANED_HTML_CACHE: OrderedDict[tuple[str, str], str] = OrderedDict()
_SOURCE_HTML_CACHE: OrderedDict[tuple[str, str], tuple[float, str]] = OrderedDict()
_SOURCE_CACHE_MAX = 512
_SOURCE_CACHE_TTL_SECONDS = 300.0


def _invalidate_circular_source_cache(circular_id: str | None = None) -> None:
    with _SOURCE_CACHE_LOCK:
        if circular_id is None:
            _SOURCE_HTML_CACHE.clear()
            return
        for key in [k for k in _SOURCE_HTML_CACHE if k[0] == circular_id]:
            _SOURCE_HTML_CACHE.pop(key, None)


def _get_cleaned_sbp_html(raw_html: bytes, base_url: str) -> tuple[str, str]:
    digest = hashlib.blake2b(raw_html, digest_size=16).hexdigest()
    key = (base_url, digest)
    with _SOURCE_CACHE_LOCK:
        cached = _CLEANED_HTML_CACHE.get(key)
        if cached is not None:
            _CLEANED_HTML_CACHE.move_to_end(key)
            return digest, cached
    cleaned = clean_sbp_html(raw_html, base_url=base_url)
    with _SOURCE_CACHE_LOCK:
        _CLEANED_HTML_CACHE[key] = cleaned
        _CLEANED_HTML_CACHE.move_to_end(key)
        while len(_CLEANED_HTML_CACHE) > _SOURCE_CACHE_MAX:
            _CLEANED_HTML_CACHE.popitem(last=False)
    return digest, cleaned


def _get_rewritten_source_html(circular: Circular, raw_html: bytes, db: Session) -> str:
    digest = hashlib.blake2b(raw_html, digest_size=16).hexdigest()
    key = (circular.id, digest)
    now = time.monotonic()
    with _SOURCE_CACHE_LOCK:
        hit = _SOURCE_HTML_CACHE.get(key)
        if hit is not None:
            expires_at, html = hit
            if now < expires_at:
                _SOURCE_HTML_CACHE.move_to_end(key)
                return html
            _SOURCE_HTML_CACHE.pop(key, None)
    _, cleaned = _get_cleaned_sbp_html(raw_html, circular.url)
    rewritten = _rewrite_document_links(cleaned, circular, db)
    with _SOURCE_CACHE_LOCK:
        _SOURCE_HTML_CACHE[key] = (now + _SOURCE_CACHE_TTL_SECONDS, rewritten)
        _SOURCE_HTML_CACHE.move_to_end(key)
        while len(_SOURCE_HTML_CACHE) > _SOURCE_CACHE_MAX:
            _SOURCE_HTML_CACHE.popitem(last=False)
    return rewritten


@app.post("/api/circulars/{circular_id}/refresh", dependencies=[Depends(require_admin)])
def refresh_circular(
    circular_id: str,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
):
    circular_id = resolve_identity_id(db, circular_id)
    circular = db.query(Circular).filter(Circular.id == circular_id).first()
    if not circular:
        return JSONResponse({"error": "Circular not found"}, status_code=404)
    try:
        raw_html = fetch_page_cached(circular.url, force=True)
        if circular.url.lower().split("?", 1)[0].endswith(".pdf"):
            if not raw_html.startswith(b"%PDF"):
                raise ValueError("The refreshed SBP source is not a PDF.")
            return _circular_summary(circular)
        soup = BeautifulSoup(raw_html, "html.parser")
        content_text = extract_sbp_text(raw_html)
        if not content_text:
            raise ValueError("The refreshed SBP page did not contain readable content.")
        if content_text != circular.content_text:
            circular.content_text = content_text
            circular.compliance_checklist = None
            circular.checklist_generated_at = None
        db.commit()
        _invalidate_circular_source_cache(circular.id)
    except Exception as exc:
        db.rollback()
        return JSONResponse(
            {"error": str(exc), "original_url": circular.url}, status_code=502
        )
    background_tasks.add_task(_lazy_index_circular, circular.id)
    return _circular_summary(circular)


@app.get("/api/circulars/{circular_id}/source")
def get_circular_source(circular_id: str, db: Session = Depends(get_db)):
    circular_id = resolve_identity_id(db, circular_id)
    c = db.query(Circular).filter(Circular.id == circular_id).first()
    if not c:
        return JSONResponse({"error": "Circular not found"}, status_code=404)
    if not _is_allowed_sbp_url(c.url):
        return JSONResponse({"error": "Only SBP (sbp.org.pk) circulars are supported."}, status_code=400)

    if c.url.lower().split("?", 1)[0].endswith(".pdf"):
        try:
            fetch_page_cached(c.url)
        except Exception as exc:
            return JSONResponse({"error": str(exc), "type": "pdf", "url": c.url}, status_code=502)
        return {
            "type": "pdf",
            "url": f"/api/circulars/{c.id}/document",
            "original_url": c.url,
            "content": None,
        }

    try:
        raw_html = fetch_page_cached(c.url)
        content = _get_rewritten_source_html(c, raw_html, db)
        return JSONResponse(
            {
                "type": "html",
                "url": c.url,
                "content": content,
            },
            headers={"Cache-Control": "private, max-age=300"},
        )
    except Exception as e:
        return JSONResponse({"error": str(e), "type": "html", "url": c.url, "content": ""}, status_code=502)


@app.get("/api/circulars/{circular_id}/document")
def circular_document(circular_id: str, db: Session = Depends(get_db)):
    circular_id = resolve_identity_id(db, circular_id)
    circular = db.query(Circular).filter(Circular.id == circular_id).first()
    if not circular or not circular.url.lower().split("?", 1)[0].endswith(".pdf"):
        return JSONResponse({"error": "Circular PDF not found."}, status_code=404)
    try:
        content = fetch_page_cached(circular.url)
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=502)
    if not content.startswith(b"%PDF"):
        return JSONResponse({"error": "The cached source is not a PDF."}, status_code=502)
    return StreamingResponse(
        iter([content]),
        media_type="application/pdf",
        headers={"Content-Disposition": 'inline; filename="circular.pdf"', "Cache-Control": "private, max-age=3600"},
    )


@app.get("/api/circulars/export_csv")
def export_search_csv(
    q: str = "",
    start_year: str | None = None,
    end_year: str | None = None,
    department: str | None = None,
    sort_by: str = "relevance",
    tag: str | None = None,
    db: Session = Depends(get_db)
):
    results, _ = search_engine.search(
        q, db, limit=500,
        start_year=_parse_year(start_year),
        end_year=_parse_year(end_year),
        department=department,
        sort_by=sort_by,
        tag=tag,
    )

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["Circular Ref", "Title", "Department", "Date", "Url"])

    for r in results:
        c = r["circular"]
        date_str = c.date.strftime('%Y-%m-%d') if c.date else 'N/A'
        writer.writerow([c.reference, c.title, c.department, date_str, c.url])

    output.seek(0)
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=sbpeye_search_results.csv"}
    )


@app.get("/api/circulars/{circular_id}")
def get_circular_detail(circular_id: str, db: Session = Depends(get_db)):
    # The `regulations` block runs each linked law through `_law_summary`, so this pays
    # the same lazy walk the laws listing does — the text of every version of every law
    # this circular cites, to render titles and version counts. Fewer documents than a
    # listing page, but the same wasted read; preloaded on the same terms.
    circular_id = resolve_identity_id(db, circular_id)
    c = (
        db.query(Circular)
        .options(
            defer(Circular.content_text),
            selectinload(Circular.entities),
            selectinload(Circular.reg_links)
            .joinedload(RegDocumentLink.document)
            .options(*law_summary_load_options()),
        )
        .filter(Circular.id == circular_id)
        .first()
    )
    if not c:
        return JSONResponse({"error": "Circular not found"}, status_code=404)

    relationships = load_circular_relationships(db, circular_id)

    # Compute `has_text` in SQL rather than hydrating extracted PDF blobs into Python.
    attachment_rows = (
        db.query(
            Attachment.id,
            Attachment.filename,
            Attachment.original_url,
            Attachment.file_type,
            Attachment.extraction_status,
            Attachment.is_vectorized,
            (func.length(func.coalesce(Attachment.content_text, "")) > 0).label("has_text"),
        )
        .filter(Attachment.circular_id == circular_id)
        .order_by(Attachment.filename.asc())
        .all()
    )

    return {
        "id": c.id,
        "title": c.title,
        "department": c.department,
        "reference": c.reference,
        "date": c.date.strftime("%Y-%m-%d") if c.date else None,
        "url": c.url,
        "new_url": c.new_url or c.url,
        "old_url": c.old_url,
        "summary": c.summary,
        "tags": _safe_json_list(c.tags),
        "compliance_checklist": _safe_json_object(c.compliance_checklist),
        "entities": [_entity_dict(e) for e in c.entities],
        "status": c.status or "active",
        "attachments": [
            {
                "id": attachment.id,
                "filename": attachment.filename,
                "original_url": attachment.original_url,
                "file_type": attachment.file_type,
                "extraction_status": attachment.extraction_status,
                "is_scanned": attachment.extraction_status == "scanned",
                "is_vectorized": bool(attachment.is_vectorized),
                "has_text": bool(attachment.has_text),
                "local_url": f"/documents/open?{urlencode({'id': attachment.id})}",
            }
            for attachment in attachment_rows
        ],
        "attachment_count": len(attachment_rows),
        "relationships": relationships,
        # The laws & regulations this circular cites. `relationships` above is
        # circular↔circular; this is the other half of the graph.
        "regulations": _circular_regulations(c),
        "generation": {
            "summary": _isoformat(c.summary_generated_at),
            "tags": _isoformat(c.tags_generated_at),
            "checklist": _isoformat(c.checklist_generated_at),
            "relationships": _isoformat(c.relationships_generated_at),
            "entities": _isoformat(c.entities_generated_at),
        },
    }


@app.get("/api/circulars/{circular_id}/checklist.xlsx")
def export_circular_checklist(circular_id: str, db: Session = Depends(get_db)):
    circular_id = resolve_identity_id(db, circular_id)
    circular = db.query(Circular).filter(Circular.id == circular_id).first()
    if not circular:
        return JSONResponse({"error": "Circular not found"}, status_code=404)

    checklist = _safe_json_object(circular.compliance_checklist)
    if not checklist:
        return JSONResponse({"error": "This circular does not have a generated checklist"}, status_code=404)

    subject = circular_subject(circular)
    return StreamingResponse(
        build_checklist_workbook(subject, checklist),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": f'attachment; filename="{subject.safe_filename()}"'
        },
    )


def _entity_dict(e: CircularEntity, *, include_circular: bool = False) -> dict:
    payload = {
        "id": e.id,
        "subject_kind": e.subject_kind or "circular",
        "circular_id": e.circular_id,
        "document_id": e.document_id,
        "entity_type": e.entity_type,
        "metric": e.metric,
        "comparator": e.comparator,
        "value_numeric": e.value_numeric,
        "value_high": e.value_high,
        "unit": e.unit,
        "value_text": e.value_text,
        "subject": e.subject,
        "effective_date": e.effective_date.strftime("%Y-%m-%d") if e.effective_date else None,
        "context_snippet": e.context_snippet,
        "page_start": e.page_start,
        "confidence": e.confidence,
    }
    if include_circular and e.circular is not None:
        c = e.circular
        payload["circular"] = {
            "id": c.id,
            "reference": c.reference,
            "title": c.title,
            "department": c.department,
            "date": c.date.strftime("%Y-%m-%d") if c.date else None,
            "status": c.status or "active",
        }
    # The law arm's equivalent. Named `document` rather than folded into `circular` so a
    # consumer cannot mistake a regulation for a circular by reading one field.
    if include_circular and e.document is not None:
        d = e.document
        payload["document"] = {
            "id": d.id,
            "title": d.title,
            "display_title": split_law_title(d.title)[0],
            "doc_type": d.doc_type,
            "part_label": d.part_label,
            "parent_title": (
                split_law_title(d.parent.title)[0] if d.parent is not None else None
            ),
            # Whether the edition this value came from is still the one in force.
            "in_force": bool(e.version is not None and e.version.is_current),
        }
    return payload


@app.get("/api/circulars/entities/query")
def query_circular_entities(
    metric: str | None = None,
    entity_type: str | None = None,
    unit: str | None = None,
    comparator: str | None = None,
    subject: str | None = None,
    department: str | None = None,
    min_value: float | None = None,
    max_value: float | None = None,
    current_only: bool = False,
    source: str = "all",
    page: int = 1,
    per_page: int = 50,
    db: Session = Depends(get_db),
):
    """Structured query over extracted regulatory values. Examples:
    ?unit=%&comparator=min&min_value=10 -> thresholds above 10%;
    ?metric=Paid-up Capital&subject=MFB&current_only=true -> the current MFB minimum capital.

    `source` selects the corpus: circulars | laws | all (default). It defaults to `all`
    because the values people look for — CAR, MCR, LTV ceilings — are stated in the
    Prudential Regulations and only moved by circulars.
    """
    # Outer joins, not inner: a law-sourced value has no circular, and the inner join this
    # replaced would have silently dropped every one of them from the browser.
    query = (
        db.query(CircularEntity)
        .outerjoin(Circular, CircularEntity.circular_id == Circular.id)
        .outerjoin(RegDocument, CircularEntity.document_id == RegDocument.id)
        .outerjoin(
            RegDocumentVersion, CircularEntity.version_id == RegDocumentVersion.id
        )
    )
    if source == "circulars":
        query = query.filter(CircularEntity.subject_kind == "circular")
    elif source == "laws":
        query = query.filter(CircularEntity.subject_kind == "law")
    if metric:
        distinct_metrics = [m[0] for m in db.query(CircularEntity.metric).distinct() if m[0]]
        matched = resolve_metric_terms(metric, distinct_metrics)
        if matched:
            query = query.filter(CircularEntity.metric.in_(matched))
        else:
            query = query.filter(CircularEntity.metric.ilike(f"%{metric}%"))
    if entity_type:
        query = query.filter(CircularEntity.entity_type == entity_type)
    if unit:
        query = query.filter(CircularEntity.unit == unit)
    if comparator:
        query = query.filter(CircularEntity.comparator == comparator)
    if subject:
        query = query.filter(CircularEntity.subject.ilike(f"%{subject}%"))
    if department:
        # A department is a circular's attribute, so this narrows to circulars by nature.
        query = query.filter(Circular.department.ilike(f"%{department}%"))
    if min_value is not None:
        query = query.filter(CircularEntity.value_numeric >= min_value)
    if max_value is not None:
        query = query.filter(CircularEntity.value_numeric <= max_value)
    if current_only:
        # "Current" means something different per corpus: a circular is superseded by
        # another circular, while a law's value ages out when SBP replaces the edition
        # that stated it. Both arms have to be expressed or one corpus filters to nothing.
        query = query.filter(
            or_(
                and_(
                    CircularEntity.subject_kind == "circular",
                    ~Circular.status.in_(("superseded", "cancelled")),
                ),
                and_(
                    CircularEntity.subject_kind == "law",
                    RegDocumentVersion.is_current == 1,
                ),
            )
        )

    # Most recent first, by the value's effective date, then by the date of whatever
    # stated it — a circular's publication date, or when we first captured the edition.
    rows = query.order_by(
        CircularEntity.effective_date.desc().nullslast(),
        func.coalesce(Circular.date, RegDocumentVersion.first_seen_at).desc().nullslast(),
    ).all()

    if current_only:
        # Keep only the latest value per (metric, subject) group.
        seen: set[tuple] = set()
        deduped = []
        for entity in rows:
            key = ((entity.metric or "").lower(), (entity.subject or "").lower())
            if key in seen:
                continue
            seen.add(key)
            deduped.append(entity)
        rows = deduped

    total = len(rows)
    per_page = max(1, min(per_page, 200))
    page = max(1, page)
    start = (page - 1) * per_page
    window = rows[start:start + per_page]
    return {
        "total": total,
        "page": page,
        "per_page": per_page,
        "results": [_entity_dict(e, include_circular=True) for e in window],
    }


@app.post("/api/circulars/{circular_id}/generate", dependencies=[Depends(require_admin)])
async def generate_circular_intelligence(
    circular_id: str,
    request: Request,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
):
    if _CIRCULAR_SYNC_LOCK.locked():
        return JSONResponse({"error": "A corpus operation is running. Start analysis after it finishes."}, status_code=409)
    circular_id = resolve_identity_id(db, circular_id)
    try:
        data = await request.json()
    except Exception:
        return JSONResponse({"error": "A JSON request body is required."}, status_code=400)
    if not isinstance(data, dict):
        return JSONResponse({"error": "The request body must be a JSON object."}, status_code=400)

    feature = str(data.get("feature", "")).lower().strip()
    if feature not in GENERATION_ACTIONS:
        return JSONResponse(
            {"error": f"Feature must be one of: {', '.join(GENERATION_ACTIONS)}."},
            status_code=400,
        )

    circular = db.query(Circular).filter(Circular.id == circular_id).first()
    if not circular:
        return JSONResponse({"error": "Circular not found"}, status_code=404)
    has_pdf_text = any(
        (attachment.file_type or "").lower() == "pdf"
        and attachment.extraction_status == "extracted"
        and bool(attachment.content_text)
        for attachment in circular.attachments
    )
    if not circular.content_text and not has_pdf_text:
        return JSONResponse(
            {"error": "This circular has no extracted content to analyze."},
            status_code=422,
        )

    active_job = db.query(AIGenerationJob).filter(
        AIGenerationJob.circular_id == circular_id,
        AIGenerationJob.status.in_(("queued", "running")),
    ).order_by(AIGenerationJob.created_at.desc()).first()
    if active_job:
        return JSONResponse(
            {"error": "Generation is already in progress for this circular.", "job": generation_job_payload(active_job)},
            status_code=409,
        )

    job = AIGenerationJob(
        id=str(uuid.uuid4()),
        target_kind="circular",
        circular_id=circular_id,
        feature=feature,
        status="queued",
    )
    db.add(job)
    db.commit()
    db.refresh(job)
    background_tasks.add_task(run_generation_job, job.id)
    return JSONResponse(generation_job_payload(job), status_code=202)


@app.get("/api/ai/jobs/{job_id}")
def get_ai_generation_job(job_id: str, db: Session = Depends(get_db)):
    job = db.query(AIGenerationJob).filter(AIGenerationJob.id == job_id).first()
    if not job:
        return JSONResponse({"error": "Generation job not found"}, status_code=404)
    return generation_job_payload(job)


@app.get("/api/circulars/{circular_id}/relationships")
def get_circular_relationships(circular_id: str, db: Session = Depends(get_db)):
    circular_id = resolve_identity_id(db, circular_id)
    return load_circular_relationships(db, circular_id)


@app.get("/api/circulars/{circular_id}/consolidation")
def get_circular_consolidation(circular_id: str, db: Session = Depends(get_db)):
    """The consolidated requirement view of the circular's amendment chain.

    Shared by every chain member: any circular connected through resolved
    `amends` relationships returns the same chain and stored consolidation."""
    circular_id = resolve_identity_id(db, circular_id)
    from .consolidation import consolidation_payload

    circular = db.query(Circular).filter(Circular.id == circular_id).first()
    if not circular:
        return JSONResponse({"error": "Circular not found"}, status_code=404)
    return consolidation_payload(db, circular)


@app.get("/api/sbp_news")
def get_sbp_news(db: Session = Depends(get_db)):
    try:
        return scrape_sbp_news(db)
    except Exception as e:
        return {"press_releases": [], "whats_new": [], "error": str(e)}


@app.post("/api/documents/resolve")
def resolve_document(
    id: str | None = None,
    url: str | None = None,
    circular_id: str | None = None,
    refresh: bool = False,
    request: Request = None,
    db: Session = Depends(get_db),
):
    # Reading a document is open to everyone; re-ingesting one is not. `refresh=True`
    # runs the full pipeline, rewriting `content_text` and resetting `is_vectorized`
    # (3.5.2), which is a corpus write and so belongs to the admin under 1.3.
    circular_id = resolve_identity_id(db, circular_id)
    id = resolve_identity_id(db, id, "attachment")
    if refresh:
        actor = getattr(getattr(request, "state", None), "user", None)
        if actor is None or not actor.is_admin:
            return JSONResponse(
                {"error": "Re-fetching a document rewrites the shared corpus and is "
                          "limited to administrators on this deployment."},
                status_code=403,
            )

    attachment = db.query(Attachment).filter(Attachment.id == id).first() if id else None
    standalone = db.query(CachedDocument).filter(CachedDocument.id == id).first() if id and not attachment else None
    if standalone:
        standalone, _ = _ensure_document_cached(db, standalone, refresh=refresh)
        payload = _document_payload(standalone)
        if not payload["cached"]:
            return JSONResponse(payload, status_code=502)
        return payload

    normalized_url = None
    if not attachment and url:
        try:
            normalized_url = _normalize_sbp_url(url)
            info = _attachment_info(normalized_url)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        query = db.query(Attachment).filter(func.lower(Attachment.original_url) == normalized_url.lower())
        if circular_id:
            query = query.filter(Attachment.circular_id == circular_id)
        attachment = query.first()
    else:
        info = None

    if attachment:
        circular = attachment.circular
        info = {
            "url": attachment.original_url,
            "filename": attachment.filename,
            "file_type": attachment.file_type,
        }
    else:
        circular = db.query(Circular).filter(Circular.id == circular_id).first() if circular_id else None

    if not attachment and not circular:
        cached_document = db.query(CachedDocument).filter(
            func.lower(CachedDocument.original_url) == normalized_url.lower()
        ).first()
        if not cached_document:
            cached_document = CachedDocument(
                id=attachment_id("standalone", normalized_url),
                filename=info["filename"],
                original_url=normalized_url,
                file_type=info["file_type"],
            )
            db.add(cached_document)
            db.commit()
        cached_document, _ = _ensure_document_cached(db, cached_document, refresh=refresh)
        payload = _document_payload(cached_document)
        if not payload["cached"]:
            return JSONResponse(payload, status_code=502)
        return payload

    if not attachment:
        attachment = process_attachment(db, circular, info, force_download=refresh)
    else:
        attachment, _ = _ensure_document_cached(db, attachment, refresh=refresh)

    payload = _document_payload(attachment)
    if not payload["cached"]:
        return JSONResponse(payload, status_code=502)
    return payload


@app.get("/api/documents/{attachment_id}/content")
def document_content(attachment_id: str, db: Session = Depends(get_db)):
    attachment_id = resolve_identity_id(db, attachment_id, "attachment")
    attachment = db.query(Attachment).filter(Attachment.id == attachment_id).first()
    if not attachment:
        attachment = db.query(CachedDocument).filter(CachedDocument.id == attachment_id).first()
    if not attachment:
        return JSONResponse({"error": "Cached document not found."}, status_code=404)
    attachment, path = _ensure_document_cached(db, attachment)
    if path is None:
        error = (
            getattr(attachment, "extraction_error", None)
            or getattr(attachment, "error", None)
            or "Cached document not found."
        )
        return JSONResponse({"error": error}, status_code=502)
    file_type = (attachment.file_type or "").lower()
    disposition = "inline" if file_type == "pdf" else "attachment"
    media_type = "application/pdf" if file_type == "pdf" else "application/octet-stream"
    return FileResponse(
        path,
        media_type=media_type,
        filename=Path(attachment.filename).name,
        content_disposition_type=disposition,
        headers={"Cache-Control": "private, max-age=3600"},
    )


@app.get("/api/laws")
def list_laws(
    q: str = "",
    doc_type: str | None = None,
    parent_id: str | None = None,
    top_level: bool = False,
    include_delisted: bool = False,
    sort_by: str = "title",
    page: int = 1,
    per_page: int = 20,
    db: Session = Depends(get_db),
):
    """List laws & regulations, or search them.

    With `q` this runs the hybrid engine against the law corpus, ordered by relevance;
    `sort_by` applies to the plain listing only. `top_level` hides the parts of container
    documents (FE Manual chapters and the like), which are documents in their own right
    but noise in a flat list.

    `sort_by=captured` orders by when we first saw the edition now in force, newest first
    — the "what moved recently" view, and the one thing SBP's own site cannot answer,
    since it replaces files in place and keeps no history.
    """
    page = max(page, 1)
    per_page = min(max(per_page, 1), 100)
    offset = (page - 1) * per_page

    if q.strip():
        results, total = search_engine.search(
            q, db, offset=offset, limit=per_page, source="laws", doc_type=doc_type,
        )
        items = [_law_summary(item["law"], item.get("snippet")) for item in results]
        return {"items": items, "total": total, "page": page, "per_page": per_page}

    query = db.query(RegDocument)
    if doc_type and doc_type.strip():
        query = query.filter(RegDocument.doc_type == doc_type.strip())
    if parent_id:
        query = query.filter(RegDocument.parent_id == parent_id)
    elif top_level:
        query = query.filter(RegDocument.parent_id.is_(None))
    if not include_delisted:
        query = query.filter(RegDocument.delisted_at.is_(None))

    total = query.count()

    if sort_by == "captured":
        # Outer join, not inner: the 21 documents with no version at all (stubs, external
        # laws, dead links) must still appear, and they sort to the end. `is_current` is
        # unique per document, so this cannot multiply rows.
        current = aliased(RegDocumentVersion)
        query = query.outerjoin(
            current,
            and_(
                current.document_id == RegDocument.id,
                current.is_current == 1,
            ),
        ).order_by(
            # Explicit nulls-last, rather than NULLS LAST, so the ordering does not
            # depend on the SQLite version underneath.
            current.first_seen_at.is_(None),
            current.first_seen_at.desc(),
            RegDocument.title,
        )
    else:
        query = query.order_by(RegDocument.doc_type, RegDocument.title)

    # Preloaded rather than lazily walked: `_law_summary` touches versions, children and
    # the current version per document, and the versions carry the full extracted text of
    # each PDF. Left to lazy loading, a 100-document page read 3.54 MB of law text off
    # disk to build a payload that contains none of it.
    documents = (
        query.options(*law_summary_load_options())
        .offset(offset).limit(per_page).all()
    )
    return {
        "items": [_law_summary(document) for document in documents],
        "total": total,
        "page": page,
        "per_page": per_page,
    }


@app.get("/api/laws/types")
def list_law_types(db: Session = Depends(get_db)):
    """Document-type facets with counts, for filter UI."""
    rows = (
        db.query(RegDocument.doc_type, func.count(RegDocument.id))
        .filter(RegDocument.delisted_at.is_(None))
        .group_by(RegDocument.doc_type)
        .all()
    )
    return [
        {"doc_type": doc_type, "count": count}
        for doc_type, count in sorted(rows, key=lambda row: -row[1])
        if doc_type
    ]


@app.get("/api/laws/most_cited")
def most_cited_laws(limit: int = 12, db: Session = Depends(get_db)):
    """The documents circulars cite most, for the laws landing page.

    Counted in distinct circulars, with a part's citations rolled up to its container: a
    circular revising four FE Manual chapters cites the Manual once, and the Manual is
    the thing a newcomer should be pointed at. The hierarchy is one level deep, so
    `coalesce(parent_id, id)` is the container.

    A circular-backed row's link to its own circular is not a citation — it is SBP listing
    the circular as the document (`link_type="listing"`), or the name pass finding the
    document's title inside itself — so those edges are left out.

    Most of these edges are name matches (`detected_via="name_match"`), which is why the
    count is of circulars that *cite* a document, never of ones that amend it.
    """
    limit = min(max(limit, 1), 24)
    part = aliased(RegDocument)
    container_id = func.coalesce(part.parent_id, part.id).label("container_id")
    circular_count = func.count(func.distinct(RegDocumentLink.circular_id))
    rows = (
        db.query(container_id, circular_count, func.max(Circular.date))
        .select_from(RegDocumentLink)
        .join(part, part.id == RegDocumentLink.document_id)
        .join(Circular, Circular.id == RegDocumentLink.circular_id)
        .filter(or_(part.circular_id.is_(None), part.circular_id != RegDocumentLink.circular_id))
        .group_by(container_id)
        .order_by(circular_count.desc(), func.max(Circular.date).desc())
        .all()
    )
    ids = [row[0] for row in rows]
    documents = {
        document.id: document
        for document in db.query(RegDocument)
        .options(*law_summary_load_options())
        .filter(RegDocument.id.in_(ids), RegDocument.delisted_at.is_(None))
        .all()
    }
    items = []
    for document_id, count, latest in rows:
        document = documents.get(document_id)
        if document is None:
            continue
        items.append({
            "document": _law_summary(document),
            "circular_count": count,
            "latest_cited_at": _isoformat(latest),
            "part_count": len(document.children),
        })
        if len(items) == limit:
            break
    return {"items": items}


# --------------------------------------------------------------- law uploads
#
# docs/LAWS_UPLOADS_PLAN.md phase 3. These live here rather than in `api/admin.py`
# because that router stays read-only by contract: `/index/audit` advertises
# `write=False` and has to be believed (see AdminSyncTab.vue's header).
#
# Declared *above* `GET /api/laws/{document_id}` on purpose — FastAPI matches routes in
# declaration order, so `/api/laws/uploads` after it would be swallowed as a document id.


def _laws_upload_max_bytes() -> int:
    """The upload size cap, enforced while streaming so an oversized file never lands
    in memory. Configurable because 50 MB is a guess about SBP-sized statutes, not a
    property of the system."""
    raw = os.getenv("LAWS_UPLOAD_MAX_BYTES")
    if raw is None or not raw.strip():
        return LAWS_UPLOAD_MAX_BYTES_DEFAULT
    try:
        return max(1, int(raw))
    except ValueError:
        logging.warning(
            "LAWS_UPLOAD_MAX_BYTES=%r is not a number; using the %d-byte default.",
            raw, LAWS_UPLOAD_MAX_BYTES_DEFAULT,
        )
        return LAWS_UPLOAD_MAX_BYTES_DEFAULT


def _upload_target_payload(target) -> dict:
    return {
        "document_id": target.document_id,
        "title": target.title,
        "exists": target.exists,
        "summary": target.summary,
        "doc_type": target.doc_type,
        "origin": target.origin,
        "is_external": target.is_external,
        "is_delisted": target.is_delisted,
        "held_versions": target.held_versions,
        "holds_text": target.holds_text,
        "is_circular_backed": target.is_circular_backed,
    }


@app.post("/api/laws/upload/resolve", dependencies=[Depends(require_admin)])
async def resolve_law_upload(request: Request, db: Session = Depends(get_db)):
    """What a title would attach to, so the form can preview it before committing.

    An admin should choose to attach an Act's text to SBP's existing listing row, not
    discover after the fact that it happened.
    """
    try:
        data = await request.json()
    except Exception:
        return JSONResponse({"error": "A JSON request body is required."}, status_code=400)
    if not isinstance(data, dict):
        return JSONResponse({"error": "The request body must be a JSON object."}, status_code=400)
    try:
        target = laws_upload.resolve_upload_target(
            db, str(data.get("title") or ""), data.get("document_id") or None
        )
    except laws_upload.UploadRejected as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    return _upload_target_payload(target)


@app.post("/api/laws/upload", status_code=202)
def upload_law(
    file: UploadFile = File(...),
    title: str = Form(...),
    doc_type: str = Form("law"),
    document_id: str | None = Form(None),
    source_url: str | None = Form(None),
    source_note: str | None = Form(None),
    version_label: str | None = Form(None),
    effective_from: str | None = Form(None),
    pin: bool = Form(False),
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """Put an uploaded document into the laws corpus.

    Declared synchronous (`def`) so file I/O, PDF extraction, and ORM persistence run
    in FastAPI's worker threadpool rather than blocking the event loop. Indexing and
    the backlink scan run asynchronously in a background thread under a `SyncStatus` row.
    """
    effective = None
    if effective_from and effective_from.strip():
        try:
            effective = datetime.fromisoformat(effective_from.strip())
        except ValueError:
            return JSONResponse(
                {"error": f"{effective_from!r} is not an ISO date (expected e.g. 2026-01-01)."},
                status_code=400,
            )

    # Streamed to a temp file rather than read whole. `file.file.read()` with no argument
    # would put an oversized upload in memory before anything could refuse it; this way the
    # cap is enforced on the way past, and the cap is then what bounds how much
    # `store_upload` loads to hash it.
    limit = _laws_upload_max_bytes()
    temp = tempfile.NamedTemporaryFile(suffix=Path(file.filename or "").suffix, delete=False)
    total = 0
    try:
        while True:
            chunk = file.file.read(1024 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > limit:
                temp.close()
                Path(temp.name).unlink(missing_ok=True)
                # Stated in whichever unit does not round to zero — a cap configured
                # small for a test should not be reported as "the 0 MB limit".
                readable = (
                    f"{limit // (1024 * 1024)} MB"
                    if limit >= 1024 * 1024
                    else f"{limit} bytes"
                )
                return JSONResponse(
                    {"error": f"The file is larger than the {readable} limit."},
                    status_code=413,
                )
            temp.write(chunk)
        temp.close()

        try:
            result = laws_upload.store_upload(
                db,
                path_or_bytes=Path(temp.name),
                filename=file.filename or "document",
                title=title,
                doc_type=doc_type,
                source_url=source_url or None,
                source_note=source_note or None,
                version_label=version_label or None,
                effective_from=effective,
                uploaded_by=admin.id,
                document_id=document_id or None,
                pin=bool(pin),
            )
        except laws_upload.UploadRejected as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
    finally:
        # Closed as well as removed: a read that raises mid-stream would otherwise leak
        # the descriptor until the object was collected.
        if not temp.closed:
            temp.close()
        Path(temp.name).unlink(missing_ok=True)

    payload = {
        "document": _law_summary(result.document),
        "version": _law_version_payload(result.version),
        "created_document": result.created_document,
        "created_version": result.created_version,
        "extraction_status": result.extraction_status,
        "will_be_searchable": result.will_be_searchable,
        "is_current": result.is_current,
        "duplicate": result.duplicate_of is not None,
        "indexing": "skipped" if result.duplicate_of is not None else "queued",
    }
    if result.duplicate_of is not None:
        # The same bytes are the same edition, so there is nothing new to index.
        return JSONResponse(payload, status_code=200)

    # Not reusing `document_id`: that is the caller's *request*, which may have been empty,
    # while this is the row the upload actually landed on.
    target_id = result.document.id
    job = SyncStatus(
        job_id=str(uuid.uuid4()),
        kind="laws_upload",
        status="queued",
        started_at=datetime.utcnow(),
        parameters=json.dumps({
            "kind": "laws_upload",
            "document_id": target_id,
            "title": result.document.title,
            "filename": result.version.original_filename,
        }),
    )
    db.add(job)
    db.commit()
    payload["job_id"] = job.job_id
    threading.Thread(
        target=_finish_law_upload, args=(job.job_id, target_id), daemon=True
    ).start()
    return JSONResponse(payload, status_code=202)


def _finish_law_upload(job_id: str, document_id: str) -> None:
    """Index the document and scan the circulars that name it, off the request thread."""
    with SessionLocal() as session:
        job = session.query(SyncStatus).filter_by(job_id=job_id).first()
        if job is not None:
            job.status = "running"
            session.commit()
        try:
            counts = laws_upload.finish_upload(session, document_id)
        except Exception as exc:
            logging.exception("Finishing law upload %s failed", document_id)
            if job is not None:
                job.status, job.error = "failed", str(exc)
                job.error_count, job.completed_at = 1, datetime.utcnow()
                session.commit()
            return
        if job is not None:
            job.status = "success"
            job.completed_at = datetime.utcnow()
            job.last_sync_date = job.completed_at
            job.processed_count = counts["indexed"]
            session.commit()


@app.get("/api/laws/uploads", dependencies=[Depends(require_admin)])
def list_law_uploads(db: Session = Depends(get_db)):
    """Uploaded documents, plus the external rows worth uploading text for.

    The second group is the reason the Library tab exists, so it comes back in the same
    list rather than having to be hunted for among 135 documents.
    """
    documents = laws_upload.upload_targets(db)
    return [
        {
            **_law_summary(document),
            "versions": [
                _law_version_payload(version)
                for version in sorted(
                    document.versions,
                    key=lambda v: v.first_seen_at or datetime.min,
                    reverse=True,
                )
            ],
        }
        for document in documents
    ]


def _upload_state_change(db: Session, action, *args):
    """Run one of the service's state changes and answer with the document."""
    try:
        subject = action(db, *args)
    except laws_upload.UploadRejected as exc:
        return JSONResponse({"error": str(exc)}, status_code=404)
    document = subject if isinstance(subject, RegDocument) else subject.document
    return _law_detail(document)


@app.post("/api/laws/{document_id}/withdraw", dependencies=[Depends(require_admin)])
def withdraw_law(document_id: str, db: Session = Depends(get_db)):
    """Take a document out of the corpus. Reversible, and deletes nothing."""
    return _upload_state_change(db, laws_upload.withdraw, document_id)


@app.post("/api/laws/{document_id}/restore", dependencies=[Depends(require_admin)])
def restore_law(document_id: str, db: Session = Depends(get_db)):
    return _upload_state_change(db, laws_upload.restore, document_id)


@app.post(
    "/api/laws/{document_id}/versions/{version_id}/pin",
    dependencies=[Depends(require_admin)],
)
def pin_law_version(document_id: str, version_id: str, db: Session = Depends(get_db)):
    """Make this edition the one in force, over SBP's own copy."""
    return _upload_state_change(db, laws_upload.pin_version, version_id, document_id)


@app.post(
    "/api/laws/{document_id}/versions/{version_id}/unpin",
    dependencies=[Depends(require_admin)],
)
def unpin_law_version(document_id: str, version_id: str, db: Session = Depends(get_db)):
    return _upload_state_change(db, laws_upload.unpin_version, version_id, document_id)


@app.get("/api/laws/{document_id}")
def get_law(document_id: str, db: Session = Depends(get_db)):
    """One document: what is in force, its version timeline, parts, linked circulars."""
    document = (
        db.query(RegDocument)
        .options(*law_detail_load_options())
        .filter(RegDocument.id == document_id)
        .first()
    )
    if document is None:
        return JSONResponse({"error": "Document not found"}, status_code=404)
    return _law_detail(document)


@app.post("/api/laws/{document_id}/generate", dependencies=[Depends(require_admin)])
async def generate_law_intelligence(
    document_id: str,
    request: Request,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
):
    """Queue AI analysis for one law/regulation. Mirrors the circular endpoint."""
    try:
        data = await request.json()
    except Exception:
        return JSONResponse({"error": "A JSON request body is required."}, status_code=400)
    if not isinstance(data, dict):
        return JSONResponse({"error": "The request body must be a JSON object."}, status_code=400)

    feature = str(data.get("feature", "")).lower().strip()
    if feature not in LAW_GENERATION_ACTIONS:
        return JSONResponse(
            {"error": f"Feature must be one of: {', '.join(LAW_GENERATION_ACTIONS)}."},
            status_code=400,
        )

    document = db.query(RegDocument).filter(RegDocument.id == document_id).first()
    if not document:
        return JSONResponse({"error": "Document not found"}, status_code=404)

    # A container holds no wording, but it is not un-analysable: its summary is a rollup
    # over its parts. Only the features that can be built that way are offered.
    if is_container(document):
        if feature != "all" and feature not in CONTAINER_FEATURES:
            return JSONResponse(
                {
                    "error": (
                        f"This is a collection with no text of its own, so it cannot "
                        f"produce a {feature}. Analyse its parts individually."
                    ),
                    "reason": GAP_MANIFEST,
                    "structural": True,
                },
                status_code=422,
            )
        if feature in ("summary", "all") and not rollup_sources(document):
            return JSONResponse(
                {
                    "error": (
                        "None of this collection's parts have been summarised yet. "
                        "Analyse the parts first, then roll them up."
                    ),
                    "reason": GAP_MANIFEST,
                    # Recoverable: summarise the parts and this becomes possible.
                    "structural": False,
                },
                status_code=422,
            )
    else:
        # 33 of the 133 documents in the corpus have nothing analysable, for six different
        # reasons. `law_corpus` knows which, and `gap_message` turns that into a sentence —
        # "this is a collection, analyse its parts" is actionable where "no content" is not.
        documents, gaps = law_corpus(document)
        if not documents:
            return JSONResponse(
                {
                    "error": gap_message(gaps),
                    "reason": gaps[0]["reason"] if gaps else None,
                    "structural": bool(gaps and gaps[0]["reason"] in STRUCTURAL_GAPS),
                },
                status_code=422,
            )

    active_job = db.query(AIGenerationJob).filter(
        AIGenerationJob.document_id == document_id,
        AIGenerationJob.status.in_(("queued", "running")),
    ).order_by(AIGenerationJob.created_at.desc()).first()
    if active_job:
        return JSONResponse(
            {
                "error": "Generation is already in progress for this document.",
                "job": generation_job_payload(active_job),
            },
            status_code=409,
        )

    job = AIGenerationJob(
        id=str(uuid.uuid4()),
        target_kind="law",
        document_id=document_id,
        feature=feature,
        status="queued",
    )
    db.add(job)
    db.commit()
    db.refresh(job)
    background_tasks.add_task(run_law_generation_job, job.id)
    return JSONResponse(generation_job_payload(job), status_code=202)


@app.get("/api/laws/{document_id}/versions/{version_id}")
def get_law_version(document_id: str, version_id: str, db: Session = Depends(get_db)):
    """One captured version, including its extracted text and archived-file reference.

    The archive copy is exposed as a `/api/documents/open`-style local path rather than
    the SBP URL: the point of the archive is that SBP's copy may already be gone.
    """
    version = (
        db.query(RegDocumentVersion)
        .filter(
            RegDocumentVersion.id == version_id,
            RegDocumentVersion.document_id == document_id,
        )
        .first()
    )
    if version is None:
        return JSONResponse({"error": "Version not found"}, status_code=404)

    payload = _law_version_payload(version, include_text=True)
    payload["document"] = {
        "id": version.document.id,
        "title": version.document.title,
        "doc_type": version.document.doc_type,
        "part_label": version.document.part_label,
    }
    # A pure read: reports what is on disk and never fetches. Downloading belongs to
    # `/file`, where the caller has actually asked for the bytes.
    payload["archive_path"] = None
    candidate = _law_archive_path(version)
    if candidate is not None:
        payload["archive_path"] = version.local_path
        payload["archive_size"] = candidate.stat().st_size
    return payload


@app.get("/api/laws/{document_id}/checklist.xlsx")
def export_law_checklist(document_id: str, db: Session = Depends(get_db)):
    """The obligations checklist for a regulation, as a workbook.

    Exports the edition in force. A checklist stored against a superseded edition is
    still on disk but is not what this document requires today, so it is never served —
    the same rule the detail payload follows.
    """
    document = db.query(RegDocument).filter(RegDocument.id == document_id).first()
    if document is None:
        return JSONResponse({"error": "Document not found"}, status_code=404)

    version = document.current_version
    checklist = _safe_json_object(version.compliance_checklist) if version else None
    if not checklist:
        return JSONResponse(
            {"error": "This document does not have a generated checklist"},
            status_code=404,
        )

    subject = law_subject(document, version)
    return StreamingResponse(
        build_checklist_workbook(subject, checklist),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": f'attachment; filename="{subject.safe_filename()}"'
        },
    )


@app.get("/api/laws/{document_id}/file")
def get_law_file(document_id: str, version_id: str | None = None, db: Session = Depends(get_db)):
    """Serve a version's archived file from disk (defaults to the version in force)."""
    query = db.query(RegDocumentVersion).filter(
        RegDocumentVersion.document_id == document_id
    )
    if version_id:
        version = query.filter(RegDocumentVersion.id == version_id).first()
    else:
        version = query.filter(RegDocumentVersion.is_current == 1).first()
    if version is None:
        return JSONResponse({"error": "No archived file for this version"}, status_code=404)

    candidate, cache_error = _ensure_law_version_cached(db, version)
    if candidate is None:
        return JSONResponse(
            {"error": cache_error or "Archived file is missing"}, status_code=404
        )
    # `inline`, not the default `attachment`: the reader renders this in an iframe, and an
    # attachment disposition makes the browser download it instead of showing it. The
    # filename is kept so saving it from the viewer still gets a meaningful name.
    return FileResponse(
        candidate, filename=candidate.name, content_disposition_type="inline"
    )


@app.get("/api/pdf_preview")
def pdf_preview(url: str):
    import io
    import base64
    import pdfplumber

    if not _is_allowed_sbp_url(url):
        return {"error": "Only SBP PDFs are supported."}

    try:
        resp = requests.get(url, headers=HEADERS, timeout=20)
        resp.raise_for_status()

        pdf = pdfplumber.open(io.BytesIO(resp.content))
        page_count = len(pdf.pages)

        if page_count == 1:
            text = pdf.pages[0].extract_text() or ""
            pdf.close()
            return {"type": "text", "content": text.strip(), "pages": page_count}

        img = pdf.pages[0].to_image(resolution=150)
        pil_img = img.original
        buf = io.BytesIO()
        pil_img.save(buf, format="PNG")
        b64 = base64.b64encode(buf.getvalue()).decode()
        pdf.close()
        return {"type": "image", "content": b64, "pages": page_count}

    except Exception as e:
        return {"error": str(e)}


@app.get("/api/pdf_proxy")
def pdf_proxy(url: str):
    if not _is_allowed_sbp_url(url):
        return JSONResponse({"error": "Only SBP PDFs are supported."}, status_code=400)

    if not urlparse(url).path.lower().endswith(".pdf"):
        return JSONResponse({"error": "Only PDF files are supported."}, status_code=400)

    try:
        resp = requests.get(url, headers=HEADERS, timeout=30)
        resp.raise_for_status()
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=502)

    content_type = resp.headers.get("content-type", "")
    if "pdf" not in content_type.lower() and not resp.content.startswith(b"%PDF"):
        return JSONResponse({"error": "The source did not return a PDF document."}, status_code=502)

    return StreamingResponse(
        iter([resp.content]),
        media_type="application/pdf",
        headers={
            "Content-Disposition": 'inline; filename="sbp-document.pdf"',
            "Cache-Control": "private, max-age=300",
        },
    )




import csv
import io
import zipfile
import time

# --- Settings Page ---

@app.get("/settings")
async def settings_page():
    return spa_index_response()


# Served to any signed-in user, unlike `/debug`, which is gated at the page. The console
# itself renders an explanation for a non-admin and every API it calls is admin-gated, so
# the worst a tester who types the URL sees is that explanation — which beats a raw 403
# body from a page they navigated to.
@app.get("/admin")
async def admin_page():
    return spa_index_response()


# The console's tabs are child routes (`/admin/corpus`, `/admin/index`, …), so they have
# to survive a reload and a pasted link, not only in-app navigation. Registered after the
# literal `/admin` above, and it cannot shadow the admin API: that lives under
# `/api/admin/…`, a different prefix entirely.
@app.get("/admin/{path:path}")
async def admin_spa_fallback(path: str):
    return spa_index_response()


@app.get("/debug", dependencies=[Depends(require_admin)])
async def debug_page():
    return spa_index_response()


@app.get("/api/settings", dependencies=[Depends(require_admin)])
def get_settings(db: Session = Depends(get_app_db)):
    config = AIConfig.from_db(db) or AIConfig.from_env()
    embedding = EmbeddingConfig.from_db(db)
    return _settings_payload(config, embedding, db)


@app.post("/api/settings/adopt-my-provider", dependencies=[Depends(require_admin)])
def adopt_my_provider(request: Request, db: Session = Depends(get_app_db)):
    """Copy the calling admin's own provider settings into the deployment configuration.

    An admin otherwise types the same credentials twice: once under Settings for their
    chat, once here for corpus generation. The two genuinely are separate — generation
    runs in background threads with no user attached, and tying it to one account would
    break the moment that account was deleted — but "separate" should not mean "entered
    twice".

    Copied server-side rather than in the browser because the personal key is write-only
    through the API: `GET /api/settings/ai` reports whether one is stored, never its
    value. A client-side copy would have to send the key back out to do it.

    It is a copy, not a link. Changing your personal key afterwards leaves the deployment
    on the old one, which is the safe direction: corpus generation keeps working when an
    admin rotates their own credentials or leaves.
    """
    from .auth import decrypt_secret

    user = request.state.user
    chosen = (getattr(user, "ai_provider", "") or "").strip()
    if not chosen:
        return JSONResponse(
            {"error": "Set your own AI provider under Settings first, then copy it here."},
            status_code=400,
        )

    provider = normalize_provider(chosen)
    definition = get_provider_definition(provider)
    api_key = decrypt_secret(getattr(user, "ai_api_key_encrypted", None))
    if not api_key and not definition.default_api_key:
        return JSONResponse(
            {"error": "Your provider settings have no API key stored to copy."},
            status_code=400,
        )

    _save_ai_secret(provider=provider, api_key=api_key or None, clear_secret=False)

    existing = AIConfig.from_db(db)
    config = AIConfig(
        provider=provider,
        base_url=(user.ai_base_url or definition.default_base_url),
        api_key="",
        model=(user.ai_model or definition.default_model),
        chat_model=(user.ai_chat_model or ""),
        # Carried over rather than re-detected: detection calls the provider, and this
        # route should not fail because the vendor is briefly unreachable.
        max_context_tokens=(existing.max_context_tokens if existing else 4000),
    )
    config.api_key, _ = get_provider_api_key(provider)
    config.save_to_db(db)
    logging.warning("%s copied their provider settings to the deployment", user.email)
    return {"ok": True, "provider": provider}


@app.post("/api/settings", dependencies=[Depends(require_admin)])
def save_settings(data: dict = Body(...), db: Session = Depends(get_app_db)):
    provider = normalize_provider(data.get("provider", data.get("ai_provider", "lmstudio")))
    provider_definition = get_provider_definition(provider)
    config = AIConfig(
        provider=provider,
        base_url=(
            data.get("base_url")
            or data.get("ai_base_url")
            or provider_definition.default_base_url
        ),
        api_key="",
        model=data.get("model", data.get("ai_model", provider_definition.default_model)),
        chat_model=data.get("chat_model", data.get("ai_chat_model", "")),
        max_context_tokens=int(data.get("max_context_tokens", data.get("ai_max_context_tokens", 4000))),
    )
    _save_ai_secret(
        provider=provider,
        api_key=data.get("api_key", data.get("ai_api_key")),
        clear_secret=bool(data.get("clear_api_key")),
    )
    config.api_key, _ = get_provider_api_key(provider)
    detected_context_window = AIClient(config).detect_context_window()
    if detected_context_window is not None:
        config.max_context_tokens = detected_context_window
    config.save_to_db(db)
    embedding = EmbeddingConfig(
        provider=data.get("embedding_provider", "fastembed"),
        model=data.get("embedding_model", "BAAI/bge-base-en-v1.5"),
        base_url=data.get("embedding_base_url", "http://localhost:1234/v1"),
        api_key="",
    )
    embedding.save_to_db(db)
    if "llm_debug_enabled" in data:
        upsert_settings(db, {
            "llm_debug_enabled": (
                "true" if bool(data.get("llm_debug_enabled")) else "false"
            )
        })
    _save_embedding_secret(
        api_key=data.get("embedding_api_key"),
        clear_secret=bool(data.get("clear_embedding_api_key")),
    )
    config = AIConfig.from_db(db) or AIConfig.from_env()
    embedding = EmbeddingConfig.from_db(db)
    context_message = (
        f" Provider context window detected: {detected_context_window:,} tokens."
        if detected_context_window is not None
        else " Provider context metadata was unavailable; the configured token limit was retained."
    )
    return {
        "message": (
            "Settings saved. LLM provider changes apply immediately."
            f"{context_message} Run sbpeye reindex after changing the embedding provider or model."
        ),
        "settings": _settings_payload(config, embedding, db),
        "context_window_detected": detected_context_window is not None,
    }


@app.post("/api/settings/models", dependencies=[Depends(require_admin)])
def list_settings_models(data: dict[str, Any] = Body(default_factory=dict)):
    provider = normalize_provider(data.get("provider", data.get("ai_provider", "lmstudio")))
    provider_definition = get_provider_definition(provider)
    api_key = (data.get("api_key") or data.get("ai_api_key") or "").strip()
    if not api_key and not data.get("clear_api_key"):
        api_key, _ = get_provider_api_key(provider)
    config = AIConfig(
        provider=provider,
        base_url=(
            data.get("base_url")
            or data.get("ai_base_url")
            or provider_definition.default_base_url
        ),
        api_key=api_key,
        model=data.get("model", data.get("ai_model", provider_definition.default_model)),
        chat_model=data.get("chat_model", data.get("ai_chat_model", "")),
    )
    try:
        return {
            "success": True,
            "provider": provider,
            "models": AIClient(config).list_models(),
        }
    except Exception as exc:
        state, detail = classify_provider_state(exc)
        return {
            "success": False,
            "provider": provider,
            "state": state,
            "error": detail,
            "models": [],
        }


@app.post("/api/settings/embeddings/test", dependencies=[Depends(require_admin)])
def test_embedding_connection(db: Session = Depends(get_app_db)):
    try:
        config = EmbeddingConfig.from_db(db)
        backend = create_embedding_backend(config)
        embedding = backend.embed_queries(["SBP monetary policy"])
        return {"success": True, "dimensions": len(embedding[0]), "provider": config.provider}
    except Exception as e:
        return {"success": False, "error": str(e)}


@app.post("/api/settings/test", dependencies=[Depends(require_admin)])
def test_ai_connection(db: Session = Depends(get_db)):
    try:
        client = get_ai_client(db)
        with trace_operation(
            "settings.connection_test", "connection_test",
            provider=client.config.provider, model=client.config.model,
        ):
            result = client.test_connection()
            return result
    except Exception as e:
        return {"success": False, "error": str(e)}


# --- Research Workspaces ---

@app.get("/api/workspaces")
def list_research_workspaces(
    db: Session = Depends(get_db), app_db: Session = Depends(get_app_db)
):
    _ensure_default_workspace(app_db)
    workspaces = app_db.query(ResearchWorkspace).order_by(
        ResearchWorkspace.is_default.desc(),
        ResearchWorkspace.created_at.asc(),
        ResearchWorkspace.id.asc(),
    ).all()
    # Loaded even though the circulars themselves are not serialized here: the pin ids
    # and count are filtered against the corpus, so an empty map would report every
    # workspace as holding nothing.
    circulars = _load_workspace_circulars(db, *workspaces)
    return [
        _workspace_payload(workspace, circulars, include_circulars=False)
        for workspace in workspaces
    ]


@app.get("/api/workspaces/default")
def get_default_research_workspace(
    db: Session = Depends(get_db), app_db: Session = Depends(get_app_db)
):
    workspace = _ensure_default_workspace(app_db)
    return _workspace_payload(workspace, _load_workspace_circulars(db, workspace))


@app.post("/api/workspaces")
async def create_research_workspace(
    request: Request,
    db: Session = Depends(get_db),
    app_db: Session = Depends(get_app_db),
):
    data = await request.json()
    name = data.get("name")
    if not isinstance(name, str) or not name.strip():
        return JSONResponse({"error": "Workspace name cannot be empty"}, status_code=400)

    search_state = data.get("search_state", {})
    if search_state is None:
        search_state = {}
    if not isinstance(search_state, dict):
        return JSONResponse({"error": "search_state must be an object"}, status_code=400)

    last_circular_id = data.get("last_circular_id")
    if last_circular_id is not None and not isinstance(last_circular_id, str):
        return JSONResponse({"error": "last_circular_id must be a string"}, status_code=400)

    workspace = ResearchWorkspace(
        id=str(uuid.uuid4()),
        name=name.strip()[:120],
        is_default=0,
        search_state=json.dumps(search_state),
        last_circular_id=last_circular_id or None,
    )
    app_db.add(workspace)
    app_db.commit()
    app_db.refresh(workspace)
    return _workspace_payload(workspace, _load_workspace_circulars(db, workspace))


@app.get("/api/workspaces/{workspace_id}")
def get_research_workspace(
    workspace_id: str,
    db: Session = Depends(get_db),
    app_db: Session = Depends(get_app_db),
):
    if workspace_id == DEFAULT_WORKSPACE_ID:
        workspace = _ensure_default_workspace(app_db)
        return _workspace_payload(workspace, _load_workspace_circulars(db, workspace))

    workspace = app_db.query(ResearchWorkspace).filter(
        ResearchWorkspace.id == workspace_id
    ).first()
    if not workspace:
        return JSONResponse({"error": "Workspace not found"}, status_code=404)
    return _workspace_payload(workspace, _load_workspace_circulars(db, workspace))


@app.patch("/api/workspaces/{workspace_id}")
async def update_research_workspace(
    workspace_id: str,
    request: Request,
    db: Session = Depends(get_db),
    app_db: Session = Depends(get_app_db),
):
    if workspace_id == DEFAULT_WORKSPACE_ID:
        _ensure_default_workspace(app_db)

    workspace = app_db.query(ResearchWorkspace).filter(
        ResearchWorkspace.id == workspace_id
    ).first()
    if not workspace:
        return JSONResponse({"error": "Workspace not found"}, status_code=404)

    data = await request.json()
    if "name" in data:
        if workspace.is_default:
            return JSONResponse({"error": "Default workspace cannot be renamed"}, status_code=400)
        name = data.get("name")
        if not isinstance(name, str) or not name.strip():
            return JSONResponse({"error": "Workspace name cannot be empty"}, status_code=400)
        workspace.name = name.strip()[:120]

    if "search_state" in data:
        search_state = data.get("search_state") or {}
        if not isinstance(search_state, dict):
            return JSONResponse({"error": "search_state must be an object"}, status_code=400)
        workspace.search_state = json.dumps(search_state)

    if "last_circular_id" in data:
        last_circular_id = data.get("last_circular_id")
        if last_circular_id is not None and not isinstance(last_circular_id, str):
            return JSONResponse({"error": "last_circular_id must be a string"}, status_code=400)
        workspace.last_circular_id = last_circular_id or None

    workspace.updated_at = datetime.utcnow()
    app_db.commit()
    app_db.refresh(workspace)
    return _workspace_payload(workspace, _load_workspace_circulars(db, workspace))


@app.delete("/api/workspaces/{workspace_id}")
def delete_research_workspace(workspace_id: str, app_db: Session = Depends(get_app_db)):
    workspace = app_db.query(ResearchWorkspace).filter(
        ResearchWorkspace.id == workspace_id
    ).first()
    if not workspace:
        return JSONResponse({"error": "Workspace not found"}, status_code=404)
    if workspace.is_default:
        return JSONResponse({"error": "Default workspace cannot be deleted"}, status_code=400)
    doomed = [
        session.id
        for session in app_db.query(ChatSession).filter(
            ChatSession.id.startswith(WORKSPACE_CHAT_SESSION_PREFIX)
        ).all()
        if _workspace_id_from_chat_session(session.id) == workspace.id
    ]
    if doomed:
        app_db.query(ChatMessage).filter(
            ChatMessage.session_id.in_(doomed)
        ).delete(synchronize_session=False)
        app_db.query(ChatSession).filter(
            ChatSession.id.in_(doomed)
        ).delete(synchronize_session=False)
    app_db.delete(workspace)
    app_db.commit()
    return {"success": True}


@app.post("/api/workspaces/{workspace_id}/circulars")
async def pin_workspace_circular(
    workspace_id: str,
    request: Request,
    db: Session = Depends(get_db),
    app_db: Session = Depends(get_app_db),
):
    workspace = app_db.query(ResearchWorkspace).filter(
        ResearchWorkspace.id == workspace_id
    ).first()
    if not workspace:
        return JSONResponse({"error": "Workspace not found"}, status_code=404)

    data = await request.json()
    circular_id = data.get("circular_id")
    if not isinstance(circular_id, str) or not circular_id.strip():
        return JSONResponse({"error": "circular_id is required"}, status_code=400)
    circular_id = resolve_identity_id(db, circular_id)

    circular = db.query(Circular).filter(Circular.id == circular_id).first()
    if not circular:
        return JSONResponse({"error": "Circular not found"}, status_code=404)

    link = app_db.query(WorkspaceCircular).filter(
        WorkspaceCircular.workspace_id == workspace_id,
        WorkspaceCircular.circular_id == circular_id,
    ).first()
    if not link:
        link = WorkspaceCircular(
            workspace_id=workspace_id,
            circular_id=circular_id,
            role="pinned",
            added_at=datetime.utcnow(),
        )
        app_db.add(link)
    link.last_viewed_at = datetime.utcnow()
    workspace.updated_at = datetime.utcnow()
    app_db.commit()
    app_db.refresh(workspace)
    return _workspace_payload(workspace, _load_workspace_circulars(db, workspace))


@app.delete("/api/workspaces/{workspace_id}/circulars/{circular_id}")
def unpin_workspace_circular(
    workspace_id: str,
    circular_id: str,
    db: Session = Depends(get_db),
    app_db: Session = Depends(get_app_db),
):
    circular_id = resolve_identity_id(db, circular_id)
    workspace = app_db.query(ResearchWorkspace).filter(
        ResearchWorkspace.id == workspace_id
    ).first()
    if not workspace:
        return JSONResponse({"error": "Workspace not found"}, status_code=404)

    link = app_db.query(WorkspaceCircular).filter(
        WorkspaceCircular.workspace_id == workspace_id,
        WorkspaceCircular.circular_id == circular_id,
    ).first()
    if link:
        app_db.delete(link)
        if workspace.last_circular_id == circular_id:
            workspace.last_circular_id = None
        workspace.updated_at = datetime.utcnow()
        app_db.commit()
    app_db.refresh(workspace)
    return _workspace_payload(workspace, _load_workspace_circulars(db, workspace))


# --- Chat Feature ---

@app.get("/chat")
async def chat_page():
    return spa_index_response()


@app.get("/chat/{path:path}")
async def chat_spa_fallback(path: str):
    """Conversations are addressable (/chat/<session id>), so a reload or a
    pasted link has to land on the SPA rather than a 404."""
    return spa_index_response()


@app.get("/api/chat/sessions")
def list_chat_sessions(
    db: Session = Depends(get_db),
    app_db: Session = Depends(get_app_db),
    user: User = Depends(current_user),
):
    _ensure_default_workspace(app_db)
    workspaces = app_db.query(ResearchWorkspace).order_by(
        ResearchWorkspace.is_default.desc(),
        func.coalesce(ResearchWorkspace.updated_at, ResearchWorkspace.created_at).desc()
    ).all()
    circulars = _load_workspace_circulars(db, *workspaces)
    # Workspaces are shared, so every user sees the same list of them; the conversation
    # inside each one is their own, which is why the id carries the owner.
    workspace_session_ids = [
        _workspace_chat_session_id(workspace.id, user.id) for workspace in workspaces
    ]
    workspace_sessions = app_db.query(ChatSession).filter(
        ChatSession.id.in_(workspace_session_ids),
        ChatSession.user_id == user.id,
    ).all() if workspace_session_ids else []
    workspace_session_by_id = {
        session.id: session for session in workspace_sessions
    }
    sessions = app_db.query(ChatSession).order_by(
        func.coalesce(ChatSession.updated_at, ChatSession.created_at).desc()
    ).filter(
        ChatSession.user_id == user.id,
        ~ChatSession.id.in_(workspace_session_ids),
    ).limit(50).all()
    return [
        *[
            _workspace_chat_session_payload(
                workspace,
                circulars,
                workspace_session_by_id.get(
                    _workspace_chat_session_id(workspace.id, user.id)
                ),
                user_id=user.id,
            )
            for workspace in workspaces
        ],
        *[_chat_session_payload(session) for session in sessions],
    ]


@app.get("/api/chat/sessions/{session_id}")
def get_chat_session(
    session_id: str,
    db: Session = Depends(get_db),
    app_db: Session = Depends(get_app_db),
    user: User = Depends(current_user),
):
    workspace = _get_workspace_for_chat_session(app_db, session_id)
    if workspace:
        circulars = _load_workspace_circulars(db, workspace)
        session = _owned_chat_session(app_db, session_id, user)
        messages = _ordered_chat_messages(app_db, session_id) if session else []
        return {
            **_workspace_chat_session_payload(
                workspace, circulars, session, user_id=user.id
            ),
            "messages": [
                {
                    "id": m.id,
                    "role": m.role,
                    "content": m.content,
                    "circular_ids": resolve_identity_ids(db, _normalize_circular_ids(_safe_json_list(m.circular_ids))),
                    "steps": _step_headers(m, user),
                    **_message_verification(m, user),
                    "created_at": _isoformat(m.created_at),
                }
                for m in messages
            ],
            "circulars": _workspace_circular_summaries(workspace, circulars),
        }
    if _workspace_id_from_chat_session(session_id):
        return JSONResponse({"error": "Workspace not found"}, status_code=404)

    session = _owned_chat_session(app_db, session_id, user)
    if not session:
        return JSONResponse({"error": "Session not found"}, status_code=404)
    messages = app_db.query(ChatMessage).filter(
        ChatMessage.session_id == session_id
    ).order_by(ChatMessage.created_at, ChatMessage.id).all()
    circular_ids = resolve_identity_ids(db, _normalize_circular_ids(_safe_json_list(session.circular_ids)))
    circulars = db.query(Circular).filter(Circular.id.in_(circular_ids)).all() if circular_ids else []
    circular_by_id = {circular.id: circular for circular in circulars}
    return {
        "id": session.id,
        "title": session.title,
        "session_type": "chat",
        "messages": [
            {
                "id": m.id,
                "role": m.role,
                "content": m.content,
                "circular_ids": resolve_identity_ids(db, _normalize_circular_ids(_safe_json_list(m.circular_ids))),
                "steps": _step_headers(m, user),
                **_message_verification(m, user),
                "created_at": _isoformat(m.created_at),
            }
            for m in messages
        ],
        "circulars": [
            _circular_summary(circular_by_id[circular_id])
            for circular_id in circular_ids
            if circular_id in circular_by_id
        ],
    }


@app.get("/api/chat/sessions/{session_id}/export.md")
def export_chat_session(
    session_id: str,
    db: Session = Depends(get_db),
    app_db: Session = Depends(get_app_db),
    user: User = Depends(current_user),
):
    """The whole conversation as one markdown file, both sides, citations linked to SBP.

    Server-side because only the database knows where a cited document lives on
    sbp.org.pk; the chat view has the labels but not the URLs behind them.
    """
    workspace = _get_workspace_for_chat_session(app_db, session_id)
    if workspace:
        title = workspace.name
    elif _workspace_id_from_chat_session(session_id):
        return JSONResponse({"error": "Workspace not found"}, status_code=404)
    else:
        session = _owned_chat_session(app_db, session_id, user)
        if not session:
            return JSONResponse({"error": "Session not found"}, status_code=404)
        title = session.title

    # The corpus session: the citations being resolved are circulars and law versions.
    markdown = render_session_markdown(
        db, title, _ordered_chat_messages(app_db, session_id)
    )
    return StreamingResponse(
        iter([markdown]),
        media_type="text/markdown; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{session_filename(title)}"'
        },
    )


@app.patch("/api/chat/sessions/{session_id}")
async def rename_chat_session(
    session_id: str,
    request: Request,
    app_db: Session = Depends(get_app_db),
    user: User = Depends(current_user),
):
    if _workspace_id_from_chat_session(session_id):
        return JSONResponse({"error": "Workspace chat sessions use the workspace name"}, status_code=400)

    session = _owned_chat_session(app_db, session_id, user)
    if not session:
        return JSONResponse({"error": "Session not found"}, status_code=404)

    data = await request.json()
    title = data.get("title")
    if not isinstance(title, str) or not title.strip():
        return JSONResponse({"error": "Title cannot be empty"}, status_code=400)

    session.title = title.strip()[:120]
    session.updated_at = datetime.utcnow()
    app_db.commit()
    return {"id": session.id, "title": session.title, "updated_at": _isoformat(session.updated_at)}


@app.delete("/api/chat/sessions/{session_id}")
def delete_chat_session(
    session_id: str,
    app_db: Session = Depends(get_app_db),
    user: User = Depends(current_user),
):
    workspace = _get_workspace_for_chat_session(app_db, session_id)
    if workspace:
        app_db.query(ChatMessage).filter(ChatMessage.session_id == session_id).delete()
        app_db.query(ChatSession).filter(
            ChatSession.id == session_id, ChatSession.user_id == user.id
        ).delete()
        if workspace.is_default:
            app_db.query(WorkspaceCircular).filter(
                WorkspaceCircular.workspace_id == workspace.id
            ).delete()
            workspace.last_circular_id = None
            workspace.updated_at = datetime.utcnow()
        else:
            app_db.delete(workspace)
        app_db.commit()
        return {"success": True}
    if _workspace_id_from_chat_session(session_id):
        return JSONResponse({"error": "Workspace not found"}, status_code=404)

    session = _owned_chat_session(app_db, session_id, user)
    if not session:
        return JSONResponse({"error": "Session not found"}, status_code=404)
    app_db.query(ChatMessage).filter(ChatMessage.session_id == session_id).delete()
    app_db.delete(session)
    app_db.commit()
    return {"success": True}


def _owned_chat_session(
    app_db: Session, session_id: str, user: User
) -> ChatSession | None:
    """A chat session, but only if it belongs to this user.

    Every route that loads a session by id goes through here. Filtering by owner at each
    call site instead would work right up until someone adds the eleventh route and
    forgets, and the failure mode of that omission is one tester reading another's
    conversation.

    Returns None for both "no such session" and "not yours", which the routes turn into
    the same 404. A 403 would confirm the id exists.
    """
    return (
        app_db.query(ChatSession)
        .filter(ChatSession.id == session_id, ChatSession.user_id == user.id)
        .first()
    )


def _ordered_chat_messages(app_db: Session, session_id: str) -> list[ChatMessage]:
    """Chat messages live in the application database — `db` here would be the corpus."""
    return app_db.query(ChatMessage).filter(
        ChatMessage.session_id == session_id
    ).order_by(ChatMessage.created_at, ChatMessage.id).all()


def _truncate_chat_messages(
    app_db: Session,
    session_id: str,
    message_id: str,
    *,
    include_message: bool,
) -> ChatMessage | None:
    messages = _ordered_chat_messages(app_db, session_id)
    target_index = next(
        (index for index, message in enumerate(messages) if message.id == message_id),
        None,
    )
    if target_index is None:
        return None

    target = messages[target_index]
    delete_from = target_index if include_message else target_index + 1
    delete_ids = [message.id for message in messages[delete_from:]]
    if delete_ids:
        app_db.query(ChatMessage).filter(ChatMessage.id.in_(delete_ids)).delete(
            synchronize_session=False
        )
    return target


@app.delete("/api/chat/sessions/{session_id}/messages/{message_id}")
def truncate_chat_session(
    session_id: str,
    message_id: str,
    app_db: Session = Depends(get_app_db),
    user: User = Depends(current_user),
):
    session = _owned_chat_session(app_db, session_id, user)
    if not session:
        return JSONResponse({"error": "Session not found"}, status_code=404)
    if not _truncate_chat_messages(
        app_db, session_id, message_id, include_message=True
    ):
        return JSONResponse({"error": "Message not found"}, status_code=404)

    session.updated_at = datetime.utcnow()
    app_db.commit()
    return {"success": True}


def _message_steps(message: ChatMessage) -> list[dict]:
    """The stored research steps of one message, or nothing readable."""
    return [
        step for step in _safe_json_list(message.steps_json)
        if isinstance(step, dict) and step.get("v") == STEP_SCHEMA_VERSION
    ]


def _steps_visible_to(user: User) -> bool:
    """Whether research steps are offered to this account at all.

    Admin-only while the feature settles: every turn records its steps regardless, so
    lifting the gate later exposes the history that was accumulating behind it rather
    than starting the record from that day.
    """
    return bool(user.is_admin)


def _step_headers(message: ChatMessage, user: User) -> list[dict]:
    """The name of each step, and nothing else.

    What a step *found* does not travel with the conversation: a turn that searched
    the corpus three times carries more evidence than the answer it produced, and
    almost none of it is ever opened. One is fetched when a reader clicks it.

    The names do travel, because a list of "Step 1, Step 2, Step 3" gives a reader no
    way to choose which one to open — and the live turn already shows these labels as
    it works, so a reloaded conversation would otherwise read as less than it did
    while it was running.
    """
    if not _steps_visible_to(user):
        return []
    return [{"label": step.get("label") or "Research step"} for step in _message_steps(message)]


# Which R6 checks the chat shows. Every check still runs, is stored on the message and is
# recorded in the trace, so benchmark rounds keep measuring it; this only decides what a
# reader sees. Supersession is off: its false positives (reference spellings, coarse
# `amends` edges) cost more trust in the chat than its hits earn, and warnings are stored
# when an answer is written, so ones raised before a fix stay on old answers.
_CHAT_VISIBLE_CHECKS = frozenset({"grounding"})


def _chat_visible_warnings(warnings: list | None) -> list[dict]:
    return [
        item for item in warnings or []
        if isinstance(item, dict) and item.get("check") in _CHAT_VISIBLE_CHECKS
    ]


def _message_verification(message: ChatMessage, user: User) -> dict:
    """R6's warnings on one answer, as a payload fragment — empty when there are none.

    Behind the same gate as the research steps while warn-only checks are being measured:
    a false positive shown to every reader would cost more trust than the check earns
    until the rate is known. Only `_CHAT_VISIBLE_CHECKS` are shown.
    """
    if not _steps_visible_to(user):
        return {}
    warnings = _chat_visible_warnings(_safe_json_list(message.verification_json))
    return {"verification": warnings} if warnings else {}


def _verify_turn(client, answer: str, db: Session, selected_ids: list[str]) -> list[dict]:
    """Run R6 on a finished answer with the turn's own client; nothing on failure.

    Guarded here as well as inside `AIClient.verify_answer`: the answer is already
    written when this runs, and no check — or a client that has none — may cost the
    reader it.
    """
    verify = getattr(client, "verify_answer", None)
    if verify is None or not answer.strip():
        return []
    try:
        return verify(answer, db, selected_ids) or []
    except Exception:
        logging.warning("Answer verification failed", exc_info=True)
        return []


@app.get("/api/chat/sessions/{session_id}/messages/{message_id}/steps/{step_index}")
def chat_message_step(
    session_id: str,
    message_id: str,
    step_index: int,
    app_db: Session = Depends(get_app_db),
    user: User = Depends(current_user),
):
    """One research step behind an answer, as it was recorded when the turn ran.

    Read-only and entirely deterministic — the digest was parsed from the tool's own
    payload at the time, so opening a step costs a database read and nothing else.
    """
    # 404 rather than 403 on the gate as well as on ownership: an account that is not
    # offered steps should see the route the way it sees any path that is not there.
    if not _steps_visible_to(user):
        return JSONResponse({"error": "Not found"}, status_code=404)
    if not _owned_chat_session(app_db, session_id, user):
        return JSONResponse({"error": "Session not found"}, status_code=404)
    message = app_db.query(ChatMessage).filter(
        ChatMessage.id == message_id, ChatMessage.session_id == session_id
    ).first()
    if not message:
        return JSONResponse({"error": "Message not found"}, status_code=404)
    steps = _message_steps(message)
    if step_index < 0 or step_index >= len(steps):
        return JSONResponse({"error": "Step not found"}, status_code=404)
    return {"index": step_index, "step_count": len(steps), "step": steps[step_index]}


def _build_chat_circulars_context(
    db: Session,
    circular_ids: list[str],
    query: str = "",
    max_context_tokens: int = 4000,
) -> str:
    circular_ids = resolve_identity_ids(db, circular_ids or [])
    from .chat_retrieval import build_chat_context

    context, _ = build_chat_context(
        db, circular_ids, query, max_context_tokens
    )
    return context


def _chat_turn_circular_ids(
    db: Session,
    circular_ids: list[str],
    message: str,
) -> list[str]:
    """Add referenced or freshness-matched circulars without pinning them."""
    circular_ids = resolve_identity_ids(db, circular_ids or [])
    from .chat_retrieval import query_context_circular_ids

    inferred_ids = query_context_circular_ids(db, message)
    return list(dict.fromkeys([
        *inferred_ids,
        *circular_ids,
    ]))


def get_or_create_chat_session(
    app_db, session_id, message, circular_ids, workspace, user, workspace_circulars=None
):
    """Resolve (and persist) the ChatSession for a chat turn.

    Returns ``(session, session_id, circular_ids)``. A new id is minted when none was
    supplied or the referenced session is missing; workspace sessions always adopt the
    workspace name and its pinned circulars as the authoritative selection.

    ``workspace_circulars`` is the corpus lookup from ``_load_workspace_circulars``,
    needed only on the workspace path; sessions live in the application database, so
    this function never holds a corpus session of its own.
    """
    if workspace:
        circular_ids = _workspace_circular_ids(workspace, workspace_circulars or {})
        session = _owned_chat_session(app_db, session_id, user)
        if not session:
            session = ChatSession(
                id=session_id,
                user_id=user.id,
                title=workspace.name,
                circular_ids=json.dumps(circular_ids),
            )
            app_db.add(session)
        else:
            session.title = workspace.name
    elif not session_id:
        session_id = str(uuid.uuid4())
        session = ChatSession(
            id=session_id,
            user_id=user.id,
            title=message[:80],
            circular_ids=json.dumps(circular_ids),
        )
        app_db.add(session)
    else:
        session = _owned_chat_session(app_db, session_id, user)
        if not session:
            session_id = str(uuid.uuid4())
            session = ChatSession(
                id=session_id,
                user_id=user.id,
                title=message[:80],
                circular_ids=json.dumps(circular_ids),
            )
            app_db.add(session)
    session.circular_ids = json.dumps(circular_ids)
    session.updated_at = datetime.utcnow()
    return session, session_id, circular_ids


class ChatMessageRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    message: str = ""
    session_id: str | None = None
    circular_ids: Any = Field(default_factory=list)


class ChatStreamRequest(ChatMessageRequest):
    replace_message_id: str | None = None


@app.post("/api/chat")
def chat_message(
    body: ChatMessageRequest,
    db: Session = Depends(get_db),
    app_db: Session = Depends(get_app_db),
    user: User = Depends(current_user),
):
    message = body.message or ""
    circular_ids = resolve_identity_ids(db, _normalize_circular_ids(body.circular_ids))
    session_id = body.session_id
    workspace = _get_workspace_for_chat_session(app_db, session_id)

    if not message.strip():
        return JSONResponse({"error": "Message cannot be empty"}, status_code=400)
    if _workspace_id_from_chat_session(session_id) and not workspace:
        return JSONResponse({"error": "Workspace not found"}, status_code=404)

    session, session_id, circular_ids = get_or_create_chat_session(
        app_db, session_id, message, circular_ids, workspace, user,
        _load_workspace_circulars(db, workspace) if workspace else None,
    )
    turn_circular_ids = _chat_turn_circular_ids(db, circular_ids, message)

    user_msg = ChatMessage(
        id=str(uuid.uuid4()),
        session_id=session_id,
        role="user",
        content=message,
        circular_ids=json.dumps(circular_ids) if circular_ids else None,
    )
    app_db.add(user_msg)
    app_db.commit()

    trace_kwargs = {
        "chat_session_id": session_id,
        "target_kind": "chat_session",
        "target_id": session_id,
        "metadata": {
            "user_message_id": user_msg.id,
            "selected_circular_ids": turn_circular_ids,
            "workspace_id": workspace.id if workspace else None,
        },
    }
    try:
        with trace_operation("chat.turn", "web_chat", **trace_kwargs):
            emit_event("context", {
                "user_message": message,
                "selected_circular_ids": turn_circular_ids,
            }, stage="chat.context")
            messages = _ordered_chat_messages(app_db, session_id)
            chat_messages = [{"role": m.role, "content": m.content} for m in messages]
            client = get_ai_client_for_user(user)
            circulars_context = _build_chat_circulars_context(
                db, turn_circular_ids, message, client.config.max_context_tokens
            )
            response_text = client.chat(
                chat_messages, db, circulars_context=circulars_context,
                selected_circular_ids=turn_circular_ids,
            )
            emit_event("normalized_result", {"response": response_text}, stage="chat.result")
            verification = _verify_turn(client, response_text, db, turn_circular_ids)
            # No narration to attach on this path: without a stream there is nothing
            # to have narrated, so the steps carry their tool labels alone.
            steps = client.turn_steps
            assistant_msg = ChatMessage(
                id=str(uuid.uuid4()), session_id=session_id,
                role="assistant", content=response_text,
                steps_json=json.dumps(steps) if steps else None,
                verification_json=json.dumps(verification) if verification else None,
            )
            app_db.add(assistant_msg)
            session.updated_at = datetime.utcnow()
            app_db.commit()
            emit_event("persisted_result", {
                "persisted": True, "message_id": assistant_msg.id,
                "chat_session_id": session_id,
            }, stage="chat.persist")
    except Exception as exc:
        response_text = friendly_chat_error(exc)
        assistant_msg = ChatMessage(
            id=str(uuid.uuid4()), session_id=session_id,
            role="assistant", content=response_text,
        )
        app_db.add(assistant_msg)
        session.updated_at = datetime.utcnow()
        app_db.commit()

    payload = {"response": response_text, "session_id": session_id}
    if assistant_msg.verification_json:
        payload.update(_message_verification(assistant_msg, user))
    return payload


@app.post("/api/chat/stream")
def chat_message_stream(
    body: ChatStreamRequest,
    db: Session = Depends(get_db),
    app_db: Session = Depends(get_app_db),
    user: User = Depends(current_user),
):
    message = body.message or ""
    circular_ids = resolve_identity_ids(db, _normalize_circular_ids(body.circular_ids))
    session_id = body.session_id
    replace_message_id = body.replace_message_id
    workspace = _get_workspace_for_chat_session(app_db, session_id)

    if not message.strip():
        return JSONResponse({"error": "Message cannot be empty"}, status_code=400)
    if _workspace_id_from_chat_session(session_id) and not workspace:
        return JSONResponse({"error": "Workspace not found"}, status_code=404)

    if replace_message_id and not session_id:
        return JSONResponse(
            {"error": "A session is required to replace a message"}, status_code=400
        )

    session, session_id, circular_ids = get_or_create_chat_session(
        app_db, session_id, message, circular_ids, workspace, user,
        _load_workspace_circulars(db, workspace) if workspace else None,
    )
    turn_circular_ids = _chat_turn_circular_ids(db, circular_ids, message)

    if replace_message_id:
        user_msg = _truncate_chat_messages(
            app_db, session_id, replace_message_id, include_message=False
        )
        if not user_msg or user_msg.role != "user":
            app_db.rollback()
            return JSONResponse({"error": "User message not found"}, status_code=404)
        user_msg.content = message
        user_msg.circular_ids = json.dumps(circular_ids) if circular_ids else None
    else:
        user_msg = ChatMessage(
            id=str(uuid.uuid4()),
            session_id=session_id,
            role="user",
            content=message,
            circular_ids=json.dumps(circular_ids) if circular_ids else None,
        )
        app_db.add(user_msg)
    app_db.commit()

    def sse(event: str, payload: dict) -> str:
        return f"event: {event}\ndata: {json.dumps(payload)}\n\n"

    def stream_response():
        # The request's own sessions are closed when this handler returns, before the
        # generator runs, so the stream opens its own pair: the corpus for retrieval,
        # the application database for the messages it writes.
        stream_db = SessionLocal()
        stream_app_db = AppSessionLocal()
        # Text streamed since the last tool call. A model that is about to call a
        # tool narrates first ("Let me search the corpus…"); that narration is
        # progress reporting, not part of the answer. It is flushed into the tool
        # status event when the call arrives, so only the final segment — the text
        # written after the last tool returned — survives as the saved answer.
        answer_parts: list[str] = []
        persisted = False
        # The turn's client, hoisted so the persist paths below — including the ones
        # that run after a failure — can read the research steps off it.
        client = None
        # (index into the step list, narration that preceded it). The model's
        # "Let me pull the circular…" is the best label a step has, but it is
        # assembled here from streamed tokens, so it is stitched on at the end.
        note_marks: list[tuple[int, str]] = []

        def collected_steps() -> list[dict]:
            if client is None:
                return []
            steps = client.turn_steps
            for offset, note in note_marks:
                if 0 <= offset < len(steps):
                    steps[offset]["note"] = note
            return steps

        def persist(
            text: str, partial: bool, verification: list[dict] | None = None,
        ) -> str | None:
            """Save the assistant turn. Returns the new message id, or None."""
            nonlocal persisted
            if persisted or not text.strip():
                return None
            steps = collected_steps()
            assistant_msg = ChatMessage(
                id=str(uuid.uuid4()), session_id=session_id,
                role="assistant", content=text,
                steps_json=json.dumps(steps) if steps else None,
                verification_json=json.dumps(verification) if verification else None,
            )
            stream_app_db.add(assistant_msg)
            stream_session = stream_app_db.query(ChatSession).filter(
                ChatSession.id == session_id, ChatSession.user_id == user.id
            ).first()
            if stream_session:
                stream_session.updated_at = datetime.utcnow()
            stream_app_db.commit()
            persisted = True
            emit_event("persisted_result", {
                "persisted": True, "message_id": assistant_msg.id,
                "chat_session_id": session_id, "partial": partial,
            }, stage="chat.persist")
            return assistant_msg.id

        try:
            with trace_operation(
                "chat.turn", "web_chat", chat_session_id=session_id,
                target_kind="chat_session", target_id=session_id,
                metadata={
                    "user_message_id": user_msg.id,
                    "selected_circular_ids": turn_circular_ids,
                    "workspace_id": workspace.id if workspace else None,
                    "stream": True,
                },
            ):
                emit_event("context", {
                    "user_message": message,
                    "selected_circular_ids": turn_circular_ids,
                }, stage="chat.context")
                yield sse("meta", {"session_id": session_id})

                rows = _ordered_chat_messages(stream_app_db, session_id)
                chat_messages = [{"role": m.role, "content": m.content} for m in rows]
                client = get_ai_client_for_user(user)
                circulars_context = _build_chat_circulars_context(
                    stream_db, turn_circular_ids, message,
                    client.config.max_context_tokens,
                )

                for chunk in client.stream_chat(
                    chat_messages, stream_db,
                    circulars_context=circulars_context,
                    selected_circular_ids=turn_circular_ids,
                ):
                    if isinstance(chunk, dict):
                        if chunk.get("phase") == "tools":
                            note = "".join(answer_parts).strip()
                            offset = chunk.get("step_offset")
                            if isinstance(offset, int) and note:
                                note_marks.append((offset, note))
                            # `step_offset` is bookkeeping for the note above. The
                            # client is told nothing about stored steps here — it asks
                            # for one when a reader opens it.
                            chunk = {
                                key: value for key, value in chunk.items()
                                if key != "step_offset"
                            }
                            chunk["note"] = note
                            answer_parts.clear()
                        yield sse("status", chunk)
                        continue
                    answer_parts.append(chunk)
                    yield sse("token", {"content": chunk})

                response_text = "".join(answer_parts)
                emit_event("normalized_result", {"response": response_text}, stage="chat.result")
                # Checked on the saved segment — the text after the last tool call —
                # since that is the answer a reader keeps. A partial answer is not
                # checked: the model had not finished citing.
                verification = _verify_turn(client, response_text, stream_db, turn_circular_ids)
                message_id = persist(response_text, partial=False, verification=verification)
                done = {"session_id": session_id, "message_id": message_id}
                shown = _chat_visible_warnings(verification)
                if shown and _steps_visible_to(user):
                    done["verification"] = shown
                yield sse("done", done)
        except Exception as e:
            stream_db.rollback()
            stream_app_db.rollback()
            # A stream that dies mid-answer used to discard everything the model had
            # already written — the user watched text appear, then lose it on the
            # next reload. Keep the partial so the turn survives in history and the
            # UI can offer to continue it.
            partial_text = "".join(answer_parts)
            persist(partial_text, partial=True)
            yield sse("error", {
                "error": friendly_chat_error(e),
                "session_id": session_id,
                "partial": bool(partial_text.strip()),
            })
        finally:
            # A closed generator means the client hit Stop, and this is the only
            # hook that runs on disconnect. Unlike the error path — where the
            # fragment is the whole of what the model managed to say, however
            # short — a stop usually lands mid tool-loop, where the buffer holds
            # the model's narration ("Let me pull the circular…") rather than an
            # answer. Keeping those turned history into a list of stubs, so only a
            # substantive fragment is worth a row.
            leftover = "".join(answer_parts)
            if not persisted and (len(leftover.strip()) >= 160 or "\n" in leftover):
                try:
                    persist(leftover, partial=True)
                except Exception:
                    stream_app_db.rollback()
            stream_db.close()
            stream_app_db.close()

    return StreamingResponse(
        # Starlette drives a sync generator through the threadpool, handing each
        # chunk to whichever worker is free. Without a pinned context the trace
        # opened while producing the first chunk is invisible while producing the
        # rest, which cost this endpoint every event after `chat.context`.
        bind_context(stream_response()),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


@app.post("/api/circulars/batch_download")
def batch_download(
    circular_ids: list[str] = Form(...),
    db: Session = Depends(get_db)
):
    circular_ids = resolve_identity_ids(db, circular_ids or [])
    circulars = db.query(Circular).filter(Circular.id.in_(circular_ids)).all()
    zip_buffer = io.BytesIO()

    with zipfile.ZipFile(zip_buffer, "a", zipfile.ZIP_DEFLATED, False) as zip_file:
        for c in circulars:
            if not c.url:
                continue

            # Safely create a file name
            safe_ref = (c.reference or c.id).replace("/", "_").replace("\\", "_")
            if c.url.lower().endswith(".pdf"):
                try:
                    resp = requests.get(c.url, headers=HEADERS, timeout=20)
                    resp.raise_for_status()
                    zip_file.writestr(f"{safe_ref}.pdf", resp.content)
                except Exception as e:
                    print(f"Failed to fetch {c.url}: {e}")
            else:
                try:
                    html = fetch_page_cached(c.url)
                    zip_file.writestr(f"{safe_ref}.html", html)
                except Exception as e:
                    print(f"Failed to fetch {c.url}: {e}")
                    continue

                used_names: set[str] = set()
                for attachment in c.attachments:
                    local_path = (
                        PROJECT_ROOT / attachment.local_path
                        if attachment.local_path
                        else None
                    )
                    if local_path is None or not local_path.exists():
                        local_path, _, error, _ = download_attachment(
                            c.id,
                            {
                                "url": attachment.original_url,
                                "filename": attachment.filename,
                                "file_type": attachment.file_type,
                            },
                        )
                        if local_path is None:
                            print(
                                f"Failed to fetch attachment "
                                f"{attachment.original_url}: {error}"
                            )
                            continue
                        attachment.local_path = local_path.relative_to(PROJECT_ROOT).as_posix()
                        db.commit()

                    safe_name = Path(attachment.filename).name or attachment.id
                    if safe_name in used_names:
                        path = Path(safe_name)
                        safe_name = f"{path.stem}_{attachment.id[:8]}{path.suffix}"
                    used_names.add(safe_name)
                    zip_file.writestr(
                        f"{safe_ref}_attachments/{safe_name}",
                        local_path.read_bytes(),
                    )
            time.sleep(0.5) # Be gentle to SBP servers

    zip_buffer.seek(0)
    return StreamingResponse(
        iter([zip_buffer.getvalue()]),
        media_type="application/zip",
        headers={"Content-Disposition": "attachment; filename=circulars_batch.zip"}
    )
