"""What the admin console shows: a summary, a circular list and one list of jobs.

Reads only. The four screens used to download the whole corpus assessment and three
differently-shaped job lists, and count them in the browser; the counting is done here so
a number on Home and the list behind it come from the same rule.
"""

import json
import os
import threading
import time
from datetime import datetime
from weakref import WeakKeyDictionary

from sqlalchemy import func
from sqlalchemy.orm import Session

from . import circular_jobs
from .admin_maintenance import assess, eligible
from .circular_ai import GENERATION_FEATURES, SYNC_GENERATION_FEATURES
from .intelligence.providers import AIConfig
from .mirror_models import MirrorAttempt, MirrorAudit, MirrorGap
from .models import AIGenerationJob, Circular, RegDocument, SyncStatus
from .ocr import laws_with_unread_pages
from .sync_schedule import format_time, load_schedule, next_circular_sync

ACTIVE = ("queued", "running")

# One rule per filter, used for the count on Home and for the rows in Content.
FILTERS = {
    "attachments": lambda row: eligible(row, "attachments"),
    "search": lambda row: eligible(row, "index") or row["index_blocked"],
    "body": lambda row: eligible(row, "body"),
    "scans": lambda row: eligible(row, "ocr"),
    "no_summary": lambda row: eligible(row, "ai", ["summary"]),
}


def _utc(value: datetime | None) -> str | None:
    return value.isoformat() if isinstance(value, datetime) else None


def _json(raw: str | None) -> dict:
    try:
        value = json.loads(raw or "{}")
    except json.JSONDecodeError:
        return {}
    return value if isinstance(value, dict) else {}


def schedule_payload(app_db: Session) -> dict:
    schedule = load_schedule(app_db)
    due = next_circular_sync(schedule.at) if schedule.at else None
    return {"time_of_day": format_time(schedule.at), "run_ai": schedule.run_ai,
            "next_run": due.isoformat() if due else None}


# ---------------------------------------------------------------------------- home


# Keep a single compact snapshot per corpus. Never cache ORM objects, file
# contents or audit results. Job selection and verification always read live data.
_SNAPSHOT_SECONDS = 30
_snapshots = WeakKeyDictionary()
_snapshot_lock = threading.Lock()


def _revision(db):
    from .database import collection, embedding_config
    from .inventory.fingerprint import embedding_fingerprint

    connection = db.connection()
    driver = connection.connection.driver_connection
    if driver.in_transaction:
        return None  # Never publish a caller's uncommitted changes.
    path = connection.engine.url.database
    if not path or path == ":memory:":
        revision = (id(driver), driver.total_changes)
    else:
        # A WAL commit usually leaves the main file untouched. Watch both
        # files so CLI writes and checkpoints invalidate the snapshot too.
        def stamp(filename):
            try:
                stat = os.stat(filename)
                return stat.st_ino, stat.st_size, stat.st_mtime_ns
            except FileNotFoundError:
                return None
        revision = stamp(path), stamp(path + "-wal")
    return revision, collection.count(), embedding_fingerprint(embedding_config)


def _build_snapshot(db):
    rows = assess(db)
    counts = {name: sum(1 for row in rows if rule(row)) for name, rule in FILTERS.items()}
    try:
        circular_jobs.preflight(db)
        blocked = None
    except ValueError as exc:
        blocked = str(exc)
    return {
        "rows": [_circular_row(row) for row in rows],
        "counts": counts,
        "departments": sorted({row["department"] for row in rows if row["department"]}),
        "scanned_pages": sum(row["scanned_pages"] for row in rows),
        "scanned_laws": len(laws_with_unread_pages(db)),
        "index_blocked": any(row["index_blocked"] for row in rows),
        "blocked": blocked,
        "ai_missing": {feature: sum(1 for row in rows if eligible(row, "ai", [feature]))
                       for feature in SYNC_GENERATION_FEATURES},
    }


def _snapshot(db):
    # Serialize rebuilds so simultaneous Home and Content requests share one walk.
    with _snapshot_lock:
        engine = db.get_bind()
        key = _revision(db)
        cached = _snapshots.get(engine)
        if key is not None and cached and cached[0] == key and time.monotonic() < cached[1]:
            return cached[2]
        snapshot = _build_snapshot(db)
        if key is not None and key == _revision(db):
            _snapshots[engine] = key, time.monotonic() + _SNAPSHOT_SECONDS, snapshot
        return snapshot


