"""Build the sample corpus, `tests/fixtures/sbpeye_sample.db`, from a full `sbpeye.db`.

It keeps a few hundred circulars and a few dozen laws, whole and unedited, chosen so each
feature has something to show: every circular status, amendment chains with their
consolidations, stored summaries, checklists and regulatory values, every attachment state,
and the FE Manual with its parts.

    uv run python scripts/make_sample_db.py                  # rewrite the committed sample

A fresh clone starts from it with `cp -n tests/fixtures/sbpeye_sample.db sbpeye.db`. To run
on it beside a real corpus, give it a data directory of its own:

    mkdir -p tmp/sample && cp .env.local tmp/sample/
    cp tests/fixtures/sbpeye_sample.db tmp/sample/sbpeye.db
    SBPEYE_DATA_DIR=tmp/sample FASTEMBED_CACHE_PATH=$PWD/models uv run python run.py

It holds no vectors, so search is keyword-only until something is re-indexed, and no files,
so an annexure is fetched from SBP when it is opened. The source is only ever read.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUTPUT = ROOT / "tests" / "fixtures" / "sbpeye_sample.db"

# Newest circulars kept from each department, and the departments large enough to browse.
PER_DEPARTMENT = 12
MIN_DEPARTMENT_SIZE = 25
# Circulars with more annexure text than this are passed over when filling departments.
MAX_ANNEXURE_CHARS = 40_000
# One annexure past that size is kept on purpose, for paging and drill-in.
LONG_ANNEXURE_CHARS = (100_000, 160_000)
LAWS_PER_TYPE = 6
MAX_PART_CHARS = 25_000

# What happened on one machine, not corpus data. The index ledger is here because the
# sample ships without a vector store, and its rows would claim vectors that do not exist.
RUNTIME_TABLES = ("sync_status", "ai_generation_jobs", "semantic_index_sources")


def ids(db: sqlite3.Connection, sql: str, *args) -> set[str]:
    return {row[0] for row in db.execute(sql, args) if row[0]}


def choose_laws(db: sqlite3.Connection) -> set[str]:
    # Anything with AI results, and what those results point at.
    keep = ids(db, "SELECT document_id FROM reg_document_versions WHERE summary IS NOT NULL")
    keep |= ids(db, "SELECT document_id FROM circular_entities WHERE document_id IS NOT NULL")
    keep |= ids(db, "SELECT source_document_id FROM reg_document_relationships")
    keep |= ids(db, "SELECT target_document_id FROM reg_document_relationships")
    # Superseded editions, for the version timeline.
    keep |= ids(db, "SELECT document_id FROM reg_document_versions WHERE is_current = 0")
    # Listing rows that are really circulars.
    keep |= ids(db, "SELECT id FROM reg_documents WHERE circular_id IS NOT NULL")
    # The shorter parts of every container.
    keep |= ids(
        db,
        "SELECT d.id FROM reg_documents d JOIN reg_document_versions v ON v.document_id = d.id "
        "WHERE d.parent_id IS NOT NULL AND length(v.content_text) <= ?",
        MAX_PART_CHARS,
    )
    for (doc_type,) in db.execute("SELECT DISTINCT doc_type FROM reg_documents").fetchall():
        keep |= ids(
            db,
            "SELECT d.id FROM reg_documents d JOIN reg_document_versions v ON v.document_id = d.id "
            "WHERE d.doc_type = ? AND d.parent_id IS NULL AND length(v.content_text) > 3000 "
            "ORDER BY length(v.content_text), d.id LIMIT ?",
            doc_type, LAWS_PER_TYPE,
        )
    while True:
        marks = ",".join("?" * len(keep))
        parents = ids(db, f"SELECT parent_id FROM reg_documents WHERE id IN ({marks})", *keep)
        if parents <= keep:
            return keep
        keep |= parents


def choose_circulars(db: sqlite3.Connection, laws: set[str]) -> set[str]:
    keep: set[str] = set()
    for (members,) in db.execute("SELECT member_ids FROM circular_consolidations"):
        keep |= set(json.loads(members))
    keep |= ids(
        db,
        "SELECT id FROM circulars WHERE summary IS NOT NULL OR compliance_checklist IS NOT NULL",
    )
    keep |= ids(db, "SELECT circular_id FROM circular_entities")
    marks = ",".join("?" * len(laws))
    keep |= ids(db, f"SELECT circular_id FROM reg_documents WHERE id IN ({marks})", *laws)

    # Every way an annexure can have turned out, by type and state.
    for status, file_type in db.execute(
        "SELECT DISTINCT extraction_status, file_type FROM attachments"
    ).fetchall():
        keep |= ids(
            db,
            "SELECT circular_id FROM attachments WHERE extraction_status = ? AND file_type IS ? "
            "ORDER BY coalesce(length(content_text), 0), id LIMIT 2",
            status, file_type,
        )
    keep |= ids(
        db,
        "SELECT circular_id FROM attachments WHERE length(content_text) BETWEEN ? AND ? "
        "ORDER BY length(content_text), id LIMIT 1",
        *LONG_ANNEXURE_CHARS,
    )

    light = (
        "(SELECT coalesce(sum(length(a.content_text)), 0) FROM attachments a "
        f"WHERE a.circular_id = c.id) <= {MAX_ANNEXURE_CHARS}"
    )
    for (department,) in db.execute(
        "SELECT department FROM circulars GROUP BY department HAVING count(*) >= ?",
        (MIN_DEPARTMENT_SIZE,),
    ).fetchall():
        keep |= ids(
            db,
            f"SELECT c.id FROM circulars c WHERE c.department = ? AND {light} "
            "ORDER BY c.date DESC, c.id LIMIT ?",
            department, PER_DEPARTMENT,
        )
    for status in ("amended", "superseded", "cancelled"):
        keep |= ids(
            db,
            f"SELECT c.id FROM circulars c WHERE c.status = ? AND {light} "
            "ORDER BY c.date DESC, c.id LIMIT 10",
            status,
        )

    # A changed circular without the one that changed it would show a status nothing explains.
    marks = ",".join("?" * len(keep))
    keep |= ids(
        db,
        "SELECT r.source_id FROM circular_relationships r JOIN circulars c ON c.id = r.source_id "
        f"WHERE r.target_id IN ({marks}) AND r.type IN ('amends', 'supersedes', 'cancels') "
        f"AND {light}",
        *keep,
    )
    return keep & ids(db, "SELECT id FROM circulars")


def build(source: Path, output: Path) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    # Built beside the target and moved over it, so a failure leaves the old sample alone.
    partial = output.with_name(output.name + ".partial")
    partial.unlink(missing_ok=True)

    original = sqlite3.connect(f"{source.resolve().as_uri()}?mode=ro", uri=True)
    db = sqlite3.connect(partial)
    try:
        original.backup(db)
        original.close()
        db.execute("PRAGMA journal_mode = DELETE")

        laws = choose_laws(db)
        circulars = choose_circulars(db, laws)
        db.execute("CREATE TEMP TABLE keep_circular (id PRIMARY KEY)")
        db.execute("CREATE TEMP TABLE keep_law (id PRIMARY KEY)")
        db.executemany("INSERT INTO keep_circular VALUES (?)", [(i,) for i in circulars])
        db.executemany("INSERT INTO keep_law VALUES (?)", [(i,) for i in laws])

        no_circular = "NOT IN (SELECT id FROM keep_circular)"
        no_law = "NOT IN (SELECT id FROM keep_law)"
        for table in RUNTIME_TABLES:
            db.execute(f"DELETE FROM {table}")
        for statement in (
            # Edges are kept only whole: one with a missing end would look like a bad link.
            f"DELETE FROM circular_relationships WHERE source_id {no_circular} "
            f"OR (target_id IS NOT NULL AND target_id {no_circular})",
            f"DELETE FROM reg_document_links WHERE circular_id {no_circular} "
            f"OR document_id {no_law}",
            f"DELETE FROM reg_document_relationships WHERE source_document_id {no_law} "
            f"OR (target_document_id IS NOT NULL AND target_document_id {no_law})",
            f"DELETE FROM circular_entities WHERE (circular_id IS NOT NULL AND circular_id "
            f"{no_circular}) OR (document_id IS NOT NULL AND document_id {no_law})",
            f"DELETE FROM attachments WHERE circular_id {no_circular}",
            f"DELETE FROM reg_document_versions WHERE document_id {no_law}",
            f"DELETE FROM circulars_fts WHERE circular_id {no_circular}",
            f"DELETE FROM laws_fts WHERE document_id {no_law}",
            f"DELETE FROM reg_documents WHERE id {no_law}",
            f"DELETE FROM circulars WHERE id {no_circular}",
            "UPDATE attachments SET is_vectorized = 0",
            # Who uploaded an edition is about a person, not about the corpus.
            "UPDATE reg_document_versions SET is_vectorized = 0, uploaded_by = NULL",
            "INSERT INTO circulars_fts(circulars_fts) VALUES ('optimize')",
            "INSERT INTO laws_fts(laws_fts) VALUES ('optimize')",
        ):
            db.execute(statement)
        db.commit()
        db.execute("ANALYZE")
        db.commit()
        db.execute("VACUUM")

        problems = db.execute("PRAGMA integrity_check").fetchall()
        orphans = db.execute("PRAGMA foreign_key_check").fetchall()
        if problems != [("ok",)] or orphans:
            raise SystemExit(f"The sample is not consistent: {problems[:3]} {orphans[:5]}")
    except BaseException:
        db.close()
        partial.unlink(missing_ok=True)
        raise
    db.close()
    os.replace(partial, output)
    print(
        f"{output}: {output.stat().st_size / 1048576:.1f} MB, "
        f"{len(circulars)} circulars, {len(laws)} laws"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--source", type=Path, default=ROOT / "sbpeye.db")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args()
    if not args.source.exists():
        parser.error(f"{args.source} does not exist")
    if args.output.resolve() == args.source.resolve():
        parser.error("The sample cannot replace the corpus it is built from")
    build(args.source, args.output)


if __name__ == "__main__":
    main()
