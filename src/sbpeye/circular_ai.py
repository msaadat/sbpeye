import json
import uuid
from datetime import datetime

from sqlalchemy import or_
from sqlalchemy.orm import Session

from .ai import get_ai_client
from .database import SessionLocal
from .circular_status import LINK_ONLY_CONFIDENCE, recompute_statuses
from .link_routing import harvest_reference_links, resolve_reference_in_context
from .models import AIGenerationJob, Circular, CircularConsolidation, CircularEntity, CircularRelationship
from .llm_debug import emit_event, trace_operation


GENERATION_FEATURES = ("summary", "tags", "checklist", "relationships", "entities")
# Consolidation is a chain-level, multi-call operation, so it is a standalone
# action rather than part of "all".
GENERATION_ACTIONS = (*GENERATION_FEATURES, "consolidation", "all")
SYNC_GENERATION_FEATURES = (*GENERATION_FEATURES, "consolidation")
# What "all" actually runs. The checklist is the most expensive feature here — one LLM
# call per chunk of the circular — and is wanted far less often than the rest, so it is
# opt-in: ask for `checklist` by name to get one.
BULK_FEATURES = tuple(item for item in GENERATION_FEATURES if item != "checklist")


def _resolve_reference(
    db: Session, reference: str, current: Circular | None = None
) -> Circular | None:
    reference = reference.strip()
    if not reference:
        return None
    if current is not None:
        target = resolve_reference_in_context(db, current, reference)
        if target is not None:
            return target
    matches = db.query(Circular).filter(
        or_(
            Circular.reference.ilike(f"%{reference}%"),
            Circular.title.ilike(f"%{reference}%"),
        )
    ).limit(5).all()
    if len(matches) == 1:
        return matches[0]
    reference_lower = reference.lower()
    return next(
        (item for item in matches if item.reference and item.reference.lower() == reference_lower),
        None,
    )


def _harvest_anchor_targets(db: Session, circular: Circular) -> list[Circular]:
    """Deterministic relationship targets from the circular's pre-linked page anchors."""
    from .scraper.circulars import cached_circular_html

    html = cached_circular_html(circular)
    if not html:
        return []
    try:
        return harvest_reference_links(html, db, circular)
    except Exception:
        return []


def remove_stale_link_edges(db: Session) -> list[CircularRelationship]:
    """Delete link-only edges that the source's saved page does not support.

    Pages were once harvested whole, so a saved page that was really SBP's circulars list
    linked its circular to the thirty newest ones. An edge whose page is not saved is kept,
    because there is nothing to check it against. Returns what was deleted.
    """
    from .scraper.circulars import cached_circular_html

    edges: dict[str, list[CircularRelationship]] = {}
    for edge in db.query(CircularRelationship).filter(
        CircularRelationship.type == "clarifies",
        CircularRelationship.confidence == LINK_ONLY_CONFIDENCE,
        CircularRelationship.target_id.isnot(None),
    ):
        edges.setdefault(edge.source_id, []).append(edge)

    removed = []
    for source_id, source_edges in edges.items():
        circular = db.get(Circular, source_id)
        html = cached_circular_html(circular) if circular is not None else None
        if not html:
            continue
        linked = {target.id for target in harvest_reference_links(html, db, circular)}
        for edge in source_edges:
            if edge.target_id not in linked:
                db.delete(edge)
                removed.append(edge)
    db.flush()
    return removed


def _compute_outputs(
    client,
    circular: Circular,
    feature: str,
    progress_callback=None,
) -> dict:
    features = BULK_FEATURES if feature == "all" else (feature,)
    outputs: dict = {}
    for item in features:
        if item == "summary":
            summary = client.summarize(circular.title, circular.content_text)
            if not summary:
                raise ValueError("The model returned an empty summary.")
            outputs[item] = summary
        elif item == "tags":
            outputs[item] = client.generate_tags(circular.title, circular.content_text)
        elif item == "checklist":
            outputs[item] = client.generate_checklist(
                circular,
                progress_callback=progress_callback,
            )
        elif item == "relationships":
            outputs[item] = client.extract_relationships(
                circular.title,
                circular.reference or "",
                circular.content_text,
            )
        elif item == "entities":
            outputs[item] = client.extract_entities(
                circular,
                progress_callback=progress_callback,
            )
    return outputs