def summary(db: Session, app_db: Session) -> dict:
    from .database import collection

    snapshot = _snapshot(db)
    counts = snapshot["counts"]
    search_state = ("different_model" if snapshot["index_blocked"] else
                    "empty" if counts["search"] and collection.count() == 0 else "outdated")
    last_full = db.query(MirrorAudit).filter(MirrorAudit.status == "success").order_by(
        MirrorAudit.started_at.desc()).first()
    return {
        "circulars": len(snapshot["rows"]),
        "laws": db.query(func.count(RegDocument.id)).filter(
            RegDocument.parent_id.is_(None), RegDocument.delisted_at.is_(None)).scalar() or 0,
        "problems": counts,
        "scanned_pages": snapshot["scanned_pages"],
        "scanned_laws": snapshot["scanned_laws"],
        "ocr_ready": bool((AIConfig.from_db(app_db) or AIConfig.from_env()).ocr_model),
        "search_state": search_state,
        # Jobs refuse to start while pre-migration ids remain, whatever else is wrong.
        "blocked": snapshot["blocked"],
        "ai_missing": snapshot["ai_missing"],
        "last_full_check": _utc(last_full.completed_at) if last_full else None,
        "failed_downloads": db.query(func.count(MirrorGap.id)).filter(
            MirrorGap.eligible.is_(True), MirrorGap.status == "failed").scalar() or 0,
        "schedule": schedule_payload(app_db),
    }


# ------------------------------------------------------------------------- content


def circular_list(db: Session, *, show: str = "all", q: str = "", department: str = "",
                  page: int = 1, per_page: int = 25) -> dict:
    snapshot = _snapshot(db)
    rows = snapshot["rows"]
    counts = {"all": len(rows), **snapshot["counts"]}
    if show == "no_summary":
        rows = [row for row in rows if eligible(row, "ai", ["summary"])]
    elif show != "all":
        rows = [row for row in rows if show in row["problems"]]
    if department:
        rows = [row for row in rows if row["department"] == department]
    words = q.lower().split()
    if words:
        rows = [row for row in rows
                if all(word in f"{row['reference'] or ''} {row['title'] or ''}".lower() for word in words)]
    start = (page - 1) * per_page
    return {
        "items": rows[start:start + per_page],
        "total": len(rows), "page": page, "per_page": per_page,
        "counts": counts, "departments": snapshot["departments"],
    }


def _circular_row(row: dict) -> dict:
    return {
        **{key: row[key] for key in ("id", "reference", "title", "department", "date", "url")},
        "problems": [name for name in ("body", "attachments", "search", "scans") if FILTERS[name](row)],
        "files": [{"filename": item["filename"], "state": item["state"], "error": item["error"]}
                  for item in row["files"] if item["state"] != "ready"],
        "attachments": row["attachments"],
        "scanned_pages": row["scanned_pages"],
        "ai": row["ai"],
        "ai_done": sum(1 for feature in GENERATION_FEATURES if row["ai"][feature] == "completed"),
        "ai_total": len(GENERATION_FEATURES),
    }


# ------------------------------------------------------------------------ activity


FEATURE_NAMES = {
    "summary": "summary", "tags": "tags", "checklist": "compliance checklist",
    "relationships": "links between circulars", "entities": "regulatory values",
    "consolidation": "merged requirements", "all": "all analyses",
}


def _plural(count: int, noun: str) -> str:
    return f"{count:,} {noun}{'' if count == 1 else 's'}"


def _row(**values) -> dict:
    return {"progress": None, "error": None, "failed": 0, "retry": None, "can_cancel": False, **values}


