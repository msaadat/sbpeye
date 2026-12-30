"""One recorded laws & regulations sync, shared by the CLI and the admin console."""

import json
import threading
import time
import uuid
from datetime import datetime

from .models import SyncStatus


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
