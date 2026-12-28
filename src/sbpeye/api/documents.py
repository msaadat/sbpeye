"""Document resolution, cached content, PDF previews and downloads."""

from pathlib import Path
from urllib.parse import urlparse

import requests
from fastapi import APIRouter, Depends, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from sqlalchemy import func
from sqlalchemy.orm import Session

from ..corpus.files import _ensure_document_cached, ingest_attachment
from ..database import get_db
from ..identity_aliases import resolve_id as resolve_identity_id
from ..link_routing import attachment_info, is_allowed_sbp_url, normalize_sbp_url
from ..models import Attachment, CachedDocument, Circular
from ..scraper.circulars import HEADERS, attachment_id
from .serializers import _document_payload

router = APIRouter()


@router.post("/api/documents/resolve")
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
                {
                    "error": "Re-fetching a document rewrites the shared corpus and is "
                    "limited to administrators on this deployment."
                },
                status_code=403,
            )

    attachment = db.query(Attachment).filter(Attachment.id == id).first() if id else None
    standalone = (
        db.query(CachedDocument).filter(CachedDocument.id == id).first()
        if id and not attachment
        else None
    )
    if standalone:
        standalone, _ = _ensure_document_cached(db, standalone, refresh=refresh)
        payload = _document_payload(standalone)
        if not payload["cached"]:
            return JSONResponse(payload, status_code=502)
        return payload

    normalized_url = None
    if not attachment and url:
        try:
            normalized_url = normalize_sbp_url(url)
            info = attachment_info(normalized_url)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        query = db.query(Attachment).filter(
            func.lower(Attachment.original_url) == normalized_url.lower()
        )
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
        circular = (
            db.query(Circular).filter(Circular.id == circular_id).first() if circular_id else None
        )

    if not attachment and not normalized_url:
        return JSONResponse({"error": "Document not found."}, status_code=404)

    if not attachment and not circular:
        cached_document = (
            db.query(CachedDocument)
            .filter(func.lower(CachedDocument.original_url) == normalized_url.lower())
            .first()
        )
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
        attachment = ingest_attachment(db, circular, info, force_download=refresh)
    else:
        attachment, _ = _ensure_document_cached(db, attachment, refresh=refresh)

    payload = _document_payload(attachment)
    if not payload["cached"]:
        return JSONResponse(payload, status_code=502)
    return payload


@router.get("/api/documents/{attachment_id}/content")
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


@router.get("/api/pdf_preview")
def pdf_preview(url: str):
    import base64
    import io

    import pdfplumber

    if not is_allowed_sbp_url(url):
        return {"error": "Only SBP PDFs are supported."}

    try:
        resp = requests.get(url, headers=HEADERS, timeout=20)
        resp.raise_for_status()

        with pdfplumber.open(io.BytesIO(resp.content)) as pdf:
            page_count = len(pdf.pages)
            if page_count == 1:
                text = pdf.pages[0].extract_text() or ""
                return {"type": "text", "content": text.strip(), "pages": page_count}

            image = pdf.pages[0].to_image(resolution=150)
            buf = io.BytesIO()
            image.original.save(buf, format="PNG")
            b64 = base64.b64encode(buf.getvalue()).decode()
            return {"type": "image", "content": b64, "pages": page_count}
    except Exception as e:
        return {"error": str(e)}


@router.get("/api/pdf_proxy")
def pdf_proxy(url: str):
    if not is_allowed_sbp_url(url):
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
