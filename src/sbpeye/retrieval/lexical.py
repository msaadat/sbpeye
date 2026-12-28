"""Search lexical and supporting helpers."""

from sqlalchemy import text
from sqlalchemy.orm import Session, joinedload

from ..models import Circular, RegDocument, RegDocumentVersion
from ..retrieval.terms import tokenize

# ---------------------------------------------------------------------------
# FTS5 lexical index (persistent, incremental — replaces in-memory rank-bm25)
# ---------------------------------------------------------------------------

# bm25() column weights, applied at query time. Reference outranks title
# outranks body, mirroring the old title×3 / reference×5 token duplication.
# One weight per column of `_FTS_CREATE_SQL`, in declaration order. FTS5 assigns bm25
# weights positionally across *every* column, including UNINDEXED ones, so the leading
# 0.0 for `circular_id` is load-bearing: without it each weight lands one column to the
# left and the last column silently keeps the default of 1.0. That is what shipped —
# `(3.0, 5.0, 1.0)` documented as "title, reference, body" actually ran as
# circular_id=3.0 (inert), title=5.0, reference=1.0, body=1.0, so the reference column
# was weighted a fifth of what was intended and the body weight was never applied.
#
# Values measured rather than assumed, over the 8 topical and 8 reference-shaped queries
# derived from `benchmarks/pilot-v1-answer-key.md` — see `tests/test_fts_weights.py`:
#
#     weighting            topical MRR   top-10      reference MRR   top-10
#     (t=5,  r=1)  shipped       0.504      6/8               0.106      4/8
#     (t=3,  r=5)  intended      0.504      6/8               0.190      5/8
#     (t=50, r=50) here          0.577      6/8               0.450      8/8
#     (t=150,r=150)              0.515      6/8               0.569      8/8
#
# Topical relevance plateaus from about 25 and falls off a cliff at 150; reference recall
# keeps climbing past it. 50 sits mid-plateau on both and three times below the cliff,
# which matters more than either peak on a sixteen-query sample.
FTS_WEIGHTS: tuple[float, ...] = (0.0, 50.0, 50.0, 1.0)  # id, title, reference, body

_FTS_CREATE_SQL = (
    "CREATE VIRTUAL TABLE IF NOT EXISTS circulars_fts USING fts5("
    "circular_id UNINDEXED, title, reference, body, tokenize='unicode61')"
)


def _bm25_order_by(table: str, weights: tuple[float, ...]) -> str:
    """`ORDER BY bm25(...)` with one weight per column, formatted from the tuple itself.

    Built from `len(weights)` rather than a fixed `%g, %g, %g`, so a column added to the
    table and to its weight tuple cannot leave the format string one short — which is the
    shape of the bug this replaces, and which SQLite reports as nothing at all: FTS5
    accepts a short weight list and defaults the rest.
    """
    return "bm25(%s, %s)" % (table, ", ".join(f"{w:g}" for w in weights))


def _fts_reference_tokens(reference: str | None) -> list[str]:
    """Reference tokens plus padded/unpadded digit forms so a query for "8"
    matches a stored "08" and vice-versa (preserves the old BM25 behavior)."""
    ref_tokens = tokenize(reference or "")
    extra: list[str] = []
    for tok in ref_tokens:
        if tok.isdigit():
            extra.append(tok.lstrip("0") or "0")
            extra.append(tok.zfill(2))
    return ref_tokens + extra


def _fts_row(circular: Circular) -> tuple[str, str, str]:
    """Build the (title, reference, body) token strings stored in one FTS row.

    Cells hold the space-joined output of ``tokenize()`` — the semantic
    tokenization (SBP stopwords, dotted-acronym handling, 1-char filtering)
    happens here in Python; FTS5's unicode61 tokenizer then just splits on
    whitespace. Body aggregates the circular's own text and every attachment's,
    exactly like the old per-circular BM25 document.
    """
    title = " ".join(tokenize(circular.title or ""))
    reference = " ".join(_fts_reference_tokens(circular.reference))
    body_tokens = tokenize(circular.content_text or "")
    for attachment in circular.attachments:
        body_tokens.extend(tokenize(attachment.content_text or ""))
    return title, reference, " ".join(body_tokens)


def _fts_ensure_table(conn) -> None:
    conn.execute(text(_FTS_CREATE_SQL))


def index_circular_fts(db: Session, circular: Circular) -> None:
    """Upsert one circular's FTS row (delete-then-insert). Idempotent.

    Call wherever a circular's or its attachments' text changes — co-located
    with the Chroma writes. Commits so the change is durable and visible to
    other processes (e.g. the web server reading a CLI sync's writes).
    """
    conn = db.connection()
    _fts_ensure_table(conn)
    title, reference, body = _fts_row(circular)
    conn.execute(
        text("DELETE FROM circulars_fts WHERE circular_id = :cid"),
        {"cid": circular.id},
    )
    conn.execute(
        text(
            "INSERT INTO circulars_fts (circular_id, title, reference, body) "
            "VALUES (:cid, :title, :reference, :body)"
        ),
        {"cid": circular.id, "title": title, "reference": reference, "body": body},
    )
    db.commit()


def delete_circular_fts(db: Session, circular_id: str) -> None:
    """Remove a circular's FTS row (for deletions)."""
    conn = db.connection()
    _fts_ensure_table(conn)
    conn.execute(
        text("DELETE FROM circulars_fts WHERE circular_id = :cid"),
        {"cid": circular_id},
    )
    db.commit()