def _sync_row(job: SyncStatus) -> dict:
    options, progress = _json(job.parameters), _json(job.progress)
    operation, kind = options.get("operation"), job.kind or "circulars"
    done, failed = job.processed_count or 0, job.error_count or 0
    active = job.status in ACTIVE
    by = "Schedule" if options.get("trigger") == "schedule" else "By hand"
    base = dict(id=job.job_id or f"sync-{job.id}", status=job.status or "unknown", by=by,
                started_at=_utc(job.started_at or job.last_sync_date), completed_at=_utc(job.completed_at),
                failed=failed, error=job.error if job.status == "failed" else None)

    if operation == "maintenance":
        items = progress.get("items", [])
        title, noun, verb = {
            "attachments": ("Download attachments", "circular", "fixed"),
            "body": ("Download missing text", "circular", "fixed"),
            "index": ("Repair search", "circular", "repaired"),
            "repair": ("Fix circulars", "circular", "fixed"),
            "ai": ("AI analysis", "analysis", "written"),
            "ocr": ("Read scanned pages", "circular", "read"),
        }.get(options.get("action"), ("Repair", "circular", "fixed"))
        if active:
            done = sum(1 for item in items if item["status"] in {"completed", "failed"})
            base["progress"] = {"done": done, "total": len(items)}
        parts = [f"{done:,} of {_plural(len(items), noun) if noun != 'analysis' else f'{len(items):,} analyses'} {verb}"]
        # `error` on the row means the runner itself broke; failures inside it are counted.
        return _row(**{**base, "title": title, "result": _result(job, parts, failed, active),
                       "retry": "job" if failed and not active else None, "can_cancel": active})

    if operation == "mirror_backfill":
        total = progress.get("selected_total", 0)
        if active:
            base["progress"] = {"done": total - progress.get("remaining", total), "total": total}
        return _row(**{**base, "title": "Download missing circulars",
                       "result": _result(job, [f"{done:,} of {_plural(total, 'circular')} added"], failed, active),
                       "retry": "download" if failed and not active else None, "can_cancel": active})

    if active and progress.get("total") is not None:
        base["progress"] = {"done": progress.get("done", 0), "total": progress["total"]}
    if kind == "laws" and operation == "ocr":
        total = progress.get("total", 0)
        return _row(**{**base, "title": "Read scanned pages of laws", "can_cancel": active,
                       "result": _result(job, [f"{done:,} of {_plural(total, 'law')} read"], failed, active)})
    if kind == "laws":
        return _row(**{**base, "title": "Check SBP for law updates", "can_cancel": active,
                       "result": _result(job, [_plural(done, "new edition") if done else "No new editions"], failed, active)})
    if kind == "laws_upload":
        return _row(**{**base, "title": f"Upload: {options.get('title') or 'law'}",
                       "result": _result(job, ["Added to search" if done else "Stored, not searchable"], failed, active)})

    title = "Download new circulars"
    if active and progress.get("stage") == "ai":
        title = "AI analysis of new circulars"
    generation = options.get("generation_result") or {}
    parts = [_plural(done, "circular") + " added" if done else "No new circulars"]
    if generation.get("completed"):
        parts.append(f"{generation['completed']:,} AI analyses written")
    return _row(**{**base, "title": title, "result": _result(job, parts, failed, active),
                   "retry": "download" if failed and not active else None, "can_cancel": active})


def _result(job, parts: list[str], failed: int, active: bool) -> str:
    if active:
        return "Running" if job.status == "running" else "Starting"
    if job.status == "failed" and job.error and not job.processed_count and not failed:
        return "Did not finish"
    text = "; ".join([*parts, *([f"{failed:,} failed"] if failed else [])])
    return f"Cancelled. {text}" if job.status == "cancelled" else text


def _audit_row(audit: MirrorAudit) -> dict:
    counts = _json(audit.counts)
    active = audit.status in ACTIVE
    found = _plural(counts.get("missing", 0), "missing circular") + " found"
    result = {
        "queued": "Starting", "running": "Running", "cancelled": "Cancelled",
        "success": f"{audit.distinct_total or 0:,} listed on SBP; {found}",
        "partial": f"Some pages could not be read; {found}",
    }.get(audit.status, "Did not finish")
    return _row(id=audit.id, title="Full check of SBP", by="By hand", status=audit.status, result=result,
                started_at=_utc(audit.started_at), completed_at=_utc(audit.completed_at),
                error=(audit.error or audit.error_code) if audit.status == "failed" else None,
                progress={"done": audit.pages_completed or 0, "total": audit.pages_total or 0} if active else None,
                can_cancel=active)


def running(db: Session) -> dict | None:
    """The corpus job in progress, if any. One at a time holds the writer lock."""
    job = db.query(SyncStatus).filter(SyncStatus.status.in_(ACTIVE), func.coalesce(SyncStatus.kind, "") != "laws_upload").order_by(
        SyncStatus.id.desc()).first()
    audit = None if job else db.query(MirrorAudit).filter(
        MirrorAudit.status.in_(ACTIVE)).order_by(MirrorAudit.started_at.desc()).first()
    if not job and not audit:
        return None
    row = _sync_row(job) if job else _audit_row(audit)
    return {**row, "cancelling": bool(job and job.cancel_requested) or circular_jobs.is_cancelling(row["id"])}


