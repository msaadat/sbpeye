"""Read-only circular assessments and durable, explicitly requested maintenance jobs.

Jobs use SyncStatus for their frozen selection and per-item outcomes. They run in
the web process under the circular writer lock; no second Chroma process is used.
"""
import json
import logging
import uuid
import threading
import time
from collections import Counter, defaultdict
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import bindparam, func, or_, text
from sqlalchemy.orm import selectinload

from .models import Circular, SyncStatus, SemanticIndexSource, AIGenerationJob
from .mirror import now, dumps
from .circular_ai import GENERATION_FEATURES, run_sync_generation
from .ocr import ProviderRefused, read_circular, require_model, unread_pages

_cancel_events = {}
_events_lock = threading.Lock()


def cancel_job(identity):
    with _events_lock:
        event = _cancel_events.get(identity)
        if event:
            event.set()


class BatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # "repair" does whichever of body, attachments and index each circular needs.
    # "ocr" sends pictures of scanned pages to a paid model, so nothing else includes it.
    action: Literal["attachments", "ai", "index", "body", "repair", "ocr"]
    # Name the documents, or leave `ids` empty and give `newest`: the server then takes
    # that many of the newest circulars the action applies to, and 0 takes all of them.
    ids: list[str] = Field(default_factory=list, max_length=10000)
    newest: int | None = Field(default=None, ge=0, le=100000)
    features: list[Literal["summary", "tags", "checklist", "relationships", "entities", "consolidation"]] = Field(default_factory=list)
    size: int = Field(default=50, ge=1, le=500)
    delay: float = Field(default=0.5, ge=0, le=10)
    source_job_id: str | None = None

    @model_validator(mode="after")
    def names_a_selection(self):
        if bool(self.ids) == (self.newest is not None):
            raise ValueError("Give either ids or newest")
        return self


def ai_done(circular, feature):
    field = {"summary": "summary", "tags": "tags", "checklist": "compliance_checklist"}.get(feature)
    return bool(getattr(circular, f"{feature}_generated_at") or (field and getattr(circular, field)))


def file_present(path):
    from .database import PROJECT_ROOT
    if not path:
        return False
    candidate = (PROJECT_ROOT / path).resolve()
    return candidate.is_relative_to(PROJECT_ROOT.resolve()) and candidate.is_file()


def attachment_state(circular):
    rows = []
    for a in circular.attachments:
        state = ("missing_file" if not file_present(a.local_path) else
                 "extraction_failed" if a.extraction_status in {"error", "failed", "pending"} else
                 "unsupported" if a.extraction_status == "unsupported" else
                 "no_text" if not (a.content_text or "").strip() else "ready")
        rows.append({"id": a.id, "filename": a.filename, "state": state, "error": a.extraction_error})
    state = ("unscanned" if circular.attachments_scanned_at is None else
             "needs_files" if any(a["state"] in {"missing_file", "extraction_failed"} for a in rows) else
             "limited" if any(a["state"] in {"unsupported", "no_text"} for a in rows) else "ready")
    return state, rows


