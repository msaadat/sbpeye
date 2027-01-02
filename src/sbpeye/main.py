import hashlib
import json
import logging
import os
import re as _re
import tempfile
import threading
import time
import uuid
from collections import OrderedDict
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import quote, urlparse

from bs4 import BeautifulSoup
from fastapi import (
    BackgroundTasks,
    Body,
    Depends,
    FastAPI,
    File,
    Form,
    HTTPException,
    Request,
    UploadFile,
)
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import (
    FileResponse,
    JSONResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from sqlalchemy import func, text
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import admin_console, easydata, laws_jobs, laws_upload, migration_console
from .ai import AIClient as AIClient, MissingUserAIConfig, get_ai_client_for_user
from .api.admin import router as admin_router
from .api.chat import (
    _chat_turn_circular_ids as _chat_turn_circular_ids,
    _message_verification as _message_verification,
    _truncate_chat_messages as _truncate_chat_messages,
    _verify_turn as _verify_turn,
    get_chat_session as get_chat_session,
    router as chat_router,
)
from .api.circulars import (
    browse_circulars as browse_circulars,
    browse_recent_circulars as browse_recent_circulars,
    export_search_csv as export_search_csv,
    get_circular_detail as get_circular_detail,
    get_circular_relationships as get_circular_relationships,
    router as circulars_router,
    search_circulars as search_circulars,
)
from .api.debug import router as debug_router
from .api.documents import router as documents_router
from .api.ecodata import router as ecodata_router
from .api.exports import router as exports_router
from .api.laws import get_law as get_law, list_laws as list_laws, router as laws_router
from .api.mirror_migration import router as migration_router
from .api.serializers import (
    _circular_summary,
    _format_timestamp,
    _isoformat,
    _law_detail,
    _law_summary,
    _law_version_payload,
    _normalize_circular_ids as _normalize_circular_ids,
    _parse_year as _parse_year,
    _safe_json_list as _safe_json_list,
    _safe_json_object as _safe_json_object,
    _workspace_chat_session_id as _workspace_chat_session_id,
    _workspace_id_from_chat_session as _workspace_id_from_chat_session,
    _workspace_payload as _workspace_payload,
)
from .api.settings import router as settings_router
from .api.values import (
    query_circular_entities as query_circular_entities,
    router as values_router,
)
from .api.workspaces import router as workspaces_router
from .api_tokens import (
    bearer_path_allowed,
    bearer_secret,
    is_mcp_path,
    resolve_request_token,
)
from .auth_routes import (
    admin_only,
    bootstrap_admin,
    current_user,
    is_public_path,
    require_admin,
    resolve_request_user,
    router as auth_router,
    verify_auth_configuration,
)
from .chat_runs import chat_runs
from .circular_ai import (
    GENERATION_ACTIONS,
    SYNC_GENERATION_FEATURES,
    generation_job_payload,
    run_generation_job,
    run_sync_generation,
)
from .database import (
    PROJECT_ROOT,
    AppSessionLocal,
    Base,
    SessionLocal,
    checkpoint_sqlite,
    engine,
    get_app_db,
    get_db,
    has_vector_store_data,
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
from .link_routing import (
    DOCUMENT_EXTENSIONS,
    is_allowed_sbp_url as _is_allowed_sbp_url,
    normalize_sbp_url as _normalize_sbp_url,
    rewrite_document_links as _rewrite_document_links,
)
from .llm_debug import fail_interrupted_traces, prune_traces
from .maintenance import MaintenanceMiddleware, maintenance, web_process_lease
from .mcp_server import MCP_ROUTE, mcp_lifespan
from .models import (
    AIGenerationJob,
    Circular,
    EcoDataEntry,
    EcoDataSeries,
    RegDocument,
    SyncStatus,
    User,
    circular_sync_only,
)
from .scraper.circulars import (
    CIRCULARS_LISTING_URL_FIRST,
    _extract_date,
    circular_identity,
    fetch_page,
    fetch_page_cached,
    page_date,
    parse_circular_listing,
    process_circular,
    scrape_circulars,
)
from .scraper.clean_html import clean_sbp_html, extract_sbp_text
from .scraper.ecodata_index import scrape_ecodata_index
from .scraper.homepage_rates import refresh_homepage_rates
from .scraper.news import scrape_sbp_news
from .scraper.pdf_summarizer import is_summarizable, summarize_pdf
from .search import backfill_fts, backfill_laws_fts
from .scraper.http import Cancelled
from .sync_schedule import (
    PAKISTAN_TIME,
    Schedule,
    load_schedule,
    next_circular_sync,
    parse_time,
    save_schedule,
)


def _lazy_index_circular(circular_id: str, *, prune_attachments: bool = False) -> None:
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
            prune_attachments=prune_attachments,
        )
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
    while the server boots. It self-corrects: `run_laws_sync` writes the terminal status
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
        from .admin_maintenance import recover as recover_maintenance
        from .circular_jobs import recover_jobs
        with SessionLocal() as mirror_db:
            recover_jobs(mirror_db)
            recover_maintenance(mirror_db)
        fail_interrupted_sync_jobs()
        maintenance.start_thread(_warm_up_search_index)
    # Started here rather than run here: the first scrape is a live HTTP round-trip to
    # sbp.org.pk, and doing it inside the lifespan would hold the container short of
    # ready for as long as SBP takes to answer.
    _ecodata_stop.clear()
    _circular_schedule_stop.clear()
    # The MCP session manager's task group lives exactly as long as the app.
    mcp_context = mcp_lifespan()
    await mcp_context.__aenter__()
    ecodata_thread = threading.Thread(
        target=_ecodata_refresh_loop, name="ecodata-refresh", daemon=True
    )
    ecodata_thread.start()
    circular_schedule_thread = threading.Thread(
        target=_circular_schedule_loop, name="circular-sync-schedule", daemon=True
    )
    circular_schedule_thread.start()
    _trace_prune_stop.clear()
    threading.Thread(target=_trace_prune_loop, name="trace-prune", daemon=True).start()
    try:
        yield
    finally:
        # Signalled rather than left to the daemon flag, so a reload in development does
        # not leave a scraper running against a database the next process owns.
        _ecodata_stop.set()
        _circular_schedule_stop.set()
        _trace_prune_stop.set()
        if chat_runs.active():
            await run_in_threadpool(chat_runs.stop_all)
        ecodata_thread.join(timeout=5)
        circular_schedule_thread.join(timeout=5)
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


def _register_router(router) -> None:
    _bind_dependency_overrides(router.routes)
    app.router.routes.extend(router.routes)
    app.router._mark_routes_changed()


# Register literal circular and law paths before their parameterized detail routes.
# Those two routers are registered alongside the remaining routes below.
for router in (
    admin_router,
    migration_router,
    debug_router,
    auth_router,
    settings_router,
    workspaces_router,
    chat_router,
    values_router,
    exports_router,
    documents_router,
    ecodata_router,
):
    _register_router(router)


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
        else {"error": (detail.get("message") if isinstance(detail, dict) else None)
              or "The request could not be completed.", "detail": detail}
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
        # Underscored keys stay in the cache: the console unions these with the gap
        # queue, so a circular known both ways is counted once.
        "_missing_ids": [item["id"] for item in missing],
        # A page with nothing we hold means there is more behind it.
        "_more": bool(listing_rows) and len(missing) == len(listing_rows),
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


def _new_on_sbp(db: Session) -> dict:
    """What pressing Download would fetch: the newest listing page plus known gaps."""
    remote = _remote_circular_check_status()
    with _REMOTE_CIRCULAR_CHECK_LOCK:
        cache = dict(_REMOTE_CIRCULAR_CHECK_CACHE or {})
    known = {identity for (identity,) in mirror_jobs.open_gaps(db).with_entities(MirrorGap.id)}
    skipped = {identity for (identity,) in db.query(MirrorGap.id).filter_by(status="skipped")}
    listed = set(cache.get("_missing_ids", [])) - skipped
    if listed:
        # The check is cached, and circulars may have been stored since.
        listed -= {identity for (identity,) in db.query(Circular.id).filter(Circular.id.in_(listed))}
    return {
        "state": {"checking": "checking", "error": "error"}.get(remote["remote_check_status"], "ok"),
        "checked_at": remote["remote_checked_at"],
        "error": remote["remote_error"],
        "count": len(listed | known),
        "more": bool(cache.get("_more") and listed),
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
        "include_gaps": bool(data.get("include_gaps", False)),
        "llm_features": [feature for feature in SYNC_GENERATION_FEATURES if feature in llm_features],
    }


def _run_circular_sync(job_id: str, options: dict) -> None:
    db = SessionLocal()
    cancel = mirror_jobs.cancel_event(job_id)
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

        def step(done: int, total: int) -> bool:
            if done == 0 or time.monotonic() - reported[0] >= 1:
                mirror_jobs.report_progress(job_id, SessionLocal, stage="ai", done=done, total=total)
                reported[0] = time.monotonic()
            return not cancel.is_set()

        reported = [0.0]
        generation = (run_sync_generation(result.get("circular_ids", []), llm_features, step)
                      if llm_features and not cancel.is_set() else None)

        job = db.query(SyncStatus).filter(SyncStatus.job_id == job_id).first()
        if not job:
            return
        job.status = "cancelled" if cancel.is_set() else "success"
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
            cancelled = isinstance(exc, Cancelled)
            job.status = "cancelled" if cancelled else "failed"
            job.completed_at = datetime.utcnow()
            job.error = None if cancelled else str(exc)
            db.commit()
        _clear_remote_circular_check_cache()
    finally:
        db.close()
        mirror_jobs.release(job_id)
        _CIRCULAR_SYNC_LOCK.release()


class CircularSyncBusy(Exception):
    """Another job holds the process-wide circular lock."""


class CircularSyncNotQueued(Exception):
    """The run could not be recorded, so it was never started."""


def _launch_circular_sync(db: Session, options: dict, *, trigger: str | None = None) -> dict:
    """Record a circular sync and start it on its own thread. Returns its status payload.

    The one way a sync starts in this process, shared by the route and the daily
    schedule so the two cannot drift into different jobs. `trigger` is only written to
    the run's stored parameters, where the Jobs tab can tell an unattended run from a pressed
    button; it never reaches the scraper.
    """
    if not _CIRCULAR_SYNC_LOCK.acquire(blocking=False):
        raise CircularSyncBusy()

    job = SyncStatus(
        job_id=str(uuid.uuid4()),
        kind="circulars",
        status="queued",
        started_at=datetime.utcnow(),
        parameters=json.dumps({**options, "trigger": trigger} if trigger else options),
    )
    try:
        mirror_jobs.preflight(db)
        db.add(job)
        db.commit()
        db.refresh(job)
        job_id = job.job_id
        payload = _sync_status_payload(job, _latest_successful_sync(db))
        db.close()
    except Exception as exc:
        db.rollback()
        _CIRCULAR_SYNC_LOCK.release()
        raise CircularSyncNotQueued(str(exc)) from exc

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
    return payload


# How often the schedule looks at the clock. Polled rather than slept through in one
# wait, because a wait does not advance while the host is suspended or its clock is set.
CIRCULAR_SCHEDULE_POLL_SECONDS = 60
# When another corpus job is in the way, how long before the day's sync is tried again.
CIRCULAR_SCHEDULE_RETRY_SECONDS = 600

_circular_schedule_stop = threading.Event()
_trace_prune_stop = threading.Event()
TRACE_PRUNE_FIRST_SECONDS = 60
TRACE_PRUNE_SECONDS = 24 * 60 * 60


def _start_scheduled_circular_sync() -> bool:
    """Start the day's sync with the sidebar button's options.

    The LLM runs only when an administrator has switched it on for the schedule. Returns whether it started; `False` means maintenance or another corpus job is in the
    way and it is worth trying again shortly.
    """
    with maintenance.background() as allowed:
        if not allowed:
            return False
        features = list(SYNC_GENERATION_FEATURES) if _saved_schedule().run_ai else []
        with SessionLocal() as db:
            try:
                _launch_circular_sync(
                    db, _sync_options_from_payload({"llm_features": features}), trigger="schedule")
            except CircularSyncBusy:
                return False
    return True


def _saved_schedule() -> Schedule:
    with AppSessionLocal() as app_db:
        return load_schedule(app_db)


def _trace_prune_loop() -> None:
    """Prune recorded AI requests a minute after starting, then once a day."""
    wait = TRACE_PRUNE_FIRST_SECONDS
    while not _trace_prune_stop.wait(wait):
        wait = TRACE_PRUNE_SECONDS
        try:
            pruned = prune_traces()
            if any(pruned.values()):
                logging.info("Pruned AI request traces: %s", pruned)
        except Exception:
            logging.exception("AI request traces could not be pruned")


def _circular_schedule_loop() -> None:
    """The daily circular sync. A day missed while the server was down is not made up:
    the next run is incremental and picks up whatever was published meanwhile.

    The time is re-read on every look at the clock, so a change made in the console takes
    effect without a restart; a new time counts from now, never retroactively."""
    at = _saved_schedule().at
    due = next_circular_sync(at) if at else None
    while not _circular_schedule_stop.wait(CIRCULAR_SCHEDULE_POLL_SECONDS):
        try:
            configured = _saved_schedule().at
        except Exception:
            logging.exception("Could not read the sync schedule; keeping the last one")
            configured = at
        if configured != at:
            at, due = configured, next_circular_sync(configured) if configured else None
        if due is None or datetime.now(PAKISTAN_TIME) < due:
            continue
        try:
            while not _start_scheduled_circular_sync():
                logging.info("Scheduled circular sync is waiting for another corpus job.")
                if _circular_schedule_stop.wait(CIRCULAR_SCHEDULE_RETRY_SECONDS):
                    return
        except Exception:
            # One bad day must not kill the scheduler.
            logging.exception("Scheduled circular sync could not start")
        due = next_circular_sync(at)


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


def _refresh_economic_data(db: Session) -> None:
    """One tick: the publication list, the homepage rates, and EasyData when it is due.

    Each on its own, so SBP redesigning one page does not stop the other two, and none of
    them raises, so no failure ends the scheduler.
    """
    for name, refresh in (
        ("publication list", refresh_ecodata_index),
        ("homepage rates", refresh_homepage_rates),
        ("EasyData series", _refresh_easydata),
    ):
        try:
            refresh(db)
        except easydata.EasyDataError as error:
            # Worded for the operator and shown in the console; a stack trace adds nothing.
            logging.warning("EasyData was not updated: %s", error)
        except Exception:
            db.rollback()
            logging.exception("Scheduled refresh of the %s failed", name)


def _refresh_easydata(db: Session) -> None:
    with AppSessionLocal() as app_db:
        if easydata.is_configured(app_db) and easydata.is_due(app_db):
            easydata.sync(db, app_db, stop=_ecodata_stop)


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
                    _refresh_economic_data(session)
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
    try:
        rates = refresh_homepage_rates(db)
    except Exception:
        logging.exception("The homepage rates could not be read")
        return JSONResponse(
            {"error": "The publication list was updated, but SBP's homepage rates could not be read."},
            status_code=502,
        )
    return {"ok": True, "entries": db.query(EcoDataEntry).count(), "rates": rates}


@app.get("/api/ecodata/pdf_summary")
def get_pdf_summary(url: str, db: Session = Depends(get_db)):
    if not is_summarizable(url):
        return {"error": "This document is not configured for summarization."}
    try:
        summary = summarize_pdf(url, db)
        return {"summary": summary, "url": url}
    except Exception as e:
        return {"error": str(e), "url": url}


@app.get("/api/circulars/sync/status")
def get_circular_sync_status(db: Session = Depends(get_db)):
    return _sync_status_payload(_latest_sync_status(db), _latest_successful_sync(db))


@app.post("/api/circulars/sync", dependencies=[Depends(require_admin)])
def start_circular_sync(data: dict | None = Body(default=None), db: Session = Depends(get_db)):
    try:
        options = _sync_options_from_payload(data or {})
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)

    try:
        response_payload = _launch_circular_sync(db, options)
    except CircularSyncBusy:
        active = _latest_sync_status(db)
        return JSONResponse(
            {
                "error": "A circular sync is already running.",
                "sync": _sync_status_payload(active, _latest_successful_sync(db)),
            },
            status_code=409,
        )
    except CircularSyncNotQueued as exc:
        return JSONResponse({"error": str(exc)}, status_code=500)
    return JSONResponse(
        response_payload,
        status_code=202,
    )


