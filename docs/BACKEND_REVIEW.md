# SBPEye backend design and performance review

Reviewed 2026-12-19 at commit `e2d1250`. This document records findings and proposed changes. The review did not change application code, repair the corpus, or rebuild the live vector store.

## 1. Priorities

Keep FastAPI, SQLAlchemy, SQLite with WAL, FTS5, and ChromaDB. The immediate risks are in how SBPEye scopes search, validates evidence, and bounds responses. The largest measured database improvement came from changing how the application loads related records.

| Priority | Finding | First change | Evidence |
|---|---|---|---|
| Critical | [Filtered search misses documents](#21-filter-before-ranking) | Apply scope before candidate limits | 29 EPD matches for `financing` yielded zero results |
| Critical | [Law search can quote an unavailable edition](#22-validate-law-evidence-against-the-current-edition) | Check each hit against the current SQLite version before scoring | 534 orphan chunks reached the retrieval pool |
| Critical | [MCP responses exceed caller budgets](#23-enforce-mcp-response-limits) | Budget rows while building the response and enforce a final size check | 541,578 characters returned for a 20,000-character request |
| High | [Relationship queries grow with each edge](#31-batch-relationship-and-law-queries) | Share a batched metadata loader | 535 SQL statements fell to 2 in a prototype |
| High | [Blocking work runs on the event loop](#32-keep-blocking-work-off-the-event-loop) | Use synchronous handlers or move blocking phases to workers | Four 250 ms calls delayed a 10 ms timer until 1,018 ms |
| High | [Large modules mix responsibilities](#4-backend-architecture) | Extract shared readers, services, and routers incrementally | `ai.py` and `main.py` contain 10,518 lines combined |
| Medium | [Chat context can outgrow its budget](#5-search-and-ai) | Track remaining capacity per model request | History and multiple calls per round are outside the six-share assumption |
| Medium | [Sync repeats work and commits in stages](#6-scraping-indexing-and-jobs) | Coordinate FTS updates and persist pending vector work | A circular with 18 attachments can trigger 20 aggregate FTS writes |

Start with the three correctness fixes and the relationship loader. Each can ship independently with a failing regression test first. Sections 7 and 8 give a suggested sequence and verification procedure.

### Review scope and measurement conditions

The review covered the FastAPI routes, ORM access, hybrid search, chat and MCP retrieval, scraping, indexing, and job lifecycle. It complements the existing [UI performance plan](PERFORMANCE_PLAN.md), [chat redesign](CHAT_REDESIGN.md), and [deployment plan](DEPLOYMENT_PLAN.md).

| Local snapshot | Value |
|---|---:|
| Backend Python code, counted across the main package, API, scraper, and CLI modules | 36,688 lines |
| Circulars | 3,653 |
| Attachments | 1,469 |
| Laws and regulations | 135 |
| Chroma chunks | 44,929 |
| SQLite corpus | About 70 MiB |
| ChromaDB directory | About 523 MiB |
| Existing test suite | 1,168 passed |

The corpus was opened read-only with no WAL sidecar present. Vector searches used an isolated copy of the local Chroma store and the local FastEmbed model on CPU. Benchmarks called handlers or tool functions in-process with fresh SQLAlchemy sessions. They count SQL statements and exclude HTTP transport, authentication, and external model latency. Repeated timings use warm runs. Treat them as local comparisons, not production percentiles. The concurrency experiment used a simulated provider.

The checkout's virtual environment lacked the locked MCP dependencies. The test run used temporary dependencies and isolated test storage. All 1,168 tests passed, including a repeat run with the cached embedding model in offline mode. The experiments below expose cases the existing suite does not cover. The deployed database and vector store were not inspected.

## 2. Correctness

### 2.1 Filter before ranking

**Observed behavior.** Both [fused web search](../src/sbpeye/search.py#L2152) and [dual-arm chat search](../src/sbpeye/search.py#L1961) form a global candidate set before applying department, year, and tag constraints. The [lexical arm](../src/sbpeye/search.py#L1259) returns up to 50 circulars. The [vector arm](../src/sbpeye/search.py#L1331) keeps up to 50 eligible chunks before collapsing them to circulars. A document outside both sets cannot survive a later filter, even if it is the strongest match within the requested scope.

| Query | Scope | Matching FTS rows in scope | Web search total |
|---|---|---:|---:|
| export | DMMMD | 4 | 0 |
| financing | EPD | 29 | 0 |
| remittance | 2007 | 24 | 0 |
| prudential | 2015 | 25 | 0 |
| exchange | 2024 | 37 | 0 |

For example, the DMMMD set includes “Export of Surplus Cash Dollars by the Authorised Dealers (ADs)”. Both chat retrieval arms were empty for the first two examples. The [tool's fallback](../src/sbpeye/ai.py#L2222) then relaxed the department for the DMMMD query. This can send an agent outside the requested department even though matching documents exist.

**Proposed retrieval order**

```text
Query and filters
        │
        ▼
Resolve eligible documents
        │
        ├── Scoped FTS5 ranking ──────────┐
        ├── Scoped semantic retrieval ────┤
        └── Scoped reference matching ────┘
                                         │
                        Rank within the requested scope
                                         │
                              Select the requested page
                                         │
                           Load text and build previews
```

- Join FTS matches to eligible circulars and apply the predicates before ordering and limiting. Apply equivalent constraints to reference candidates before their limit.
- For narrow scopes, pass eligible circular IDs or indexed metadata to Chroma. Keep circular and attachment chunks together and exclude law chunks. Benchmark large ID sets and keep the existing fast path for searches without user filters.
- Apply the same principle to law `doc_type` filtering. Preserve the separate web and chat ranking policies. Chat should keep its independently ranked lexical and semantic lists.
- Define whether `total` represents ranked candidates or all lexical matches. Expose separate counts when both are useful. Use a deterministic ID tie-breaker for pagination.
- Keep explicit department relaxation visible to the caller. Only consider it after a real scoped lookup has failed.

**Regression tests.** Seed more than 50 higher-ranked documents outside a filter and one valid result inside it. Exercise department, date range, tag, exact reference, attachment evidence, and law type. Check the web result, both chat arms, and MCP's `department_filter_relaxed` flag. Verify that unfiltered relevance and latency remain acceptable.

### 2.2 Validate law evidence against the current edition

The [read-only index audit](../src/sbpeye/api/admin.py#L509) uses [reconciliation](../src/sbpeye/inventory/ledger.py#L190) to compare the expected corpus with Chroma. The local audit reported the following.

| Metric | Value |
|---|---:|
| Searchable sources | 4,900 |
| Indexed sources | 4,892 |
| Stale sources | 8 |
| Expected chunks | 44,477 |
| In-scope stored chunks | 44,395 |
| Orphan chunks | 534 |
| Total stored chunks | 44,929 |

All 534 orphan chunks belonged to **Banking Companies Ordinance 1962 (being updated)**.

| Identifier | Local value |
|---|---|
| Document ID | `05a7c35c-3e17-5314-87ca-0da8fb9b6c99` |
| Chroma version ID | `088a21d5-f90f-56e3-bc4b-fe29002794f3` |
| SQLite version rows for the document | 0 |
| FTS body length | 0 characters |

The title-only FTS row is legitimate. The problem is that a search for `banking companies ordinance` returned the law first with a text preview despite `current_version` being null. The chat retrieval layer returned three passages. MCP also returned passages at a 120,000-character budget. A separate synthetic test paired text from an old version with a current version's metadata. A simulated stale vector hit also put a withdrawn document into web search.

**Cause.** The [law vector arm](../src/sbpeye/search.py#L1529) groups by document ID. The [evidence parser](../src/sbpeye/search.py#L663) retains the source version ID, but [result assembly](../src/sbpeye/search.py#L1751) can use the passage without checking it against the version now in force. The [web scoring path](../src/sbpeye/search.py#L1564) also lacks the explicit delisting predicate used by the [chat law arm](../src/sbpeye/search.py#L1600). The [chat passage ledger](../src/sbpeye/ai.py#L1990) derives passage keys from the resolved edition, which can misattribute stale text.

**Recommended safeguards**

1. Batch-load current version IDs and eligibility for the law IDs returned by Chroma. SQLite and the existing currency selection rules remain authoritative.
2. Exclude withdrawn documents and reject chunks with missing or mismatched version IDs, missing current text, or manifest versions. Do this before scoring, evidence caps, snippet selection, and ledger updates. Refill the candidate pool if invalid hits displaced valid ones.
3. Preserve title-only discovery for eligible stubs and external listings. Do not attach text or page references that cannot be tied to a readable edition.
4. Surface orphan and stale counts in index health. Keep the audit and admin reporting routes read-only.
5. Investigate the local archive and the provenance of the missing edition before repairing anything. Recover a valid archived edition through the normal ingestion and currency process if available. Otherwise remove orphan vectors through explicit maintenance. Verify the eight stale sources separately and rerun the audit.

The local mismatch establishes a retrieval defect and a local data issue. It does not establish why the stores diverged or whether deployment has the same data. Never promote an orphaned passage to an archived edition solely because Chroma contains its text.

**Regression tests.** Include current, superseded, absent, delisted, and manifest versions in the same fake vector response. Verify web search, chat, and MCP. An invalid hit must contribute no semantic score, quote, page number, or passage-ledger entry.

### 2.3 Enforce MCP response limits

[fit_to_budget](../src/sbpeye/corpus_tools.py#L157) promises to bound the serialized JSON response. The following local examples exceeded the requested limit. Lengths count JSON characters using `json.dumps(payload, ensure_ascii=False)`.

| Tool and case | Requested characters | Returned characters | Local time |
|---|---:|---:|---:|
| `get_analysis`, circular checklist A | 2,000 | 11,149 | 28 ms |
| `get_analysis`, circular checklist B | 2,000 | 11,998 | 30 ms |
| `get_analysis`, AML/CFT/CPF Regulations | 20,000 | 541,578 | 1,088 ms |
| `get_relationships`, Banking Companies Ordinance | 20,000 | 196,720 | 638 ms |
| `search_corpus`, `export` with DMMMD fallback | 20,000 | 30,596 | — |

The largest analysis exceeded its requested size by about 27 times. Its document ID is `f1e971b6-3a48-53ca-9f35-ca40c3a6a5ce`.

**Cause.** The loop serializes the payload and walks nested content up to 400 times. A string clipped to 160 characters plus the marker is still longer than the 160-character threshold. The next pass can select it again and make no progress. Once the loop exhausts its iterations, it returns the oversized object. A synthetic list of 15 objects with 200-character strings returned 3,192 characters against a limit of 2,000.

**Recommended design**

- Reserve space for required identifiers, document status, truncation metadata, and continuation information first.
- Add requested analysis sections, rows, and passages while they fit. Paginate large checklists and relationship sets. Keep the list of clipping notices bounded too.
- Size encoded rows incrementally. Guarantee progress on every clipping step and stop reconsidering strings at their minimum size.
- Check the final serialized size. If necessary return a small, valid envelope with the document identity, an explicit truncation reason, and a way to request the next portion.
- In [CorpusSession.run_tool](../src/sbpeye/corpus_tools.py#L380), stage ledger changes and commit only evidence that survived final serialization. Otherwise later calls can suppress passages the caller never received.

**Regression tests.** Extend [MCP coverage](../tests/test_mcp_server.py#L340) beyond a single long letter and a flat list. Test deeply nested checklists, many strings near the minimum, Unicode and escaped text, high-degree relationships, and repeated reads after truncation. Assert final size for 2,000, 5,000, 20,000, and 120,000 characters. Check that the output remains valid JSON with useful citations.

## 3. Request performance

### 3.1 Batch relationship and law queries

The same circular endpoints are fetched repeatedly, once per side of each edge. Law detail and MCP also walk related ORM objects lazily. The largest cases were incoming relationships and a law with 315 circular links.

| Operation | SQL statements | Local time |
|---|---:|---:|
| Recent circulars, empty search | 2 | 1.7 ms |
| Circular search, `capital adequacy` | 3 | 23 ms |
| Law search, 20 results across four queries | 44–45 | 32–39 ms |
| Circular detail, 51 outgoing edges | 66 | 7.3 ms |
| Circular detail, 266 incoming edges | 539 | 53 ms |
| Circular relationships, 266 incoming edges | 535 | 47 ms |
| Law detail, 315 circular links | 323 | 28 ms |
| MCP relationships for the same law | 810 | 638 ms |

The MCP time includes response fitting. Removing SQL round trips alone will not fix the budget problem in section 2.3.

[The detail route](../src/sbpeye/main.py#L1774) and [the relationship route](../src/sbpeye/main.py#L2117) each define a serializer that queries the source and target for each edge. Extract one reader that resolves the requested identity, retrieves both directions, then fetches the required metadata for distinct endpoints. The following sketch starts with a resolved circular ID.

```python
edges = db.query(CircularRelationship).filter(
    or_(
        CircularRelationship.source_id == circular_id,
        CircularRelationship.target_id == circular_id,
    )
).all()

related_ids = {
    value
    for edge in edges
    for value in (edge.source_id, edge.target_id)
    if value
}

circulars = {
    row.id: row
    for row in db.query(
        Circular.id,
        Circular.title,
        Circular.reference,
        Circular.url,
        Circular.status,
        Circular.date,
    ).filter(Circular.id.in_(related_ids))
}
```

The temporary prototype used circular `77c42ad5-6537-5ed8-8e00-14debadacd75`, “Cash Reserve Requirement for Deposits raised under FE Circular 25 of 1998”.

| Measurement | Existing relationship handler | Batched prototype |
|---|---:|---:|
| SQL statements | 535 | 2 |
| Median time | 46.8 ms | 2.4 ms |
| Serialized characters | 227,217 | 227,217 |

The complete response objects compared equal for this example. The prototype was approximately **19.5× faster**. Production code must retain identity resolution, unresolved targets and raw references, both directions, date formatting, and status defaults. Test self-references and missing endpoints too.

**Extend the same approach to laws and MCP.**

- [Law search](../src/sbpeye/main.py#L2291) needs versions, children, and parent labels. A temporary eager-loading experiment for `capital adequacy` reduced 44 statements to 5 with an identical response. Load the selected page's related metadata in batches. Allow text for legitimate fallback previews without fetching every edition's checklist.
- [Law detail](../src/sbpeye/api/serializers.py#L364) should preload linked circular summaries, related law endpoints, and child versions. Use `selectinload` for collections and narrow projections for summaries.
- [MCP circular relationships](../src/sbpeye/corpus_tools.py#L598) and [law relationships](../src/sbpeye/corpus_tools.py#L651) need amendment and replacement information. Batch it for all returned endpoint IDs. Share the query layer while preserving each API's response format.
- Extend the [existing detail benchmark](../benchmarks/perf_baseline.py#L359) to measure the actual handlers and cover the largest incoming and outgoing sets. A benchmark that copies the old loop can continue measuring the old code after a fix.

### 3.2 Keep blocking work off the event loop

FastAPI runs plain synchronous route handlers in a worker pool. An asynchronous route that awaits JSON parsing still executes subsequent synchronous work on the event loop.

| Route handler | Blocking work to isolate |
|---|---|
| [chat_message](../src/sbpeye/main.py#L3905) | ORM access, retrieval, synchronous model completion loop |
| [chat_message_stream](../src/sbpeye/main.py#L3999) | Initial ORM and retrieval work before returning the response. The synchronous stream generator already runs in workers |
| [upload_law](../src/sbpeye/main.py#L2509) | File writes, PDF extraction, ORM work |
| [list_settings_models](../src/sbpeye/main.py#L3136) | Synchronous provider HTTP call |
| [login](../src/sbpeye/auth_routes.py#L286) | Database lookup and password verification |
| [add_user](../src/sbpeye/auth_routes.py#L402) | Password hashing and persistence |

**Measured behavior.** Four concurrent direct calls to the non-streaming chat handler used a fake provider taking 250 ms per call. They completed in 1,018 ms. An independent 10 ms timer fired after 1,018 ms. The timer delay demonstrates that unrelated work could not run while the calls were in progress.

For JSON endpoints, use validated request bodies and synchronous handlers when the remaining work is synchronous. A simplified signature illustrates the approach.

```python
class ChatRequest(BaseModel):
    message: str
    session_id: str | None = None
    circular_ids: list[str] = Field(default_factory=list)


@app.post("/api/chat")
def chat_message(
    request: ChatRequest,
    db: Session = Depends(get_db),
    app_db: Session = Depends(get_app_db),
    user: User = Depends(current_user),
):
    ...
```

Keep existing authentication, ownership checks, and validation behavior. For asynchronous forms, uploads, or streams, isolate the blocking phase in a worker with a clearly owned session. Avoid concurrent use of the same SQLAlchemy session. Bound expensive work so slow providers and password hashing cannot consume every available worker.

The [current concurrency guard](../tests/test_route_concurrency.py) exempts a handler containing any `await`. Add a behavioral test using a delayed provider and a concurrent timer or health request. Exercise stream setup separately from token production.

### 3.3 Add indexes for common access paths

The local SQLite query plans showed a scan and temporary sort for the latest circulars, plus full relationship table scans for source and target lookups. Prioritize the relationship keys and date ordering. Measure the remaining candidates against real queries and include their write cost.

```sql
CREATE INDEX IF NOT EXISTS ix_relationships_source
ON circular_relationships(source_id);

CREATE INDEX IF NOT EXISTS ix_relationships_target
ON circular_relationships(target_id);

CREATE INDEX IF NOT EXISTS ix_circulars_date
ON circulars(date DESC);

CREATE INDEX IF NOT EXISTS ix_circulars_department_date
ON circulars(department, date DESC);

CREATE INDEX IF NOT EXISTS ix_circulars_indexed_at
ON circulars(indexed_at);
```

These are proposed migrations. Add approved indexes to both the schema definitions and the existing upgrade path so fresh and existing databases agree. Check `EXPLAIN QUERY PLAN` before and after each change. A single scan over 3,653 circulars is inexpensive, so prioritize measured latency and repeated work.

[Year filtering](../src/sbpeye/search.py#L1299) and [department browsing](../src/sbpeye/main.py#L1561) can use half-open date ranges instead of extracting the year from every row.

```python
query = query.filter(
    Circular.date >= datetime(year, 1, 1),
    Circular.date < datetime(year + 1, 1, 1),
)
```

Validate supported year bounds first. Exact department equality can use the composite index. Substring matching and JSON tag searches require separate consideration. Preserve existing matching semantics unless the API contract changes deliberately.

### 3.4 Reduce unnecessary reads and payloads

[Department browsing](../src/sbpeye/main.py#L1561) returns complete ORM rows. The [frontend API](../frontend/src/lib/api.ts#L1329) expects circular summaries. The BPRD 2004 listing contained 84 rows.

| Encoded size | Full circulars | Existing summary serializer |
|---|---:|---:|
| Compact JSON | 188,962 bytes | 47,145 bytes |
| Gzip, level 6 | 44,796 bytes | 6,193 bytes |

Using the existing [summary serializer](../src/sbpeye/api/serializers.py#L88) reduced the compressed representation by **86%** in this example. Check other clients before removing fields. Use a column projection as well so SQLite can avoid loading full text and checklists. Clamp user-supplied limits on recent listings.

For [fused search](../src/sbpeye/search.py#L2152), retain lightweight IDs, title, department, status, and date while ranking. Select the page, then batch-load summaries and evidence for that page. Fetch attachment text only when the [lexical preview fallback](../src/sbpeye/search.py#L1927) needs it. Calculate attachment `has_text` in SQL for metadata-only views. Preserve richer chat evidence, filename attribution, and page citations.

### 3.5 Bound batch download memory and request time

[batch_download](../src/sbpeye/main.py#L4217) fetches documents sequentially, sleeps 500 ms after each normally processed circular, builds a ZIP in memory, and sends the completed buffer as one chunk. For 100 successfully processed circulars, the sleeps alone add 50 seconds. This is an estimate from the loop, not an observed network benchmark.

- Prefer cached files. Throttle requests to SBP while allowing local cache hits to proceed immediately.
- Use a temporary disk-backed archive and stream the completed file in bounded chunks. Set limits for document count, archive size, and temporary file lifetime.
- For larger exports, return a job ID, expose progress and failures, and provide an owner-checked download when ready. Include a manifest of missing files so a partial archive is identifiable.
- Preserve the archive invariant. Generated ZIPs belong in disposable storage, separate from immutable law editions.

A possible API would use `POST /api/exports` to queue work, `GET /api/exports/{id}/status` for progress, and `GET /api/exports/{id}/download` for retrieval. These routes are proposals.

## 4. Backend architecture

### 4.1 Keep a modular monolith

The main design issue is how many unrelated changes require editing the same files. Two modules account for roughly 29% of the Python lines counted in the review.

| Module | Lines at review |
|---|---:|
| [ai.py](../src/sbpeye/ai.py) | 6,230 |
| [main.py](../src/sbpeye/main.py) | 4,288 |
| [cli/commands.py](../src/sbpeye/cli/commands.py) | 2,463 |
| [search.py](../src/sbpeye/search.py) | 2,356 |
| [scraper/laws.py](../src/sbpeye/scraper/laws.py) | 1,436 |
| [scraper/circulars.py](../src/sbpeye/scraper/circulars.py) | 1,310 |

A possible destination for incremental extractions follows. The tree shows proposed responsibilities, not a required one-time move.

```text
src/sbpeye/
├── main.py                    Application setup, middleware, lifespan, routing
├── config.py
├── api/
│   ├── circulars.py           HTTP validation and response contracts
│   ├── laws.py
│   ├── chat.py
│   ├── workspaces.py
│   ├── documents.py
│   ├── settings.py
│   ├── admin.py               Read-only reporting
│   └── schemas/
├── services/
│   ├── circulars.py           Use cases and transaction boundaries
│   ├── laws.py
│   ├── relationships.py
│   ├── downloads.py
│   └── generation.py
├── search/
│   ├── engine.py              Retrieval orchestration
│   ├── lexical.py
│   ├── semantic.py
│   ├── ranking.py
│   ├── filters.py
│   ├── evidence.py
│   └── indexing.py
├── ai/
│   ├── client.py              Model interaction and generation
│   ├── providers.py
│   ├── prompts.py
│   ├── chat.py
│   ├── budgets.py
│   └── analysis.py
├── corpus/
│   ├── tools.py               Provider-independent access
│   ├── readers.py
│   ├── citations.py
│   └── sessions.py
├── db/
│   ├── engines.py
│   ├── models.py
│   ├── migrations.py
│   └── queries/
├── jobs/
├── scraper/
├── cli/
└── mcp_server.py
```

The web API, CLI, and MCP should call application services or corpus readers. These own their use cases and call query, search, and integration modules. Keep HTTP details out of shared readers. Limit `main.py` to application construction, lifespan, middleware, exception handling, router registration, and static assets. A few hundred lines would be a reasonable outcome, with no need to enforce a line-count rule.

Start with relationships because the duplication and performance benefit are measurable. Next extract chat preparation and persistence shared by the two chat routes. Move one router at a time, retaining public imports where existing code and tests depend on them. Keep route order, dependency overrides, admin gates, and SPA fallback behavior covered by tests.

### 4.2 Separate corpus access from model integration

The provider-independent [CorpusTools](../src/sbpeye/ai.py#L1628) base is already shared by chat and [MCP sessions](../src/sbpeye/corpus_tools.py#L380). Move it and its readers out of the provider module. Keep exact tool names and old-name replay compatibility. Document resolution, amendment status, search filters, evidence selection, citations, and loading policies should have one implementation.

| Shared capability | Caller-specific policy |
|---|---|
| Document resolution and retrieval | Web search uses fused ranking. Chat keeps separate circular arms |
| Citation and passage identity | Chat uses short handles in model prose. MCP exposes persistent IDs |
| Passage ledger | Chat scopes it to one turn. MCP scopes it to a session and supports `fresh` |
| Evidence selection | Chat uses model context limits. MCP accepts a caller's character budget |
| Stored analysis | MCP reads existing analysis. Generation requires explicitly authorized application workflows |

Keep provider configuration and credentials outside the corpus reader. Preserve the existing separation between user-funded chat and deployment-funded batch generation.

### 4.3 Make storage initialization explicit

[database.py](../src/sbpeye/database.py#L159) opens Chroma during import. [Module initialization](../src/sbpeye/database.py#L765) also creates tables, relocates data, runs schema upgrades, and configures embeddings. [reset_collection](../src/sbpeye/database.py#L171) must rebind references held by multiple modules. The [test fixtures](../tests/conftest.py) have to isolate storage before imports and replace several global bindings.

Introduce an explicit resource container during application startup and CLI bootstrap. One possible interface is shown below.

```python
@dataclass
class AppResources:
    corpus_sessions: sessionmaker
    app_sessions: sessionmaker
    debug_sessions: sessionmaker
    vector_store: VectorStore
    embeddings: EmbeddingBackend
```

Initialize only the resources each command needs. Make migration order explicit, initialize settings before choosing the embedding backend, and keep the web-process lease and clean-shutdown checkpoint behavior. Resolve the current collection through one owning object. Test imports with an empty temporary data root and verify they do not perform migrations or create a vector store.

## 5. Search and AI

### 5.1 Evaluate separate Chroma collections

Circulars and laws currently share a collection. The circular path over-fetches, filters the returned metadata in Python, and falls back to a Chroma filter when it runs short. The law path pre-filters because law chunks are sparse in the combined store. The trade-off is documented in [the earlier performance work](PERFORMANCE_PLAN.md).

After correcting scope and version validation, benchmark two collections against the current approach.

```text
ChromaDB
├── circulars_v2     Circular bodies and attachments
└── laws_v2          Searchable law editions in force
```

Separate collections could simplify corpus isolation, candidate limits, rebuilds, and independent embedding experiments. They would introduce another collection lifecycle and migration work. Measure retrieval quality, p50 and p95 latency, memory, disk use, and indexing time before committing to the change.

Build new collections alongside the old one on isolated storage. Preserve chunk IDs, geometry, source metadata, and passage keys. Compare ranked results, attachment recall, law coverage, citations, and audit counts. Switch readers and writers together with a rollback plan. Keep the current single-process ownership of persistent Chroma storage.

### 5.2 Account for the entire chat request

[resolve_turn_share](../src/sbpeye/ai.py#L3523) divides the input budget into six shares for selected material plus five tool rounds. This improves the common case. Two inputs can still exceed the assumption.

- [History loading](../src/sbpeye/main.py#L3660) reads the full conversation and [message assembly](../src/sbpeye/ai.py#L5607) replays it.
- [Tool execution](../src/sbpeye/ai.py#L5739) can append several tool responses in one iteration. A per-result ceiling does not bound the combined round.

Before each provider request, calculate remaining capacity after reserving output tokens, system instructions, tool schemas, replayed history, selected context, previous tool calls, and accumulated evidence. Divide the available evidence allowance among calls in the current round. Apply one policy to blocking and streaming chat and retain the existing final synthesis and clipping notices.

For long sessions, preserve recent messages and cited document identities and compress older context into a bounded summary. Keep original persisted messages intact. Test long histories, small model windows, multiple calls per round, repeated reads, and synthesis after the final round. Record estimated and provider-reported token usage when available.

### 5.3 Shorten database connection lifetimes

A session that has already executed a query can hold a connection while the application waits for a provider or a slow stream. The actual pool impact under deployed concurrency was not measured.

1. Load authorization, conversation state, and selected document metadata. Persist the user turn.
2. Materialize the fields needed for inference and release the application database connection.
3. Acquire short-lived corpus sessions for retrieval as needed. Keep passage IDs and turn state independent of live ORM objects.
4. Persist the assistant response, verification results, and partial-response state in a fresh transaction.

Preserve workspace ownership, replacement semantics, streaming cancellation, partial answers, and tracing across worker boundaries. Measure pool checkout duration, wait time, concurrent streams, and disconnect cleanup before changing pool sizes.

## 6. Scraping, indexing, and jobs

### 6.1 Avoid repeated aggregate FTS updates

[process_circular](../src/sbpeye/scraper/circulars.py#L820) indexes the body, processes attachments, and refreshes the aggregate FTS row again. Each successful [vectorize_attachment](../src/sbpeye/scraper/circulars.py#L1162) also refreshes that row. The largest local attachment set contained 18 files. Processing all 18 successfully can therefore run 20 aggregate FTS updates, each potentially tokenizing the body and attachments again.

Centralize indexing around the unit of work. When text changes can be committed together, build the aggregate FTS row once for that transaction. Keep immediate FTS updates for standalone attachment changes. If partial commits are necessary, preserve search consistency at each commit or record durable pending repair work in the same transaction. An interrupted scrape must not silently strand new text outside keyword search. Count FTS writes and verify final searchable text for successful, failed, and skipped attachment processing.

### 6.2 Coordinate SQLite and vector updates

The [circular](../src/sbpeye/search.py#L941) and [law](../src/sbpeye/search.py#L1068) FTS helpers commit internally. This makes it difficult to group related writes. The [vector replacement helper](../src/sbpeye/scraper/circulars.py#L1095) computes embeddings first, then deletes the previous chunks before adding their replacements. A writer lock serializes those calls but cannot roll them back together. A failed add can leave no vectors. The [law indexer](../src/sbpeye/scraper/laws.py#L1121) logs vector failures and proceeds with FTS, so callers also need explicit status for each index.

Move transaction control into the coordinating service. Reuse the existing index ledger and durable job infrastructure where practical.

```text
One SQLite transaction
    ├── Persist document or selected law edition
    ├── Update the matching FTS row
    └── Record pending vector work with source ID and content hash
                         │
                       Commit
                         │
             Bounded embedding worker
                         │
            Check source is still current
                         │
             Update and verify vectors
                         │
           Mark complete or schedule retry
```

Use idempotent jobs and discard superseded work. Record failures and retry with bounded backoff. Recheck edition and content identity before marking completion. Ensure a failed write is visible to the operator and recoverable after a restart. Test interruptions after the SQLite commit, after vector deletion, and before ledger completion. Retain the existing law currency rules, immutable archives, and explicit attachment-vectorization opt-out.

### 6.3 Standardize background job execution

The application uses FastAPI background tasks, daemon threads, process-wide locks, [maintenance-aware workers](../src/sbpeye/maintenance.py), and durable job rows. Consolidate job lifecycle management behind a bounded runner with the following responsibilities.

- Persist queued, running, completed, failed, and cancelled states with progress and per-item failures.
- Enforce concurrency limits and existing mutual exclusion for jobs that write the same resources.
- Register work before dispatch so maintenance can drain pending and active jobs. Release reservations on startup failure and completion.
- Support cancellation, restart recovery, bounded retries, and graceful shutdown.
- Keep the admin reporting module read-only. Start work only through explicit write operations.

A SQLite-backed queue and bounded in-process workers fit the present single-web-process deployment. Reassess an external broker if measured queue depth, isolation needs, or throughput justify it.

## 7. Implementation roadmap

These rough engineering estimates assume incremental delivery with regression tests. They are planning guidance, not measured implementation times.

| Phase | Deliverable | Estimated effort |
|---|---|---:|
| 1. Correctness | Scoped retrieval, current-edition validation, MCP response guarantees | 3–5 days |
| 2. Request performance | Batched relationships, law loading, indexes, smaller payloads | 2–3 days |
| 3. Concurrency | Blocking handler fixes, session lifetimes, export improvements | 2–4 days |
| 4. Architecture | Router extraction, shared readers, search and AI boundaries | 5–8 days |
| 5. Indexing | Consolidated FTS updates, durable retries, common job runner | 4–6 days |
| 6. Retrieval evaluation | Collection split experiment, cumulative chat budgets, quality comparisons | 3–5 days |

**Preserve** SQLite WAL, separate corpus/application/debug databases, persistent FTS5, hybrid retrieval, content-hash versioning, immutable law archives, read-only admin reporting, shared corpus tools, per-user AI settings, and the characterization tests. Checkpoint SQLite before copying a live corpus. Keep Chroma runtime data out of Git.

Defer PostgreSQL, a distributed service split, Redis caching, and a full async ORM migration until evidence points to a limitation they would solve. Reevaluate these decisions using query latency, queue depth, connection pressure, and growth in corpus size.

## 8. Verification and regression targets

The targets below are proposed acceptance criteria. The prototype results are local experiments and have not been applied to the backend.

| Metric | Review baseline | Proposed target |
|---|---:|---:|
| Heavily linked circular detail SQL statements | 539 | ≤ 15 |
| Circular relationships SQL statements | 535 | ≤ 5 |
| Law search SQL statements, 20 results | 44–45 | ≤ 8 |
| MCP relationships SQL statements, 315 linked circulars | 810 | ≤ 15 |
| MCP size violations across supported budgets | Reproduced | 0 |
| Invalid edition passages admitted into retrieval | Reproduced | 0 |
| Scoped lexical misses caused by a global candidate cap | Reproduced | 0 |
| Independent timer delay during four simulated provider calls | About 1 second | < 50 ms |

### Reproduce the checks

Use an isolated test environment and a consistent local snapshot. The existing benchmark script initializes application resources. Point `SBPEYE_DATA_DIR` at isolated benchmark storage before running it. Avoid a second persistent client against a live Chroma directory.

```bash
# Run from the project root in a synced environment.
.venv/bin/python -m pytest -q
.venv/bin/python benchmarks/perf_baseline.py --section search
.venv/bin/python benchmarks/perf_baseline.py --section laws
.venv/bin/python benchmarks/perf_baseline.py --section detail
```

The existing [benchmark script](../benchmarks/perf_baseline.py) covers part of this review. Its detail section selects the largest outgoing set and reconstructs the query loop. The additional measurements here used temporary probes. To repeat them, instrument the live handler functions with SQLAlchemy's `before_cursor_execute` event, warm up once, open a fresh session for each run, and compare repeated-run medians and complete response objects. Count SQL through serialization so lazy loads are visible.

Use these read-only SQL checks against the same snapshot to locate representative cases. The example FTS query checks literal `export` matches in DMMMD. For expanded queries, use the engine's exact token expansion and quoting rules.

```sql
SELECT COUNT(DISTINCT c.id)
FROM circulars_fts
JOIN circulars AS c ON c.id = circulars_fts.circular_id
WHERE circulars_fts MATCH 'export' AND c.department = 'DMMMD';

SELECT target_id, COUNT(*) AS incoming
FROM circular_relationships
WHERE target_id IS NOT NULL
GROUP BY target_id ORDER BY incoming DESC LIMIT 1;

SELECT source_id, COUNT(*) AS outgoing
FROM circular_relationships
GROUP BY source_id ORDER BY outgoing DESC LIMIT 1;

SELECT document_id, COUNT(*) AS links
FROM reg_document_links
GROUP BY document_id ORDER BY links DESC LIMIT 1;

EXPLAIN QUERY PLAN SELECT * FROM circulars ORDER BY date DESC LIMIT 20;
EXPLAIN QUERY PLAN SELECT * FROM circular_relationships WHERE target_id = ?;
EXPLAIN QUERY PLAN SELECT * FROM circular_relationships WHERE source_id = ?;
```

For the last two statements, bind a representative circular ID. Exercise `capital adequacy`, `foreign exchange`, `Islamic banking`, and `AML CFT` against both search corpora. Compare scoped results with the cases in section 2.1. Run the authenticated, read-only `GET /api/admin/index/audit` separately and compare law chunk version IDs with current SQLite rows.

For MCP, use the analysis and relationship IDs in section 2, measure the final structured JSON with Unicode preserved, and check repeated reads after clipping. For concurrency, use a fake 250 ms synchronous provider and a concurrent 10 ms timer. Add HTTP-level checks under simultaneous streams and ordinary requests before drawing production capacity conclusions.

Track query counts and functional invariants in CI. Record wall-clock percentiles under controlled load separately so machine variability does not obscure correctness regressions.
