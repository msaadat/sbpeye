"""Locate and cache law editions, attachments and linked documents."""

from pathlib import Path

from sqlalchemy.orm import Session

from ..env import CIRCULAR_FILES_DIR, LAWS_ARCHIVE_DIR, PROJECT_ROOT
from ..models import Attachment, CachedDocument, Circular, RegDocumentVersion
from ..retrieval.lexical import index_circular_fts
from ..scraper.circulars import download_attachment, process_attachment
from ..scraper.laws import download_law_file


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


def ingest_attachment(db: Session, circular: Circular, info: dict, *, force_download: bool) -> Attachment:
    """Publish a single new or explicitly refreshed attachment outside a sync batch."""
    document = process_attachment(db, circular, info, force_download=force_download)
    db.expire(circular, ["attachments"])
    index_circular_fts(db, circular)
    return document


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
            document = ingest_attachment(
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