def backfill_fts(db: Session, force: bool = False) -> None:
    """Build the FTS index from all circulars if it is empty (or ``force``).

    Replaces the old per-startup full BM25 rebuild: once populated this is a
    cheap no-op, and thereafter the index is maintained incrementally. Pass
    ``force=True`` to fully rebuild (e.g. the ``reindex`` CLI command).
    """
    conn = db.connection()
    _fts_ensure_table(conn)
    if force:
        conn.execute(text("DELETE FROM circulars_fts"))
    elif conn.execute(text("SELECT count(*) FROM circulars_fts")).scalar():
        return
    circulars = db.query(Circular).options(joinedload(Circular.attachments)).all()
    for circular in circulars:
        title, reference, body = _fts_row(circular)
        conn.execute(
            text(
                "INSERT INTO circulars_fts (circular_id, title, reference, body) "
                "VALUES (:cid, :title, :reference, :body)"
            ),
            {"cid": circular.id, "title": title, "reference": reference, "body": body},
        )
    db.commit()


# ---------------------------------------------------------------------------
# FTS5 lexical index for laws & regulations
# ---------------------------------------------------------------------------

# A separate table rather than a doc_kind column on circulars_fts: the two corpora have
# different column shapes (a law has no reference; it has a part label), and keeping them
# apart means nothing about circular search can regress.
# One weight per column, same rule and the same defect as `FTS_WEIGHTS` above: shipped as
# three weights against four columns, so `title=3, part_label=4, body=1` actually ran as
# document_id=3.0 (inert), title=4.0, part_label=1.0, body=1.0.
#
# The values are left at what the comment always claimed, because unlike the circular
# index there is nothing to tune against: across the seven law-sourced benchmark queries
# the ranking is *identical* at every weighting from (3, 4) to (200, 200) — a law target
# either ranks first or is nowhere near, and column weighting does not move it. Changing
# these numbers on that evidence would be guessing. Fixing the arity is not.
LAW_FTS_WEIGHTS: tuple[float, ...] = (0.0, 3.0, 4.0, 1.0)  # id, title, part_label, body

_LAW_FTS_CREATE_SQL = (
    "CREATE VIRTUAL TABLE IF NOT EXISTS laws_fts USING fts5("
    "document_id UNINDEXED, title, part_label, body, tokenize='unicode61')"
)

# Manifest versions hold JSON bookkeeping, not readable text (see scraper/laws.py).
NON_TEXT_LAW_FILE_TYPES = {"manifest"}


def _law_fts_ensure_table(conn) -> None:
    conn.execute(text(_LAW_FTS_CREATE_SQL))


def searchable_law_version(document: RegDocument) -> RegDocumentVersion | None:
    """The version of a document that search should see: the one in force, if it's text.

    Superseded versions stay in SQLite and in the archive but are not searchable — a
    search hit on text SBP no longer publishes would be actively misleading. A withdrawn
    document is the same case: both search arms already filter `delisted_at` at query
    time, and honouring it here too means the index says what the query says instead of
    holding rows that are dropped a moment later.
    """
    if document.delisted_at is not None:
        return None
    version = document.current_version
    if version is None or version.file_type in NON_TEXT_LAW_FILE_TYPES:
        return None
    return version


def _law_fts_row(document: RegDocument) -> tuple[str, str, str]:
    """The (title, part_label, body) token strings for one document's FTS row.

    All three empty for a withdrawn document, which is what keeps it out of the index:
    every writer here treats "no title and no body" as "no row", so the rule lives once
    rather than in each of `index_law_fts` and `backfill_laws_fts`. Emptying only the body
    is not enough — a title matches lexically on its own, and the query filter would then
    drop the hit a moment later.
    """
    if document.delisted_at is not None:
        return "", "", ""
    version = searchable_law_version(document)
    title = " ".join(tokenize(document.title or ""))
    part_label = " ".join(tokenize(document.part_label or ""))
    body = " ".join(tokenize(version.content_text or "" if version else ""))
    return title, part_label, body


def index_law_fts(db: Session, document: RegDocument) -> None:
    """Upsert one law/regulation's FTS row (delete-then-insert). Idempotent.

    Call from every path that changes which text is in force for a document — paired
    with the Chroma write, the same rule circulars follow.
    """
    conn = db.connection()
    _law_fts_ensure_table(conn)
    title, part_label, body = _law_fts_row(document)
    conn.execute(
        text("DELETE FROM laws_fts WHERE document_id = :did"), {"did": document.id}
    )
    if title or body:
        conn.execute(
            text(
                "INSERT INTO laws_fts (document_id, title, part_label, body) "
                "VALUES (:did, :title, :part_label, :body)"
            ),
            {"did": document.id, "title": title, "part_label": part_label, "body": body},
        )
    db.commit()


def delete_law_fts(db: Session, document_id: str) -> None:
    conn = db.connection()
    _law_fts_ensure_table(conn)
    conn.execute(
        text("DELETE FROM laws_fts WHERE document_id = :did"), {"did": document_id}
    )
    db.commit()


def backfill_laws_fts(db: Session, force: bool = False) -> int:
    """Build the laws FTS index if it is empty (or ``force``). Returns rows written."""
    conn = db.connection()
    _law_fts_ensure_table(conn)
    if force:
        conn.execute(text("DELETE FROM laws_fts"))
    elif conn.execute(text("SELECT count(*) FROM laws_fts")).scalar():
        return 0

    written = 0
    for document in db.query(RegDocument).all():
        title, part_label, body = _law_fts_row(document)
        if not (title or body):
            continue
        conn.execute(
            text(
                "INSERT INTO laws_fts (document_id, title, part_label, body) "
                "VALUES (:did, :title, :part_label, :body)"
            ),
            {"did": document.id, "title": title, "part_label": part_label, "body": body},
        )
        written += 1
    db.commit()
    return written
