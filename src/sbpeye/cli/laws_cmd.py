"""CLI for law sync, version management and analysis."""

import json
import uuid
from datetime import datetime
from pathlib import Path

import click

from sbpeye.ai import get_ai_client
from sbpeye.database import SessionLocal
from sbpeye.llm_debug import emit_event, trace_operation


@click.group()
def laws():
    """Manage SBP laws & regulations — sync the /laws-regulations listing."""
    pass


def _run_laws_sync(
    db, doc_types, limit, force, delay, verbose, skip_subpages=False, skip_indexing=False
) -> dict:
    """Run a laws sync, recording it in SyncStatus so runs are auditable.

    The row is tagged `kind="laws"` — the circular sync UI filters on that, so a laws
    run never shows up as the circular sync's status (see models.circular_sync_only).
    """
    from sbpeye.models import SyncStatus
    from sbpeye.scraper.laws import sync_laws

    job = SyncStatus(
        job_id=str(uuid.uuid4()),
        kind="laws",
        status="running",
        started_at=datetime.utcnow(),
        parameters=json.dumps({
            "kind": "laws",
            "doc_types": list(doc_types),
            "limit": limit,
            "force": force,
            "skip_subpages": skip_subpages,
        }),
    )
    db.add(job)
    db.commit()

    try:
        counts = sync_laws(
            db,
            doc_types=list(doc_types) or None,
            limit=limit,
            force=force,
            delay=delay,
            verbose=verbose,
            skip_subpages=skip_subpages,
            skip_indexing=skip_indexing,
        )
    except Exception as exc:
        job.status = "failed"
        job.error = str(exc)
        job.completed_at = datetime.utcnow()
        db.commit()
        raise

    job.status = "success"
    job.completed_at = datetime.utcnow()
    job.last_sync_date = job.completed_at
    job.processed_count = counts["new_versions"]
    job.skipped_count = counts["unchanged"] + counts["stubs"] + counts["external"]
    job.error_count = counts["errors"]
    db.commit()
    return counts


@laws.command("sync")
@click.option(
    "--type", "doc_types", multiple=True,
    type=click.Choice(["law", "regulation", "guideline", "gazette", "licensing"]),
    help="Only sync these document types (repeatable)",
)
@click.option("--limit", "-l", type=int, default=0, help="Max listing rows to process (0=unlimited)")
@click.option("--force", is_flag=True, help="Re-fetch the listing and re-download every file")
@click.option("--delay", type=float, default=0.5, show_default=True, help="Delay between downloads in seconds")
@click.option("--skip-subpages", is_flag=True, help="Don't follow container pages into their parts")
@click.option("--skip-indexing", is_flag=True, help="Don't update the search indexes (run 'laws reindex' later)")
@click.option("--verbose", "-v", is_flag=True, help="Print per-row progress")
def laws_sync(doc_types, limit, force, delay, skip_subpages, skip_indexing, verbose):
    """Scrape SBP's laws & regulations listing, versioning by content hash."""
    db = SessionLocal()
    try:
        _run_laws_sync(
            db, doc_types, limit, force, delay, verbose, skip_subpages, skip_indexing
        )
    finally:
        db.close()

    _show_laws_status()


@laws.command("backlink")
@click.option("--limit", "-l", type=int, default=0, help="Max circulars to scan (0=unlimited)")
@click.option("--rescan", is_flag=True, help="Include circulars that already have scanned links")
@click.option("--request-refetch", is_flag=True, help="Also flag every linked document for the next sync")
@click.option("--verbose", "-v", is_flag=True, help="Print each link created")
def laws_backlink(limit, rescan, request_refetch, verbose):
    """Scan circulars for references to laws & regulations and record the links."""
    from sbpeye.laws_links import backlink_circulars

    db = SessionLocal()
    try:
        totals = backlink_circulars(
            db, limit=limit, rescan=rescan,
            request_refetch=request_refetch, verbose=verbose,
        )
        print(
            f"\nScanned {totals['scanned']} circular(s); {totals['linked']} carry "
            f"references. Links: {totals['url_scan']} by URL, "
            f"{totals['name_match']} by name."
        )
    finally:
        db.close()