def _persist_outputs(db: Session, circular: Circular, outputs: dict, client=None) -> None:
    generated_at = datetime.utcnow()
    if "summary" in outputs:
        circular.summary = outputs["summary"]
        circular.summary_generated_at = generated_at
    if "tags" in outputs:
        circular.tags = json.dumps(outputs["tags"])
        circular.tags_generated_at = generated_at
    if "checklist" in outputs:
        circular.compliance_checklist = json.dumps(outputs["checklist"])
        circular.checklist_generated_at = generated_at
    if "relationships" in outputs:
        db.query(CircularRelationship).filter(
            CircularRelationship.source_id == circular.id
        ).delete(synchronize_session=False)
        relationships = outputs["relationships"]
        produced_target_ids: set[str] = set()
        for relationship_type in ("amends", "supersedes", "cancels", "adds_to", "clarifies"):
            for target_reference in relationships.get(relationship_type, []):
                target = _resolve_reference(db, str(target_reference), current=circular)
                if target is not None:
                    produced_target_ids.add(target.id)
                db.add(CircularRelationship(
                    source_id=circular.id,
                    target_id=target.id if target else None,
                    target_reference=str(target_reference),
                    type=relationship_type,
                ))
        # Seed any pre-linked references the model missed straight from the page anchors.
        for target in _harvest_anchor_targets(db, circular):
            if target.id in produced_target_ids:
                continue
            produced_target_ids.add(target.id)
            db.add(CircularRelationship(
                source_id=circular.id,
                target_id=target.id,
                target_reference=target.reference or target.title,
                type="clarifies",
                confidence=LINK_ONLY_CONFIDENCE,
            ))
        if client is not None:
            from .supersession import apply_blanket_supersession
            apply_blanket_supersession(db, client, circular, relationships)
        from .supersession import apply_annexure_supersession
        apply_annexure_supersession(db, circular, relationships)
        circular.relationships_generated_at = generated_at
        db.flush()
        recompute_statuses(db)
        # The amendment chain may have gained or lost a member; stored
        # consolidations touching any affected circular need regeneration.
        from .consolidation import mark_stale
        mark_stale(db, {circular.id} | produced_target_ids)
    if "entities" in outputs:
        db.query(CircularEntity).filter(
            CircularEntity.circular_id == circular.id
        ).delete(synchronize_session=False)
        for entity in outputs["entities"]:
            # Explicit rather than leaning on the column default: `subject_kind` is the
            # discriminator the values browser and the chat tool filter on, and the law
            # arm sets its own, so both writers should read the same way.
            db.add(CircularEntity(
                subject_kind="circular", circular_id=circular.id, **entity
            ))
        circular.entities_generated_at = generated_at


def _run_generation_job(job_id: str) -> None:
    db = SessionLocal()
    try:
        job = db.query(AIGenerationJob).filter(AIGenerationJob.id == job_id).first()
        if not job:
            return
        job.status = "running"
        job.started_at = datetime.utcnow()
        db.commit()

        circular = db.query(Circular).filter(Circular.id == job.circular_id).first()
        has_pdf_text = circular and any(
            (attachment.file_type or "").lower() == "pdf"
            and attachment.extraction_status == "extracted"
            and bool(attachment.content_text)
            for attachment in circular.attachments
        )
        if not circular or (not circular.content_text and not has_pdf_text):
            raise ValueError("This circular has no extracted content to analyze.")

        client = get_ai_client(db)
        def update_progress(completed: int, total: int) -> None:
            job.progress_completed = completed
            job.progress_total = total
            db.commit()

        if job.feature == "consolidation":
            # Chain-level: computes and upserts its own row (consolidation.py).
            from .consolidation import generate_consolidation
            consolidation = generate_consolidation(
                db, client, circular, progress_callback=update_progress
            )
            outputs = {
                "consolidation": json.loads(consolidation.requirements or "[]")
            }
        else:
            outputs = _compute_outputs(
                client,
                circular,
                job.feature,
                progress_callback=update_progress,
            )
            _persist_outputs(db, circular, outputs, client=client)
        job.status = "succeeded"
        if "checklist" in outputs:
            job.result_status = outputs["checklist"].get("status")
        job.completed_at = datetime.utcnow()
        db.commit()
        emit_event("normalized_result", outputs, stage="generation.result")
        emit_event("persisted_result", {
            "persisted": True, "job_id": job.id, "target_id": circular.id,
            "features": list(outputs),
        }, stage="generation.persist")
    except Exception as exc:
        db.rollback()
        job = db.query(AIGenerationJob).filter(AIGenerationJob.id == job_id).first()
        if job:
            job.status = "failed"
            job.error = str(exc)
            job.completed_at = datetime.utcnow()
            db.commit()
        raise
    finally:
        db.close()