@app.post("/api/circulars/sync/check", dependencies=[Depends(require_admin)])
def check_for_new_circulars(db: Session = Depends(get_db)):
    """Look at SBP's newest listing page again now, instead of when the cache expires."""
    _clear_remote_circular_check_cache()
    return _new_on_sbp(db)


@app.post("/api/circulars/sync/schedule", dependencies=[Depends(require_admin)])
def update_sync_schedule(time_of_day: str = Body(...), run_ai: bool = Body(...),
                         app_db: Session = Depends(get_app_db)):
    """Set the daily sync's time (`HH:MM` Pakistan time, or `off`) and whether it runs AI."""
    try:
        save_schedule(app_db, Schedule(at=parse_time(time_of_day), run_ai=run_ai))
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    return admin_console.schedule_payload(app_db)


@app.get("/api/ecodata")
def get_ecodata(series: str = "KIBOR_6M", db: Session = Depends(get_db)):
    # Retrieve ecodata for charts
    data = db.query(EcoDataSeries).filter(EcoDataSeries.name == series).order_by(EcoDataSeries.date.asc()).all()
    return [{"date": d.date.strftime("%Y-%m-%d"), "value": d.value} for d in data]


from . import circular_jobs as mirror_jobs
from .identity_aliases import resolve_id as resolve_identity_id
from .mirror import dumps as mirror_dumps, now as mirror_now
from .mirror_models import MirrorAudit, MirrorGap
from .mirror_reads import payload as mirror_payload
from .mirror_types import AuditRequest, BackfillRequest, SkipRequest