def activity(db: Session, limit: int = 25) -> dict:
    """Everything that worked on the corpus, newest first, each run listed once."""
    jobs = db.query(SyncStatus).order_by(SyncStatus.id.desc()).limit(limit + 1).all()
    audits = db.query(MirrorAudit).order_by(MirrorAudit.started_at.desc()).limit(limit + 1).all()
    rows = [_sync_row(job) for job in jobs] + [_audit_row(audit) for audit in audits]
    rows += _single_analyses(db, limit + 1)
    rows.sort(key=lambda row: row["started_at"] or "", reverse=True)
    return {"items": rows[:limit], "more": len(rows) > limit}


def _single_analyses(db: Session, limit: int) -> list[dict]:
    """AI jobs started from a document's own page.

    A batch writes one of these per analysis too. Those are already counted in the
    batch's row, so any that fall inside a batch that ran the same feature are left out.
    """
    batches = []
    for job in db.query(SyncStatus.started_at, SyncStatus.completed_at, SyncStatus.parameters):
        options = _json(job.parameters)
        features = options.get("features") or options.get("llm_features")
        if features and job.started_at:
            batches.append((job.started_at, job.completed_at or datetime.max, set(features)))
    kept, offset = [], 0
    query = db.query(AIGenerationJob).order_by(AIGenerationJob.created_at.desc(), AIGenerationJob.id)
    while len(kept) < limit:
        page = query.offset(offset).limit(500).all()
        kept += [job for job in page if job.target_kind != "circular" or not any(
            start <= job.created_at <= end and job.feature in features for start, end, features in batches)]
        if len(page) < 500:
            break
        offset += 500
    kept = kept[:limit]
    labels = dict(db.query(Circular.id, func.coalesce(Circular.reference, Circular.title)).filter(
        Circular.id.in_([job.circular_id for job in kept if job.circular_id])).all())
    labels.update(db.query(RegDocument.id, RegDocument.title).filter(
        RegDocument.id.in_([job.document_id for job in kept if job.document_id])).all())
    rows = []
    for job in kept:
        target = labels.get(job.circular_id or job.document_id, "a removed document")
        rows.append(_row(
            id=job.id, by="By hand", status="success" if job.status == "succeeded" else job.status,
            title=f"AI {FEATURE_NAMES.get(job.feature, job.feature)}: {target}",
            result={"queued": "Starting", "running": "Running", "succeeded": "Written"}.get(job.status, "Did not finish"),
            started_at=_utc(job.started_at or job.created_at), completed_at=_utc(job.completed_at),
            error=job.error, failed=1 if job.status == "failed" else 0))
    return rows


def activity_failures(db: Session, job_id: str) -> list[dict] | None:
    """The documents that failed in one run and why, or None when the run is unknown."""
    job = db.query(SyncStatus).filter_by(job_id=job_id).first()
    if job is None:
        return [] if db.get(MirrorAudit, job_id) or db.get(AIGenerationJob, job_id) else None
    failures = [{"id": item["id"], "label": None, "feature": item.get("feature"), "error": item.get("error")}
                for item in _json(job.progress).get("items", []) if item["status"] == "failed"]
    labels = dict(db.query(Circular.id, func.coalesce(Circular.reference, Circular.title)).filter(
        Circular.id.in_([item["id"] for item in failures])).all())
    labels.update(db.query(RegDocument.id, RegDocument.title).filter(
        RegDocument.id.in_([item["id"] for item in failures])).all())
    for item in failures:
        item["label"] = labels.get(item["id"], item["id"])
    for attempt in db.query(MirrorAttempt).filter_by(job_id=job_id).filter(
            MirrorAttempt.outcome.in_(["failed", "interrupted"])):
        stored = _json(attempt.descriptor)
        descriptor = stored.get("descriptor", stored)
        failures.append({"id": None, "label": descriptor.get("reference") or descriptor.get("title"),
                         "feature": None, "error": attempt.error})
    details = (_json(job.parameters).get("generation_result") or {}).get("error_details", [])
    failures += [{"id": None, "label": "AI analysis", "feature": None, "error": detail} for detail in details]
    return failures


def failed_downloads(db: Session) -> list[dict]:
    rows = db.query(MirrorGap).filter(MirrorGap.eligible.is_(True), MirrorGap.status == "failed").order_by(
        MirrorGap.sort_date.desc(), MirrorGap.id).limit(200)
    result = []
    for gap in rows:
        descriptor = _json(gap.descriptor)
        result.append({"id": gap.id, "reference": descriptor.get("reference"), "title": descriptor.get("title"),
                       "url": descriptor.get("url"), "attempts": gap.attempts, "error": gap.last_error})
    return result
