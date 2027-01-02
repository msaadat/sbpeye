"""Coordinate hybrid searches and expose the established retrieval imports."""

import logging
import re
from collections.abc import Collection
from datetime import datetime

from sqlalchemy import case, column, extract, func, or_, select, table, text
from sqlalchemy.orm import Session, defer, joinedload, load_only, selectinload

from .circular_status import AMENDING_RELATIONSHIPS, REPLACING_RELATIONSHIPS, can_change
from .database import collection, embedding_backend
from .models import (
    Circular,
    CircularRelationship,
    RegDocument,
    RegDocumentLink,
    RegDocumentVersion,
)
from .retrieval.evidence import (
    _HEADING_SCAN as _HEADING_SCAN,
    PREVIEW_REGION_CHARS as PREVIEW_REGION_CHARS,
    SNIPPET_WINDOW as SNIPPET_WINDOW,
    MatchEvidence,
    SnippetScorer,
    _collect_evidence as _collect_evidence,
    _preview_region as _preview_region,
    best_window as best_window,
    choose_evidence,
    highlight_terms as highlight_terms,
    is_listing_chunk as is_listing_chunk,
    make_preview,
    order_evidence,
    prepare_chunks as prepare_chunks,
    strip_boilerplate as strip_boilerplate,
)
from .retrieval.lexical import (
    _FTS_CREATE_SQL as _FTS_CREATE_SQL,
    _LAW_FTS_CREATE_SQL as _LAW_FTS_CREATE_SQL,
    FTS_WEIGHTS,
    LAW_FTS_WEIGHTS,
    NON_TEXT_LAW_FILE_TYPES as NON_TEXT_LAW_FILE_TYPES,
    _bm25_order_by,
    _fts_ensure_table,
    _fts_row as _fts_row,
    _law_fts_ensure_table,
    backfill_fts as backfill_fts,
    backfill_laws_fts as backfill_laws_fts,
    delete_circular_fts as delete_circular_fts,
    delete_law_fts as delete_law_fts,
    index_circular_fts as index_circular_fts,
    index_law_fts as index_law_fts,
    searchable_law_version,
)
from .retrieval.ranking import circular_scores, reciprocal_rank_score
from .retrieval.semantic import SemanticRetriever
from .retrieval.terms import (
    MULTIWORD_SYNONYMS as MULTIWORD_SYNONYMS,
    REFERENCE_PATTERN,
    STOPWORDS as STOPWORDS,
    SYNONYMS as SYNONYMS,
    expand_query_tokens,
    resolve_metric_terms as resolve_metric_terms,
    tokenize,
)

logger = logging.getLogger(__name__)

# A circular one of these edges points at is no longer the operative text. 273 of the
# corpus's 3,655 circulars (7.5%) are in this state, and until now nothing in retrieval
# read the column: 13.2% of every result set handed to chat was withdrawn text, 11.9% of
# it in the top three positions. See `docs/CHAT_CONTEXT_PLAN.md` C11.
WITHDRAWN_STATUSES = frozenset({"superseded", "cancelled"})
# An amended circular must never be dropped or demoted. `circular_status` derives the status
# from AMENDING_RELATIONSHIPS, where `adds_to` outnumbers `amends`: in many amended circulars
# nothing that was already there changed.
# Amenders named on a result row, most recent first. Fan-out is a median of 1 and a p90
# of 3, but `BSD Circular No.18 of 2001` has 266 — uncapped, annotating that one row
# would cost ~16,000 characters, which is a fifth of a whole search response spent on a
# list nobody reads past the top of.
MAX_NAMED_AMENDERS = 3


def _relationship_annotation(circular: Circular) -> dict | None:
    """Name the circulars that changed this one, or ``None`` when nothing did.

    A status flag says *that* something happened; it never says what, and the model has
    to notice it among thirty results while answering a question. Measured over the
    traced turns, 64.8% of amended circulars reached the model with no amender anywhere
    in the result set — so it read a figure that is still on the page of a circular still
    in force, with the document that changed it absent.

    The amender is named, not fetched. An annotation is ~140 characters against ~2,000
    for a covering letter, and fetching is an escalation the loop already supports and
    which C1a made cheap. What makes naming *sufficient* is not that the model will
    always follow it but that the omission becomes checkable afterwards: an answer citing
    an amended circular without mentioning the amendment is one join away from a flag.
    """
    edges = [
        edge for edge in (circular.amended_by or [])
        if edge.source is not None
        and can_change(edge.source.id, edge.source.date, circular.id, circular.date)
    ]
    replacing = [edge for edge in edges if edge.type in REPLACING_RELATIONSHIPS]
    amending = [edge for edge in edges if edge.type in AMENDING_RELATIONSHIPS]
    # Replacement wins when both exist: a circular that was amended and later superseded
    # is not "amended", and reporting the amendment would bury the fact that it is gone.
    chosen, key, note = (
        (replacing, "replaced_by",
         "This circular is no longer in force. Read the replacement before quoting it.")
        if replacing else
        (amending, "amended_by",
         "Read the amending circular before quoting a figure from this one.")
    )
    if not chosen:
        return None

    chosen.sort(
        key=lambda edge: (edge.source.date or datetime.min, edge.source.id),
        reverse=True,
    )
    annotation = {
        key: [
            {
                "citation": f"[[circular:{edge.source.id}|{edge.source.display_name}]]",
                "date": edge.source.date.strftime("%Y-%m-%d") if edge.source.date else None,
                "type": edge.type,
            }
            for edge in chosen[:MAX_NAMED_AMENDERS]
        ],
        "note": note,
    }
    if len(chosen) > MAX_NAMED_AMENDERS:
        annotation["older_changes_not_shown"] = len(chosen) - MAX_NAMED_AMENDERS
    return annotation


def _withdrawn_pointer(circular: Circular) -> dict:
    """A withdrawn hit reduced to what makes it findable, and nothing else.

    No body, no passages, no excerpt. The entry exists so the document stays one
    `get_circular_details` call away — measured, a hard filter would take the #1 ranked
    hit out of 12.6% of arms, and a document the corpus holds being answered as "not in
    the corpus" is a worse failure than the one this clause exists to fix.

    `title` earns its ~60 characters: it is the whole of what tells the model whether a
    withdrawn hit is worth opening. The instruction that goes with the list does not
    repeat per row — it is one key on the response, for the reason C1a exists.
    """
    replacement = (_relationship_annotation(circular) or {}).get("replaced_by") or []
    pointer = {
        "citation": f"[[circular:{circular.id}|{circular.display_name}]]",
        "reference": circular.reference,
        "title": circular.title,
        "date": circular.date.strftime("%Y-%m-%d") if circular.date else None,
        "status": circular.status or "active",
    }
    if replacement:
        pointer["superseded_by"] = replacement[0]
    return pointer