def chain_states(db, ids=None):
    """Batch the same directed ancestry/descendant walk used by resolve_chain."""
    from .models import CircularRelationship, CircularConsolidation
    from .consolidation import CHAIN_MAX_MEMBERS, CHAIN_RELATIONSHIP_TYPES, _closure

    # A few indexed walks are cheaper than building the whole graph for one
    # document. Large selections share the adjacency lists instead.
    if ids is not None and len(ids) <= 5:
        candidates = ids
        chains = {}
        for identity in candidates:
            bases = _closure(db, {identity}, forward=False)
            chains[identity] = _closure(db, bases, forward=True)
        dates = dict(db.query(Circular.id, Circular.date).filter(
            Circular.id.in_(set().union(*chains.values()))))
        members_for = chains.__getitem__
    else:
        ancestors, descendants = defaultdict(set), defaultdict(set)
        edges = db.query(CircularRelationship.source_id, CircularRelationship.target_id).filter(
            CircularRelationship.type.in_(CHAIN_RELATIONSHIP_TYPES), CircularRelationship.target_id.isnot(None))
        for source, target in edges:
            ancestors[source].add(target)
            descendants[target].add(source)
        candidates = set(ancestors) | set(descendants)
        if ids is not None:
            candidates.intersection_update(ids)
        if not candidates:
            return {}
        dates = dict(db.query(Circular.id, Circular.date))

        def closure(seen, edges):
            frontier = set(seen)
            while frontier and len(seen) <= CHAIN_MAX_MEMBERS:
                frontier = set().union(*(edges.get(i, set()) for i in frontier)) - seen
                seen |= frontier
            return seen
        def members_for(identity):
            return closure(closure({identity}, ancestors), descendants)

    query = db.query(CircularConsolidation.chain_id, CircularConsolidation.member_ids,
                     CircularConsolidation.stale)
    if ids is not None:
        query = query.filter(CircularConsolidation.chain_id.in_(candidates))
    saved = {c.chain_id: c for c in query}

    states = {}
    for identity in candidates:
        members = members_for(identity)
        members.intersection_update(dates)
        if len(members) < 2 or identity not in members:
            continue
        first = (dates[identity] or datetime.min, identity)
        if any((dates[i] or datetime.min, i) < first for i in members):
            continue
        ordered = sorted(members, key=lambda i: (dates[i] or datetime.min, i))
        saved_chain = saved.get(identity)
        states[identity] = ("blocked" if len(ordered) > CHAIN_MAX_MEMBERS else
                            "completed" if saved_chain and not saved_chain.stale and json.loads(saved_chain.member_ids) == ordered else "missing")
    return states


def _held_sources(collection, claimed):
    """Which sources really have entries, or None when the ledger can be believed.

    The ledger outlives the store it describes: restore a database without its Chroma
    directory and every row still reads "indexed", including after the first repair has put
    two circulars back. Comparing totals is cheap, so the ids are read only when the store
    holds fewer entries than the ledger claims.
    """
    total = collection.count()
    if total >= claimed:
        return None
    from .vector_store import pages
    held = set()
    for page in pages(collection, limit=20_000, include=[]):
        held.update(key.rsplit("__chunk_", 1)[0] for key in page["ids"])
    return held


def _incompatible(db, fingerprint):
    # This safety check is global even for a repair of just one source.
    # Two indexed ranges skip the entire run of matching fingerprints.
    ledger = SemanticIndexSource
    return db.query(ledger.id).filter(
        or_((ledger.embedding_fingerprint > "") & (ledger.embedding_fingerprint < fingerprint),
            ledger.embedding_fingerprint > fingerprint)
    ).first() is not None


def _fts_rows(db, selected, verify):
    if not db.execute(text("SELECT 1 FROM sqlite_master WHERE name='circulars_fts'")).first():
        return {}
    columns = "circular_id,title,reference,body" if verify else "circular_id"
    sql = f"SELECT {columns} FROM circulars_fts"
    if selected is None:
        return {r[0]: tuple(r[1:]) for r in db.execute(text(sql))}
    # The UUID is unindexed in FTS5. A batch shares rowid hints, but writes
    # can replace rows, so validate each hit and retry misses by UUID.
    hints = db.info.get("maintenance_fts_rowids", {})
    rowids = [hints[i] for i in selected if i in hints]
    found = {}
    if rowids:
        stmt = text(sql + " WHERE rowid IN :ids").bindparams(bindparam("ids", expanding=True))
        found = {r[0]: tuple(r[1:]) for r in db.execute(stmt, {"ids": rowids}) if r[0] in selected}
    missing = selected.difference(found)
    if missing:
        stmt = text(sql + " WHERE circular_id IN :ids").bindparams(bindparam("ids", expanding=True))
        found.update({r[0]: tuple(r[1:]) for r in db.execute(stmt, {"ids": sorted(missing)})})
    return found


