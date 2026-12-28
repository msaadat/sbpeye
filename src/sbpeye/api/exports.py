"""Short-lived owner-scoped ZIP jobs for the single-process server."""

import logging
from dataclasses import dataclass
from tempfile import TemporaryFile
from threading import Lock, Timer
from typing import BinaryIO
from uuid import uuid4

from fastapi import APIRouter, Depends, Form, HTTPException
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy.orm import Session

from ..auth_routes import current_user
from ..corpus.exports import CHUNK, MAX_CIRCULARS, build_zip, export_files
from ..database import get_db
from ..maintenance import maintenance
from ..models import User

router = APIRouter()
MAX_JOBS = 4
TTL_SECONDS = 600


@dataclass
class Job:
    owner: str
    total: int
    completed: int = 0
    missing: int = 0
    error: str | None = None
    archive: BinaryIO | None = None
    expiry: Timer | None = None
    claimed: bool = False

    def status(self):
        return {
            "state": "failed" if self.error else "ready" if self.archive else "running",
            "completed": self.completed,
            "total": self.total,
            "missing": self.missing,
            "error": self.error,
        }


_jobs: dict[str, Job] = {}
_lock = Lock()


def _expire(key, *, finished=False):
    with _lock:
        job = _jobs.get(key)
        # A timer may already be waiting on the lock when a download starts.
        if job is None or (job.claimed and not finished):
            return
        del _jobs[key]
        if job.expiry:
            job.expiry.cancel()
    if job.archive:
        job.archive.close()


class ArchiveResponse(StreamingResponse):
    """Keep the slot until the last chunk or disconnect, then close the file."""

    def __init__(self, key, archive):
        self.key = key
        super().__init__(
            iter(lambda: archive.read(CHUNK), b""),
            media_type="application/zip",
            headers={
                "Content-Disposition": 'attachment; filename="circulars_batch.zip"',
                "Cache-Control": "private, no-store",
            },
        )

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            _expire(self.key, finished=True)


def _run(key, job, files, *, background=False):
    def progress(done, missing):
        with _lock:
            job.completed, job.missing = done, missing

    archive = error = None
    try:
        archive = TemporaryFile()
        build_zip(files, archive, progress)
    except Exception as exc:
        if archive:
            archive.close()
        logging.exception("ZIP generation failed")
        archive = None
        error = str(exc) if isinstance(exc, ValueError) else "Could not create ZIP."
    with _lock:
        job.archive, job.error = archive, error
        if background:
            job.expiry = Timer(TTL_SECONDS, _expire, args=(key,))
            job.expiry.daemon = True
            job.expiry.start()


def _owned(key, user):
    job = _jobs.get(key)
    if job is None or job.claimed or job.owner != user.id:
        raise HTTPException(404, "Export not found or expired.")
    return job


@router.get("/api/exports/{key}/status")
def export_status(key: str, user: User = Depends(current_user)):
    with _lock:
        status = _owned(key, user).status()
    if status["state"] == "failed":
        _expire(key)
    return status


@router.get("/api/exports/{key}/download")
def download_export(key: str, user: User = Depends(current_user)):
    with _lock:
        job = _owned(key, user)
        if not job.archive:
            raise HTTPException(409, job.error or "Export is still running.")
        response = ArchiveResponse(key, job.archive)
        job.claimed = True
        if job.expiry:
            job.expiry.cancel()
        return response


@router.post("/api/circulars/batch_download")
def batch_download(
    circular_ids: list[str] = Form(...),
    background: bool = False,
    db: Session = Depends(get_db),
    user: User = Depends(current_user),
):
    """The SPA opts into polling. Existing clients can still receive the ZIP directly."""
    if len(circular_ids) > MAX_CIRCULARS:
        raise HTTPException(422, f"Select at most {MAX_CIRCULARS} circulars per export.")
    key = str(uuid4())
    job = Job(user.id, 0)
    with _lock:
        if len(_jobs) >= MAX_JOBS:
            raise HTTPException(429, "Export capacity reached. Try again shortly.")
        _jobs[key] = job
    try:
        try:
            files = export_files(db, circular_ids)
            job.total = len(files)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        finally:
            # Release the read transaction before remote transfers and streaming.
            db.close()
        if background:
            if not maintenance.start_thread(lambda: _run(key, job, files, background=True)):
                raise HTTPException(503, "Maintenance is in progress.")
            return JSONResponse({"job_id": key, "total": job.total}, status_code=202)
        _run(key, job, files)
        if job.error:
            raise HTTPException(422, job.error)
        return download_export(key, user)
    except Exception:
        _expire(key)
        raise
