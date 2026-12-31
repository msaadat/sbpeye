"""Recorded laws & regulations jobs: the sync, shared by the CLI and the console, and scans."""

import json
import threading
import time
import uuid
from datetime import datetime

from .models import RegDocument, SyncStatus
from .ocr import ProviderRefused, laws_with_unread_pages, read_law, require_model


def create_laws_sync(db, **options) -> SyncStatus:
    """Record the run before it starts, so it is auditable however it ends.

    The row is tagged `kind="laws"`: the circular sync UI filters on that, so a laws run
    never shows up as the circular sync's status (see models.circular_sync_only).
    """
    job = SyncStatus(
        job_id=str(uuid.uuid4()),
        kind="laws",
        status="running",
        started_at=datetime.utcnow(),
        parameters=json.dumps({"kind": "laws", **options}),
    )
    db.add(job)
    db.commit()
    return job


def run_laws_sync(db, job: SyncStatus | None = None, cancel: threading.Event | None = None, **options) -> dict:
    """Run a laws sync and write its outcome to `job`, which is created when not given."""
    from .scraper.laws import sync_laws

    job = job or create_laws_sync(db, **options)
    last_report = 0.0

    def step(done: int, total: int) -> bool:
        nonlocal last_report
        if cancel is not None and cancel.is_set():
            return False
        if time.monotonic() - last_report >= 1:
            job.progress = json.dumps({"done": done, "total": total})
            db.commit()
            last_report = time.monotonic()
        return True

    try:
        counts = sync_laws(db, step=step, **{**options, "doc_types": options.get("doc_types") or None})
    except Exception as exc:
        db.rollback()
        job.status = "failed"
        job.error = str(exc)
        job.completed_at = datetime.utcnow()
        db.commit()
        raise

    job.status = "cancelled" if cancel is not None and cancel.is_set() else "success"
    job.completed_at = datetime.utcnow()
    job.last_sync_date = job.completed_at
    job.processed_count = counts["new_versions"]
    job.skipped_count = counts["unchanged"] + counts["stubs"] + counts["external"]
    job.error_count = counts["errors"]
    db.commit()
    return counts


def create_laws_ocr(db) -> SyncStatus:
    """Record a run that reads the scanned pages of every law in force that has some."""
    from .ai import get_ai_client

    require_model(get_ai_client(db))
    selected = laws_with_unread_pages(db)
    if not selected:
        raise ValueError("No law has scanned pages waiting to be read.")
    job = SyncStatus(
        job_id=str(uuid.uuid4()),
        kind="laws",
        status="running",
        started_at=datetime.utcnow(),
        parameters=json.dumps({"kind": "laws", "operation": "ocr"}),
        selection=json.dumps(selected),
        progress=json.dumps({"done": 0, "total": len(selected)}),
    )
    db.add(job)
    db.commit()
    return job


def run_laws_ocr(db, job: SyncStatus, cancel: threading.Event) -> None:
    from .ai import get_ai_client

    selected = json.loads(job.selection)
    failures: list[dict] = []
    done, stopped = 0, None
    try:
        client = get_ai_client(db)
        for position, identity in enumerate(selected):
            if cancel.is_set():
                break
            try:
                read_law(db, client, db.get(RegDocument, identity))
                done += 1
            except Exception as exc:
                db.rollback()
                failures.append({"id": identity, "status": "failed", "error": str(exc)})
                if isinstance(exc, ProviderRefused):
                    stopped = str(exc)
            job.progress = json.dumps({"done": position + 1, "total": len(selected), "items": failures})
            db.commit()
            if stopped:
                break
    except Exception as exc:
        db.rollback()
        stopped = str(exc)
    job.status = ("success" if done == len(selected) else
                  "cancelled" if cancel.is_set() and not stopped else "failed")
    job.error = stopped
    job.completed_at = datetime.utcnow()
    job.processed_count, job.error_count = done, len(failures)
    db.commit()