def assess(db, source_job_id=None, ids=None, verify=False, *, include_ai=True):
    from .database import embedding_config, collection
    from .inventory.fingerprint import content_hash, embedding_fingerprint, CHUNKER_VERSION
    from .checklist import prepare_index_chunks
    from .search import _fts_row
    query = db.query(Circular).options(selectinload(Circular.attachments))
    if source_job_id:
        source = db.query(SyncStatus).filter_by(job_id=source_job_id).first()
        if source is None:
            raise ValueError("Unknown source job")
        selection = json.loads(source.selection or "[]")
        selected_ids = [item if isinstance(item, str) else item["id"] for item in selection]
        query = query.filter(Circular.id.in_(selected_ids))
    if ids is not None:
        query = query.filter(Circular.id.in_(ids))
    circulars = query.order_by(Circular.date.desc(), Circular.id).all()
    if not circulars:
        return []
    selected = {c.id for c in circulars} if ids is not None or source_job_id else None
    model = SemanticIndexSource
    records = db.query(model.source_id, model.status, model.content_hash, model.chunker_version,
                       model.embedding_fingerprint, model.indexed_chunks)
    if selected is not None:
        sources = selected | {a.id for c in circulars for a in c.attachments}
        records = records.filter(model.source_id.in_(sources))
    ledger = {r.source_id: r for r in records}
    fp = embedding_fingerprint(embedding_config)
    if selected is None:
        incompatible = any(r.embedding_fingerprint and r.embedding_fingerprint != fp for r in ledger.values())
    else:
        incompatible = _incompatible(db, fp)
    held = None
    if not verify:
        if selected is None:
            claimed = sum(r.indexed_chunks or 0 for r in ledger.values() if r.status == "indexed")
        else:
            claimed = db.query(func.sum(model.indexed_chunks)).filter(model.status == "indexed").scalar() or 0
        held = _held_sources(collection, claimed)
    stored = None
    if verify:
        from .vector_store import circular_store
        collection = circular_store(collection)
        stored = {}
        def retain(page):
            for key, value in zip(page["ids"], page["documents"]):
                stored.setdefault(key.rsplit("__chunk_", 1)[0], {})[key] = value
        if len(circulars) <= 50:
            for circular in circulars:
                retain(collection.get(where={"circular_id": circular.id}, include=["documents"]))
        else:
            offset = 0
            while True:
                page = collection.get(limit=5000, offset=offset, include=["documents"])
                if not page["ids"]:
                    break
                retain(page)
                offset += len(page["ids"])
    fts = _fts_rows(db, selected, verify)
    latest = {}
    if include_ai:
        job = AIGenerationJob
        jobs = db.query(job.circular_id, job.feature, job.status).filter(job.circular_id.isnot(None))
        if selected is not None:
            jobs = jobs.filter(job.circular_id.in_(selected))
        latest = {(j.circular_id, j.feature): j for j in jobs.order_by(job.created_at)}
        consolidations = chain_states(db, selected)
    result = []
    for c in circulars:
        attachments, details = attachment_state(c)
        ai = {}
        if include_ai:
            for feature in GENERATION_FEATURES:
                job = latest.get((c.id, feature))
                ai[feature] = ("running" if job and job.status in {"queued", "running"} else
                               "completed" if ai_done(c, feature) else
                               "blocked" if not (c.content_text or "").strip() else
                               "failed" if job and job.status == "failed" else "missing")
            ai["consolidation"] = consolidations.get(c.id, "not_applicable")
        sources = [(c.id, c.content_text or "", "Circular body")]
        sources += [(a.id, a.content_text or "", a.filename) for a in c.attachments]
        vectors = []
        for identity, body, label in sources:
            record = ledger.get(identity)
            state = "blocked" if not body.strip() else "recorded"
            if body.strip():
                # "empty" is as finished as "indexed": a scanned file extracts to page markers
                # and no words, so there is nothing to embed however often it is repaired.
                if not record or record.status not in {"indexed", "empty"}:
                    state = "missing" if not record else "stale"
                elif (record.content_hash != content_hash(body) or record.chunker_version != CHUNKER_VERSION
                      or record.embedding_fingerprint != fp):
                    state = "stale"
                elif record.status == "indexed" and held is not None and identity not in held:
                    state = "missing"
                elif stored is not None:
                    from .scraper.circulars import circular_document, attachment_document
                    document = (circular_document(c) if identity == c.id else
                                attachment_document(next(a for a in c.attachments if a.id == identity)))
                    document["text"] = body
                    expected = {f"{identity}__chunk_{i}": chunk["text"] for i, chunk in enumerate(prepare_index_chunks(document))}
                    actual = stored.get(identity, {})
                    state = "verified" if expected == actual else "stale"
            vectors.append({"id": identity, "label": label, "state": state})
        keyword = "missing" if c.id not in fts else "recorded"
        if verify and c.id in fts:
            keyword = "verified" if fts[c.id] == _fts_row(c) else "stale"
        held_files = {item["id"] for item in details if item["state"] == "ready"}
        result.append({"id": c.id, "reference": c.reference, "title": c.title,
                       "scanned_pages": sum(len(unread_pages(a)) for a in c.attachments if a.id in held_files),
                       "department": c.department, "year": c.date.year if c.date else None,
                       "date": c.date.date().isoformat() if c.date else None, "url": c.url,
                       "body": "ready" if (c.content_text or "").strip() else "missing",
                       "attachments": attachments, "files": details, "ai": ai,
                       "keyword": keyword, "vectors": vectors,
                       "index_blocked": incompatible})
    return result


