"""Structured generation for circulars and laws."""

import hashlib
import json
import re
import time
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

from ..llm_debug import emit_event
from .providers import (
    _is_context_size_error,
    is_rate_limit_error,
    is_transient_error,
)

# Source text per extraction call, however large the model's window. The answer is longer
# than the input (6,700 tokens in, 9,000 out), so a larger batch runs into the model's own
# output limit and loses more when it fails. A circular letter still travels whole.
_MAX_EXTRACTION_INPUT_TOKENS = 6_000

TAG_TAXONOMY = [
    "AML",
    "CFT",
    "KYC",
    "CDD",
    "EDD",
    "Sanctions",
    "Compliance",
    "Forex",
    "Remittance",
    "Exchange Rate",
    "Export",
    "Import",
    "Trade Finance",
    "LC",
    "Guarantees",
    "Prudential",
    "Capital Adequacy",
    "Liquidity",
    "Risk Management",
    "Corporate Governance",
    "Payment Systems",
    "Digital Banking",
    "RAAST",
    "RTGS",
    "Card Operations",
    "Consumer Protection",
    "Microfinance",
    "Islamic Banking",
    "Sukuk",
    "Reporting",
    "IT",
    "Cybersecurity",
    "Branch Licensing",
    "Penalty",
    "Interest Rate",
    "Monetary Policy",
    "Tax",
    "Housing Finance",
    "SME Finance",
    "Agriculture Credit",
    "Sustainable Finance",
    "Deposit Insurance",
    "Anti-Fraud",
    "Data Privacy",
    "Outsourcing",
    "Internal Audit",
    "Credit Risk",
    "Market Risk",
    "Operational Risk",
    "Treasury",
]


# Relationship extraction reads the whole cover letter: supersession clauses often sit
# at the very end, past the default max_context_tokens clip. 24k chars covers the
# longest cover letter observed in the DB while still bounding pathological inputs.
RELATIONSHIP_CONTEXT_CHARS = 24_000