def _result_sort_date(item) -> float:
    """Sort key for date-ordering a mixed result list.

    A circular has a publication date; a law has only the moment we first captured its
    current text, since SBP's listing dates are unreliable placeholders.
    """
    if isinstance(item, Circular):
        return item.date.timestamp() if item.date else 0.0
    if isinstance(item, RegDocument):
        version = searchable_law_version(item)
        stamp = (version.first_seen_at if version else None) or item.first_seen_at
        return stamp.timestamp() if stamp else 0.0
    return 0.0


# ---------------------------------------------------------------------------
# Search Engine
# ---------------------------------------------------------------------------


class SearchEngine(SemanticRetriever):
    @property
    def collection(self):
        return collection

    @property
    def embedding_backend(self):
        return embedding_backend

    CANDIDATE_COUNT = 50           # candidates per retrieval method
    VECTOR_OVERFETCH = 5           # neighbours per candidate for wide circular scopes
    _CHROMA_IN_BATCH_SIZE = 500    # max IDs per Chroma `$in` metadata filter batch
    RRF_K = 60                     # RRF damping constant
    TITLE_MATCH_BONUS = 0.05       # per-word title overlap bonus
    DEPT_MATCH_BONUS = 0.02        # per-word department overlap bonus
    RECENCY_WEIGHT = 0.008         # recency decay weight
    REFERENCE_BONUS = 0.5          # bonus for exact reference matches
    EVIDENCE_K = 3                 # matched body chunks retained per result
    # Attachment chunks retained per result. Wider than `EVIDENCE_K` because the
    # count is not the real bound — `_passage_sets` in `ai.py` budgets what goes on
    # the wire by characters, per result and per response — so this only needs to be
    # large enough that the chunk holding the answer survives retrieval. Sized from
    # the case in `_collect_evidence`'s docstring (position 5) with room to spare;
    # `CANDIDATE_COUNT` is the ceiling either way.
    ATTACHMENT_EVIDENCE_K = 8
    # Chunks either side of an attachment hit fetched with it, for the chat arms. See
    # `_expand_attachment_evidence`.
    EVIDENCE_NEIGHBOURS = 1
    FACET_REFERENCES = 40          # reference matches counted: what a page of 20 admits

    @staticmethod
    def _has_circular_filters(**scope) -> bool:
        return any(
            value.strip() if isinstance(value, str) else value
            for name, value in scope.items()
            if name not in ("exact_department", "named_ids")
        )

    def _eligible_circular_ids(
        self,
        db: Session,
        **scope,
    ) -> set[str]:
        """IDs of circulars matching the user-supplied scope predicates."""
        q_obj = self._apply_circular_filters(db.query(Circular.id), **scope)
        return {row[0] for row in q_obj.all()}

    def _fts_ranks(
        self,
        db: Session,
        expanded_tokens: list[str],
        **scope,
    ) -> dict[str, int]:
        """Rank circulars via the persistent FTS5 index for the expanded query.

        Returns ``{circular_id: rank}`` (rank 1 = best), the same shape the old
        in-memory BM25 arm produced, so RRF fusion downstream is unchanged.
        When scope filters are supplied, they are joined onto `circulars` before
        `ORDER BY` and `LIMIT` so in-scope matches are never displaced by
        higher-scoring out-of-scope circulars.
        """
        ranks: dict[str, int] = {}
        terms = [t for t in expanded_tokens if t]
        if not terms:
            return ranks

        # Ensure the virtual table exists so a never-backfilled DB yields an empty
        # lexical arm rather than crashing the query (and poisoning the session).
        _fts_ensure_table(db.connection())

        # Quote every term so FTS5 treats it as a literal (never as a bare
        # operator), doubling any embedded quote; OR them across all columns.
        match_query = " OR ".join('"%s"' % t.replace('"', '""') for t in terms)
        order_by = _bm25_order_by("circulars_fts", FTS_WEIGHTS)
        try:
            if self._has_circular_filters(**scope):
                fts_tbl = table("circulars_fts", column("circular_id"))
                q_obj = (
                    db.query(fts_tbl.c.circular_id)
                    .join(Circular, Circular.id == fts_tbl.c.circular_id)
                    .filter(text("circulars_fts MATCH :mq").bindparams(mq=match_query))
                )
                q_obj = self._apply_circular_filters(q_obj, **scope)
                rows = (
                    q_obj.order_by(text(order_by), Circular.id.asc())
                    .limit(self.CANDIDATE_COUNT)
                    .all()
                )
            else:
                rows = db.execute(
                    text(
                        "SELECT circular_id FROM circulars_fts "
                        "WHERE circulars_fts MATCH :mq "
                        f"ORDER BY {order_by}, circular_id ASC "
                        "LIMIT :lim"
                    ),
                    {"mq": match_query, "lim": self.CANDIDATE_COUNT},
                ).fetchall()
        except Exception:
            logger.exception(
                "FTS5 lexical search failed — falling back to vector/reference only"
            )
            return ranks

        for rank, row in enumerate(rows):
            ranks[row[0]] = rank + 1
        return ranks

    @staticmethod
    def _apply_circular_filters(
        q_obj,
        *,
        start_year: int | None = None,
        end_year: int | None = None,
        department: str | None = None,
        tag: str | None = None,
        statuses: Collection[str] | None = None,
        exact_department: bool = False,
        hide_superseded: bool = False,
        named_ids: Collection[str] = (),
    ):
        """Apply the circular-corpus filters to a query. Shared by every search path.

        `hide_superseded` leaves out superseded circulars except those in `named_ids`, which
        the query asked for by reference: one that is named and missing reads as not held.

        `exact_department` is for a department picked from a list, where "FD" must not also
        mean "SHSFD". A model or a person types one from memory, so the default stays loose:
        "BSD" finds BSD1 and BSD2.
        """
        if start_year:
            if 1 <= start_year <= 9998:
                q_obj = q_obj.filter(Circular.date >= datetime(start_year, 1, 1))
            else:
                q_obj = q_obj.filter(extract('year', Circular.date) >= start_year)
        if end_year:
            if 1 <= end_year <= 9998:
                q_obj = q_obj.filter(Circular.date < datetime(end_year + 1, 1, 1))
            else:
                q_obj = q_obj.filter(extract('year', Circular.date) <= end_year)
        if department and department.strip():
            dept = department.strip()
            q_obj = q_obj.filter(
                Circular.department == dept
                if exact_department
                else or_(
                    Circular.department == dept,
                    Circular.department.ilike(f"%{dept}%"),
                )
            )
        if tag and tag.strip():
            q_obj = q_obj.filter(
                or_(
                    Circular.tags.like(f'%"{tag}"%'),
                    Circular.tags.like(f'%{tag}%'),
                )
            )
        if statuses:
            q_obj = q_obj.filter(func.coalesce(Circular.status, "active").in_(statuses))
        if hide_superseded:
            q_obj = q_obj.filter(or_(
                func.coalesce(Circular.status, "active") != "superseded",
                Circular.id.in_(named_ids),
            ))
        return q_obj

    def _law_fts_ranks(
        self,
        db: Session,
        expanded_tokens: list[str],
        *,
        doc_type: str | None = None,
    ) -> dict[str, int]:
        """Rank laws/regulations via the `laws_fts` index. ``{document_id: rank}``.

        Joins `reg_documents` before ordering and limiting so withdrawn documents
        and out-of-scope `doc_type` rows never consume candidate slots.
        """
        ranks: dict[str, int] = {}
        terms = [t for t in expanded_tokens if t]
        if not terms:
            return ranks

        _law_fts_ensure_table(db.connection())
        match_query = " OR ".join('"%s"' % t.replace('"', '""') for t in terms)
        order_by = _bm25_order_by("laws_fts", LAW_FTS_WEIGHTS)
        try:
            fts_tbl = table("laws_fts", column("document_id"))
            q_obj = (
                db.query(fts_tbl.c.document_id)
                .join(RegDocument, RegDocument.id == fts_tbl.c.document_id)
                .filter(RegDocument.delisted_at.is_(None))
                .filter(text("laws_fts MATCH :mq").bindparams(mq=match_query))
            )
            if doc_type and doc_type.strip():
                q_obj = q_obj.filter(RegDocument.doc_type == doc_type.strip())
            rows = (
                q_obj.order_by(text(order_by), RegDocument.id.asc())
                .limit(self.CANDIDATE_COUNT)
                .all()
            )
        except Exception:
            logger.exception("laws_fts lexical search failed — vector arm only")
            return ranks

        for rank, row in enumerate(rows):
            ranks[row[0]] = rank + 1
        return ranks

    def _law_scores(
        self, query: str, db: Session, query_tokens: list[str], expanded_tokens: list[str],
        doc_type: str | None = None, *, by_date: bool = False,
    ) -> tuple[dict[str, float], dict[str, float], dict[str, list[MatchEvidence]]]:
        """Score using titles and, for mixed date sorting, edition metadata only."""
        fts_ranks = self._law_fts_ranks(db, expanded_tokens, doc_type=doc_type)
        vector_ranks, evidence = self._law_vector_ranks(query, db, doc_type=doc_type)
        candidate_ids = set(fts_ranks) | set(vector_ranks)
        if not candidate_ids:
            return {}, {}, {}

        candidates = db.query(RegDocument).filter(
            RegDocument.id.in_(candidate_ids), RegDocument.delisted_at.is_(None)
        )
        if doc_type and doc_type.strip():
            candidates = candidates.filter(RegDocument.doc_type == doc_type.strip())

        dates = {}
        if by_date:
            # Reuse current_version's ordering and manifest rules without fetching
            # edition bodies for every candidate in the mixed list.
            documents = candidates.options(
                load_only(RegDocument.title, RegDocument.first_seen_at, RegDocument.delisted_at),
                selectinload(RegDocument.versions).load_only(
                    RegDocumentVersion.is_current, RegDocumentVersion.file_type,
                    RegDocumentVersion.first_seen_at,
                ),
            ).all()
            dates = {doc.id: _result_sort_date(doc) for doc in documents}
            titles = [(doc.id, doc.title) for doc in documents]
        else:
            titles = candidates.with_entities(RegDocument.id, RegDocument.title).all()

        query_words = set(query_tokens)
        scores = {}
        for document_id, title in titles:
            score = reciprocal_rank_score(document_id, fts_ranks, vector_ranks, self.RRF_K)
            score += len(query_words.intersection(tokenize(title or ""))) * self.TITLE_MATCH_BONUS
            scores[document_id] = score
        return scores, dates, evidence

    @staticmethod
    def _load_page_laws(db: Session, ids: list[str]) -> dict[str, RegDocument]:
        if not ids:
            return {}
        documents = (
            db.query(RegDocument)
            .options(
                selectinload(RegDocument.versions).defer(RegDocumentVersion.compliance_checklist),
                selectinload(RegDocument.children),
                selectinload(RegDocument.parent),
            )
            .filter(RegDocument.id.in_(ids), RegDocument.delisted_at.is_(None))
            .all()
        )
        return {doc.id: doc for doc in documents}

    def _law_arm(
        self,
        query: str,
        db: Session,
        scorer: SnippetScorer,
        expanded_tokens: list[str],
        limit: int,
    ) -> list[dict]:
        """The law corpus as one unfused, unbonused ranked list — for chat.

        `_law_scores` is the search-UI fusion and adds a title-overlap bonus. That bonus
        is the very thing `dual_arm_search` exists to keep out of a chat tool, so this
        fuses the two law arms with plain RRF and stops there. Each result carries the
        rank each retriever gave it, so a caller can still see where they agreed.
        """
        fts_ranks = self._law_fts_ranks(db, expanded_tokens)
        vector_ranks, evidence = self._law_vector_ranks(query, db)
        candidate_ids = set(fts_ranks) | set(vector_ranks)
        if not candidate_ids:
            return []

        # RRF depends only on ranks. Filter missing/delisted IDs before LIMIT,
        # then selectinload fetches editions only for the winning documents.
        scores = {
            did: reciprocal_rank_score(did, fts_ranks, vector_ranks, self.RRF_K)
            for did in candidate_ids
        }
        documents = (
            db.query(RegDocument)
            .options(selectinload(RegDocument.versions).defer(RegDocumentVersion.compliance_checklist))
            .filter(RegDocument.id.in_(candidate_ids), RegDocument.delisted_at.is_(None))
            .order_by(case(scores, value=RegDocument.id).desc(), RegDocument.id)
            .limit(limit)
            .all()
        )
        results = []
        for document in documents:
            document_id = document.id
            result = self._law_result(document, scorer, evidence)
            result["lexical_rank"] = fts_ranks.get(document_id)
            result["semantic_rank"] = vector_ranks.get(document_id)
            results.append(result)
        return results

    def _evidence_filename(
        self, circular: Circular, evidence: MatchEvidence
    ) -> str | None:
        """The attachment filename a piece of evidence came from, if any."""
        if evidence.source_label:
            return evidence.source_label
        if not evidence.source_id:
            return None
        return next(
            (
                item.filename
                for item in circular.attachments
                if item.id == evidence.source_id
            ),
            None,
        )

    def _circular_result(
        self,
        circular: Circular,
        scorer: SnippetScorer,
        evidence_by_id: dict[str, list[MatchEvidence]],
    ) -> dict:
        """Build one circular search result (snippet + provenance of the match).

        The preview is cut from the chunk the vector arm matched, so the snippet, the
        `match_source` badge and the page citation all describe one passage. The old
        code re-derived the passage independently and then had to check whether the
        two agreed before it dared cite a page; they now agree by construction.

        `passages` carries *every* retained chunk whole, in `order_evidence`'s order —
        densest run first, document order within a run — for readers that can take more
        than one preview. Windowing is safe on prose and unsafe on a table: PDF
        extraction interleaves a table's columns, so a window centred on the query's
        words lands mid-row and can pair one row's label with the next row's figure.
        Whole chunks are the only form of a table that cannot mislead, so the preview
        and the passage list deliberately carry different things — a snippet for a
        human scanning results, and the passage itself for a reader that will quote it.
        """
        evidence_list = order_evidence(
            evidence_by_id.get(circular.id) or [], scorer,
            radius=self.EVIDENCE_NEIGHBOURS,
        )
        passages = [
            {
                "text": item.text,
                "match_source": item.doc_type,
                "attachment_id": item.source_id,
                "attachment_filename": self._evidence_filename(circular, item),
                "source_page": item.page,
                "source_ref": item.source_ref,
                "chunk_index": item.chunk_index,
                "is_neighbour": item.is_neighbour,
            }
            for item in evidence_list
            if item.text
        ]
        chosen = choose_evidence(evidence_list, scorer)
        if chosen is not None:
            evidence, snippet = chosen
            return {
                "result_kind": "circular",
                "circular": circular,
                "snippet": snippet,
                "match_source": evidence.doc_type,
                "attachment_id": evidence.source_id,
                "attachment_filename": self._evidence_filename(circular, evidence),
                "source_ref": evidence.source_ref,
                "source_page": evidence.page,
                "passages": passages,
            }

        # No vector evidence: a lexical-only hit, or Chroma is unavailable. Fall back
        # to scanning the documents themselves. This path cannot cite a page — nothing
        # located the passage, so there is no page to name.
        snippet, source, attachment_id, filename = self._scan_documents(
            circular, scorer
        )
        return {
            "result_kind": "circular",
            "circular": circular,
            "snippet": snippet,
            "match_source": source,
            "attachment_id": attachment_id,
            "attachment_filename": filename,
            # Nothing located a passage, so there is none to hand over whole.
            "passages": [],
        }

    def _latest_laws(
        self, db: Session, limit: int, offset: int, doc_type: str | None = None
    ) -> tuple[list[dict], int]:
        """Empty-query browse for the law corpus: most recently captured first."""
        q_obj = db.query(RegDocument).filter(RegDocument.delisted_at.is_(None))
        if doc_type and doc_type.strip():
            q_obj = q_obj.filter(RegDocument.doc_type == doc_type.strip())
        total = q_obj.count()
        documents = (
            q_obj.options(
                selectinload(RegDocument.versions)
                .defer(RegDocumentVersion.content_text)
                .defer(RegDocumentVersion.compliance_checklist),
                selectinload(RegDocument.children),
                selectinload(RegDocument.parent),
            )
            .order_by(RegDocument.first_seen_at.desc(), RegDocument.id.asc())
            .offset(offset)
            .limit(limit)
            .all()
        )
        scorer = SnippetScorer(set())
        return [self._law_result(document, scorer, {}) for document in documents], total

    def _law_result(
        self,
        document: RegDocument,
        scorer: SnippetScorer,
        evidence_by_id: dict[str, list[MatchEvidence]],
    ) -> dict:
        """Build one law result. Same evidence rule as circulars.

        Laws need this more than circulars do, not less: a captured edition is a whole
        instrument — an FE Manual chapter runs to tens of thousands of words — so a
        preview cut by term density across the full text is picking from an enormous
        field. The matched chunk narrows that to the passage retrieval actually scored.

        Defense-in-depth: never attach passages, snippets, or page citations that cannot
        be tied to the readable current edition in SQLite (preserving title-only discovery
        for eligible stubs and external listings).
        """
        version = searchable_law_version(document)
        has_readable_text = bool(scorer.tokens and version is not None and (version.content_text or "").strip())
        evidence_list = [
            item
            for item in (evidence_by_id.get(document.id) or [])
            if has_readable_text and item.source_id and item.source_id == version.id
        ]
        # Same rule and the same reasoning as `_circular_result`: the preview is a
        # window for a human scanning results, `passages` are whole chunks for a reader
        # that will quote them. A statute needs the second more than a circular does —
        # its "document" is 96k characters, so a window is the only thing a caller
        # could otherwise quote, and a window across a provision boundary quotes half
        # a rule.
        passages = [
            {
                "text": item.text,
                "source_page": item.page,
                "source_ref": item.source_ref,
                "chunk_index": item.chunk_index,
                "version_id": item.source_id,
            }
            for item in evidence_list
            if item.text
        ]
        chosen = choose_evidence(evidence_list, scorer)
        if chosen is not None:
            evidence, snippet = chosen
            return {
                "result_kind": "law",
                "law": document,
                "version": version,
                "snippet": snippet,
                "source_ref": evidence.source_ref,
                "source_page": evidence.page,
                "passages": passages,
            }
        return {
            "result_kind": "law",
            "law": document,
            "version": version,
            "snippet": (
                make_preview(version.content_text or "", scorer)
                if has_readable_text
                else ""
            ),
            # Nothing located a passage, so there is none to hand over whole.
            "passages": [],
        }

    # ------------------------------------------------------------------
    # Reference-pattern search
    # ------------------------------------------------------------------

    @staticmethod
    def _search_by_reference(
        query: str,
        db: Session,
        limit: int,
        **scope,
    ) -> list[Circular]:
        """Return circulars whose reference field matches a reference pattern."""
        match = REFERENCE_PATTERN.search(query)
        if not match:
            return []

        dept_code  = match.group(1).upper()
        doc_type   = (match.group(2) or "").lower().strip()
        num_raw    = match.group(3).lstrip("0") or "0"  # "08" -> "8"
        year       = match.group(4)                      # None when omitted
        if not year:
            # Users and model tools often cite references as
            # "Circular No. 04 dated March 08, 2018" rather than "of 2018".
            year_match = re.search(r"\b(19\d{2}|20\d{2})\b", query)
            year = year_match.group(1) if year_match else None

        # Determine whether the query pins a specific type.
        # "circular letter" / "cir let" → must contain "letter"
        # plain "circular" / "cir"      → must NOT contain "letter"
        # no type token at all          → no type constraint
        is_letter  = bool(re.search(r"let", doc_type))
        is_plain   = bool(doc_type) and not is_letter   # explicitly said "circular" but not "letter"


        # Search broadly in SQL, then parse candidate references in Python.
        # A raw LIKE for "04" also matches "14" and "24".
        q_obj = db.query(Circular).filter(
            or_(
                Circular.reference.ilike(f"%{dept_code}%"),
                Circular.title.ilike(f"%{dept_code}%"),
            )
        )

        # Enforce document-type constraint so "Circular No. 08" ≠ "Circular Letter No. 08"
        if is_letter:
            q_obj = q_obj.filter(
                or_(
                    Circular.reference.ilike("%letter%"),
                    Circular.title.ilike("%letter%"),
                )
            )
        elif is_plain:
            q_obj = q_obj.filter(
                ~Circular.reference.ilike("%letter%"),
                ~Circular.title.ilike("%letter%"),
            )

        # The year the user cites is the one in the *reference number*, which is not
        # always the year SBP published in: EDMD's 2002-2004 circulars all carry a
        # backfilled 2001-03-31 date, and a circular numbered "of 2011" can be dated
        # January 2012. Admit a candidate on either signal here and let
        # reference_matches() settle which one actually governs.
        if year:
            q_obj = q_obj.filter(
                or_(
                    Circular.reference.ilike(f"%{year}%"),
                    extract("year", Circular.date) == int(year),
                )
            )

        # Apply user scope constraints before the candidate limit so out-of-scope
        # references cannot crowd out in-scope matches.
        q_obj = SearchEngine._apply_circular_filters(q_obj, **scope)

        candidates = (
            q_obj.options(load_only(Circular.reference, Circular.title, Circular.date))
            .order_by(Circular.date.desc(), Circular.id.asc())
            .limit(max(limit * 20, 100))
            .all()
        )

        def reference_matches(text: str | None) -> tuple[bool, bool]:
            """Return ``(dated, undated)`` over the occurrences in `text` that match
            the query's department, number and document type.

            `dated` — an occurrence spelled its own year and it is the year asked for.
            `undated` — an occurrence carried no year, so only the circular's date can
            settle it. An occurrence whose year *disagrees* names a different circular
            and sets neither flag.

            The year has to come from the same occurrence that matched the number;
            reading it from anywhere in the string would let an unrelated year in the
            title decide, and titles like "Constitution Petition No.57 Of 2016" carry
            years of their own.
            """
            dated = undated = False
            for candidate in REFERENCE_PATTERN.finditer(text or ""):
                candidate_dept = candidate.group(1).upper()
                candidate_type = (candidate.group(2) or "").lower().strip()
                candidate_num = candidate.group(3).lstrip("0") or "0"
                candidate_year = candidate.group(4)
                candidate_is_letter = bool(re.search(r"let", candidate_type))
                candidate_is_plain = bool(candidate_type) and not candidate_is_letter
                if candidate_dept != dept_code or candidate_num != num_raw:
                    continue
                if is_letter and not candidate_is_letter:
                    continue
                if is_plain and candidate_is_letter:
                    continue
                if candidate_year is None:
                    undated = True
                elif year is None or candidate_year == year:
                    dated = True
            return dated, undated

        def is_match(circular: Circular) -> bool:
            reference_dated, reference_undated = reference_matches(circular.reference)
            title_dated, title_undated = reference_matches(circular.title)
            if reference_dated or title_dated:
                return True
            if not (reference_undated or title_undated):
                return False
            # The reference number gave no year of its own — fall back to the date,
            # which is what references like "FD Circular Letter No. 08 / 2018" need.
            if year is None:
                return True
            return circular.date is not None and circular.date.year == int(year)

        return [circular for circular in candidates if is_match(circular)][:limit]

    # ------------------------------------------------------------------
    # Snippet fallback (no vector evidence)
    # ------------------------------------------------------------------

    def _scan_documents(
        self, circular: Circular, scorer: SnippetScorer,
    ) -> tuple[str, str, str | None, str | None]:
        """Pick a document by token overlap and preview it. Fallback only.

        Used when the vector arm returned nothing for this circular — a lexical-only
        hit, or Chroma being down. It carries the known weakness of scanning whole
        documents (a long attachment's densest window is often prose near the answer
        rather than the answer), which is why it is no longer the primary path.
        """
        candidates: list[tuple[str, str, str | None, str | None]] = [
            (circular.content_text or "", "circular", None, None)
        ]
        candidates.extend(
            (item.content_text or "", "attachment", item.id, item.filename)
            for item in circular.attachments
            if item.content_text
        )

        def score(candidate: tuple[str, str, str | None, str | None]) -> int:
            candidate_tokens = tokenize(candidate[0])
            return sum(token in scorer.tokens for token in candidate_tokens)

        text, source, attachment_id, filename = max(candidates, key=score)
        return (
            make_preview(text, scorer),
            source,
            attachment_id,
            filename,
        )

    # ------------------------------------------------------------------
    # Unfused retrieval (chat)
    # ------------------------------------------------------------------
    def dual_arm_search(
        self,
        query: str,
        db: Session,
        *,
        limit: int = 10,
        department: str | None = None,
        tag: str | None = None,
        start_year: int | None = None,
        end_year: int | None = None,
        include_laws: bool = True,
        include_withdrawn: bool = False,
    ) -> dict[str, list[dict]]:
        """Return the lexical and semantic arms separately, unfused — for chat.

        ``search()`` fuses the two retrievers with RRF and then adds title/recency
        bonuses. That is right for the search UI, where a human scans titles and dates
        and does their own judging. It is wrong for a chat tool, because the bonuses are
        an order of magnitude larger than the entire RRF range: a two-word title match
        is +0.10 against a best-case +0.033 from both arms at rank 1. A circular that
        names the topic only in its body or an annexure therefore cannot outrank one
        that names it in the title, however much better the retrieval judged it to be.

        Handing the model both ranked lists keeps that signal intact and lets it decide,
        which is the one thing an LLM is better at than a scoring formula. Every entry
        carries both `lexical_rank` and `semantic_rank`, so agreement between the arms
        stays visible. Reference-pattern hits come back as their own list rather than as
        a score bonus, for the same reason.

        `law_results` is the law corpus, always searched alongside the circulars rather
        than behind a corpus argument. Which corpus holds an answer is exactly what the
        asker does not know — the 2026-08-23 round has two questions answerable only
        from an Act, and the model routed both to circulars and answered from the wrong
        instrument. A choice it cannot make correctly should not be a choice.

        Laws come back as **one** RRF-fused list where circulars come back as two. The
        split above exists because the title bonus drowned the arms' disagreement; no
        bonus is applied here, so there is nothing to preserve them from, and 135
        indexed documents is a field one list can carry. Circular ranks and law ranks
        are never interleaved: each is a rank within its own candidate pool, so "rank 3"
        in one means nothing against "rank 3" in the other, and merging them would
        invent an ordering the retrievers never expressed.

        `include_laws=False` is for a caller that has applied a circular-only filter
        (`department`, `tag`, the year bounds). Those have no law equivalent, so laws
        would come back unfiltered beside filtered circulars and read as though they had
        passed the same test.
        """
        empty: dict[str, list[dict]] = {
            "reference_matches": [], "lexical_results": [], "semantic_results": [],
            "law_results": [], "withdrawn_matches": [],
        }
        query_tokens = tokenize(query)
        if not query.strip() or not query_tokens:
            return empty

        expanded_tokens = expand_query_tokens(query_tokens)
        # Chat and MCP send plain text. Only the search UI needs HTML highlights.
        scorer = SnippetScorer(set(query_tokens) | set(expanded_tokens), highlight=False)

        # Computed before the circular arms so that the two short-circuits below cannot
        # discard it. A question answerable only from an Act typically matches no
        # circular at all, which is precisely the case that used to return nothing.
        law_results = (
            self._law_arm(query, db, scorer, expanded_tokens, limit)
            if include_laws
            else []
        )
        empty = {**empty, "law_results": law_results}

        has_filters = self._has_circular_filters(
            start_year=start_year,
            end_year=end_year,
            department=department,
            tag=tag,
        )
        eligible_ids: set[str] | None = None
        if has_filters:
            eligible_ids = self._eligible_circular_ids(
                db,
                start_year=start_year,
                end_year=end_year,
                department=department,
                tag=tag,
            )
            if not eligible_ids:
                return empty

        ref_results = self._search_by_reference(
            query,
            db,
            limit,
            start_year=start_year,
            end_year=end_year,
            department=department,
            tag=tag,
        )
        fts_ranks = self._fts_ranks(
            db,
            expanded_tokens,
            start_year=start_year,
            end_year=end_year,
            department=department,
            tag=tag,
        )
        vector_ranks, vector_evidence = self._vector_ranks(
            query, eligible_ids=eligible_ids
        )

        candidate_ids = (
            set(fts_ranks) | set(vector_ranks) | {c.id for c in ref_results}
        )
        if eligible_ids is not None:
            candidate_ids &= eligible_ids
        if not candidate_ids:
            return empty

        # Select the two top-K sets and fetch their union in one statement.
        # Stale IDs must not take a slot. Withdrawn rows DO take one, and are
        # demoted later. A direct reference qualifies independently of rank.
        def winners(ranks: dict[str, int]):
            scoped = {cid: rank for cid, rank in ranks.items() if cid in candidate_ids}
            if len(scoped) <= limit:
                return Circular.id.in_(scoped)
            return Circular.id.in_(
                select(Circular.id)
                .where(Circular.id.in_(scoped))
                .order_by(case(scoped, value=Circular.id), Circular.id)
                .limit(limit)
            )

        referenced = [c.id for c in ref_results if c.id in candidate_ids]
        id_to_circular = {
            c.id: c
            for c in db.query(Circular)
            .options(
                defer(Circular.compliance_checklist),
                joinedload(Circular.attachments),
                # Eager, because the annotation below touches it on every row and a
                # lazy load here is one query per result.
                selectinload(Circular.amended_by).joinedload(CircularRelationship.source).load_only(
                    Circular.reference, Circular.title, Circular.department, Circular.date
                ),
                # The evidence card's REFERENCES line reads these on every row, for the
                # same reason.
                selectinload(Circular.reg_links).joinedload(RegDocumentLink.document),
            )
            .filter(or_(winners(fts_ranks), winners(vector_ranks), Circular.id.in_(referenced)))
            .all()
        }

        # Withdrawn hits are demoted out of the ranked arms, never deleted: they land in
        # `withdrawn_matches` as pointers. Deleting them would make the best-matching
        # document silently invisible — measured, a hard filter removes the #1 ranked hit
        # in 12.6% of arms — and "that is not in the corpus" about a document the corpus
        # holds is a worse failure than the one C11 exists to fix.
        withdrawn = (
            set()
            if include_withdrawn
            else {
                circular_id
                for circular_id, circular in id_to_circular.items()
                if (circular.status or "active") in WITHDRAWN_STATUSES
            }
        )
        demoted: dict[str, None] = {}

        def build(circular_id: str) -> dict:
            # Both lists share `vector_evidence`, so a circular appearing in each gets
            # the same passage quoted rather than two different ones.
            circular = id_to_circular[circular_id]
            result = self._circular_result(circular, scorer, vector_evidence)
            result["lexical_rank"] = fts_ranks.get(circular_id)
            result["semantic_rank"] = vector_ranks.get(circular_id)
            annotation = _relationship_annotation(circular)
            if annotation:
                result.update(annotation)
            return result

        def arm(ranks: dict[str, int]) -> list[str]:
            """The arm's top `limit`, with withdrawn hits set aside rather than replaced.

            The slice comes *before* the split on purpose. Filtering first and slicing
            after would pull the next-ranked circular up into the vacated slot, and since
            that replacement carries a body and passages of its own the response would be
            the same size — the demotion would cost a hit and save nothing. Measured on
            the live corpus: filter-then-slice moves the payload -2.5%, partition moves it
            an order of magnitude further, because a 2,814-character entry becomes a
            pointer instead of becoming a different 2,814-character entry.
            """
            ordered = sorted(
                (cid for cid in ranks if cid in id_to_circular),
                key=lambda cid: (ranks[cid], cid),
            )
            kept = []
            for circular_id in ordered[:limit]:
                if circular_id in withdrawn:
                    demoted.setdefault(circular_id)
                else:
                    kept.append(circular_id)
            return kept

        # `reference_matches` is built from `_search_by_reference` and never consults
        # `withdrawn`: a circular the asker named by reference is returned whatever its
        # status, with the withdrawal stated by the annotation rather than withheld.
        # It is also the *only* path by which a directly-named circular reaches the model
        # — measured on `BC & CPD Circular No. 08 of 2021`, neither ranked arm returns it
        # at all — so applying the status clause uniformly across all three lists would
        # answer "what did circular X say?" with five irrelevant active circulars and no
        # mention of X.
        chosen = {
            "reference_matches": [c.id for c in ref_results if c.id in id_to_circular],
            "lexical_results": arm(fts_ranks),
            "semantic_results": arm(vector_ranks),
        }
        # Only the circulars that will be serialized, in one store round trip, after the
        # arms are cut: the 50 candidates the vector arm scored are five times what the
        # response carries.
        self._expand_attachment_evidence(
            vector_evidence, {cid for ids in chosen.values() for cid in ids}
        )
        arms = {
            key: [build(circular_id) for circular_id in ids]
            for key, ids in chosen.items()
        }
        arms["law_results"] = law_results
        named = {result["circular"].id for result in arms["reference_matches"]}
        arms["withdrawn_matches"] = [
            _withdrawn_pointer(id_to_circular[circular_id])
            for circular_id in demoted
            if circular_id not in named
        ]
        return arms

    # ------------------------------------------------------------------
    # Main search (fused — search UI, browse, laws)
    # ------------------------------------------------------------------
    def _circular_candidates(
        self, query: str, db: Session, expanded_tokens: list[str], ref_limit: int, scope: dict,
    ) -> tuple[set[str], dict[str, int], dict[str, int], dict[str, list[MatchEvidence]]]:
        """What each arm finds inside `scope`: reference matches, lexical ranks, vector ranks
        and the vector arm's evidence. Every arm is scoped before its limit, so a match in
        scope is never displaced by a stronger one outside it.
        """
        eligible_ids: set[str] | None = None
        if self._has_circular_filters(**scope):
            eligible_ids = self._eligible_circular_ids(db, **scope)
            if not eligible_ids:
                return set(), {}, {}, {}

        # 1. Reference-pattern search (exact match)
        ref_ids = {c.id for c in self._search_by_reference(query, db, ref_limit, **scope)}
        # 2. FTS5 lexical arm with synonym-expanded query
        bm25_ranks = self._fts_ranks(db, expanded_tokens, **scope)
        # 3. Vector search (original query — embeddings handle semantics)
        vector_ranks, evidence = self._vector_ranks(query, eligible_ids=eligible_ids)
        if eligible_ids is not None:
            ref_ids &= eligible_ids
            bm25_ranks = {cid: rank for cid, rank in bm25_ranks.items() if cid in eligible_ids}
            vector_ranks = {cid: rank for cid, rank in vector_ranks.items() if cid in eligible_ids}
        return ref_ids, bm25_ranks, vector_ranks, evidence

    def _named_superseded(self, query: str, db: Session, scope: dict) -> set[str]:
        """Superseded circulars the query gives the reference of, within the other filters."""
        scope = {**scope, "statuses": ["superseded"], "hide_superseded": False}
        return {c.id for c in self._search_by_reference(query, db, self.FACET_REFERENCES, **scope)}

    def facets(self, query: str, db: Session, **scope) -> dict:
        """Circulars per year, department and status: ``{"years": {2024: 3}, …}``, and how
        many superseded ones `hide_superseded` leaves out.

        Each is counted without its own filter, so choosing a year does not empty the other
        years. Without a query the counts are exact. With one they cover what `search` would
        rank, which is the best matches and not every circular containing the words; a filter
        applied afterwards looks deeper, and can find more than was counted here.
        """
        expanded_tokens = expand_query_tokens(tokenize(query))
        named = self._named_superseded(query, db, scope) if scope.get("hide_superseded") else set()
        scope["named_ids"] = named
        dimensions = {
            "years": (extract("year", Circular.date), ("start_year", "end_year")),
            "departments": (Circular.department, ("department",)),
            "statuses": (func.coalesce(Circular.status, "active"), ("statuses", "hide_superseded", "named_ids")),
        }
        candidates: dict[tuple, set[str]] = {}
        counts = {}
        for name, (value, own) in dimensions.items():
            rest = {key: held for key, held in scope.items() if held and key not in own}
            rows = db.query(value, func.count(Circular.id))
            if expanded_tokens:
                # Most searches filter on nothing here, and then all three share one pass.
                key = tuple(sorted((k, str(v)) for k, v in rest.items() if k != "exact_department"))
                if key not in candidates:
                    refs, lexical, semantic, _ = self._circular_candidates(
                        query, db, expanded_tokens, self.FACET_REFERENCES, rest
                    )
                    candidates[key] = refs | set(lexical) | set(semantic)
                rows = rows.filter(Circular.id.in_(candidates[key]))
            else:
                rows = self._apply_circular_filters(rows, **rest)
            counts[name] = {held: count for held, count in rows.group_by(value).all() if held}
        counts["superseded_hidden"] = (
            max(0, counts["statuses"].get("superseded", 0) - len(named))
            if scope.get("hide_superseded") else 0
        )
        return counts

    def search(
        self, query: str, db: Session, limit: int = 20,
        offset: int = 0,
        start_year: int | None = None,
        end_year: int | None = None,
        department: str | None = None,
        sort_by: str = "relevance",
        tag: str | None = None,
        source: str = "circulars",
        doc_type: str | None = None,
        statuses: Collection[str] | None = None,
        exact_department: bool = False,
        hide_superseded: bool = False,
    ) -> tuple[list[dict], int]:
        """Hybrid search returning ``([{dict}, …], total_count)``.

        `source` selects the corpus: ``circulars`` (default — unchanged behavior),
        ``laws``, or ``all``. Every result carries `result_kind` so a caller can tell
        which shape it got: circular results keep their `circular` key, law results carry
        `law` plus the `version` whose text matched.

        The default stays `circulars` because rendering law results is frontend work this
        phase deliberately leaves out; flipping it is a one-line change once the SPA can
        badge them. `department`, `tag` and the year bounds are circular-only concepts and
        are simply not applied to the law arm; `doc_type` is the law-side filter.
        """
        include_circulars = source in ("circulars", "all")
        include_laws = source in ("laws", "all")
        if not include_circulars and not include_laws:
            raise ValueError(f"Unknown search source: {source!r}")

        scope = {
            "start_year": start_year,
            "end_year": end_year,
            "department": department,
            "tag": tag,
            "statuses": statuses,
            "exact_department": exact_department,
            "hide_superseded": hide_superseded,
        }
        if hide_superseded and include_circulars:
            scope["named_ids"] = self._named_superseded(query, db, scope)
        query_tokens = tokenize(query)

        # Empty query → return the latest of whichever corpus was asked for
        if not query.strip() or not query_tokens:
            if not include_circulars:
                return self._latest_laws(db, limit, offset, doc_type)
            q_obj = self._apply_circular_filters(db.query(Circular), **scope)
            total = q_obj.count()
            circulars = (
                q_obj.options(
                    defer(Circular.content_text),
                    defer(Circular.compliance_checklist),
                )
                .order_by(Circular.date.desc(), Circular.id.asc())
                .offset(offset)
                .limit(limit)
                .all()
            )
            return (
                [{"result_kind": "circular", "circular": c, "snippet": ""} for c in circulars],
                total,
            )

        expanded_tokens = expand_query_tokens(query_tokens)
        scorer = SnippetScorer(set(query_tokens) | set(expanded_tokens))
        if not include_circulars:
            scores, _, law_evidence = self._law_scores(
                query, db, query_tokens, expanded_tokens, doc_type
            )
            ordered_ids = sorted(scores, key=lambda did: (-scores[did], did))
            total = len(ordered_ids)
            page_ids = ordered_ids[offset:offset + limit]
            documents = self._load_page_laws(db, page_ids)
            return (
                [
                    self._law_result(
                        documents[document_id], scorer, law_evidence
                    )
                    for document_id in page_ids if document_id in documents
                ],
                total,
            )

        ref_ids, bm25_ranks, vector_ranks, vector_evidence = self._circular_candidates(
            query, db, expanded_tokens, limit * 2, scope
        )
        # 4. Reciprocal Rank Fusion + bonuses
        all_candidate_ids = set(bm25_ranks) | set(vector_ranks) | ref_ids

        # Rank using lightweight metadata columns only; full rows and attachments are
        # batch-loaded below strictly for the selected page.
        rank_meta = (
            {
                row.id: row
                for row in db.query(
                    Circular.id,
                    Circular.title,
                    Circular.department,
                    Circular.date,
                )
                .filter(Circular.id.in_(all_candidate_ids))
                .all()
            }
            if all_candidate_ids
            else {}
        )

        rrf_scores = circular_scores(
            rank_meta, bm25_ranks, vector_ranks, ref_ids, query_tokens, self, datetime.now()
        )

        def _load_page_circulars(page_ids: list[str]) -> dict[str, Circular]:
            if not page_ids:
                return {}
            rows = (
                db.query(Circular)
                .options(
                    defer(Circular.compliance_checklist),
                    selectinload(Circular.attachments),
                )
                .filter(Circular.id.in_(page_ids))
                .all()
            )
            return {c.id: c for c in rows}

        # 5. Sort — with laws merged in when asked for. Both corpora produce RRF scores
        # on the same scale and constant, so one sorted list is meaningful.
        if include_laws:
            law_scores, law_dates, law_evidence = self._law_scores(
                query, db, query_tokens, expanded_tokens, doc_type, by_date=sort_by == "date"
            )
            merged = [("circular", cid, score) for cid, score in rrf_scores.items()]
            merged += [("law", did, score) for did, score in law_scores.items()]
            if sort_by == "date":
                merged.sort(
                    key=lambda item: (
                        -(
                            (rank_meta[item[1]].date.timestamp() if rank_meta[item[1]].date else 0.0)
                            if item[0] == "circular"
                            else law_dates[item[1]]
                        ),
                        item[0],
                        item[1],
                    ),
                )
            else:
                merged.sort(key=lambda item: (-item[2], item[0], item[1]))
            total = len(merged)
            page_slice = merged[offset:offset + limit]
            page_circulars = _load_page_circulars(
                [item_id for kind, item_id, _ in page_slice if kind == "circular"]
            )
            law_documents = self._load_page_laws(
                db, [item_id for kind, item_id, _ in page_slice if kind == "law"]
            )
            ordered = []
            for kind, item_id, _score in page_slice:
                if kind == "law":
                    if item_id not in law_documents:
                        continue
                    ordered.append(
                        self._law_result(
                            law_documents[item_id], scorer, law_evidence
                        )
                    )
                    continue
                circular = page_circulars.get(item_id)
                if circular is not None:
                    ordered.append(
                        self._circular_result(circular, scorer, vector_evidence)
                    )
            return ordered, total

        if sort_by == "date":
            # Sort valid candidates by date with deterministic ID tie-breaker
            sorted_ids = sorted(
                rank_meta,
                key=lambda cid: (
                    -(rank_meta[cid].date.timestamp() if rank_meta[cid].date else 0),
                    cid,
                ),
            )
            total = len(sorted_ids)
            sorted_ids = sorted_ids[offset:offset + limit]
        else:
            sorted_ids = sorted(
                rrf_scores, key=lambda cid: (-rrf_scores[cid], cid),
            )
            total = len(sorted_ids)
            sorted_ids = sorted_ids[offset:offset + limit]

        if not sorted_ids:
            return [], total

        # 6. Load full rows + attachments strictly for the selected page and generate snippets
        id_to_circular = _load_page_circulars(sorted_ids)
        ordered: list[dict] = []
        for cid in sorted_ids:
            c = id_to_circular.get(cid)
            if c:
                ordered.append(
                    self._circular_result(c, scorer, vector_evidence)
                )

        return ordered, total


search_engine = SearchEngine()