REPAIRS = ("body", "attachments", "index")


def eligible(row, action, features=()):
    if action == "repair":
        return any(eligible(row, step) for step in REPAIRS)
    if action == "body":
        return row["body"] == "missing"
    if action == "attachments":
        return row["attachments"] in {"unscanned", "needs_files"}
    if action == "ocr":
        return row["scanned_pages"] > 0
    if action == "ai":
        return any(row["ai"].get(f) in {"missing", "failed"} for f in features)
    return not row["index_blocked"] and (row["keyword"] in {"missing", "stale"} or
        any(v["state"] in {"missing", "stale"} for v in row["vectors"]))


def create_job(db, request):
    from .circular_jobs import preflight
    preflight(db)
    if request.action == "ai" and not request.features:
        raise ValueError("Select at least one AI feature")
    if request.action == "ocr":
        from .ai import get_ai_client
        require_model(get_ai_client(db))
    ids = request.ids
    if request.newest is not None:
        # Assessed without `verify`, which is what the console's counts are made from.
        rows = [r for r in assess(db, include_ai=request.action == "ai")
                if eligible(r, request.action, request.features)]
        if request.newest:
            rows = rows[:request.newest]
        ids = [r["id"] for r in rows]
    if db.query(AIGenerationJob.id).filter(AIGenerationJob.circular_id.in_(ids),
            AIGenerationJob.status.in_(["queued", "running"])).first():
        raise ValueError("Analysis is already running for a selected circular. Wait for it to finish.")
    if request.newest is None or request.action == "index":
        rows = assess(db, ids=ids, verify=request.action == "index", include_ai=request.action == "ai")
    if request.action != "ai" and any(r["index_blocked"] for r in rows):
        raise ValueError("Embedding configuration differs from the stored index. Resolve it before work that writes vectors.")
    selected = [r["id"] for r in rows if eligible(r, request.action, request.features)]
    if not selected:
        raise ValueError("No eligible documents remain in this selection")
    identity = str(uuid.uuid4())
    items = [{"id": i, "status": "pending"} for i in selected]
    if request.action == "ai":
        from .circular_ai import SYNC_GENERATION_FEATURES
        by_id = {row["id"]: row for row in rows}
        items = [{"id": i, "feature": feature, "status": "pending"}
                 for feature in SYNC_GENERATION_FEATURES if feature in request.features
                 for i in selected if by_id[i]["ai"].get(feature) in {"missing", "failed"}]
    job = SyncStatus(job_id=identity, kind="circulars", status="queued", started_at=now(),
                     parameters=dumps({**request.model_dump(exclude={"ids"}), "operation": "maintenance"}),
                     selection=dumps(selected), progress=dumps({"items": items, "cancel_requested": False}))
    db.add(job)
    db.commit()
    with _events_lock:
        _cancel_events[identity] = threading.Event()
    return job


