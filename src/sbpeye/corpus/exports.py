"""Disk-backed circular exports. Workers consume immutable metadata, never ORM sessions."""

import time
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryFile
from urllib.parse import urlparse
from uuid import NAMESPACE_URL, uuid5
from zipfile import ZIP_DEFLATED, ZipFile

from sqlalchemy.orm import Session

from ..env import CIRCULAR_FILES_DIR, HTML_CACHE_DIR, PROJECT_ROOT
from ..identity_aliases import resolve_ids
from ..models import Attachment, Circular
from ..scraper.circulars import (
    HEADERS,
    _content_matches_file_type,
    _looks_like_valid_cached_page,
)
from ..scraper.http import RequestPacer, get

MAX_CIRCULARS = 100
MAX_FILES = 1000
MAX_BYTES = 256 * 1024 * 1024
MAX_SECONDS = 600
CHUNK = 64 * 1024
_pacer = RequestPacer()


@dataclass(frozen=True)
class ExportFile:
    name: str
    url: str
    cached: Path | None
    kind: str


def _unique(name, used):
    name = name.replace("\\", "_").replace("/", "_").replace("\x00", "_")
    name = name.strip(" .") or "document"
    stem, suffix = Path(name).stem, Path(name).suffix
    index = 1
    while name.casefold() in used:
        index += 1
        name = f"{stem}_{index}{suffix}"
    used.add(name.casefold())
    return name


def export_files(db: Session, ids: list[str]) -> list[ExportFile]:
    ids = resolve_ids(db, ids)
    rows = db.query(Circular.id, Circular.reference, Circular.url).filter(Circular.id.in_(ids))
    by_id = {row.id: row for row in rows}
    if len(by_id) != len(ids):
        raise ValueError("One or more selected circulars could not be found.")

    # Bound metadata reads as well as file reads. One extra row detects overflow.
    available = MAX_FILES - len(ids)
    attachments = (
        db.query(
            Attachment.id,
            Attachment.circular_id,
            Attachment.original_url,
            Attachment.filename,
            Attachment.local_path,
            Attachment.file_type,
        )
        .filter(Attachment.circular_id.in_(ids))
        .limit(max(0, available + 1))
        .all()
    )
    if len(attachments) > available:
        raise ValueError(f"Select fewer circulars. An export can contain up to {MAX_FILES} files.")
    grouped = defaultdict(list)
    for item in attachments:
        grouped[item.circular_id].append(item)
    root = CIRCULAR_FILES_DIR.resolve()
    files, references = [], set()
    for identity in ids:
        row = by_id[identity]
        ref = _unique(row.reference or row.id, references)
        url = row.url or ""
        kind = "pdf" if urlparse(url).path.lower().endswith(".pdf") else "html"
        cached = HTML_CACHE_DIR / f"{uuid5(NAMESPACE_URL, url)}.html"
        files.append(ExportFile(f"{ref}.{kind}", url, cached, kind))
        names = set()
        for item in grouped[identity]:
            name = _unique(Path(item.filename).name or item.id, names)
            path = (PROJECT_ROOT / item.local_path).resolve() if item.local_path else None
            if path and root not in path.parents:
                path = None
            files.append(
                ExportFile(f"{ref}_attachments/{name}", item.original_url, path, item.file_type)
            )
    return files


class ExportLimit(ValueError):
    pass


def _copy(chunks, output, remaining, deadline):
    total = 0
    for chunk in chunks:
        if time.monotonic() >= deadline:
            raise ExportLimit("Export timed out. Select fewer circulars.")
        total += len(chunk)
        if total > remaining:
            raise ExportLimit("Export exceeds 256 MiB. Select fewer circulars.")
        output.write(chunk)
    return total


def _valid(source, kind):
    head = source.read(16384)
    source.seek(0)
    if kind == "html":
        return _looks_like_valid_cached_page(head)
    return bool(head) and _content_matches_file_type(head, kind)


def _write_member(archive, item, remaining, deadline):
    def write(source):
        with archive.open(item.name, "w") as target:
            return _copy(iter(lambda: source.read(CHUNK), b""), target, remaining, deadline)

    if item.cached and item.cached.is_file():
        with item.cached.open("rb") as source:
            if _valid(source, item.kind):
                return write(source)

    # Stage a single remote member before opening its ZIP entry. Retried or
    # interrupted transfers cannot leave a truncated file in a successful ZIP.
    with TemporaryFile() as source:

        def consume(response, until):
            source.seek(0)
            source.truncate()
            _copy(response.iter_content(CHUNK), source, remaining, min(until, deadline))
            source.seek(0)
            if not _valid(source, item.kind):
                raise ValueError("Unexpected document type")

        get(
            item.url,
            headers=HEADERS,
            pacer=_pacer,
            stream=True,
            consume=consume,
            deadline_seconds=min(60, deadline - time.monotonic()),
        )
        return write(source)


def build_zip(files, target, progress):
    deadline = time.monotonic() + MAX_SECONDS
    remaining = MAX_BYTES
    missing = []
    with ZipFile(target, "w", ZIP_DEFLATED, compresslevel=3) as archive:
        for index, item in enumerate(files, 1):
            if time.monotonic() >= deadline:
                raise ExportLimit("Export timed out. Select fewer circulars.")
            try:
                remaining -= _write_member(archive, item, remaining, deadline)
            except ExportLimit:
                raise
            except (ValueError, OSError) as exc:
                # Never return an archive with a partially written member.
                if item.name in archive.NameToInfo:
                    raise
                missing.append(f"{item.name} ({type(exc).__name__})")
            progress(index, len(missing))
        if len(missing) == len(files):
            raise ValueError("None of the selected files could be retrieved.")
        if missing:
            archive.writestr("missing-files.txt", "\n".join(missing) + "\n")
    if target.tell() > MAX_BYTES:
        raise ExportLimit("Export exceeds 256 MiB. Select fewer circulars.")
    target.seek(0)
