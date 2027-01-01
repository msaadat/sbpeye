"""Vector retrieval scoped by corpus, filters and the current law edition."""

import logging
from collections.abc import Iterable

from sqlalchemy import func
from sqlalchemy.orm import Session

from ..models import RegDocument, RegDocumentVersion
from ..vector_store import CIRCULAR_FILTER, LAW_FILTER, SplitIndex, circular_store, law_store
from .evidence import (
    MatchEvidence,
    _collect_evidence,
    _evidence_from_chunk,
    is_listing_chunk,
)
from .lexical import NON_TEXT_LAW_FILE_TYPES

logger = logging.getLogger(__name__)


class SemanticRetriever:
    """The search engine supplies the active collection, embedding backend and limits."""

    @staticmethod
    def _slice_chroma_results(results: dict, indices: list[int]) -> dict:
        """Rebuild a Chroma response keeping only `indices` in order."""
        return {
            field: [[results[field][0][i] for i in indices]]
            for field in ("ids", "metadatas", "documents", "distances")
            if results.get(field) and results[field]
        }

    def _query_chunks_batched(
        self,
        embeddings,
        *,
        store,
        where_base: dict | None,
        id_field: str,
        ids: list[str],
        keep_chunk,
        n_results: int,
    ) -> dict:
        """Query Chroma scoped to `ids` (in bounded `$in` batches) and merge by distance."""
        if not ids:
            return {"ids": [[]], "metadatas": [[]], "documents": [[]], "distances": [[]]}

        merged: dict[str, tuple[float, int, str, dict, str]] = {}
        order_counter = 0
        for start in range(0, len(ids), self._CHROMA_IN_BATCH_SIZE):
            batch = ids[start : start + self._CHROMA_IN_BATCH_SIZE]
            id_clause = {id_field: {"$in": batch}}
            where = {"$and": [where_base, id_clause]} if where_base else id_clause
            res = store.query(
                query_embeddings=embeddings,
                n_results=n_results,
                where=where,
                include=["metadatas", "documents", "distances"],
            )
            res_ids = res["ids"][0] if res.get("ids") and res["ids"] else []
            res_metas = res["metadatas"][0] if res.get("metadatas") and res["metadatas"] else []
            res_docs = res["documents"][0] if res.get("documents") and res["documents"] else []
            res_dists = res["distances"][0] if res.get("distances") and res["distances"] else []
            for i, chunk_id in enumerate(res_ids):
                meta = res_metas[i] if i < len(res_metas) else {}
                if not keep_chunk(meta or {}):
                    continue
                doc = res_docs[i] if i < len(res_docs) else ""
                dist = res_dists[i] if i < len(res_dists) else None
                sort_dist = float(dist) if dist is not None else float("inf")
                existing = merged.get(chunk_id)
                if existing is None or sort_dist < existing[0]:
                    merged[chunk_id] = (sort_dist, order_counter, chunk_id, meta or {}, doc)
                    order_counter += 1

        ranked = sorted(merged.values(), key=lambda row: (row[0], row[1]))[:n_results]
        return {
            "ids": [[row[2] for row in ranked]],
            "metadatas": [[row[3] for row in ranked]],
            "documents": [[row[4] for row in ranked]],
            "distances": [[None if row[0] == float("inf") else row[0] for row in ranked]],
        }

    def _vector_ranks(
        self, query: str, *, eligible_ids: set[str] | None = None
    ) -> tuple[dict[str, int], dict[str, list[MatchEvidence]]]:
        """Rank circulars via Chroma. ``({circular_id: rank}, {circular_id: evidence})``.

        Chunks are collapsed to their parent circular for ranking; the chunks
        themselves come back as evidence, so a result can quote the passage that
        actually matched instead of hunting for one afterwards. A vector-store
        failure degrades to an empty arm rather than taking the whole search down.

        When `eligible_ids` is supplied (a filtered search), retrieval is scoped
        to those circular IDs before the candidate cap is applied so in-scope
        matches cannot be displaced by higher-scoring out-of-scope chunks.
        """
        if eligible_ids is not None and not eligible_ids:
            return {}, {}

        try:
            embeddings = self.embedding_backend.embed_queries([query])
            store = circular_store(self.collection)
            where = None if isinstance(self.collection, SplitIndex) else CIRCULAR_FILTER

            def eligible(meta):
                return meta.get("doc_type") in ("circular", "attachment") and (
                    eligible_ids is None or meta.get("circular_id") in eligible_ids
                )

            # Small scopes fit a single ID query. Wide scopes first try one
            # corpus-filtered search, then refill in ID batches only if needed.
            results = None
            if eligible_ids is None or len(eligible_ids) > self._CHROMA_IN_BATCH_SIZE:
                requested = self.CANDIDATE_COUNT
                if eligible_ids is not None:
                    requested *= self.VECTOR_OVERFETCH
                raw = store.query(
                    query_embeddings=embeddings,
                    n_results=requested,
                    where=where,
                    include=["metadatas", "documents", "distances"],
                )
                metas = (raw.get("metadatas") or [[]])[0]
                keep = [i for i, meta in enumerate(metas) if eligible(meta or {})]
                if eligible_ids is None or len(keep) >= self.CANDIDATE_COUNT or len(metas) < requested:
                    results = self._slice_chroma_results(raw, keep[:self.CANDIDATE_COUNT])

            if results is None:
                results = self._query_chunks_batched(
                    embeddings,
                    store=store,
                    where_base=where,
                    id_field="circular_id",
                    ids=sorted(eligible_ids),
                    keep_chunk=eligible,
                    n_results=self.CANDIDATE_COUNT,
                )
        except Exception:
            logger.exception(
                "ChromaDB vector search failed — falling back to BM25-only"
            )
            return {}, {}

        return _collect_evidence(
            results, "circular_id", self.EVIDENCE_K, self.ATTACHMENT_EVIDENCE_K
        )

    def _expand_attachment_evidence(
        self,
        evidence_by_id: dict[str, list[MatchEvidence]],
        circular_ids: set[str],
    ) -> None:
        """Fetch the chunks either side of each attachment hit, for `circular_ids`.

        In place, one Chroma `get` for all of them. An annexure is numbered in
        paragraphs and the chunker does not respect them: "4.11. Stable retail deposits
        are the amount of the retail deposits that are fully insured…" ends one chunk
        and the conditions it goes on to list open the next. A hit on either half,
        served alone, is a definition with its conditions missing — the failure
        `LAW_NEIGHBOUR_CHUNKS` fixed for statutes, arriving here from the other corpus.

        Body chunks are not expanded: a covering letter short enough to matter travels
        whole as `full_circular_text`. Neighbours are marked `is_neighbour`, so they
        never pick the snippet or the cited page, and `order_evidence` keeps them
        beside the hit they belong to. Index ids are ``{attachment_id}__chunk_{n}``,
        written by `scraper.circulars._replace_document_chunks`; a store that cannot
        answer leaves the evidence exactly as it was.
        """
        if self.EVIDENCE_NEIGHBOURS <= 0:
            return
        wanted: dict[str, tuple[str, int]] = {}
        for circular_id in circular_ids:
            items = evidence_by_id.get(circular_id) or []
            present = {
                (item.source_id, item.chunk_index)
                for item in items
                if item.doc_type == "attachment" and item.chunk_index is not None
            }
            for item in items:
                if (
                    item.doc_type != "attachment"
                    or item.chunk_index is None
                    or not item.source_id
                    # A contents page's neighbours are more contents page.
                    or is_listing_chunk(item.text)
                ):
                    continue
                for offset in range(-self.EVIDENCE_NEIGHBOURS, self.EVIDENCE_NEIGHBOURS + 1):
                    index = item.chunk_index + offset
                    if offset == 0 or index < 0 or (item.source_id, index) in present:
                        continue
                    wanted[f"{item.source_id}__chunk_{index}"] = (circular_id, index)
        if not wanted:
            return
        try:
            stored = circular_store(self.collection).get(
                ids=list(wanted), include=["documents", "metadatas"]
            )
        except Exception:
            logger.info("Neighbour chunk fetch unavailable", exc_info=True)
            return
        ids = stored.get("ids") or []
        documents = stored.get("documents") or []
        metadatas = stored.get("metadatas") or []
        for position, chunk_id in enumerate(ids):
            if chunk_id not in wanted or position >= len(documents):
                continue
            text = documents[position]
            if not text or is_listing_chunk(text):
                continue
            meta = metadatas[position] if position < len(metadatas) else {}
            circular_id, _ = wanted[chunk_id]
            neighbour = _evidence_from_chunk(meta or {}, text, None)
            evidence_by_id.setdefault(circular_id, []).append(
                MatchEvidence(**{**neighbour.__dict__, "is_neighbour": True})
            )

    @staticmethod
    def _valid_law_versions(
        db: Session,
        document_ids: Iterable[str] | None = None,
        *,
        doc_type: str | None = None,
    ) -> dict[str, str]:
        """Authoritative ``{document_id: current_version_id}`` from SQLite in one SQL query.

        Only non-delisted documents (matching `doc_type`, if given) whose
        `searchable_law_version()` is non-manifest and has non-empty text are
        eligible to supply semantic hits or passages.
        """
        q_obj = (
            db.query(
                RegDocument.id,
                RegDocumentVersion.id,
                RegDocumentVersion.file_type,
                func.length(func.trim(func.coalesce(RegDocumentVersion.content_text, ""))),
            )
            .join(RegDocumentVersion, RegDocumentVersion.document_id == RegDocument.id)
            .filter(RegDocument.delisted_at.is_(None))
            .filter(RegDocumentVersion.is_current == 1)
        )
        if document_ids is not None:
            ids_list = list(document_ids)
            if not ids_list:
                return {}
            q_obj = q_obj.filter(RegDocument.id.in_(ids_list))
        if doc_type and doc_type.strip():
            q_obj = q_obj.filter(RegDocument.doc_type == doc_type.strip())

        valid: dict[str, str] = {}
        # Order by `first_seen_at` to match `RegDocument.current_version`'s rule.
        for doc_id, version_id, file_type, text_len in q_obj.order_by(
            RegDocumentVersion.first_seen_at.asc()
        ).all():
            if doc_id in valid:
                continue
            if file_type not in NON_TEXT_LAW_FILE_TYPES and (text_len or 0) > 0:
                valid[doc_id] = version_id
        return valid

    @staticmethod
    def _is_valid_law_chunk(meta: dict, valid_versions: dict[str, str]) -> bool:
        if not isinstance(meta, dict):
            return False
        doc_kind = meta.get("doc_type")
        kind = meta.get("kind")
        if (doc_kind and doc_kind != "law") or (kind and kind != "law"):
            return False
        doc_id = meta.get("document_id")
        version_id = meta.get("version_id")
        if not doc_id or not version_id:
            return False
        return valid_versions.get(doc_id) == version_id

    def _law_vector_ranks(
        self,
        query: str,
        db: Session | None = None,
        *,
        doc_type: str | None = None,
    ) -> tuple[dict[str, int], dict[str, list[MatchEvidence]]]:
        """Rank laws via Chroma, restricted to validated current-edition law chunks.

        Returns ``({document_id: rank}, {document_id: [MatchEvidence, …]})``.

        Every returned chunk is verified against SQLite's authoritative edition in
        force before scoring, evidence caps, or snippet selection. Chunks with
        missing/mismatched `version_id`, delisted documents, missing current text,
        or manifest versions are rejected; if invalid hits displaced valid ones,
        the candidate pool is refilled against the authoritative current versions.
        """
        try:
            embeddings = self.embedding_backend.embed_queries([query])
            store = law_store(self.collection)
            where = None if isinstance(self.collection, SplitIndex) else LAW_FILTER
            if db is None:
                results = store.query(
                    query_embeddings=embeddings,
                    n_results=self.CANDIDATE_COUNT,
                    where=where,
                    include=["metadatas", "documents", "distances"],
                )
            elif doc_type and doc_type.strip():
                valid_versions = self._valid_law_versions(db, doc_type=doc_type)
                if not valid_versions:
                    return {}, {}
                results = self._query_chunks_batched(
                    embeddings,
                    store=store,
                    where_base=where,
                    id_field="version_id",
                    ids=sorted(valid_versions.values()),
                    keep_chunk=lambda meta: self._is_valid_law_chunk(meta, valid_versions),
                    n_results=self.CANDIDATE_COUNT,
                )
            else:
                raw = store.query(
                    query_embeddings=embeddings,
                    n_results=self.CANDIDATE_COUNT,
                    where=where,
                    include=["metadatas", "documents", "distances"],
                )
                metas = raw["metadatas"][0] if raw.get("metadatas") and raw["metadatas"] else []
                doc_ids = {
                    meta.get("document_id")
                    for meta in metas
                    if isinstance(meta, dict) and meta.get("document_id")
                }
                if not doc_ids:
                    return {}, {}
                valid_versions = self._valid_law_versions(db, doc_ids)
                keep = [
                    i
                    for i, meta in enumerate(metas)
                    if self._is_valid_law_chunk(meta or {}, valid_versions)
                ]
                if len(keep) < self.CANDIDATE_COUNT and len(metas) >= self.CANDIDATE_COUNT:
                    # Invalid hits (orphan/superseded/delisted/manifest) filled part or all
                    # of the initial top-N; refill directly from authoritative in-force
                    # versions so valid documents are not displaced.
                    all_valid = self._valid_law_versions(db)
                    if all_valid:
                        results = self._query_chunks_batched(
                            embeddings,
                            store=store,
                            where_base=where,
                            id_field="version_id",
                            ids=sorted(all_valid.values()),
                            keep_chunk=lambda meta: self._is_valid_law_chunk(meta, all_valid),
                            n_results=self.CANDIDATE_COUNT,
                        )
                    else:
                        return {}, {}
                else:
                    results = self._slice_chroma_results(raw, keep[: self.CANDIDATE_COUNT])
        except Exception:
            logger.exception("ChromaDB law vector search failed — lexical arm only")
            return {}, {}

        return _collect_evidence(results, "document_id", self.EVIDENCE_K)