def perform(db, identity, action, features):
    from .scraper.circulars import fetch_attachments_for_circular, vectorize_attachments, _index_circular, vectorize_attachment
    from .search import index_circular_fts
    circular = db.get(Circular, identity)
    if circular is None:
        raise ValueError("Circular no longer present")
    if action == "repair":
        # In this order: text and files that arrive are what the index is then checked against.
        if not (circular.content_text or "").strip():
            perform(db, identity, "body", features)
        if attachment_state(circular)[0] in {"unscanned", "needs_files"}:
            perform(db, identity, "attachments", features)
        perform(db, identity, "index", features)
        return
    if action == "body":
        from .scraper.circulars import process_circular
        process_circular(db, title=circular.title, url=circular.url,
                         reference=circular.reference or "", department=circular.department or "Unknown",
                         force_fetch=True, include_attachments=False)
        return
    if action == "ocr":
        from .ai import get_ai_client
        read_circular(db, get_ai_client(db), circular)
        return
    if action == "ai":
        db.close()
        result = run_sync_generation([identity], features)
        if result["errors"]:
            raise RuntimeError("; ".join(result["error_details"]))
        return
    if action == "attachments":
        from .scraper.circulars import fetch_page_cached, process_attachment
        from .scraper.http import Cancelled
        # The saved page may predate SBP renaming an annexure, and retrying its links
        # can then only fail. Without a fresh page there is still the saved one to work
        # from, but not to remove anything by.
        try:
            fetch_page_cached(circular.url, force=True)
            fresh = True
        except Cancelled:
            raise
        except Exception:
            logging.warning("Using the saved page for %s: it could not be re-fetched", circular.url, exc_info=True)
            fresh = False
        try:
            fetch_attachments_for_circular(db, circular, prune_attachments=fresh)
            db.expire(circular, ["attachments"])
            for attachment in circular.attachments:
                if (not file_present(attachment.local_path) or
                        attachment.extraction_status in {"pending", "error", "failed"}):
                    process_attachment(db, circular, {"id": attachment.id,
                        "url": attachment.original_url, "filename": attachment.filename,
                        "file_type": attachment.file_type})
        finally:
            index_circular_fts(db, circular)
        db.expire(circular, ["attachments"])
        vectorize_attachments(db, circular)
        state, files = attachment_state(circular)
        if state == "needs_files":
            raise RuntimeError("Some attachments could not be downloaded or extracted")
        if any((a.content_text or "").strip() and not a.is_vectorized for a in circular.attachments):
            raise RuntimeError("Attachment text saved but vector indexing failed")
        return
    row = assess(db, ids=[identity], verify=True, include_ai=False)[0]
    if row["index_blocked"]:
        raise ValueError("Embedding configuration differs from the stored index; a full rebuild is required")
    if not eligible(row, "index"):
        return
    if row["keyword"] in {"missing", "stale"}:
        index_circular_fts(db, circular)
    for source in row["vectors"]:
        if source["state"] not in {"missing", "stale"}:
            continue
        ok = (_index_circular(circular, db=db) if source["id"] == circular.id else
              vectorize_attachment(db, next(a for a in circular.attachments if a.id == source["id"]), refresh_fts=False))
        if not ok:
            raise RuntimeError(f"Index repair failed: {source['label']}")
    checked = assess(db, ids=[identity], verify=True, include_ai=False)[0]
    if eligible(checked, "index"):
        raise RuntimeError("Index verification still reports outstanding work")