# ------------------------------------------------------------------- laws uploads
#
# docs/LAWS_UPLOADS_PLAN.md. Two writers share one archive and one database with no merge
# tool between them, so §6 sets the rule: **production is the writer, local is for
# seeding before a push.** These commands are for bulk-seeding a fresh corpus and for
# development; routine uploads go through the admin console on the deployment.


def _record_upload_run(db, parameters: dict):
    """A SyncStatus row so an upload shows up in the Runs tab like any other write.

    Tagged `kind="laws_upload"`, which `circular_sync_only()` already excludes — it
    admits only NULL and "circulars", so a new kind needs no change there.
    """
    from sbpeye.models import SyncStatus

    job = SyncStatus(
        job_id=str(uuid.uuid4()),
        kind="laws_upload",
        status="running",
        started_at=datetime.utcnow(),
        parameters=json.dumps({"kind": "laws_upload", **parameters}),
    )
    db.add(job)
    db.commit()
    return job


def _finish_upload_run(db, job, *, processed=0, skipped=0, errors=0, error=None):
    job.status = "failed" if error else "success"
    job.error = error
    job.completed_at = datetime.utcnow()
    job.last_sync_date = job.completed_at
    job.processed_count = processed
    job.skipped_count = skipped
    job.error_count = errors
    db.commit()