def run_generation_job(job_id: str) -> None:
    """Run one web job inside a durable, correlated logical trace."""
    db = SessionLocal()
    try:
        job = db.query(AIGenerationJob).filter(AIGenerationJob.id == job_id).first()
        if not job:
            return
        operation = f"circular.{job.feature}"
        target_id = job.circular_id
        metadata = {"feature": job.feature}
    finally:
        db.close()
    try:
        with trace_operation(
            operation, "web_generation", job_id=job_id,
            target_kind="circular", target_id=target_id, metadata=metadata,
        ):
            _run_generation_job(job_id)
    except Exception:
        return


def generation_job_payload(job: AIGenerationJob) -> dict:
    return {
        "id": job.id,
        "target_kind": job.target_kind or "circular",
        "circular_id": job.circular_id,
        "document_id": job.document_id,
        "feature": job.feature,
        "status": job.status,
        "error": job.error,
        "progress_total": job.progress_total or 0,
        "progress_completed": job.progress_completed or 0,
        "result_status": job.result_status,
        "created_at": job.created_at.isoformat() if job.created_at else None,
        "started_at": job.started_at.isoformat() if job.started_at else None,
        "completed_at": job.completed_at.isoformat() if job.completed_at else None,
    }


def run_sync_generation(circular_ids: list[str], features: list[str], step=None) -> dict:
    """Generate selected missing analyses, sequentially, after the sync has stored its rows.

    Feature-first ordering resolves relationships across the whole batch before chain
    consolidation. Each analysis uses the same durable jobs/traces as the detail page.
    No provider is contacted for unchecked or already-generated features.

    `step(done, total)` is called before each analysis; returning False ends the batch.
    """
    invalid = set(features) - set(SYNC_GENERATION_FEATURES)
    if invalid:
        raise ValueError(f"Unknown sync analysis: {', '.join(sorted(invalid))}")
    result = {"completed": 0, "skipped": 0, "errors": 0, "error_details": []}
    ids = list(dict.fromkeys(circular_ids))
    wanted = [feature for feature in SYNC_GENERATION_FEATURES if feature in features]
    for position, feature in enumerate(wanted):
        for offset, circular_id in enumerate(ids):
            if step and step(position * len(ids) + offset, len(wanted) * len(ids)) is False:
                return result
            db = SessionLocal()
            try:
                circular = db.get(Circular, circular_id)
                if circular is None:
                    raise ValueError("Synced circular is no longer present.")
                if feature == "consolidation":
                    from .consolidation import resolve_chain

                    members = resolve_chain(db, circular_id)
                    if len(members) < 2:
                        result["skipped"] += 1
                        continue
                    existing = db.get(CircularConsolidation, members[0].id)
                    if (existing is not None and not existing.stale
                            and json.loads(existing.member_ids) == [m.id for m in members]):
                        result["skipped"] += 1
                        continue
                else:
                    timestamp = getattr(circular, f"{feature}_generated_at")
                    # Legacy summary/tag/checklist rows may predate timestamps.
                    value_field = {"summary": "summary", "tags": "tags",
                                   "checklist": "compliance_checklist"}.get(feature)
                    if timestamp is not None or (value_field and getattr(circular, value_field)):
                        result["skipped"] += 1
                        continue
                active = db.query(AIGenerationJob.id).filter(
                    AIGenerationJob.circular_id == circular_id,
                    AIGenerationJob.status.in_(("queued", "running")),
                ).first()
                if active:
                    raise ValueError("Another analysis is already running for this circular.")
                job = AIGenerationJob(
                    id=str(uuid.uuid4()), target_kind="circular", circular_id=circular_id,
                    feature=feature, status="queued",
                )
                db.add(job)
                db.commit()
                job_id = job.id
                # Do not retain a read transaction while another session runs the model.
                db.close()
                run_generation_job(job_id)
                db = SessionLocal()
                job = db.get(AIGenerationJob, job_id)
                if job is None or job.status != "succeeded":
                    raise RuntimeError(job.error if job and job.error else "Analysis did not finish.")
                result["completed"] += 1
            except Exception as exc:
                db.rollback()
                result["errors"] += 1
                if len(result["error_details"]) < 10:
                    result["error_details"].append(f"{circular_id} ({feature}): {exc}")
            finally:
                db.close()
    return result