def run_job(identity, factory):
    from .scraper.http import RequestPacer, http_job
    with factory() as db:
        job = db.query(SyncStatus).filter_by(job_id=identity).one()
        options = json.loads(job.parameters)
        initial = json.loads(job.progress)
        items = initial["items"]
        rowids = {}
        if options["action"] in {"index", "repair"} and db.execute(
            text("SELECT 1 FROM sqlite_master WHERE name='circulars_fts'")
        ).first():
            rowids = dict(db.execute(text("SELECT circular_id, rowid FROM circulars_fts")).all())
        job.status = "running"
        db.commit()
    # Outcomes are rewritten as one document, so a batch of thousands saves about once a
    # second rather than twice per item. A crash loses at most that second of bookkeeping,
    # and what was finished in it is skipped as already done when the batch is retried.
    last_save = 0.0

    def save(batch):
        nonlocal last_save
        if time.monotonic() - last_save < 1:
            return
        with factory() as db:
            db.query(SyncStatus).filter_by(job_id=identity).update({
                SyncStatus.progress: dumps({"items": items, "batch": batch, "cancel_requested": cancel.is_set()})
            }, synchronize_session=False)
            db.commit()
        last_save = time.monotonic()

    pacer = RequestPacer(options["delay"])
    stopped = None
    with _events_lock:
        cancel = _cancel_events.setdefault(identity, threading.Event())
    try:
        # Keep legacy requests and the in-process event. A cancellation from
        # another process only needs a scalar read, independent of batch size.
        if initial.get("cancel_requested"):
            cancel.set()
        for offset, item in enumerate(items):
            if cancel.is_set():
                break
            with factory() as db:
                if db.query(SyncStatus.cancel_requested).filter_by(job_id=identity).scalar():
                    cancel.set()
                    break
            item["status"] = "running"
            save(offset // options["size"] + 1)
            try:
                with factory() as db, http_job(pacer):
                    db.info["maintenance_fts_rowids"] = rowids
                    perform(db, item["id"], options["action"], [item["feature"]] if item.get("feature") else options["features"])
                item["status"] = "completed"
            except Exception as exc:
                item["status"], item["error"] = "failed", str(exc)
                if isinstance(exc, ProviderRefused):
                    # The rest would be refused too. They stay pending, and still need it.
                    stopped = str(exc)
                    break
    finally:
        with factory() as db:
            job = db.query(SyncStatus).filter_by(job_id=identity).one()
            progress = json.loads(job.progress)
            if job.cancel_requested:
                cancel.set()
            counts = Counter(i["status"] for i in items)
            job.status = ("success" if counts["completed"] == len(items) else
                          "cancelled" if cancel.is_set() else "failed")
            job.completed_at, job.error = now(), stopped
            job.processed_count, job.error_count = counts["completed"], counts["failed"]
            job.progress = dumps({**progress, "items": items, "counts": dict(counts), "cancel_requested": cancel.is_set()})
            db.commit()
        with _events_lock:
            _cancel_events.pop(identity, None)


def recover(db):
    for job in db.query(SyncStatus).filter(SyncStatus.status.in_(["queued", "running"])):
        if json.loads(job.parameters or "{}").get("operation") == "maintenance":
            progress = json.loads(job.progress or "{}")
            for item in progress.get("items", []):
                if item["status"] == "running":
                    item["status"], item["error"] = "failed", "Interrupted; verify or retry this item"
            job.progress, job.status, job.error, job.completed_at = dumps(progress), "failed", "Interrupted", now()
    db.commit()