class GenerationMixin:
    """Document analysis tasks using the host client’s completion methods."""

    def _truncate_context(self, content_text: str, limit: int | None = None) -> str:
        """Clip document text to the configured context budget before prompting."""
        if limit is None:
            limit = self.config.max_context_tokens
        return content_text[:limit] if len(content_text) > limit else content_text

    def summarize(self, title: str, content_text: str, *, subject: str = "circular") -> str:
        system = f"You are a concise financial regulations analyst. Summarize the following SBP {subject} in 3-5 sentences, focusing on the key regulatory changes, requirements, and impact on banks/DFIs/MFBs. Be factual and specific."
        truncated = self._truncate_context(content_text)
        user = f"Title: {title}\n\nContent:\n{truncated}"
        result = self._complete(system, user)
        return result.strip()

    def reduce_summaries(
        self, title: str, summaries: list[str], *, subject: str = "document"
    ) -> str:
        """Fold per-section summaries of one long document into a single summary.

        The map half of summarising something too long to read in one call. A law runs to
        382k characters, where a circular is a two-page letter — sending the head of it and
        calling the result a summary would describe the title page.
        """
        system = (
            f"You are a concise financial regulations analyst. You are given ordered "
            f"section summaries of a single SBP {subject}. Write one 3-5 sentence summary "
            "of the whole document, focusing on the obligations it imposes and who they "
            "apply to. Do not mention sections, summaries, or that the document was split. "
            "Be factual and specific."
        )
        sections = "\n\n".join(
            f"[Section {index}]\n{summary}" for index, summary in enumerate(summaries, 1)
        )
        user = f"Title: {title}\n\nSection summaries:\n{sections}"
        return self._complete(system, user).strip()

    def generate_tags(
        self, title: str, content_text: str, *, subject: str = "circular"
    ) -> list[str]:
        system = f"You are a financial regulations classifier. Select the most relevant tags from the following taxonomy that apply to the given SBP {subject}.\n\nTaxonomy: {json.dumps(TAG_TAXONOMY)}\n\nReturn ONLY a JSON object with a 'tags' key containing a list of 1-5 selected tag strings from the taxonomy."
        truncated = self._truncate_context(content_text)
        user = f"Title: {title}\n\nContent:\n{truncated}"
        result = self._complete(
            system,
            user,
            json_schema={
                "type": "object",
                "properties": {
                    "tags": {
                        "type": "array",
                        "items": {"type": "string", "enum": TAG_TAXONOMY},
                        "maxItems": 5,
                    },
                },
                "required": ["tags"],
                "additionalProperties": False,
            },
        )
        try:
            parsed = json.loads(result)
        except json.JSONDecodeError as exc:
            raise ValueError("The model returned invalid JSON for tags.") from exc
        tags = parsed.get("tags") if isinstance(parsed, dict) else None
        if not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags):
            raise ValueError("The model returned an invalid tags payload.")
        valid_tags = [tag for tag in tags if tag in TAG_TAXONOMY]
        if not valid_tags:
            valid_tags = tags[:5]
        return valid_tags[:5]

    @staticmethod
    def _response_excerpt(result: str, limit: int = 300) -> str:
        compact = re.sub(r"\s+", " ", result or "").strip()
        return compact[:limit] + ("..." if len(compact) > limit else "")

    @staticmethod
    def _parse_json_object(result: str) -> dict[str, Any]:
        text = (result or "").strip()
        if not text:
            raise ValueError("The model returned an empty checklist response.")

        candidates = [text]
        fenced = re.fullmatch(
            r"```(?:json)?\s*(.*?)\s*```",
            text,
            flags=re.IGNORECASE | re.DOTALL,
        )
        if fenced:
            candidates.insert(0, fenced.group(1).strip())
        decoder = json.JSONDecoder()
        for start, char in enumerate(text):
            if char not in "[{":
                continue
            try:
                _, end = decoder.raw_decode(text[start:])
            except json.JSONDecodeError:
                continue
            candidates.append(text[start:start + end])
            break

        for candidate in candidates:
            try:
                parsed = json.loads(candidate)
                if isinstance(parsed, str):
                    parsed = json.loads(parsed)
            except (json.JSONDecodeError, TypeError):
                continue
            if isinstance(parsed, dict):
                return parsed
            if isinstance(parsed, list):
                return {"items": parsed}
        raise ValueError("The model returned an invalid checklist JSON payload.")

    @staticmethod
    def _checklist_extraction_schema() -> dict[str, Any]:
        string_field = {"type": "string"}
        return {
            "type": "object",
            "properties": {
                "items": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "requirement": string_field,
                            "classification": {
                                "type": "string",
                                "enum": ["required", "optional"],
                            },
                            "actor": string_field,
                            "action": string_field,
                            "object": string_field,
                            "conditions": string_field,
                            "deadline": string_field,
                            "evidence": string_field,
                            "applicability": string_field,
                            "source_unit_ids": {
                                "type": "array",
                                "items": {"type": "string"},
                                "minItems": 1,
                            },
                        },
                        "required": ["requirement", "classification", "source_unit_ids"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["items"],
            "additionalProperties": False,
        }

    @classmethod
    def _parse_checklist_items(
        cls,
        result: str,
        valid_source_ids: set[str],
    ) -> list[dict[str, Any]]:
        parsed = cls._parse_json_object(result)
        entries = parsed.get("items", parsed.get("checklist_items", parsed.get("checklist")))
        if not isinstance(entries, list):
            raise ValueError("The model returned a checklist payload without an items array.")

        normalized: list[dict[str, Any]] = []
        for entry in entries:
            if not isinstance(entry, dict):
                raise ValueError("The model returned a non-object checklist item.")
            requirement = entry.get("requirement", entry.get("item"))
            if not isinstance(requirement, str) or len(requirement.strip()) < 8:
                raise ValueError("The model returned a checklist item without a usable requirement.")
            classification = entry.get("classification")
            if classification is None and isinstance(entry.get("action_required"), bool):
                classification = "required" if entry["action_required"] else "optional"
            classification = str(classification or "").strip().lower()
            if classification not in {"required", "optional"}:
                raise ValueError("The model returned an invalid checklist classification.")

            source_ids = entry.get(
                "source_unit_ids",
                entry.get("source_ids", entry.get("citations", [])),
            )
            if isinstance(source_ids, str):
                source_ids = [source_ids]
            if not isinstance(source_ids, list):
                raise ValueError("The model returned invalid source citations.")
            citations_provided = bool(source_ids)
            cited = list(dict.fromkeys(
                str(source_id) for source_id in source_ids
                if str(source_id) in valid_source_ids
            ))
            if not cited and not citations_provided and len(valid_source_ids) == 1:
                cited = list(valid_source_ids)
            if not cited:
                raise ValueError("The model returned a checklist item without a valid source citation.")

            item = {
                "requirement": re.sub(r"\s+", " ", requirement).strip(),
                "classification": classification,
                "source_unit_ids": cited,
            }
            for field_name in (
                "actor", "action", "object", "conditions", "deadline", "evidence", "applicability"
            ):
                value = entry.get(field_name, "")
                item[field_name] = re.sub(r"\s+", " ", str(value or "")).strip()
            normalized.append(item)
        return normalized

    _CHECKLIST_SYSTEM_PROMPT = (
        "You are a conservative SBP regulatory compliance analyst. Extract "
        "actionable compliance requirements from the SOURCE BLOCKS below. The "
        "text may contain several sections, forms, or tables; read them together "
        "as one corpus so related clauses inform each other.\n\n"
        "INCLUDE: explicit duties, prohibitions, eligibility conditions, "
        "controls, deadlines, recordkeeping, submission requirements, required "
        "evidence, and explicit permissions or recommendations.\n"
        "EXCLUDE: headings, definitions without an obligation, explanatory "
        "narrative, addresses, greetings, signature labels, blank form fields, "
        "empty table cells, and formatting fragments. For forms and tables, "
        "extract only substantive required fields, attestations, evidence, "
        "submission actions, or format constraints; never turn individual words "
        "or decorative labels into items.\n"
        "GROUPING: combine an introductory clause with its dependent list when "
        "they form one obligation, but keep genuinely separate actions separate.\n"
        "CLASSIFICATION: use \"required\" for duties, prohibitions, conditions, "
        "and mandatory evidence; use \"optional\" only for explicit permissions "
        "or recommendations.\n"
        "FIELDS: each item is a JSON object with these keys: \"requirement\" (one "
        "self-contained sentence of at least 8 characters stating the obligation), "
        "\"classification\" (\"required\" or \"optional\"), \"actor\", \"action\", "
        "\"object\", \"conditions\", \"deadline\", \"evidence\", \"applicability\", "
        "and \"source_unit_ids\". Populate actor, action, object, conditions, "
        "deadline, evidence, and applicability when present, using an empty string "
        "when a field is absent.\n"
        "CITATIONS: \"source_unit_ids\" must be a non-empty JSON array citing the "
        "[SOURCE_ID: ...] value(s) from the block(s) the item came from, copied "
        "exactly. Use no other key name for citations.\n"
        "OUTPUT: return only a JSON object {\"items\":[...]}. If there is no "
        "actionable requirement, return {\"items\":[]}."
    )

    @staticmethod
    def _subject_label(circular, label: str | None) -> str:
        """Name the instrument under analysis, however the caller identified it.

        An explicit `label` wins, so a caller holding a law rather than a circular does not
        have to fake one. Neither is a programming error worth raising over — the label is
        prompt context, and an empty one degrades the extraction rather than breaking it.
        """
        if label:
            return label
        if circular is None:
            return ""
        return circular.reference or circular.title

    def _extract_checklist_batch(
        self,
        *,
        label: str,
        blocks: list,
        trace_callback=None,
    ) -> list[dict[str, Any]]:
        schema = self._checklist_extraction_schema()
        doc_label = blocks[0].doc_label
        pages = [
            page
            for block in blocks
            for page in (block.page_start, block.page_end)
            if page is not None
        ]
        page_span = f"pages {min(pages)}-{max(pages)}" if pages else "HTML"
        sections = "\n\n".join(
            f"--- Section: {block.ref} (type: {block.block_type}, pages "
            f"{block.page_start or 'HTML'}-{block.page_end or block.page_start or 'HTML'}) ---\n"
            f"{block.source_text}"
            for block in blocks
        )
        system = self._CHECKLIST_SYSTEM_PROMPT
        # "Subject" rather than "Circular": the same extractor now runs over laws and
        # regulations, and telling the model a 200-page Act is a circular is a claim about
        # the document it is reading. `Document` below stays the file within the subject —
        # the circular's body, an attachment PDF, or a law's archived edition.
        user = f"""Subject: {label}
Document: {doc_label}
Sections: {len(blocks)} ({page_span})

SOURCE BLOCKS:
{sections}"""
        valid_source_ids = {
            source_id for block in blocks for source_id in block.source_unit_ids
        }
        trace_block = (
            blocks[0]
            if len(blocks) == 1
            else SimpleNamespace(
                ref=f"{len(blocks)} sections ({blocks[0].ref} … {blocks[-1].ref})",
                block_id=blocks[0].block_id,
            )
        )
        if trace_callback:
            trace_callback("llm_input", {
                "block": trace_block,
                "system_prompt": system,
                "user_prompt": user,
            })
        result = self._complete_json(system, user, json_schema=schema)
        if trace_callback:
            trace_callback("llm_output", {"block": trace_block, "raw_response": result})
        try:
            return self._parse_checklist_items(result, valid_source_ids)
        except ValueError as exc:
            emit_event("parse_error", {
                "parser": "checklist_items", "error": str(exc),
            }, stage="checklist.parse")
            emit_event("retry", {
                "reason": "malformed_checklist", "next_attempt": 2,
            }, stage="checklist.retry")
            retry_system = (
                system
                + "\n\nYour previous response was malformed. Return the "
                "schema-compliant JSON object only, with valid SOURCE_ID citations."
            )
            retry_result = self._complete_json(
                retry_system, user, json_schema=schema
            )
            if trace_callback:
                trace_callback("llm_output", {
                    "block": trace_block,
                    "raw_response": retry_result,
                    "attempt": 2,
                })
            try:
                return self._parse_checklist_items(retry_result, valid_source_ids)
            except ValueError as exc:
                emit_event("parse_error", {
                    "parser": "checklist_items", "error": str(exc),
                    "attempt": 2,
                }, stage="checklist.parse")
                first = self._response_excerpt(result)
                second = self._response_excerpt(retry_result)
                message = "The model returned an invalid checklist response after retry."
                error = ValueError(f"{message} First: {first!r}; retry: {second!r}")
                error.trace_message = message  # Without the answers it quotes.
                raise error from exc

    @staticmethod
    def _best_excerpt(requirement: str, source_text: str) -> str:
        """Pick the source sentence that best supports the requirement.

        Uses Jaccard token overlap (overlap relative to the union) with a minimum
        length floor so a single high-frequency word can no longer win with a
        misleadingly short fragment. Falls back to the full text when nothing
        meaningfully overlaps.
        """
        requirement_tokens = set(re.findall(r"[a-z0-9]+", requirement.casefold()))
        candidates = [
            re.sub(r"\s+", " ", candidate).strip(" -*|\n")
            for candidate in re.split(r"(?<=[.;:])\s+|\n+", source_text)
        ]
        candidates = [candidate for candidate in candidates if len(candidate) >= 20]

        def score(candidate: str) -> float:
            tokens = set(re.findall(r"[a-z0-9]+", candidate.casefold()))
            if not tokens or not requirement_tokens:
                return 0.0
            return len(requirement_tokens & tokens) / len(requirement_tokens | tokens)

        best = max(candidates, key=score, default="")
        excerpt = best if best and score(best) > 0.0 else source_text
        if len(excerpt) > 900:
            excerpt = excerpt[:897].rstrip() + "..."
        return excerpt

    @staticmethod
    def _materialize_checklist_item(entry, units_by_id) -> dict[str, Any]:
        source_units = [units_by_id[source_id] for source_id in entry["source_unit_ids"]]
        primary = source_units[0]
        refs = list(dict.fromkeys(unit.ref for unit in source_units))
        pages = [
            page
            for unit in source_units
            for page in (unit.page_start, unit.page_end)
            if page is not None
        ]
        digest = hashlib.sha256(
            f"{primary.doc_id}\0{entry['requirement']}\0{'|'.join(entry['source_unit_ids'])}".encode("utf-8")
        ).hexdigest()[:20]
        source_text = "\n\n".join(unit.source_text for unit in source_units)
        source_excerpt = GenerationMixin._best_excerpt(entry["requirement"], source_text)
        return {
            "item_id": f"checklist:{digest}",
            "requirement": entry["requirement"],
            "classification": entry["classification"],
            "actor": entry["actor"],
            "action": entry["action"],
            "object": entry["object"],
            "conditions": entry["conditions"],
            "deadline": entry["deadline"],
            "evidence": entry["evidence"],
            "applicability": entry["applicability"],
            "ref": "; ".join(refs),
            "source_refs": refs,
            "source_unit_ids": entry["source_unit_ids"],
            "source_text": source_excerpt,
            "doc_id": primary.doc_id,
            "doc_type": primary.doc_type,
            "doc_label": primary.doc_label,
            "page_start": min(pages) if pages else None,
            "page_end": max(pages) if pages else None,
        }

    @staticmethod
    def _deduplicate_checklist_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        deduplicated: list[dict[str, Any]] = []
        by_key: dict[str, dict[str, Any]] = {}
        for item in items:
            semantic_fields = [
                item.get("actor"), item.get("action"), item.get("object"),
                item.get("conditions"), item.get("deadline"), item.get("applicability"),
            ]
            key_text = " | ".join(str(value or "") for value in semantic_fields)
            if not item.get("action") or not item.get("object"):
                key_text = str(item.get("requirement") or "")
            key = re.sub(r"[^a-z0-9]+", " ", key_text.casefold()).strip()
            existing = by_key.get(key)
            if existing is None:
                by_key[key] = item
                deduplicated.append(item)
                continue
            existing["classification"] = (
                "required"
                if "required" in {existing.get("classification"), item.get("classification")}
                else "optional"
            )
            for list_field in ("source_refs", "source_unit_ids"):
                existing[list_field] = list(dict.fromkeys([
                    *existing.get(list_field, []), *item.get(list_field, [])
                ]))
            existing["ref"] = "; ".join(existing["source_refs"])
            merged_source_text = "\n\n".join(dict.fromkeys([
                existing.get("source_text", ""), item.get("source_text", "")
            ]))
            existing["source_text"] = (
                merged_source_text
                if len(merged_source_text) <= 900
                else merged_source_text[:897].rstrip() + "..."
            )
            pages = [
                page for page in (
                    existing.get("page_start"), existing.get("page_end"),
                    item.get("page_start"), item.get("page_end"),
                ) if page is not None
            ]
            if pages:
                existing["page_start"] = min(pages)
                existing["page_end"] = max(pages)
        return deduplicated

    def _extraction_budget(self) -> int:
        """Input tokens one extraction call may carry."""
        return min(self.resolve_context_budget(), _MAX_EXTRACTION_INPUT_TOKENS)

    @staticmethod
    def _run_batches(batches: list[list], run, finished, delay: float = 0.0):
        """Run every batch, and give the ones that stalled a second chance in halves.

        Returns the results in document order, and what was lost as (blocks, error) pairs.
        A long regulation is a dozen calls or more, so one stalled call used to be a likely
        way to lose all of them. Halves, because a call can also stall by asking for too
        much. An error that would meet every call the same way is raised at once.
        """
        results: list[list] = [[] for _ in batches]
        stalled: list[int] = []
        lost: list[tuple[list, Exception]] = []
        succeeded = 0
        for index, batch in enumerate(batches):
            try:
                results[index] = run(batch)
            except Exception as exc:
                if not is_transient_error(exc):
                    raise
                stalled.append(index)
                if len(stalled) == 2 and not succeeded:
                    raise  # nothing has worked yet: the provider is down, not slow
                continue
            succeeded += 1
            finished(batch, results[index])
            if delay > 0 and index < len(batches) - 1:
                time.sleep(delay)

        for index in stalled:
            batch = batches[index]
            middle = (len(batch) + 1) // 2
            for piece in filter(None, (batch[:middle], batch[middle:])):
                try:
                    results[index].extend(run(piece))
                    succeeded += 1
                except Exception as exc:
                    if not is_transient_error(exc):
                        raise
                    lost.append((piece, exc))
            finished(batch, results[index])
        if lost and not succeeded:
            raise lost[-1][1]
        return results, lost

    @staticmethod
    def _record_block_gap(gaps: list[dict[str, Any]], block, exc: Exception) -> None:
        gaps.append({
            "doc_id": block.doc_id,
            "doc_type": block.doc_type,
            "doc_label": block.doc_label,
            "reason": "checklist_extraction_error",
            "error": (
                "The AI provider did not answer for this section. Generate the checklist "
                "again to include it."
                if is_transient_error(exc) else str(exc)
            ),
            "block_id": block.block_id,
            "ref": block.ref,
            "page_start": block.page_start,
            "page_end": block.page_end,
        })

    def _run_checklist_batch(
        self,
        *,
        label: str,
        batch: list,
        units_by_id: dict[str, Any],
        gaps: list[dict[str, Any]],
        trace_callback=None,
    ) -> list[dict[str, Any]]:
        """Extract one batch, degrading to per-block calls when the batch fails.

        Rate-limit errors propagate so callers can abort, and stalled calls so that
        `_run_batches` can try them again later. Parse and context-size failures on a multi-block batch are recovered by retrying each block on
        its own; a block that still fails is recorded as a coverage gap.
        """
        try:
            extracted = self._extract_checklist_batch(
                label=label,
                blocks=batch,
                trace_callback=trace_callback,
            )
            return [
                self._materialize_checklist_item(entry, units_by_id)
                for entry in extracted
            ]
        except Exception as exc:
            if is_rate_limit_error(exc):
                raise
            if not isinstance(exc, ValueError) and not _is_context_size_error(exc):
                raise
            if len(batch) == 1:
                self._record_block_gap(gaps, batch[0], exc)
                return []

        # Multi-block batch failed for a recoverable reason: salvage per block.
        materialized: list[dict[str, Any]] = []
        # Kept apart until the end: if a call stalls, the whole batch is run again.
        failed: list[tuple[Any, Exception]] = []
        for block in batch:
            try:
                extracted = self._extract_checklist_batch(
                    label=label,
                    blocks=[block],
                    trace_callback=trace_callback,
                )
                materialized.extend(
                    self._materialize_checklist_item(entry, units_by_id)
                    for entry in extracted
                )
            except Exception as block_exc:
                if is_rate_limit_error(block_exc) or is_transient_error(block_exc):
                    raise
                failed.append((block, block_exc))
        for block, block_exc in failed:
            self._record_block_gap(gaps, block, block_exc)
        return materialized

    def generate_checklist(
        self,
        circular=None,
        *,
        label: str | None = None,
        delay: float = 0.0,
        progress_callback=None,
        trace_callback=None,
        documents: list[dict[str, Any]] | None = None,
        gaps: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Extract a cited obligations checklist from a circular, or from any prepared corpus.

        Two ways in. Pass a `circular` and the corpus is built from it. Pass `documents`
        and `label` and the subject can be anything the segmenter can read — which is how
        the laws arm reaches this without a `Circular` to hand (see `laws_ai.law_corpus`).
        """
        from ..checklist import (
            build_analysis_blocks,
            build_checklist_corpus,
            build_extraction_batches,
            scanned_page_gap,
            segment_document,
        )

        label = self._subject_label(circular, label)
        if documents is None:
            documents, discovered_gaps = build_checklist_corpus(circular)
            gaps = discovered_gaps if gaps is None else list(gaps)
        else:
            documents = list(documents)
            gaps = list(gaps or [])
        if trace_callback:
            for document in documents:
                trace_callback("document", {"document": document})
        document_units = []
        failed_document_ids: set[str] = set()
        for document in documents:
            try:
                units = segment_document(document)
                scanned = scanned_page_gap(document)
            except Exception as exc:
                units = []
                scanned = None
                failed_document_ids.add(document["doc_id"])
                gaps.append({
                    "doc_id": document["doc_id"],
                    "doc_type": document["doc_type"],
                    "doc_label": document["doc_label"],
                    "reason": "conversion_error",
                    "error": str(exc),
                })
            if scanned:
                gaps.append(scanned)
                if not units:
                    # The scan is why there is nothing; "no_items" would only repeat it.
                    failed_document_ids.add(document["doc_id"])
            document_units.append((document, units))
        if trace_callback:
            for document, units in document_units:
                trace_callback("parsing", {"document": document, "units": units})
        for document, units in document_units:
            if not units and document["doc_id"] not in failed_document_ids:
                gaps.append({
                    "doc_id": document["doc_id"],
                    "doc_type": document["doc_type"],
                    "doc_label": document["doc_label"],
                    "reason": "no_items",
                })
        document_blocks = [
            (document, units, build_analysis_blocks(units))
            for document, units in document_units
        ]
        if trace_callback:
            for document, _, blocks in document_blocks:
                trace_callback("analysis_blocks", {"document": document, "blocks": blocks})
        # Pack each document's blocks into the fewest LLM calls that fit the
        # extraction budget. A small circular collapses to a single call so
        # the model sees the whole document at once.
        budget = self._extraction_budget()
        document_batches = [
            (document, build_extraction_batches(blocks, budget, self._estimate_tokens))
            for document, _, blocks in document_blocks
        ]
        total_batches = sum(len(batches) for _, batches in document_batches)
        completed = 0
        all_units = [unit for _, units in document_units for unit in units]
        units_by_id = {unit.unit_id: unit for unit in all_units}
        if progress_callback:
            progress_callback(0, total_batches)

        def finished(batch, materialized):
            nonlocal completed
            completed += 1
            if trace_callback:
                trace_callback("normalized_block", {
                    "block": (
                        batch[0]
                        if len(batch) == 1
                        else SimpleNamespace(
                            ref=f"{len(batch)} sections",
                            block_id=batch[0].block_id,
                        )
                    ),
                    "items": materialized,
                    "completed": completed,
                    "total": total_batches,
                })
            if progress_callback:
                progress_callback(completed, total_batches)

        results, lost = self._run_batches(
            [batch for _, batches in document_batches for batch in batches],
            lambda batch: self._run_checklist_batch(
                label=label,
                batch=batch,
                units_by_id=units_by_id,
                gaps=gaps,
                trace_callback=trace_callback,
            ),
            finished,
            delay,
        )
        for blocks, exc in lost:
            for block in blocks:
                self._record_block_gap(gaps, block, exc)
        checklist_items = [item for items in results for item in items]

        checklist_items = self._deduplicate_checklist_items(checklist_items)
        return {
            "schema_version": 2,
            "status": "completed_with_gaps" if gaps else "completed",
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "coverage_gaps": gaps,
            "checklist_items": checklist_items,
            "source_units": [unit.payload() for unit in all_units],
            "analysis_blocks": [
                {
                    key: value
                    for key, value in block.payload().items()
                    if key != "source_text"
                }
                for _, _, blocks in document_blocks
                for block in blocks
            ],
        }

    @staticmethod
    def _entity_extraction_schema() -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "entities": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "entity_type": {
                                "type": "string",
                                "enum": [
                                    "ratio",
                                    "monetary_threshold",
                                    "percentage_limit",
                                    "numeric_limit",
                                    "deadline",
                                    "effective_date",
                                ],
                            },
                            "metric": {"type": "string"},
                            "comparator": {
                                "type": ["string", "null"],
                                "enum": ["min", "max", "exactly", "range", None],
                            },
                            "value_numeric": {"type": ["number", "null"]},
                            "value_high": {"type": ["number", "null"]},
                            "unit": {
                                "type": ["string", "null"],
                                "enum": ["%", "PKR", "USD", "times", "days", "months", None],
                            },
                            "value_text": {"type": "string"},
                            "subject": {"type": "string"},
                            "effective_date": {"type": ["string", "null"]},
                            "context_snippet": {"type": "string"},
                            "source_unit_ids": {
                                "type": "array",
                                "items": {"type": "string"},
                            },
                            "confidence": {"type": ["number", "null"]},
                        },
                        "required": [
                            "entity_type", "metric", "comparator", "value_numeric",
                            "value_high", "unit", "value_text", "subject",
                            "effective_date", "context_snippet", "source_unit_ids",
                            "confidence",
                        ],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["entities"],
            "additionalProperties": False,
        }

    @staticmethod
    def _entity_system_prompt() -> str:
        return """You are a meticulous SBP regulatory data analyst. From the SOURCE BLOCKS supplied, extract every specific regulatory VALUE that a bank/DFI/MFB must comply with. Capture:
- ratios named in the text (e.g. CAR/Capital Adequacy Ratio, LCR, NSFR, Leverage Ratio, CCB);
- monetary thresholds (minimum paid-up capital, MCR, exposure/finance limits) in PKR or USD;
- percentage limits (caps, floors, weights, rates);
- other numeric limits (e.g. number of branches, multiples/"times", tenor in days/months);
- deadlines and effective dates attached to a requirement.

For each value output:
- entity_type: one of ratio | monetary_threshold | percentage_limit | numeric_limit | deadline | effective_date.
- metric: the canonical short name of what the value measures (e.g. "CAR", "LCR", "NSFR", "MCR", "Paid-up Capital", "Leverage Ratio", "Exposure Limit"). Use a concise noun phrase if no standard acronym exists.
- comparator: min (for "at least"/"minimum"/"not less than"), max (for "maximum"/"shall not exceed"/"up to"), exactly (a fixed required value), or range; null for pure dates.
- value_numeric: the value NORMALIZED TO BASE UNITS as a plain number. Convert scales: "Rs. 23 billion" -> 23000000000, "Rs 5 crore" -> 50000000, "US$ 300 million" -> 300000000, "8%" -> 8, "1.5 times" -> 1.5. For dates use null.
- value_high: upper bound when comparator is range, else null.
- unit: % | PKR | USD | times | days | months, or null for dates.
- value_text: the value exactly as written in the text (e.g. "Rs. 23 billion", "8%").
- subject: who/what the value applies to (e.g. "locally incorporated banks", "MFBs", "foreign banks with up to 5 branches"); empty string if unspecified.
- effective_date: the date this value takes effect or is due, as ISO YYYY-MM-DD, or null if none. For entity_type deadline/effective_date this is the date itself.
- context_snippet: the sentence/clause the value came from (<= 300 chars).
- source_unit_ids: one or more SOURCE_ID values cited exactly as supplied.
- confidence: 0.0-1.0.

Emit one entry per distinct (metric, subject, value) tuple — phased schedules produce multiple entries. Do NOT extract values from definitions, examples, or narrative that impose no requirement. If the blocks contain no regulatory value, return {"entities": []}. Return only the JSON object."""

    def _parse_entities(self, result: str, valid_source_ids: set[str]) -> list[dict[str, Any]]:
        parsed = self._parse_json_object(result)
        raw_entities = parsed.get("entities")
        if not isinstance(raw_entities, list):
            raise ValueError("The model returned an invalid entities payload.")
        valid_types = {
            "ratio", "monetary_threshold", "percentage_limit",
            "numeric_limit", "deadline", "effective_date",
        }
        cleaned: list[dict[str, Any]] = []
        for entry in raw_entities:
            if not isinstance(entry, dict):
                continue
            entity_type = str(entry.get("entity_type") or "").strip()
            if entity_type not in valid_types:
                continue
            # Keep the raw citations the model returned; they are resolved against the
            # block's units later (tolerant of full ids or suffix-only ids). A mangled
            # citation must not discard an otherwise-valid extracted value.
            source_ids = [
                str(sid).strip() for sid in (entry.get("source_unit_ids") or []) if str(sid).strip()
            ]
            value_numeric = self._coerce_number(entry.get("value_numeric"))
            value_text = re.sub(r"\s+", " ", str(entry.get("value_text") or "")).strip()
            effective_date = self._coerce_date(entry.get("effective_date"))
            # A ratio/threshold/limit with no usable number carries no queryable value.
            if entity_type in {"ratio", "monetary_threshold", "percentage_limit", "numeric_limit"} and value_numeric is None:
                continue
            if entity_type in {"deadline", "effective_date"}:
                # Models often place the date in value_text rather than effective_date.
                if effective_date is None:
                    effective_date = self._coerce_date(value_text)
                if effective_date is None and not value_text:
                    continue
            cleaned.append({
                "entity_type": entity_type,
                "metric": re.sub(r"\s+", " ", str(entry.get("metric") or "")).strip() or None,
                "comparator": (str(entry.get("comparator")).strip() or None) if entry.get("comparator") else None,
                "value_numeric": value_numeric,
                "value_high": self._coerce_number(entry.get("value_high")),
                "unit": (str(entry.get("unit")).strip() or None) if entry.get("unit") else None,
                "value_text": value_text or None,
                "subject": re.sub(r"\s+", " ", str(entry.get("subject") or "")).strip() or None,
                "effective_date": effective_date,
                "context_snippet": re.sub(r"\s+", " ", str(entry.get("context_snippet") or "")).strip()[:500] or None,
                "source_unit_ids": list(dict.fromkeys(source_ids)),
                "confidence": self._coerce_number(entry.get("confidence")),
            })
        return cleaned

    @staticmethod
    def _coerce_number(value: Any) -> float | None:
        if isinstance(value, bool):
            return None
        if isinstance(value, (int, float)):
            return float(value)
        if isinstance(value, str):
            cleaned = re.sub(r"[,\s]", "", value)
            try:
                return float(cleaned)
            except ValueError:
                return None
        return None

    @staticmethod
    def _coerce_date(value: Any):
        if not value or not isinstance(value, str):
            return None
        text = value.strip()
        for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%d-%m-%Y", "%d/%m/%Y"):
            try:
                return datetime.strptime(text, fmt)
            except ValueError:
                continue
        try:
            return datetime.fromisoformat(text[:10])
        except ValueError:
            return None

    def _extract_entities_batch(
        self, *, label: str, blocks: list
    ) -> list[dict[str, Any]]:
        system = self._entity_system_prompt()
        doc_label = blocks[0].doc_label
        pages = [
            page
            for block in blocks
            for page in (block.page_start, block.page_end)
            if page is not None
        ]
        page_span = f"pages {min(pages)}-{max(pages)}" if pages else "HTML"
        sections = "\n\n".join(
            f"--- Section: {block.ref} (pages "
            f"{block.page_start or 'HTML'}-{block.page_end or block.page_start or 'HTML'}) ---\n"
            f"{block.source_text}"
            for block in blocks
        )
        user = f"""Subject: {label}
Document: {doc_label}
Sections: {len(blocks)} ({page_span})

SOURCE BLOCKS:
{sections}"""
        result = self._complete(
            system, user, json_schema=self._entity_extraction_schema()
        )
        valid_source_ids = {
            source_id for block in blocks for source_id in block.source_unit_ids
        }
        try:
            return self._parse_entities(result, valid_source_ids)
        except ValueError as exc:
            emit_event("parse_error", {
                "parser": "entities", "error": str(exc),
            }, stage="entities.parse")
            emit_event("retry", {
                "reason": "malformed_entities", "next_attempt": 2,
            }, stage="entities.retry")
            retry_system = (
                system
                + "\nYour previous response was malformed. Return the schema-compliant JSON object only, with valid SOURCE_ID citations."
            )
            retry_result = self._complete(
                retry_system, user, json_schema=self._entity_extraction_schema()
            )
            return self._parse_entities(retry_result, valid_source_ids)

    def _run_entities_batch(self, *, label: str, batch: list) -> list[dict[str, Any]]:
        """Extract one batch, degrading to per-block calls when the batch fails.

        The same recovery the checklist arm uses, and it matters more here: before
        batching, a malformed response cost one block's values, and now it would cost
        every block packed alongside it.
        """
        try:
            return self._extract_entities_batch(
                label=label, blocks=batch
            )
        except Exception as exc:
            if is_rate_limit_error(exc):
                raise
            if not isinstance(exc, ValueError) and not _is_context_size_error(exc):
                raise
            if len(batch) == 1:
                return []

        extracted: list[dict[str, Any]] = []
        for block in batch:
            try:
                extracted.extend(
                    self._extract_entities_batch(
                        label=label, blocks=[block]
                    )
                )
            except Exception as block_exc:
                if is_rate_limit_error(block_exc):
                    raise
                if not isinstance(block_exc, ValueError) and not _is_context_size_error(block_exc):
                    raise
        return extracted

    def extract_entities(
        self,
        circular=None,
        *,
        label: str | None = None,
        delay: float = 0.0,
        progress_callback=None,
        documents: list[dict[str, Any]] | None = None,
        gaps: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        """Extract structured regulatory values from a circular, or from any prepared corpus.

        Takes the same two ways in as `generate_checklist`. Returns one dict per value,
        with keys matching the CircularEntity columns (entity_type, metric, comparator,
        value_numeric, value_high, unit, value_text, subject, effective_date,
        context_snippet, source_unit_id, page_start, confidence)."""
        from ..checklist import (
            build_analysis_blocks,
            build_checklist_corpus,
            build_extraction_batches,
            segment_document,
        )

        label = self._subject_label(circular, label)
        if documents is None:
            documents, _ = build_checklist_corpus(circular)
        document_units: list[tuple[dict[str, Any], list]] = []
        for document in documents:
            try:
                # Values are looked up and quoted as numbers, away from the page they came
                # from, so none are taken from text a model read off a scan.
                units = segment_document({**document, "ocr_text": None})
            except Exception:
                units = []
            document_units.append((document, units))

        units_by_id = {
            unit.unit_id: unit for _, units in document_units for unit in units
        }
        # Models frequently cite only the hash suffix of a unit_id ("doc:suffix").
        # Map suffixes back so those citations still resolve to a page.
        suffix_to_id: dict[str, str] = {}
        for uid in units_by_id:
            suffix_to_id.setdefault(uid.rsplit(":", 1)[-1], uid)
        # Pack blocks into the fewest calls that fit the extraction budget, exactly as the
        # checklist arm does. One call per block was affordable on a two-page circular
        # and is not on a 200-page regulation, where the same document is 80-150 blocks.
        budget = self._extraction_budget()
        document_batches = [
            (
                units,
                build_extraction_batches(
                    build_analysis_blocks(units), budget, self._estimate_tokens
                ),
            )
            for _, units in document_units
        ]
        total_batches = sum(len(batches) for _, batches in document_batches)
        completed = 0
        if progress_callback:
            progress_callback(0, total_batches)

        def finished(batch, entries):
            nonlocal completed
            completed += 1
            if progress_callback:
                progress_callback(completed, total_batches)

        results, lost = self._run_batches(
            [batch for _, batches in document_batches for batch in batches],
            lambda batch: self._run_entities_batch(label=label, batch=batch),
            finished,
            delay,
        )
        if lost:
            # Values have nowhere to record a gap, and a partial set would pass for whole.
            raise lost[-1][1]

        entities = [entry for entries in results for entry in entries]
        for entry in entities:
            resolved_ids = []
            for sid in entry["source_unit_ids"]:
                uid = sid if sid in units_by_id else suffix_to_id.get(sid)
                if uid:
                    resolved_ids.append(uid)
            pages = [
                units_by_id[uid].page_start
                for uid in resolved_ids
                if units_by_id[uid].page_start is not None
            ]
            entry["source_unit_id"] = resolved_ids[0] if resolved_ids else None
            entry["page_start"] = min(pages) if pages else None
            del entry["source_unit_ids"]
        return entities

    # Fixed from the corpus, not guessed — see `RegDocumentRelationship`.
    LAW_RELATION_TYPES = ("made_under", "amends", "repeals", "references")
    # What a circular does to a regulation it names. `listing` and `annexure_of` are
    # written by the deterministic passes and are not judgements a model should make.
    CIRCULAR_LAW_ACTIONS = ("amends", "implements", "clarifies", "references")

    @staticmethod
    def _relation_schema(key: str, types: tuple[str, ...]) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                key: {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "type": {"type": "string", "enum": list(types)},
                            "confidence": {"type": ["number", "null"]},
                        },
                        "required": ["id", "type", "confidence"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": [key],
            "additionalProperties": False,
        }

    def _parse_relations(
        self, result: str, key: str, valid_ids: set[str], types: tuple[str, ...]
    ) -> dict[str, dict[str, Any]]:
        parsed = self._parse_json_object(result)
        rows = parsed.get(key)
        if not isinstance(rows, list):
            raise ValueError(f"The model returned an invalid {key} payload.")
        classified: dict[str, dict[str, Any]] = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            identifier = str(row.get("id") or "").strip()
            relation = str(row.get("type") or "").strip()
            # An id the model invented cannot be written as an edge, and a type outside
            # the vocabulary is not a weaker claim — it is an unusable one.
            if identifier not in valid_ids or relation not in types:
                continue
            classified[identifier] = {
                "type": relation,
                "confidence": self._coerce_number(row.get("confidence")),
            }
        return classified

    def classify_law_references(
        self, source_title: str, candidates: list[dict[str, Any]]
    ) -> dict[str, dict[str, Any]]:
        """Decide what one law's mention of another actually asserts.

        The candidates are already known to be named in the text; the only question is
        meaning. Most mentions are definitional, so the prompt has to make `references`
        the comfortable answer rather than a failure to find something stronger.
        """
        if not candidates:
            return {}
        system = (
            "You are a financial regulations analyst. A source SBP instrument names other "
            "instruments in its text. For each candidate, classify the relationship the "
            "SOURCE has to that candidate, using the quoted excerpts as your only evidence.\n"
            "- 'made_under': the source is subordinate legislation issued under the "
            "candidate's authority (\"in exercise of the powers conferred by section X of "
            "the candidate\", \"made under\", \"framed under\").\n"
            "- 'amends': the source alters the candidate's text (substitutes, inserts or "
            "omits words, or is an Amendment Act of it).\n"
            "- 'repeals': the source repeals or withdraws the candidate.\n"
            "- 'references': any other mention — a definition borrowed from it, a "
            "cross-reference, a list of related laws. THIS IS THE MOST COMMON ANSWER; use "
            "it whenever the excerpts do not clearly show one of the three above.\n"
            "Return only {\"relations\":[{\"id\":..., \"type\":..., \"confidence\":0.0-1.0}]}, "
            "one entry per candidate, copying each id exactly."
        )
        blocks = "\n\n".join(
            f"[id: {candidate['id']}] {candidate['title']}\n"
            + "\n".join(f"  \"…{snippet}…\"" for snippet in candidate["snippets"][:3])
            for candidate in candidates
        )
        user = f"SOURCE: {source_title}\n\nCANDIDATES:\n{blocks}"
        schema = self._relation_schema("relations", self.LAW_RELATION_TYPES)
        result = self._complete(system, user, json_schema=schema)
        valid_ids = {str(candidate["id"]) for candidate in candidates}
        return self._parse_relations(
            result, "relations", valid_ids, self.LAW_RELATION_TYPES
        )

    def classify_circular_law_actions(
        self, law_title: str, circulars: list[dict[str, Any]]
    ) -> dict[str, dict[str, Any]]:
        """Decide what each circular does to a regulation it names.

        Phase 6b of the laws plan. The deterministic pass can prove a circular *names* a
        regulation; only the wording says whether it amends it, implements it, explains
        it, or merely mentions it in passing.
        """
        if not circulars:
            return {}
        system = (
            "You are a financial regulations analyst. Each candidate is an SBP circular "
            "that names the TARGET regulation. Using the quoted excerpts as your only "
            "evidence, classify what the circular does to the target.\n"
            "- 'amends': changes the target's text or the substance of its requirements.\n"
            "- 'implements': gives effect to it — operating instructions, formats, "
            "timelines, or reporting required by the target.\n"
            "- 'clarifies': explains or interprets the target without changing it.\n"
            "- 'references': mentions it in passing, as background or a cross-reference. "
            "Use this whenever the excerpts do not clearly show one of the three above.\n"
            "Return only {\"actions\":[{\"id\":..., \"type\":..., \"confidence\":0.0-1.0}]}, "
            "one entry per candidate, copying each id exactly."
        )
        blocks = "\n\n".join(
            f"[id: {circular['id']}] {circular['label']}\n"
            + "\n".join(f"  \"…{snippet}…\"" for snippet in circular["snippets"][:2])
            for circular in circulars
        )
        user = f"TARGET REGULATION: {law_title}\n\nCANDIDATE CIRCULARS:\n{blocks}"
        schema = self._relation_schema("actions", self.CIRCULAR_LAW_ACTIONS)
        result = self._complete(system, user, json_schema=schema)
        valid_ids = {str(circular["id"]) for circular in circulars}
        return self._parse_relations(
            result, "actions", valid_ids, self.CIRCULAR_LAW_ACTIONS
        )

    def extract_relationships(self, title: str, reference: str, content_text: str) -> dict:
        system = (
            "You are a financial regulations analyst. Extract any mentions of this circular relating to "
            "previous circulars — whether it amends, supersedes, cancels, adds to, or clarifies them. Return "
            "ONLY valid JSON with these keys: 'amends' (list of reference strings), 'supersedes' (list), "
            "'cancels' (list), 'adds_to' (list), 'clarifies' (list). Each reference string should be as close "
            "to the original format as possible, e.g. 'BPRD Circular No. 12 of 2023'.\n"
            "Type definitions — classify each referenced circular under exactly one:\n"
            "- 'amends': changes, revises, relaxes, or extends ANY requirement, value, rate, date, or "
            "deadline of the earlier circular, even if all other instructions remain unchanged. Extending "
            "an implementation date or timeline IS an amendment, not a clarification.\n"
            "- 'supersedes': fully replaces the earlier circular.\n"
            "- 'cancels': withdraws the earlier circular without replacement.\n"
            "- 'adds_to': introduces new requirements or annexures on top of the earlier circular, which "
            "stays in force unchanged.\n"
            "- 'clarifies': explains or interprets the earlier circular WITHOUT changing any requirement, "
            "value, or date. When anything changes, prefer 'amends' over 'clarifies'.\n"
            "Also detect BLANKET supersession: when the circular supersedes, withdraws, repeals, or "
            "consolidates ALL previous/earlier instructions on a subject WITHOUT naming specific circulars "
            "(e.g. 'This will supersede all previous instructions issued on the subject', 'all earlier "
            "instructions stand withdrawn', 'consolidated the existing instructions on the subject'). In that "
            "case set 'supersedes_all_previous' to true and set 'subject' to a short noun phrase naming that "
            "subject (e.g. 'Cash Reserve Requirement'). If there is no such blanket clause, set "
            "'supersedes_all_previous' to false and 'subject' to an empty string.\n"
            "Also detect ATTACHMENT LISTS: when the circular states that the withdrawn/superseded/cancelled "
            "circulars are LISTED in an attached annexure, appendix, or enclosure rather than named in the "
            "text (e.g. 'the circulars listed at Annexure-A stand withdrawn/superseded'). In that case set "
            "'references_attachment_list' to true, set 'attachment_list_label' to the label as written "
            "(e.g. 'Annexure-A'), and set 'attachment_list_action' to 'supersedes' (consolidation or "
            "withdrawn/superseded wording) or 'cancels' (pure cancellation/withdrawal without replacement). "
            "If there is no such attachment list, set 'references_attachment_list' to false, "
            "'attachment_list_label' to an empty string, and 'attachment_list_action' to 'supersedes'."
        )
        truncated = self._truncate_context(
            content_text,
            limit=max(self.config.max_context_tokens, RELATIONSHIP_CONTEXT_CHARS),
        )
        user = f"Title: {title}\nReference: {reference}\n\nContent:\n{truncated}"
        relationship_properties = {
            key: {"type": "array", "items": {"type": "string"}}
            for key in ("amends", "supersedes", "cancels", "adds_to", "clarifies")
        }
        relationship_properties["supersedes_all_previous"] = {"type": "boolean"}
        relationship_properties["subject"] = {"type": "string"}
        relationship_properties["references_attachment_list"] = {"type": "boolean"}
        relationship_properties["attachment_list_label"] = {"type": "string"}
        relationship_properties["attachment_list_action"] = {
            "type": "string",
            "enum": ["supersedes", "cancels"],
        }
        result = self._complete(
            system,
            user,
            json_schema={
                "type": "object",
                "properties": relationship_properties,
                "required": list(relationship_properties),
                "additionalProperties": False,
            },
        )
        try:
            parsed = json.loads(result)
        except json.JSONDecodeError as exc:
            raise ValueError("The model returned invalid JSON for relationships.") from exc
        if not isinstance(parsed, dict):
            raise ValueError("The model returned an invalid relationships payload.")
        relationships = {}
        for key in ("amends", "supersedes", "cancels", "adds_to", "clarifies"):
            values = parsed.get(key, [])
            if not isinstance(values, list) or not all(isinstance(value, str) for value in values):
                raise ValueError(f"The model returned invalid {key} relationships.")
            relationships[key] = values
        relationships["supersedes_all_previous"] = bool(parsed.get("supersedes_all_previous", False))
        subject = parsed.get("subject", "")
        relationships["subject"] = subject.strip() if isinstance(subject, str) else ""
        relationships["references_attachment_list"] = bool(parsed.get("references_attachment_list", False))
        label = parsed.get("attachment_list_label", "")
        relationships["attachment_list_label"] = label.strip() if isinstance(label, str) else ""
        action = parsed.get("attachment_list_action", "supersedes")
        relationships["attachment_list_action"] = action if action in ("supersedes", "cancels") else "supersedes"
        return relationships

    _REQUIREMENTS_SYSTEM_PROMPT = (
        "You are a conservative SBP regulatory analyst. Extract the discrete "
        "REQUIREMENTS this circular currently imposes, so they can later be "
        "diffed against amending circulars.\n"
        "A requirement is one self-contained obligation, prohibition, rate, "
        "limit, procedure step, or condition. Keep each item atomic: one "
        "requirement per changeable fact, so a later amendment to a single "
        "rate or threshold maps to exactly one item.\n"
        "EXCLUDE greetings, addresses, signature blocks, and narrative that "
        "imposes nothing.\n"
        "For each item output:\n"
        "- requirement: one self-contained sentence stating the obligation, "
        "preserving exact figures, rates, and dates as written.\n"
        "- section: the heading or topic the item falls under, as written in "
        "the circular (empty string if none).\n"
        "- value: the single key figure the requirement pins down (e.g. "
        "'11.00%', 'Rs. 5 million', '30 days'), exactly as written; empty "
        "string when the requirement has no central figure.\n"
        "- applies_to: who the item binds (e.g. 'All Commercial Banks'); "
        "empty string if unspecified.\n"
        "Return only a JSON object {\"items\": [...]}."
    )

    @staticmethod
    def _requirements_schema() -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "items": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "requirement": {"type": "string"},
                            "section": {"type": "string"},
                            "value": {"type": "string"},
                            "applies_to": {"type": "string"},
                        },
                        "required": ["requirement"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["items"],
            "additionalProperties": False,
        }

    def _parse_requirement_items(self, result: str) -> list[dict[str, Any]]:
        parsed = self._parse_json_object(result)
        entries = parsed.get("items", parsed.get("requirements"))
        if not isinstance(entries, list):
            raise ValueError("The model returned a payload without an items array.")
        cleaned: list[dict[str, Any]] = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            requirement = re.sub(r"\s+", " ", str(entry.get("requirement") or "")).strip()
            if len(requirement) < 8:
                continue
            cleaned.append({
                "requirement": requirement,
                "section": re.sub(r"\s+", " ", str(entry.get("section") or "")).strip(),
                "value": re.sub(r"\s+", " ", str(entry.get("value") or "")).strip(),
                "applies_to": re.sub(r"\s+", " ", str(entry.get("applies_to") or "")).strip(),
            })
        if not cleaned:
            raise ValueError("The model returned no usable requirements.")
        return cleaned

    def extract_requirements(
        self, title: str, reference: str, content_text: str
    ) -> list[dict[str, Any]]:
        """Extract the base circular's requirement list for chain consolidation."""
        user = (
            f"Circular: {reference or title}\nTitle: {title}\n\n"
            f"CIRCULAR TEXT:\n{self._truncate_context(content_text)}"
        )
        schema = self._requirements_schema()
        result = self._complete_json(
            self._REQUIREMENTS_SYSTEM_PROMPT, user, json_schema=schema
        )
        try:
            return self._parse_requirement_items(result)
        except ValueError as exc:
            emit_event("parse_error", {
                "parser": "requirements", "error": str(exc),
            }, stage="consolidation.extract")
            emit_event("retry", {
                "reason": "malformed_requirements", "next_attempt": 2,
            }, stage="consolidation.extract")
            retry_system = (
                self._REQUIREMENTS_SYSTEM_PROMPT
                + "\n\nYour previous response was malformed. Return the "
                "schema-compliant JSON object only."
            )
            return self._parse_requirement_items(
                self._complete_json(retry_system, user, json_schema=schema)
            )

    _ALIGNMENT_SYSTEM_PROMPT = (
        "You are a conservative SBP regulatory analyst consolidating an "
        "amendment chain. You are given the CURRENT consolidated requirement "
        "list (each item has a req_id) and the full text of an AMENDING "
        "circular. Decide what the amendment changes.\n"
        "Report ONLY the changes — do not restate unchanged requirements. "
        "Amendments typically change a few figures and state that 'other "
        "instructions remain unchanged'; take that literally.\n"
        "Each change is one of:\n"
        "- {\"action\": \"modify\", \"req_id\": \"...\", \"requirement\": "
        "\"the full updated sentence\", \"value\": \"the new key figure as "
        "written in the amending circular\"} — when an existing item's "
        "figure, deadline, scope, or wording is changed. Preserve the exact "
        "new figures from the amending text.\n"
        "- {\"action\": \"add\", \"requirement\": \"...\", \"section\": "
        "\"...\", \"value\": \"...\", \"applies_to\": \"...\"} — when the "
        "amendment introduces a genuinely new requirement that matches no "
        "existing req_id.\n"
        "- {\"action\": \"remove\", \"req_id\": \"...\"} — when the "
        "amendment withdraws or deletes an existing requirement.\n"
        "Never invent figures: every value you output must appear verbatim "
        "in the amending circular's text. If the amendment changes nothing "
        "in the list, return an empty changes array.\n"
        "Return only a JSON object {\"changes\": [...]}."
    )

    @staticmethod
    def _alignment_schema() -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "changes": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "action": {
                                "type": "string",
                                "enum": ["modify", "add", "remove"],
                            },
                            "req_id": {"type": "string"},
                            "requirement": {"type": "string"},
                            "section": {"type": "string"},
                            "value": {"type": "string"},
                            "applies_to": {"type": "string"},
                        },
                        "required": ["action"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["changes"],
            "additionalProperties": False,
        }

    def _parse_alignment_changes(self, result: str) -> list[dict[str, Any]]:
        parsed = self._parse_json_object(result)
        entries = parsed.get("changes", parsed.get("items"))
        if not isinstance(entries, list):
            raise ValueError("The model returned a payload without a changes array.")
        cleaned: list[dict[str, Any]] = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            action = str(entry.get("action") or "").strip().lower()
            if action not in ("modify", "add", "remove"):
                continue
            cleaned.append({
                "action": action,
                "req_id": str(entry.get("req_id") or "").strip(),
                "requirement": re.sub(r"\s+", " ", str(entry.get("requirement") or "")).strip(),
                "section": re.sub(r"\s+", " ", str(entry.get("section") or "")).strip(),
                "value": re.sub(r"\s+", " ", str(entry.get("value") or "")).strip(),
                "applies_to": re.sub(r"\s+", " ", str(entry.get("applies_to") or "")).strip(),
            })
        return cleaned

    def align_requirements(
        self,
        *,
        current_requirements: list[dict[str, Any]],
        amending_reference: str,
        amending_title: str,
        amending_text: str,
    ) -> list[dict[str, Any]]:
        """Classify what one amending circular changes in the consolidated state."""
        user = (
            f"Amending circular: {amending_reference or amending_title}\n"
            f"Title: {amending_title}\n\n"
            "CURRENT CONSOLIDATED REQUIREMENTS:\n"
            f"{json.dumps(current_requirements, indent=1)}\n\n"
            f"AMENDING CIRCULAR TEXT:\n{self._truncate_context(amending_text)}"
        )
        schema = self._alignment_schema()
        result = self._complete_json(
            self._ALIGNMENT_SYSTEM_PROMPT, user, json_schema=schema
        )
        try:
            return self._parse_alignment_changes(result)
        except ValueError:
            retry_system = (
                self._ALIGNMENT_SYSTEM_PROMPT
                + "\n\nYour previous response was malformed. Return the "
                "schema-compliant JSON object only."
            )
            return self._parse_alignment_changes(
                self._complete_json(retry_system, user, json_schema=schema)
            )

    def select_superseded(
        self,
        current_title: str,
        subject: str,
        candidates: list[dict],
    ) -> list[str]:
        """Given a blanket supersession on `subject`, decide which candidate circulars it covers.

        `candidates` is a list of {"id", "title", "date", "snippet"} dicts. Returns the subset of
        candidate ids that genuinely concern the same subject and are therefore superseded.
        """
        if not candidates:
            return []
        system = (
            "You are a financial regulations analyst. A newer circular supersedes ALL previous "
            "instructions on a stated subject. From the list of older candidate circulars, identify "
            "ONLY those that concern the SAME subject and are therefore superseded. Be strict: include a "
            "candidate only if its title/content clearly addresses the same subject. Exclude circulars on "
            "merely adjacent or broader topics. Return ONLY valid JSON: "
            '{"superseded_ids": [list of candidate id strings]}.'
        )
        lines = [
            f"Superseding circular title: {current_title}",
            f"Subject superseded: {subject}",
            "",
            "Candidates (older circulars):",
        ]
        for candidate in candidates:
            entry = f"- id={candidate['id']} | date={candidate.get('date', '')} | title={candidate['title']}"
            snippet = candidate.get("snippet")
            if snippet:
                entry += f" | snippet={snippet}"
            lines.append(entry)
        valid_ids = [candidate["id"] for candidate in candidates]
        result = self._complete(
            system,
            "\n".join(lines),
            json_schema={
                "type": "object",
                "properties": {
                    "superseded_ids": {"type": "array", "items": {"type": "string"}}
                },
                "required": ["superseded_ids"],
                "additionalProperties": False,
            },
        )
        try:
            parsed = json.loads(result)
        except json.JSONDecodeError as exc:
            raise ValueError("The model returned invalid JSON for superseded selection.") from exc
        selected = parsed.get("superseded_ids", []) if isinstance(parsed, dict) else []
        if not isinstance(selected, list):
            return []
        allowed = set(valid_ids)
        return [str(item) for item in selected if str(item) in allowed]