def _mirror_busy():
    with SessionLocal() as session:
        job = session.query(SyncStatus).filter(SyncStatus.status.in_(["queued", "running"])).order_by(SyncStatus.id.desc()).first()
        audit = session.query(MirrorAudit).filter(MirrorAudit.status.in_(["queued", "running"])).order_by(MirrorAudit.started_at.desc()).first()
        detail = {"code": "circular_job_busy", "message": "Another job is already running. Try again when it ends.",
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
        job.cancel_requested = 1
        job.progress = mirror_dumps({**json.loads(job.progress), "cancel_requested": True})
        db.commit()
    return {"job_id": job_id, "status": job.status}


@app.post("/api/circulars/maintenance/jobs/{job_id}/retry", dependencies=[Depends(require_admin)], status_code=202)
def retry_maintenance_job(job_id: str, db: Session = Depends(get_db)):
    """Start the job again for only the documents that failed in it."""
    job = db.query(SyncStatus).filter_by(job_id=job_id).first()
    options = json.loads(job.parameters or "{}") if job else {}
    if options.get("operation") != "maintenance":
        raise HTTPException(404, "Unknown maintenance job")
    failed = list(dict.fromkeys(item["id"] for item in json.loads(job.progress or "{}").get("items", [])
                                if item["status"] == "failed"))
    if not failed:
        raise HTTPException(409, "Nothing failed in this job.")
    return start_maintenance_job(corpus_maintenance.BatchRequest(
        action=options["action"], ids=failed, features=options.get("features", []),
        size=options.get("size", 50), delay=options.get("delay", 0.5)), db)


@app.post("/api/laws/sync", dependencies=[Depends(require_admin)], status_code=202)
def start_laws_sync(db: Session = Depends(get_db)):
    """Check SBP's laws & regulations listing for new documents and new editions."""
    return _start_laws_job(db, laws_jobs.create_laws_sync, laws_jobs.run_laws_sync)


@app.post("/api/laws/ocr", dependencies=[Depends(require_admin)], status_code=202)
def start_laws_ocr(db: Session = Depends(get_db)):
    """Have the model for scanned pages read those of every law in force."""
    return _start_laws_job(db, laws_jobs.create_laws_ocr, laws_jobs.run_laws_ocr)


def _start_laws_job(db: Session, create, run) -> dict:
    if not _CIRCULAR_SYNC_LOCK.acquire(blocking=False):
        raise _mirror_busy()
    job_id = None
    try:
        job_id = create(db).job_id
        cancel = mirror_jobs.cancel_event(job_id)

        def worker():
            try:
                with SessionLocal() as session:
                    job = session.query(SyncStatus).filter_by(job_id=job_id).one()
                    run(session, job, cancel)
            except Exception:
                logging.exception("Laws job %s failed", job_id)
            finally:
                mirror_jobs.release(job_id)
                _CIRCULAR_SYNC_LOCK.release()

        if not maintenance.start_thread(worker):
            raise ValueError("The application is in maintenance mode")
    except Exception as exc:
        db.rollback()
        if job_id:
            db.query(SyncStatus).filter_by(job_id=job_id).update(
                {"status": "failed", "error": str(exc), "completed_at": datetime.utcnow()})
            db.commit()
            mirror_jobs.release(job_id)
        _CIRCULAR_SYNC_LOCK.release()
        raise HTTPException(409, str(exc)) from exc
    return {"job_id": job_id, "status": "running"}


@app.post("/api/circulars/jobs/{job_id}/cancel", dependencies=[Depends(require_admin)], status_code=202)
def cancel_corpus_job(job_id: str, db: Session = Depends(get_db)):
    """Ask any running corpus job to stop: sync, download, repair, analysis or full check.

    Items already being worked on are finished, so the job ends shortly afterwards.
    """
    job = db.query(SyncStatus).filter_by(job_id=job_id).first()
    audit = None if job else db.get(MirrorAudit, job_id)
    if job is None and audit is None:
        raise HTTPException(404, "Unknown job")
    if (job or audit).status not in ACTIVE_SYNC_STATUSES:
        return JSONResponse({"job_id": job_id, "status": (job or audit).status}, status_code=200)
    if job and json.loads(job.parameters or "{}").get("operation") == "maintenance":
        return cancel_maintenance_job(job_id, db)
    if not mirror_jobs.cancel_job(job_id):
        raise HTTPException(409, "This job cannot be cancelled from here.")
    return {"job_id": job_id, "status": "cancelling"}


@app.post("/api/circulars/mirror/gaps/{gap_id}/requeue", dependencies=[Depends(require_admin)])
def requeue_mirror_gap(gap_id: str, db: Session = Depends(get_db)):
    return _mirror_transition(db, gap_id, "requeue")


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
            date=page_date(soup) or _extract_date(content_text) or datetime.now(),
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
    # The page was fetched just above, so what it links is what SBP publishes now.
    background_tasks.add_task(_lazy_index_circular, circular.id, prune_attachments=True)
    return _circular_summary(circular)


_register_router(circulars_router)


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


async def _json_object(request: Request) -> dict:
    """Read the request asynchronously before dispatching ORM work to a worker."""
    try:
        data = await request.json()
    except ValueError as exc:
        raise HTTPException(400, "A JSON request body is required.") from exc
    if not isinstance(data, dict):
        raise HTTPException(400, "The request body must be a JSON object.")
    return data


@app.post("/api/circulars/{circular_id}/generate", dependencies=[Depends(require_admin)])
def generate_circular_intelligence(
    circular_id: str,
    background_tasks: BackgroundTasks,
    data: dict = Depends(_json_object),
    db: Session = Depends(get_db),
):
    if _CIRCULAR_SYNC_LOCK.locked():
        return JSONResponse({"error": "A corpus operation is running. Start analysis after it finishes."}, status_code=409)
    circular_id = resolve_identity_id(db, circular_id)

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


@app.get("/api/sbp_news")
def get_sbp_news(db: Session = Depends(get_db)):
    try:
        return scrape_sbp_news(db)
    except Exception as e:
        return {"press_releases": [], "whats_new": [], "error": str(e)}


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
def resolve_law_upload(data: dict = Depends(_json_object), db: Session = Depends(get_db)):
    """What a title would attach to, so the form can preview it before committing.

    An admin should choose to attach an Act's text to SBP's existing listing row, not
    discover after the fact that it happened.
    """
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


_register_router(laws_router)


@app.post("/api/laws/{document_id}/generate", dependencies=[Depends(require_admin)])
def generate_law_intelligence(
    document_id: str,
    background_tasks: BackgroundTasks,
    data: dict = Depends(_json_object),
    db: Session = Depends(get_db),
):
    """Queue AI analysis for one law/regulation. Mirrors the circular endpoint."""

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


# --- Chat Feature ---

@app.get("/chat")
async def chat_page():
    return spa_index_response()


@app.get("/chat/{path:path}")
async def chat_spa_fallback(path: str):
    """Conversations are addressable (/chat/<session id>), so a reload or a
    pasted link has to land on the SPA rather than a 404."""
    return spa_index_response()