@laws.command("upload")
@click.argument("path", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--title", required=True, help="The document's title; also its identity")
@click.option(
    "--type", "doc_type", default="law",
    type=click.Choice(["law", "regulation", "guideline", "gazette", "licensing"]),
    show_default=True, help="What kind of instrument this is",
)
@click.option("--document-id", default=None, help="Attach to this document instead of resolving the title")
@click.option("--source-url", default=None, help="Where the file came from, if it has a URL")
@click.option("--note", "source_note", default=None, help="Citation for the text, e.g. 'Consolidated text from pakistancode.gov.pk, as of March 2024'")
@click.option("--version-label", default=None, help="Edition label, e.g. 'Updated till March 2024'")
@click.option("--effective-from", default=None, help="ISO date this edition takes force (future dates stay pending)")
@click.option("--pin", is_flag=True, help="Make this the edition in force even over SBP's own copy")
@click.option("--verbose", "-v", is_flag=True, help="Print per-circular backlink progress")
def laws_upload(path, title, doc_type, document_id, source_url, source_note,
                version_label, effective_from, pin, verbose):
    """Add a document to the laws corpus from a local file (PDF or TXT)."""
    from sbpeye.laws_upload import UploadRejected, finish_upload, store_upload

    effective = None
    if effective_from:
        try:
            effective = datetime.fromisoformat(effective_from)
        except ValueError:
            raise click.BadParameter(
                f"{effective_from!r} is not an ISO date (expected e.g. 2026-01-01)",
                param_hint="--effective-from",
            )

    db = SessionLocal()
    try:
        job = _record_upload_run(db, {
            "title": title, "doc_type": doc_type, "filename": path.name, "pin": pin,
        })
        # One try around everything after the run row exists: a crash between storing the
        # file and finishing the indexing would otherwise leave the row at "running"
        # forever, which reads in the Runs tab as a job that never came back.
        try:
            result = store_upload(
                db,
                path_or_bytes=path,
                filename=path.name,
                title=title,
                doc_type=doc_type,
                source_url=source_url,
                source_note=source_note,
                version_label=version_label,
                effective_from=effective,
                document_id=document_id,
                pin=pin,
            )

            if result.duplicate_of is not None:
                print(
                    f"\nAlready held: these bytes are edition {result.version.id} of "
                    f"{result.document.title[:60]}. Nothing stored."
                )
                _finish_upload_run(db, job, skipped=1)
                return

            target_id = result.document.id
            print(f"\n{'Created' if result.created_document else 'Attached to'}: "
                  f"{result.document.title[:60]}")
            print(f"  Document id:  {target_id}")
            print(f"  Edition:      {result.version.id}")
            print(f"  Archived at:  {result.version.local_path}")
            print(f"  Extraction:   {result.extraction_status}")
            if not result.will_be_searchable:
                # Said now, not discovered later by someone whose search came back empty.
                print("  NOT SEARCHABLE: no text could be read from this file.")
            if result.is_current:
                print("  In force:     yes")
            else:
                print("  In force:     no — SBP's own copy is. Use 'laws pin' to override.")

            counts = finish_upload(db, target_id, verbose=verbose)
            print(f"  Indexed, and {counts['linked']} circular(s) reference it.")
            _finish_upload_run(db, job, processed=1)
        except UploadRejected as exc:
            _finish_upload_run(db, job, errors=1, error=str(exc))
            raise click.ClickException(str(exc))
        except Exception as exc:
            # Rolled back first: recording the failure is itself a commit, and a session
            # left mid-transaction by the error would fail that too, losing the reason.
            db.rollback()
            _finish_upload_run(db, job, errors=1, error=str(exc))
            raise
    finally:
        db.close()


def _upload_document_action(document_id: str, action, done: str):
    """Shared plumbing for the one-document state changes below."""
    from sbpeye.laws_upload import UploadRejected

    db = SessionLocal()
    try:
        document = action(db, document_id)
        print(f"\n{done}: {(document.title or document.id)[:60]}")
    except UploadRejected as exc:
        raise click.ClickException(str(exc))
    finally:
        db.close()


@laws.command("withdraw")
@click.argument("document_id")
def laws_withdraw(document_id):
    """Take a document out of the corpus, reversibly. Nothing is deleted."""
    from sbpeye.laws_upload import withdraw

    _upload_document_action(document_id, withdraw, "Withdrawn")


@laws.command("restore")
@click.argument("document_id")
def laws_restore(document_id):
    """Put a withdrawn document back."""
    from sbpeye.laws_upload import restore

    _upload_document_action(document_id, restore, "Restored")


def _upload_version_action(version_id: str, action, done: str):
    from sbpeye.laws_upload import UploadRejected

    db = SessionLocal()
    try:
        version = action(db, version_id)
        document = version.document
        in_force = "in force" if version.is_current else "not in force"
        print(f"\n{done}: edition {version.id} of "
              f"{(document.title or document.id)[:50]} — now {in_force}.")
    except UploadRejected as exc:
        raise click.ClickException(str(exc))
    finally:
        db.close()


@laws.command("pin")
@click.argument("version_id")
def laws_pin(version_id):
    """Force this edition to be the one in force, over SBP's own copy."""
    from sbpeye.laws_upload import pin_version

    _upload_version_action(version_id, pin_version, "Pinned")


@laws.command("unpin")
@click.argument("version_id")
def laws_unpin(version_id):
    """Hand currency back to the tier rule — SBP's copy, where there is one."""
    from sbpeye.laws_upload import unpin_version

    _upload_version_action(version_id, unpin_version, "Unpinned")


@laws.command("uploads")
def laws_uploads():
    """List uploaded documents, and the external rows worth uploading text for."""
    from sbpeye.laws_upload import upload_targets

    db = SessionLocal()
    try:
        documents = upload_targets(db)
        if not documents:
            print("\nNo uploads, and no external documents awaiting text.")
            return
        print(f"\n--- Uploads and upload targets ({len(documents)}) ---")
        for document in documents:
            current = document.current_version
            if current is None:
                state = "no text held"
            else:
                state = f"{current.source}, {current.extraction_status}"
                if current.pinned:
                    state += ", pinned"
            if document.delisted_at is not None:
                state += ", withdrawn"
            print(f"  {document.id}  {(document.title or '')[:52]:<52s} {state}")
        print()
    finally:
        db.close()


@laws.command("reindex")
@click.option("--force", is_flag=True, help="Re-embed every document, not just stale ones")
@click.option("--verbose", "-v", is_flag=True, help="Print per-document progress")
def laws_reindex(force, verbose):
    """Rebuild the laws search indexes (FTS5 + ChromaDB) from stored text."""
    from sbpeye.scraper.laws import index_pending_laws
    from sbpeye.search import backfill_laws_fts

    db = SessionLocal()
    try:
        if force:
            # Drop the lexical index first so documents that lost their text (delisted,
            # or whose current version became a manifest) don't linger as stale rows.
            rows = backfill_laws_fts(db, force=True)
            print(f"Rebuilt laws_fts: {rows} row(s)")
        indexed = index_pending_laws(db, force=force, verbose=verbose)
        print(f"Indexed {indexed} document(s) into ChromaDB + FTS")
    finally:
        db.close()

    _show_laws_status()


@laws.command("status")
def laws_status():
    """Show laws & regulations counts by type, versions, and pending extractions."""
    _show_laws_status()


def _show_laws_status():
    from sqlalchemy import func

    from sbpeye.models import RegDocument, RegDocumentVersion

    db = SessionLocal()
    try:
        documents = db.query(RegDocument).count()
        containers = db.query(RegDocument).filter(
            RegDocument.children.any()
        ).count()
        parts = db.query(RegDocument).filter(RegDocument.parent_id.isnot(None)).count()
        versions = db.query(RegDocumentVersion).count()
        current = db.query(RegDocumentVersion).filter(RegDocumentVersion.is_current == 1).count()
        pending = db.query(RegDocumentVersion).filter(
            RegDocumentVersion.effective_from.isnot(None),
            RegDocumentVersion.is_current == 0,
            RegDocumentVersion.effective_from > datetime.utcnow(),
        ).count()
        delisted = db.query(RegDocument).filter(RegDocument.delisted_at.isnot(None)).count()
        external = db.query(RegDocument).filter(RegDocument.is_external == 1).count()
        linked = db.query(RegDocument).filter(RegDocument.circular_id.isnot(None)).count()
        # Documents still waiting for content: no versions, and not deliberately
        # content-free (external links and rows that resolved to a circular).
        stubs = db.query(RegDocument).filter(
            ~RegDocument.versions.any(),
            RegDocument.is_external == 0,
            RegDocument.circular_id.is_(None),
        ).count()

        print(f"\n--- Laws & Regulations ---")
        print(f"  Documents:         {documents} ({containers} container(s), {parts} part(s))")
        print(f"  Versions:          {versions} ({current} current)")
        if pending:
            print(f"  Not yet in force:  {pending}")
        print(f"  Are circulars:     {linked}")
        print(f"  Awaiting content:  {stubs} stub(s), {external} external")
        if delisted:
            print(f"  Delisted:          {delisted}")

        type_counts = (
            db.query(RegDocument.doc_type, func.count(RegDocument.id))
            .group_by(RegDocument.doc_type)
            .all()
        )
        if type_counts:
            print(f"\n  By type:")
            for doc_type, count in sorted(type_counts, key=lambda row: -row[1]):
                print(f"    {doc_type or 'unknown':<20s} {count:>4}")

        status_counts = (
            db.query(RegDocumentVersion.extraction_status, func.count(RegDocumentVersion.id))
            .group_by(RegDocumentVersion.extraction_status)
            .all()
        )
        if status_counts:
            print(f"\n  Extraction:")
            for status, count in sorted(status_counts, key=lambda row: -row[1]):
                print(f"    {status or 'unknown':<20s} {count:>4}")
        print()
    finally:
        db.close()


# --------------------------------------------------------------- laws AI enrichment


def _law_feature_done_at(document, feature: str):
    """When `feature` was last generated for this document, or None.

    Reads through the same rule the API does: a container's summary and tags are its
    rollup on the document row, everything else belongs to the edition in force. A new
    capture therefore reads as ungenerated, which is exactly what should trigger a rerun.
    """
    from sbpeye.laws_ai import is_container

    if feature in ("summary", "tags") and is_container(document):
        return getattr(document, f"{feature}_generated_at", None)
    version = document.current_version
    if version is None:
        return None
    return getattr(version, f"{feature}_generated_at", None)


def _run_laws_feature(
    feature: str, doc_type, document_id, limit, force, delay, verbose
) -> None:
    """Batch one analysis feature over the laws corpus.

    Deliberately sequential and resumable: each document is committed on its own, so an
    interrupted run keeps everything it finished, and a rerun without `--force` picks up
    where it stopped. Docling parses are cached on content hash, so the expensive half of
    a repeat run costs nothing.
    """
    import time as _time

    from sbpeye.laws_ai import (
        CONTAINER_FEATURES,
        _compute_container_outputs,
        _compute_outputs,
        _persist_outputs,
        gap_message,
        is_container,
        law_corpus,
        rollup_sources,
    )
    from sbpeye.models import RegDocument

    db = SessionLocal()
    try:
        query = db.query(RegDocument)
        if document_id:
            query = query.filter(RegDocument.id == document_id)
        if doc_type:
            query = query.filter(RegDocument.doc_type == doc_type)
        documents = query.order_by(RegDocument.title).all()
        # Containers last, so a rollup sees the part summaries this same run produced.
        # In title order the Draft White Label ATM Guidelines sort before their only
        # chapter, and the collection was skipped as "no part summaries yet" on a run
        # that went on to summarise the very part it needed.
        documents.sort(key=lambda document: (bool(document.children), document.title or ""))

        client = get_ai_client(db)
        processed = skipped = failed = 0
        invocation_id = str(uuid.uuid4())
        reasons: dict[str, int] = {}

        def note(reason: str) -> None:
            reasons[reason] = reasons.get(reason, 0) + 1

        for document in documents:
            if limit and processed >= limit:
                break
            label = document.title[:60]

            if not force and _law_feature_done_at(document, feature) is not None:
                skipped += 1
                note("already generated")
                continue

            container = is_container(document)
            if container and feature not in CONTAINER_FEATURES:
                skipped += 1
                note("collection has no text of its own")
                continue
            if container and feature == "summary" and not rollup_sources(document):
                skipped += 1
                note("no part summaries to roll up yet")
                continue
            if not container:
                corpus, gaps = law_corpus(document)
                if not corpus:
                    skipped += 1
                    note(gap_message(gaps))
                    continue

            try:
                with trace_operation(
                    f"law.{feature}", "cli", target_kind="law",
                    target_id=document.id, command_name=f"laws {feature}",
                    metadata={
                        "invocation_id": invocation_id,
                        "version_id": (
                            document.current_version.id if document.current_version else None
                        ),
                    },
                ):
                    if container:
                        outputs = _compute_container_outputs(client, db, document, feature)
                    else:
                        outputs = _compute_outputs(
                            client, db, document, document.current_version,
                            corpus, gaps, feature,
                        )
                    emit_event("normalized_result", outputs, stage="cli.result")
                    _persist_outputs(db, document, document.current_version, outputs)
                    db.commit()
                    emit_event("persisted_result", {
                        "persisted": True, "target_id": document.id,
                        "features": list(outputs),
                    }, stage="cli.persist")
                processed += 1
                if verbose:
                    print(f"  [OK] {label}")
            except Exception as exc:
                db.rollback()
                failed += 1
                print(f"  [FAIL] {label}: {exc}")

            if delay > 0:
                _time.sleep(delay)

        print(f"\n{feature}: {processed} generated, {skipped} skipped, {failed} failed")
        for reason, count in sorted(reasons.items(), key=lambda row: -row[1]):
            print(f"  {count:>4} skipped — {reason}")
    finally:
        db.close()


def _laws_feature_command(name: str, feature: str, help_text: str):
    """Register one `sbpeye laws <name>` batch command running `feature`.

    The five features take identical options and differ only in which one they run, so
    the command surface is generated rather than copied five times. Name and feature are
    separate arguments because they are not always the same word — the command is
    `summarize` to match `sbpeye circulars summarize`, while the feature is `summary`.
    """

    # `help=` rather than a docstring: Click reads the docstring at decoration time, so
    # assigning `__doc__` afterwards leaves every generated command unhelped.
    @laws.command(name, help=help_text)
    @click.option("--id", "document_id", help="Process a single document by id")
    @click.option("--doc-type", help="Only process this doc_type (law/regulation/guideline)")
    @click.option("--limit", "-l", type=int, default=0, help="Max documents to process (0=unlimited)")
    @click.option("--force", is_flag=True, help="Regenerate documents that already have output")
    @click.option("--delay", type=float, default=1.0, help="Delay between documents in seconds")
    @click.option("--verbose", "-v", is_flag=True, help="Print each document processed")
    def command(document_id, doc_type, limit, force, delay, verbose):
        _run_laws_feature(feature, doc_type, document_id, limit, force, delay, verbose)

    return command


laws_summarize = _laws_feature_command(
    "summarize", "summary",
    "Generate AI summaries for laws & regulations (collections roll up their parts).",
)
laws_tags = _laws_feature_command(
    "tags", "tags", "Assign taxonomy tags to laws & regulations."
)
laws_checklist = _laws_feature_command(
    "checklist", "checklist",
    "Extract cited compliance checklists from laws & regulations.",
)
laws_entities = _laws_feature_command(
    "entities", "entities",
    "Extract structured regulatory values from laws & regulations.",
)
laws_relationships = _laws_feature_command(
    "relationships", "relationships",
    "Type law-to-law edges and the circulars that act on each law.",
)
