# SBPEye

## Purpose

SBPEye is an independent indexer and search engine for State Bank of Pakistan (SBP) circulars and economic data. It scrapes SBP's website, indexes circulars from all departments, and provides a modern web UI with full-text search (hybrid SQLite FTS5 + vector/semantic), browse-by-department/year navigation, PDF previews, AI-powered analysis, and live SBP news.

## Tech Stack

- **Backend**: Python 3.12+, FastAPI (served via Uvicorn)
- **Frontend**: Vue 3 + TypeScript + Vite + Vue Router + Pinia, PrimeVue Aura (SBP green/gold accents, light/dark support), Chart.js for every chart
- **Database**: SQLite via SQLAlchemy ORM (file `sbpeye.db` at project root); also hosts the `circulars_fts` FTS5 virtual table used for keyword search
- **Vector DB**: ChromaDB (persistent, at `chroma_db/`)
- **Search**: Hybrid engine combining a persistent, incrementally-updated SQLite FTS5 keyword index with ChromaDB vector similarity, fused via Reciprocal Rank Fusion (RRF) with title/department match bonuses
- **Scraping**: BeautifulSoup4, requests
- **PDFs**: PyMuPDF for text, tables and previews, always through `pdf.open_pdf`, which holds the lock it needs; PyMuPDF4LLM for checklist headings and clause numbers. AGPL-3.0 or commercial. Scanned pages are read by a vision model, on request (`ocr.py`)
- **AI Engine**: Flexible OpenAI-compatible client supporting LM Studio (local), OpenAI API, and Google Gemini. Configured via Settings page or environment variables.
- **CLI**: Click-based command-line interface for syncing, tagging, summarization, etc.
- **Entry point**: `run.py` - runs `uvicorn sbpeye.main:app` on host `0.0.0.0:8000` with reload enabled

## Project Structure

```
SBPEye/
├── run.py                          # Entry point (uvicorn runner)
├── pyproject.toml                  # Project metadata and dependencies
├── sbpeye.db                       # SQLite database file (not in git; tests/fixtures/sbpeye_sample.db is)
├── chroma_db/                      # ChromaDB persistent storage
├── frontend/                       # Vue 3 + PrimeVue SPA
│   ├── index.html
│   ├── vite.config.ts
│   ├── tsconfig.json
│   ├── package.json
│   ├── src/
│   │   ├── App.vue
│   │   ├── main.ts
│   │   ├── router/
│   │   ├── stores/
│   │   ├── views/
│   │   ├── components/
│   │   └── assets/
│   └── public/
├── src/sbpeye/
│   ├── __init__.py
│   ├── main.py                     # FastAPI app, all routes, HTML cleaning logic
│   ├── models.py                   # SQLAlchemy models (Circular, ChatSession, Settings, etc.)
│   ├── database.py                 # DB engine, session factory, ChromaDB client, migrations
│   ├── search.py                   # Hybrid search engine (SQLite FTS5 + ChromaDB + RRF)
│   ├── ai.py                       # AI client module (LM Studio, OpenAI, Google Gemini); CorpusTools base class
│   ├── checklist.py                # Checklist corpus, citable reference units, batching, parse cache
│   ├── pdf.py                      # Opening PDFs: the one place PyMuPDF is opened, and its lock
│   ├── ocr.py                      # Scanned pages read by a vision model: stored per file, merged into content_text
│   ├── document_structure.py       # Headings, clause numbers and tables from a PDF or plain text
│   ├── chat_charts.py              # Charts in answers: checking what the model asked for, and their text form
│   ├── chat_runs.py                # Answers being written, kept apart from the page that asked for them
│   ├── circular_status.py          # Which relationships change a circular, and the status they give it
│   ├── citation_pages.py           # Which page a citation means, so its link opens there
│   ├── answer_figures.py           # Key figures shown above an answer: checking what the model offered
│   ├── answer_sources.py           # What a saved answer cites, with the sentence that bears it out
│   ├── chat_memory.py              # What a follow-up is told about the reading behind earlier answers
│   ├── corpus_tools.py             # Provider-free corpus reads for MCP: CorpusSession, analysis, relationships, files
│   ├── mcp_server.py               # MCP server mounted at /mcp (read-only tools, audit, rate limits)
│   ├── economic_data.py            # Looking up rates and series, and rates that hold until changed: what chat, MCP and the page read
│   ├── economic_analysis.py        # Statistical analysis and mixed-frequency alignment over stored economic series (regression, correlation, derived)
│   ├── easydata.py                 # SBP's EasyData: API client, sign-in for the 90-day key, sync
│   ├── sync_schedule.py            # When the daily circular sync runs (Pakistan time), saved or from env
│   ├── admin_console.py            # What the admin console shows: counts, lists and activity (reads only)
│   ├── admin_maintenance.py        # Per-circular repair and AI batches, and what each circular needs
│   ├── laws_jobs.py                # Laws sync (shared by the CLI and the console) and scanned pages of laws, as jobs
│   ├── llm_debug.py                # Recording AI requests: traces, levels, HTTP attempts, pruning
│   ├── trace_content.py            # What a trace may hold: key redaction, and the `calls` level
│   ├── api_tokens.py               # Bearer tokens for /mcp and the file routes it links to
│   ├── api/
│   │   ├── __init__.py
│   │   └── serializers.py          # Pure payload/serialization + workspace/settings helpers
│   ├── scraper/
│   │   ├── __init__.py
│   │   ├── circulars.py            # SBP circulars scraper
│   │   ├── laws.py                 # SBP laws & regulations scraper (content-hash versioning)
│   │   ├── ecodata.py              # Economic data scraper
│   │   ├── ecodata_index.py       # EcoData index page scraper
│   │   ├── homepage_rates.py       # Headline rates on SBP's homepage (KIBOR, policy rate, auctions)
│   │   ├── news.py                 # SBP homepage news scraper
│   │   └── pdf_summarizer.py       # PDF summarization for EcoData
│   ├── cli/
│   │   ├── __init__.py
│   │   └── commands.py             # Click CLI: sync, summarize, tags, checklist, relationships, status
│   └── static/                     # Built Vue SPA served at the root route (static/spa/)
└── tests/                          # pytest suite
```

## Database Models (models.py)

- **Circular** (`circulars`): `id` (UUID5 from URL), `reference`, `title`, `department`, `date`, `url`, `content_text`, `summary`, `tags` (JSON), `compliance_checklist` (JSON), `status` (active/amended/superseded/cancelled)
- **CircularRelationship** (`circular_relationships`): `source_id`, `target_id` (nullable), `target_reference` (raw text), `type` (amends/supersedes/cancels/adds_to/clarifies), `confidence` (float)
- **Settings** (`settings`): `key` (PK), `value` — stores AI config (provider, API key, model, etc.)
- **CircularConsolidation** (`circular_consolidations`): one row per amendment chain, keyed by `chain_id` (the base circular's id); `member_ids` (JSON, date-ordered), `as_of_circular_id`, `requirements` (JSON merged requirement list with per-item provenance and old/new values), `stale` flag (set when a relationships pass touches a chain member). Built by `consolidation.py`.
- **RegDocument** (`reg_documents`): a law/regulation/guideline from SBP's `/laws-regulations` listing. `id` (UUID5 from normalized title), `normalized_title` (identity basis, version suffixes stripped), `doc_type` (law/regulation/guideline/gazette/licensing), `parent_id` (self-referencing — FE Manual chapters and appendices), `part_label`/`part_order`, `circular_id` (set when the listing row is really an indexed circular), `is_external`, `delisted_at` (rows are never deleted). See `docs/LAWS_REGULATIONS_PLAN.md`
- **RegDocumentVersion** (`reg_document_versions`): one captured state per `content_hash` — SBP replaces PDFs in place and keeps no history, so hashes are the only change detector and every fetched file is archived immutably under `attachments/laws/<document_id>/`. `is_current` is decided per document per sync from `effective_from` (parallel editions), not by recency; `source` is live/wayback
- **RegDocumentLink** (`reg_document_links`): circular ↔ regulation edge; `link_type` (amends/annexure_of/references/implements/listing), `detected_via` (url_scan/ai/listing), `confidence`
- **OcrPage** (`ocr_pages`): one scanned page as a vision model read it, keyed by the file's sha256 and the page number; `text` (empty means the page has none), `model`, `created_at`. `Attachment` and `RegDocumentVersion` carry `ocr_state`, JSON `{"read": [pages], "blank": [pages]}`
- **ApiToken** (`api_tokens`, app DB): bearer token for the MCP server — `token_hash` (SHA-256; the secret is shown once), `prefix`, `user_id`, `scopes`, `last_used_at`, `revoked_at` (revocation is a timestamp, never a delete)
- **McpToolCall** (`mcp_tool_calls`, debug DB): one audited MCP tool call — token, session, tool, arguments, result size, `max_chars_used`, `truncated`, latency, error
- **LLMTrace** / **LLMTraceEvent** (`llm_traces`, `llm_trace_events`, debug DB): one AI operation and its ordered events. `level` (calls/full), `commit_sha`, `process_id`, `user_id`, `user_message_id`, `message_id`, `http_request_count`
- **ResearchWorkspace** (`research_workspaces`): `user_id` (its owner), `name`, `is_default`, `search_state`, `last_circular_id`; its pins are **WorkspaceCircular** (`workspace_circulars`)
- **ChatSession** (`chat_sessions`): `id` (UUID), `title`, `circular_ids` and `law_ids` (JSON, what is attached), `created_at`
- **ChatMessage** (`chat_messages`): `id` (UUID), `session_id`, `role`, `content`, `circular_ids` and `law_ids` (JSON), `created_at`
- **EcoRate** (`eco_rates`): one headline rate from SBP's homepage, latest value only: `key` (`kibor_6m_offer`), `value` or `value_text` ("Bids Rejected"), `unit`, `as_of` (null where SBP prints no date, as for the policy rate), `checked_at`
- **EasyDataSeries** (`easydata_series`): one series copied from EasyData: `key` (SBP's own), `name`, `unit`, `synced_at`, `error`
- **EcoDataSeries** (`ecodata_series`): every dated observation, from both. `name` is the `EcoRate` or `EasyDataSeries` key
- **EcoDataEntry**, **EcoDataCache**, **SyncStatus** — unchanged

## AI Engine (ai.py)

Supports three providers via OpenAI-compatible API:
- **LM Studio** (local): `http://localhost:1234/v1`
- **OpenAI**: `https://api.openai.com/v1`
- **Google Gemini**: Uses `generativelanguage.googleapis.com/v1beta/openai/` endpoint

Configuration priority: Settings DB > Environment variables > Defaults

Task methods:
- `summarize()` — 3-5 sentence summary of a circular
- `generate_tags()` — Selects 1-5 tags from predefined taxonomy of ~50 SBP-relevant categories
- `generate_checklist()` — Compliance checklist with action_required flags
- `extract_relationships()` — Identifies amends/supersedes/cancels/adds_to/clarifies references
- `extract_requirements()` / `align_requirements()` — Chain consolidation: extract a base circular's requirement list, then classify what each amending circular changes (modify/add/remove); orchestrated by `consolidation.py`
- `chat()` — Conversational Q&A with circular context
- `test_connection()` — Validates API connectivity

### Chat tools (`TOOLS` in `ai.py`)

The model reaches the corpus only through these. Names are load-bearing: the model routes
on them before it reads a description, which is why the discovery tool is not called
`search_circulars` — under that name it never looked for an Act.

Four document tools since R5a (`docs/CHAT_REDESIGN.md` §6, `tests/test_open_document.py`); there were
nine. `tools_for_turn(selected_circular_ids, db)` decides what one turn is offered, once per
turn.

| Tool | Reaches | Notes |
|---|---|---|
| `search_corpus` | circulars **and** laws | Default search. Returns `lexical_results` / `semantic_results` (circulars, unfused, both ranks visible), `reference_matches`, and `law_results` (laws, RRF-fused, ranked separately — a rank among laws is not comparable with a rank among circulars). Department, tag and year (`start_year`/`end_year`) filters are circular-only and drop the law arm. `scope: "selected"` searches only the attached circulars and laws (was `search_selected_documents`); the parameter is withheld from the schema on a turn with no selection, and refused by `_execute_tool` if called anyway. |
| `open_document` | one circular, attachment or law | Routes onto the three readers that were separate tools — `_read_circular` (was `get_circular_details`: letter, manifest, annexure passages for `query`), `_read_attachment` (was `read_attachment`: `page`, `section` ("4.11") or `query`, with `ATTACHMENT_NEIGHBOUR_CHUNKS` either side) and `_read_law` (was `get_law_details`: `page`, `section` or `query`, through the same `_drill_in`, with `LAW_NEIGHBOUR_CHUNKS` either side, because a statute's sub-sections split across chunk boundaries). The prompt tells the model to open an instrument the question names by that name, not to search for it first (P17, 2026-09-27 R5a round). A handle decides by its kind; a circular given `page`/`section`/`attachment` reads inside its annexure. Free text goes through `_resolve_document`: this turn's `CitationHandles`, then a slug from history (circular or law), then a **law title before any circular** — the reference parser reads any word and number as a reference ("Chapter 12"), and a circular's title can contain an Act's name — then the reference parser, then the near-match fallbacks, each of which says so in `resolution_note`. A law listing row that is a circular opens as the circular. |
| `list_documents` | pointer rows | Without `query`: circulars newest first, filtered by department, tag and years (was `get_latest_circulars` / `get_circulars_by_tag`). With `query`: the exhaustive inventory sweep (was `search_regulatory_inventory`) — "list all" questions only; rows are unreviewed pointers with one short excerpt. |
| `query_regulatory_values` | circulars | Structured values. **Offered only while `circular_entities` covers `VALUES_TOOL_MIN_COVERAGE` of circulars** (0.19% on 2026-09-26, so withheld). |
| `get_economic_data` | rates and series | The level of a market rate or statistic (`economic_data.lookup`): latest value with unit and date, and history when given a period. **Offered only once a rate is stored**; the prompt names it only then. A result has no citation, so `_note_round_result` records each figure as evidence itself, or C6 would end the turn. |
| `analyze_economic_data` | full stored series | Deterministic statistical and time-series analysis (`economic_analysis.run_tool`): OLS regression (simple/multiple with lags & transforms), Pearson/Spearman correlation, lagged cross-correlation, descriptive summary stats, and derived series (`spread`, `ratio`, `index`, `rolling_mean`, `rolling_std`, `rolling_corr`). Aligns mixed frequencies and step-held rates automatically. A period covers only the days asked for, an annual series sets where the year ends (GDP: July to June), a partial period is left out of a sum and otherwise named in `notes`, and a name that is not fully matched is refused. **Offered under the same gate as `get_economic_data`**. Pinned by `tests/test_economic_analysis.py`. |

The nine old names are still served by `_execute_tool`, labelled in `TOOL_LABELS` and digested
by `chat_steps` — a replayed conversation can prompt a call to one, and stored research steps
name them. The prose below names the readers by their old tool names, which is what the
traces and benchmark rounds it cites recorded.

Retrieval into the laws corpus is exercised by `tests/test_law_chat_reach.py`, which
documents the 2026-08-23 benchmark failure each property fixes; retrieval into a
circular's annexures by `tests/test_attachment_reach.py`, from the 2026-09-08 session in
which the defining paragraph of a 63-page annexure was retrieved and then lost.

**Chunk geometry is the index's.** Every retriever that resolves a Chroma chunk id must
hold the chunk the store wrote under that id: `ScopedChatRetriever` and
`IndexedDocumentRetriever` (`chat_retrieval.py`) read their chunks *from* the store and
fall back to `prepare_index_chunks` — never `prepare_reference_chunks` — when it has none.
Laws and annexures both do; a law did not until 2026-12-31, so one missing from the store was
reported as "nothing matched". `_nothing_read_note` keeps "no match" and "no readable text" apart.
The scoped retriever once re-chunked locally at 350 words under the store's 130-word ids,
so a vector hit on chunk 53 boosted a passage thirty pages away; every
`get_circular_details` call ran with its semantic arm scrambled that way.

**Evidence.** `_collect_evidence` keeps `EVIDENCE_K` body chunks and
`ATTACHMENT_EVIDENCE_K` attachment chunks per circular; the chat arms then fetch
`EVIDENCE_NEIGHBOURS` either side of each attachment hit in one store call
(`_expand_attachment_evidence`) and `order_evidence` serves the densest hit first with
its neighbours around it, contents pages last (`is_listing_chunk`). What goes on the wire
is bounded by characters — `SEARCH_PASSAGE_BUDGET_CHARS` per response,
`SEARCH_PASSAGES_PER_RESULT_CHARS` per circular — not by the count.

**Passage ledger.** Beside `_sent_text_keys` (which documents a turn has sent) the client
keeps `_sent_passages` (which chunks, keyed by `passage_key` — the store's own ids, so a
chunk from `search_corpus`, `get_circular_details` and `read_attachment` is the same
chunk). A repeat search row carries only passages no earlier row did, marked
`passages_not_provided_earlier`; the scoped retrievers return already-sent hits as
`provided_earlier` pointers that cost no budget. The drill-in tools obey it too (C5):
`get_law_details` and `read_attachment` pass the held chunks to
`IndexedDocumentRetriever` as `exclude`, withhold them, and name them in `provided_earlier`;
law chunks are keyed `{version_id}__chunk_N` and shared with the law arm of `search_corpus`.
A held hit's un-held neighbours still go out. Pinned by `tests/test_repeat_reads.py`.
`get_circular_details` joins in (C1): a letter search already inlined, or a document whose
every chunk is held, is listed as already provided rather than re-sent, and what it hands over
whole is written back to both ledgers; a repeat search row can *upgrade* to the letter
(`letter_not_provided_earlier`). Pinned by `tests/test_document_ledger.py`.

**Follow-up memory** (`chat_memory.py`). The conversation is replayed as message text only, so
each step stored with an answer also records `read`: the documents whose *text* the call
delivered, with pages and sections (`chat_steps._reads`; a hit that carried no text is not a
reading). `research_note` folds the last `MAX_EARLIER_ANSWERS` answers' steps into a note in the
system prompt, which also mints their handles, so an annexure cited earlier can be reopened by
its handle. The note is pointers, never text, and writes nothing to the turn's ledgers: the
model must open a document again before quoting it, and grounding still means read *this* turn.
It takes at most a quarter of what the question leaves free, and the final synthesis goes
without it. Pinned by `tests/test_chat_memory.py`.

**Turn budget.** A chat turn is assembled from the selected-circular context plus one
tool result per round, and the loop keeps every one of them, so the request grows
monotonically — measured at iteration 1 ≈ 3k prompt tokens against iteration 5 ≈ 114k,
with a worst case of 285,007 on a single call. `resolve_turn_share()` therefore divides
`resolve_context_budget()` by `_TURN_CONTRIBUTORS` (`_MAX_TOOL_ITERATIONS` + 1), so every
contributor at its ceiling still fits the window. `_search_payload_budgets()` scales
`SEARCH_INLINE_BODY_BUDGET_CHARS` / `SEARCH_PASSAGE_BUDGET_CHARS` /
`LAW_SEARCH_PASSAGE_BUDGET_CHARS` down together against a share — those constants are the
ceiling for a model with room for all of it, not a floor for one without. Chat's
`max_context_tokens` is set from the share in `get_ai_client_for_user`, because
`AIConfig.for_user` has no client to probe the provider with and left the dataclass
default of 4,000 — a number belonging to no model. Windows are probed once per
(provider, base URL, model) per `_WINDOW_CACHE_TTL_SECONDS`, since a chat request builds
its own `AIClient`. Pinned by `tests/test_chat_turn_budget.py`.
Each stored research step carries the `round` it ran in (`_record_step`), so
`chat_messages.steps_json` shows which answers used all `_MAX_TOOL_ITERATIONS` rounds without
tracing being on. Steps stored before 2026-12-31 have no `round`.

**Final synthesis.** A turn that exhausts `_MAX_TOOL_ITERATIONS` (5) — or whose last round
added no new evidence (C6, `_round_added_nothing`, `tests/test_early_stop.py`) — falls through to a
tool-free synthesis call that rebuilds the conversation from the tool results gathered so
far (`_tool_result_synthesis_messages`, shared by the blocking and streaming paths). The
evidence budget comes from `resolve_context_budget()`, i.e. the model's own window — not
from `max_context_tokens`, whose other meaning is a per-document character clip (still
what the corpus generation paths under `get_ai_client` use it for). Within it, results get
a max-min fair share so no single lookup can starve the rest, each section names the tool
that produced it, and anything clipped is marked as clipped in both the evidence and the
system prompt. Pinned by `tests/test_chat_synthesis_budget.py`.

**Charts** (`chat_charts.py`). The model never draws: it writes a ` ```chart ` fence of JSON and the
page draws it (`ChatChart.vue`). `{"type": "line"|"bar", "indicator": …, "start", "end"}` is a stored
rate or series, whose values come from `/api/ecodata/history` and not from the model. `"indicators": […]`
puts up to `MAX_SERIES` of them on one axis; different units are refused, since a second scale misleads.
Every chart is drawn with Chart.js through `ChartCanvas.vue`, which loads it when first needed, follows the
theme and answers the arrow keys: `SeriesChart.vue` for series (raw and derived via `/api/ecodata/derived`), `ScatterChart.vue` for two-series scatter plots with optional OLS regression fit (`/api/ecodata/scatter`, supporting different units on X and Y), `ItemsChart.vue` for other bars and pies.
A scatter or derived spec saves `through`, the last day its finer series were read to. The page asks with it again, which
is what keeps the fit the same as the answer's. An analysis error becomes its fixed `reason`, never its message, which quotes
the model.
`{"type": "bar"|"pie", "title", "unit", "data": [{"label", "value"}]}` is anything else, and each value
must appear (or round from one that does) in what the turn gave the model: context, tool results,
the user's words and earlier answers, but not its own tool-calling messages. That stops invented
figures, not a real one under the wrong label. `resolve_charts` runs before an answer is saved, on
every path, partial answers included; it writes a full spec marked `checked`, which is the only kind
the page draws, or a sentence saying why the chart is missing. That sentence must not repeat the
refused figure, and `_CHART_RULES` must contain no figures, because either would then pass the check.
Copies and exports get words and tables (`charts_as_text`, `chartsAsText`); the values themselves
come from the chart's CSV button (`lib/csv.ts`, also used for a rate's full history on the Economic
data page). Pinned by `tests/test_chat_charts.py`.

**Attached documents.** A conversation can have circulars and laws attached, and `ScopedChatRetriever`
ranks them together for the opening context and for `scope: "selected"`. Attaching a law with parts
attaches its parts (`law_with_parts`): the FE Manual has no text of its own. A short law is handed over
whole only if it was attached itself, not for being a short chapter. Law chunks are filed in the passage
ledger under the law's id, as the law reader files them. The routes set `client.selected_law_ids`; the
circulars are passed as arguments because a question adds circulars of its own to them. A listing row
that is a circular is attached as the circular, and a workspace takes no laws, because its selection is its
pins. Pinned by `tests/test_chat_attach_laws.py`.

**Key figures** (`answer_figures.py`). An answer about a few figures ends with a ` ```figures ` fence, and
the page sets them large at the top of the card (`AnswerFigures.vue`). `resolve_figures` runs with
`resolve_charts` and is stricter: each number must have been given to the turn unrounded and at the same
scale (million, billion), and the value must be in the answer's own sentences. One that fails drops them
all, silently, since the text states every figure. Copies and exports leave the fence out. `_FIGURE_RULES`
must contain no figures, for the reason `_CHART_RULES` must not. Pinned by `tests/test_answer_figures.py`.

**Running answers** (`chat_runs.py`). A streamed answer is written on a thread of its own, and a
page only *follows* it: closing or reloading the page, or losing the connection, no longer ends the
answer. `chat_runs` holds one `ChatRun` per conversation with its events so far, so a page that comes
back is sent them and then the rest. A second message to a conversation that is still answering is
refused (409). Only `POST …/stop` stops one and keeps what was written; deleting the conversation or
cutting it back (edit, regenerate) discards it. `AIClient.stop_requested` is checked between rounds,
tool calls and chunks. The registry is in memory, which is right because a deployment has one web
process (`web_process_lease`); a restart still ends a running answer, and a clean shutdown saves
what it had. Pinned by `tests/test_chat_stop.py`.

**Citation pages** (`citation_pages.py`). The page is part of a citation's *label*
("C8-Annex.pdf, p. 15"), so the token keeps its form, and the page number is the PDF's own count from
1. The model writes it on the handle (`[[a:C8-Annex#15]]`); it is kept only if this turn, or an
earlier answer, really had that page, and dropped otherwise. Where the model writes none,
`AIClient.place_citations` adds the page whose text the sentence repeats, before the answer is saved,
and adds nothing when that is unclear. A letter cited at a page of its one annexure becomes a citation
of the annexure. Circular letters have no pages. The prompt's rule must contain no figure, for the
reason `_CHART_RULES` must not. The app opens the PDF with `pdfFrameUrl(url, page)`. Pinned by
`tests/test_citation_pages.py`.

**Sources** (`answer_sources.py`). The cards under an answer are worked out when it is opened, from the
saved text and the corpus: no model, nothing stored. A quotation is always the document's own words,
found by the words it shares with the sentence citing it, and is left out when too few are shared. It
is never cut beside a number. Pinned by `tests/test_answer_sources.py`.

**Answer checks (R6, warn-only).** After a turn, both chat routes run
`AIClient.verify_answer` on the saved answer text (`answer_checks.py`): *grounding* flags a
citation whose text the turn's ledgers say was never sent (lineage — an amender named off a
read circular's `amended_by` — is exempt), *supersession* flags a withdrawn circular, or one
changed by an `amends` edge, cited without saying so. Warnings never alter the answer; they are
stored in `chat_messages.verification_json`, returned on the session payload and the stream's
`done` event, recorded as a `verification` trace event, and rendered under the answer — all
behind the same admin gate as research steps. **Only `_CHAT_VISIBLE_CHECKS` (main.py) reach the
chat: supersession is turned off there** (stored and traced, not shown). Pinned by
`tests/test_answer_checks.py`.

## AI request traces (`llm_debug.py`, `trace_content.py`)

Every model call goes through `_create_traced_completion` and is recorded in `sbpeye_debug.db`.
The level is `llm_debug_level` in Settings, capped by `LLM_DEBUG_ALLOWED` (`true`/`calls`/`false`).
`calls`, the default, is meant to stay on in production, so **it must never store what was said**:
`reduce_event` names what it keeps of each kind of event, and a kind it does not know is withheld. A
new `emit_event` kind needs a rule there. An exception that quotes an answer sets `trace_message`, and
one that means a person stopped the work sets `trace_status = "cancelled"`. Keys are removed by value
(`register_secret`), because a provider can repeat one in an error. The SDK retries inside itself, so
`ObservedHttpClient` counts the requests. `prune_traces` reduces full traces to `calls` after 14 days
and deletes them after 180; MCP audit rows are kept. Pinned by `tests/test_llm_debug_levels.py`.

## MCP server (`mcp_server.py`, `corpus_tools.py`)

Read-only access to the corpus for another project's agent, at `/mcp` (Streamable HTTP, JSON
responses, stateful). Plan and as-built notes: `docs/MCP_SERVER_PLAN.md`. Pinned by
`tests/test_mcp_server.py`.

- **Tools:** the chat's `search_corpus`, `open_document`, `list_documents` and (coverage-gated)
  `query_regulatory_values`, `get_economic_data`, `analyze_economic_data`, plus `get_analysis`, `get_relationships`, `get_consolidation`,
  `list_facets` and `get_file`. No tool calls a model, syncs or generates: missing analysis is
  `not_generated`, a stale chain is served as `stale`. The chat loop is **not** exposed.
- **The tool code is shared with chat.** `ai.CorpusTools` is the provider-free base class of
  `AIClient` holding the retrieval tools and ledgers; `corpus_tools.CorpusSession` subclasses it
  per MCP session (so the passage ledger spans the session, with `fresh: true` to bypass it).
  Change a reader and both surfaces change. `CorpusTools` must never need an `AIConfig` or
  provider — the MCP path has none.
- **Budgets are the caller's.** Every text tool takes `max_chars` (2,000–120,000, default
  20,000); `fit_to_budget` guarantees the JSON fits and names what it clipped.
- **Ids are real.** Rows carry `{kind, id, label}` citations (the chat's handles exist for
  model-written prose, not for tool arguments); tools accept an id, reference or title.
- **Every circular row carries `status` and `amended_by`/`replaced_by`**, even though the chat
  hides its supersession warning.
- **Auth:** `/mcp` requires `Authorization: Bearer <token>` — a cookie is refused there. A
  token reaches only `api_tokens.BEARER_PATHS` (`/mcp` and the three file routes); anything
  else is 403. Tokens: `sbpeye tokens create|list|revoke` or Admin → Users. Limits:
  `MCP_RATE_PER_MINUTE`, `MCP_MAX_CONCURRENT`, `MCP_INLINE_FILE_MAX_BYTES`; download links use
  `SBPEYE_PUBLIC_URL` when set.

## CLI Commands

```bash
# Scrape circulars from SBP website
sbpeye circulars sync --dept bprd --year 2025 --limit 10 -v

# AI-powered batch processing (one-time, results stored in DB)
sbpeye circulars summarize          # Generate summaries
sbpeye circulars tags               # Assign tags from taxonomy
sbpeye circulars checklist          # Generate compliance checklists
sbpeye circulars relationships      # Extract circular relationships
sbpeye circulars consolidate        # Consolidate amendment chains (merged requirement views)
sbpeye circulars ocr --limit 10 -v  # Read scanned annexure pages (--force to try another model)
sbpeye circulars status             # Recompute status from relationships (no AI)
                                    # --recheck-links first deletes page links that are not in the letter

# Run full pipeline
sbpeye circulars all --dept bprd --year 2025

# Laws & regulations (sbp.org.pk/laws-regulations)
sbpeye laws sync --type regulation -v   # Scrape the listing; new content hash = new version
sbpeye laws backlink [--rescan]         # Link circulars to the regulations they cite (no LLM)
sbpeye laws reindex [--force]           # Rebuild the laws FTS5 + ChromaDB indexes
sbpeye laws ocr [--id ID [--force]]     # Read scanned pages of the editions in force
sbpeye laws status                      # Counts by type, versions, pending extractions

# AI analysis of laws & regulations (docs/LAWS_AI_PLAN.md). Same options as the circular
# commands: --id/--doc-type/--limit/--force/--delay/-v. Results are stored against the
# *version* in force, so a new edition reads as un-analysed rather than showing stale text.
sbpeye laws summarize                   # Summaries; collections roll up their parts
sbpeye laws tags                        # Taxonomy tags (drawn from the summary)
sbpeye laws checklist                   # Cited obligations, page-anchored via PyMuPDF4LLM
sbpeye laws entities                    # Structured regulatory values (CAR, MCR, limits)
sbpeye laws relationships               # Type law↔law edges and the circulars acting on each law

# API tokens for the MCP server at /mcp
sbpeye tokens create --email you@example.com --name compliance-agent   # secret printed once
sbpeye tokens list [--all]
sbpeye tokens revoke <token_id>

# Other commands
sbpeye stats                        # Show DB statistics
sbpeye dry-run --dept bprd --year 2025  # Preview what would be scraped

# Options for all AI commands:
--force          # Re-process already-processed circulars
--limit N        # Process only N circulars
--delay SECONDS  # Delay between API calls (default: 1.0)
--verbose / -v   # Print extra details
```

## Routes (main.py)

### Page Routes (SPA — all served from built frontend)
| Method | Path | Description |
|--------|------|-------------|
| GET | `/` | SPA entry point (Vue Router handles all client-side routes) |

### API Routes
| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/circulars/search` | Hybrid search. Query: `q`, `tag`, `department`, `start_year`, `end_year`, `sort_by`, `status` (comma list of active/amended/superseded/cancelled), `source` (circulars/laws/all, default circulars), `doc_type`, `hide_superseded` (off by default; the results page sends it, and a superseded circular named by its reference is returned anyway). A department is matched by its whole name here, in the facets and in the CSV |
| GET | `/api/circulars/facets` | Counts for the results page's filters: per year, department and status. Same filters as search; each count leaves its own filter out. `superseded_hidden` is how many `hide_superseded` left out. With words it counts only the closest matches, which is what search ranks. Pinned by `tests/test_search_facets.py` |
| GET | `/api/laws` | List or search laws & regulations. Query: `q`, `doc_type`, `parent_id`, `top_level`, `include_delisted` |
| GET | `/api/laws/types` | Document-type facets with counts |
| GET | `/api/laws/most_cited` | Top-level documents ranked by distinct citing circulars (parts roll up to their container; a circular-backed row's own circular is excluded). Query: `limit` (default 12). Feeds the laws landing page |
| GET | `/api/laws/{id}` | Detail: current version, version timeline, parts, linked circulars, AI analysis (`generation`, `entities`, `relationships`) |
| POST | `/api/laws/{id}/generate` | Queue AI analysis for a law. Body `{feature}`; 422 names the reason and whether it is structural |
| GET | `/api/laws/{id}/checklist.xlsx` | Export the in-force edition's obligations checklist as a workbook |
| GET | `/api/laws/{id}/versions/{vid}` | Version detail incl. extracted text and archive reference |
| GET | `/api/laws/{id}/file` | Serve a version's archived file from disk |
| GET | `/api/circulars/departments` | List departments with circular counts |
| GET | `/api/circulars/years` | List years for a department |
| GET | `/api/circulars/browse` | List circulars for dept+year |
| GET | `/api/circulars/browse_recent` | List recent circulars (for chat context) |
| GET | `/api/circulars/by_url` | Find circular by URL |
| GET | `/api/circulars/{id}` | Full circular detail (summary, tags, checklist, relationships) |
| GET | `/api/circulars/{id}/relationships` | Relationship graph for a circular |
| GET | `/api/circulars/tags` | List all tags with counts |
| GET | `/api/ecodata` | Get economic data series |
| GET | `/api/ecodata/entries` | List EcoData entries |
| GET | `/api/circulars/entities/query` | Regulatory values from circulars and laws. Filters: `metric`, `entity_type`, `unit`, `comparator`, `subject`, `department`, `min_value`, `max_value`, `current_only`, `source`. `group=true` keeps each document's values together, newest first, and adds `types`, the count of each type |
| GET | `/api/ecodata/indicators` | Every rate and series held, with its latest value |
| GET | `/api/ecodata/history` | Every stored value of one indicator, and whether it holds until changed. Query: `id` |
| GET | `/api/easydata` | The EasyData account and its series (admin; never the password or key) |
| POST/DELETE | `/api/easydata/login` | Save the login and sign in with it, or forget it (admin) |
| POST | `/api/easydata/key` | Save a pasted key. Body `{key}` (admin) |
| POST | `/api/easydata/renew` | Generate a new key now (admin) |
| POST | `/api/easydata/series` | Choose the series copied. Body `{keys}` (admin) |
| POST | `/api/easydata/sync` | Update the series now (admin) |
| GET | `/api/ecodata/pdf_summary` | PDF summary for EcoData |
| GET | `/api/sbp_news` | Scrape SBP homepage news |
| GET | `/api/pdf_preview` | PDF preview |
| GET | `/api/circulars/export_csv` | Export search results as CSV. Same filters as search |
| POST | `/api/circulars/batch_download` | Download multiple circulars as ZIP |
| POST | `/api/chat` | Send chat message with circular context |
| GET | `/api/chat/sessions` | Every workspace, then the newest conversations. Query: `limit` (default 50) |
| GET | `/api/chat/sessions/search` | Conversations of any age that say every word of `q`, in the title or one message, with a `snippet`. Matched on the text as read, not on stored ids or chart code |
| GET | `/api/chat/sessions/{id}` | Get session messages |
| DELETE | `/api/chat/sessions/{session_id}` | Delete a chat session |
| POST | `/api/chat/stream` | Ask, with `circular_ids` and `law_ids` attached, and follow the answer as it is written. 409 if that session is still answering |
| GET | `/api/chat/sessions/{id}/stream` | Follow the answer being written now, from its start. 204 if there is none |
| GET | `/api/chat/sessions/{id}/messages/{mid}/sources` | Every document an answer cites, with a quotation, its standing and the page |
| POST | `/api/chat/sessions/{id}/stop` | Stop it and keep what was written. Returns `{saved}` |
| GET | `/api/settings` | Get current AI settings |
| POST | `/api/settings` | Save AI settings |
| POST | `/api/settings/test` | Test AI connection |
| GET/POST/DELETE | `/mcp` | MCP server (Streamable HTTP). Bearer token only |
| GET | `/api/admin/tokens` | List API tokens (admin; never the secrets) |
| POST | `/api/admin/tokens` | Issue a token. Body `{name, user_id?}`; the response carries the secret, once |
| POST | `/api/admin/tokens/{id}/revoke` | Revoke a token |

### Admin console (`api/admin.py`)

Admin-gated at the router, and **read-only by design** — every route in this module is a GET
that changes nothing, and that is a contract rather than a description. What the console can
start is posted to `main.py`, where the process-wide lock and the `SyncStatus` rows are.

The UI is `/admin`, four sections as child routes: **Home** (`/admin/home`: new on SBP, what
needs attention, recent activity), **Content** (`/admin/content` and `/admin/content/laws`),
**Activity** (`/admin/activity`) and **Settings** (`/admin/settings?open=<section>`, with the
diagnostics folded under Advanced). Every earlier console path redirects
(`OLD_ADMIN_PATHS` in `router/index.ts`). One corpus job runs at a time, so the running one is
shown above all four, from `useAdminJobs.ts`. How it works: `docs/ADMIN_MAINTENANCE.md`.

| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/admin/summary` | Home: circulars needing each repair, missing AI analyses, what is new on SBP, the schedule, and why jobs are blocked if they are |
| GET | `/api/admin/circulars` | One page of circulars with their problems. Query: `show` (all/attachments/search/body/scans/no_summary), `q`, `department`, `page`, `per_page` |
| GET | `/api/admin/activity` | Every job from both corpora, one row each, with its result in words. Query: `limit` |
| GET | `/api/admin/activity/running` | The job running now, or null. Cheap; the console polls it |
| GET | `/api/admin/activity/{job_id}/failures` | Which items failed in a job, and why |
| GET | `/api/admin/failed-downloads` | Circulars SBP lists that could not be fetched |
| GET | `/api/admin/schedule` | The daily download's time, whether it runs AI analysis, and the next run |
| GET | `/api/admin/corpus` | Corpus composition and AI coverage — what `sbpeye stats` and `laws status` print, structured |
| GET | `/api/admin/index` | Index health as *recorded* by the ledger, plus FTS sizes and embedding-fingerprint drift |
| GET | `/api/admin/index/audit` | Live `reconcile(write=False)` against the vector store — a measurement, never a repair |
| GET | `/api/admin/runs` | Sync runs (both corpora) and AI generation jobs, newest first |
| GET | `/api/admin/version` | Package version, running commit (`SOURCE_COMMIT` from Coolify, else the local `.git`; `version.py`) and process start time; shown in the console header |
| GET | `/api/admin/environment` | Data root, database and file-tree sizes, and capability flags (vector store, tracing) |
| GET | `/api/admin/users` | User management (in `auth_routes.py`; shares the prefix) |
| GET | `/api/admin/mcp/calls` | Recent MCP tool calls from the audit log. Query: `limit`, `token_id` |

The writes behind the console's buttons (admin only, in `main.py`):

| Method | Path | Description |
|--------|------|-------------|
| POST | `/api/circulars/sync` | Download new circulars. `include_gaps: true` also fetches what the last full check found missing |
| POST | `/api/circulars/sync/check` | Look at SBP's newest page now |
| POST | `/api/circulars/sync/schedule` | Save the daily download. Body `{time_of_day: "HH:MM"\|"off", run_ai}` |
| POST | `/api/circulars/mirror/audit` | Full check: compare SBP's whole list with what is held. Downloads nothing |
| POST | `/api/circulars/maintenance/jobs` | Repair or analyse. Body `{action, ids}` or `{action, newest}` (0 for all that need it); actions `repair`, `body`, `attachments`, `index`, `ai`, `ocr` |
| POST | `/api/circulars/maintenance/jobs/{id}/retry` | Run a job's failures again |
| POST | `/api/circulars/jobs/{id}/cancel` | Stop any running job after its current item |
| POST | `/api/laws/sync` | Check SBP's laws listing for new editions |
| POST | `/api/laws/ocr` | Read the scanned pages of every law in force that has some |

## Running the Project

```bash
# Install dependencies
uv sync

# Run the server (port 8000; add --dev for auto-reload; needs SBPEYE_SECRET_KEY, see README)
uv run python run.py

# Or use CLI for batch operations
sbpeye circulars sync --dept bprd --year 2025 -v
sbpeye circulars summarize --dept bprd --limit 10 -v
sbpeye circulars tags --force -v
sbpeye circulars all --dept bprd --year 2025
sbpeye stats
```

### Frontend Development

```bash
cd frontend && npm install    # Install frontend dependencies
cd frontend && npm run dev    # Vite dev server (port 5173, proxies API to FastAPI)
cd frontend && npm run build  # Production build to frontend/dist/
cd frontend && npm run typecheck  # TypeScript type checking
```

## Key Conventions

- Python 3.12+ required
- Dependencies managed with uv (`pyproject.toml`, `uv.lock`)
- DB sessions are managed via FastAPI dependency injection (`get_db` generator)
- Database migrations are handled automatically via `_ensure_columns()` in database.py (no Alembic); it also creates the `circulars_fts` virtual table
- A circular's status comes from its relationships through `circular_status.recompute_statuses`, and
  from nowhere else. `clarifies` changes nothing, so it leaves a circular Active. An edge counts only if `can_change` allows it: not from itself, and not from a
  circular of an earlier **year**. It compares years because stored dates are often wrong within
  one. Links are harvested only from inside the letter. Pinned by `tests/test_circular_status.py`
- The FTS5 keyword index (`circulars_fts`) is maintained at the application layer, not via SQL triggers — any code path that changes a circular's or attachment's text must call `index_circular_fts(db, circular)` (search.py) alongside the existing ChromaDB write, or the circular won't surface in keyword search
- `document_structure.py` puts the heading path and clause numbers on every checklist unit. An
  annexure's title sits above all of its sections, because the title can carry the rule: under
  BPRD Circular 06 of 2019's "Not to Be Performed By Third Party Employees", a section read
  without it turns a ban into a duty. Bump `PARSE_CACHE_VERSION` when its output changes. Scanned
  pages nobody has read are reported as a `scanned_pages` coverage gap; ones a model has read
  come from `content_text` (`transcribed_elements`). Pinned by `tests/test_document_structure.py`
- Scanned pages are read by the model in `ai_ocr_model` (Admin → Settings → AI provider, or
  `AI_OCR_MODEL`), through the deployment's provider and key. It has no fallback, because the
  default model may not accept images. Reading costs money, so it starts only from Admin or the CLI:
  no sync, "Fix problems" or repair includes it. The text goes into `content_text` under the page's
  marker, and **any code that extracts a PDF into a row must pass the result through
  `ocr.with_stored_pages`**, or extracting it again drops what was read. An answer that is empty or
  cut off is a failure, never a blank page; a refusal by the provider (key, credit, limit, no image
  support) stops the job. `ocr_state` says which pages a model read, and whatever shows that text
  says so. Regulatory values are not extracted from those pages and a scanned withdrawal list
  withdraws nothing, because one misread digit would be stored as fact. Pinned by `tests/test_ocr.py`
- Checklist and value extraction run a document in batches of at most `_MAX_EXTRACTION_INPUT_TOKENS`
  (6,000), whatever the model's window, because the answer is longer than the input. Generation
  calls are streamed, so the 120 s client timeout measures silence rather than length: a healthy call
  can write for minutes. A batch that stalls is run again in halves after the rest (`_run_batches`); for a checklist, what still fails
  becomes a coverage gap and the finished parts are kept, while values fail as a whole, having
  nowhere to record a gap. If the first two calls both stall, the provider is taken to be down
- No request sends `temperature`: reasoning models reject it, and one rejected call failed the run
- Laws/regulations are versioned by content hash, never by URL, title or listing date — SBP replaces PDFs in place. Archived files under `attachments/laws/<document_id>/<hash8>-<name>` are immutable: never overwrite one, never delete a delisted document. Which version is in force is decided once per document per sync by `select_current_versions()`, never as a side effect of fetch order — any new code path that captures a version must record it via `_observe()` so the currency tiebreak can see it
- A container document (the FE Manual and its chapters) has no bytes of its own: its version is a **manifest** (`file_type="manifest"`) hashed over its children's hashes, so a new row appears only when a part actually changed, and diffing two manifests says which part moved. Manifests are bookkeeping, not readable text — keep them out of the search index
- New and migrated Chroma stores use separate circular/attachment and law collections
  with HNSW `ef_search=200`. Route reads and writes through `vector_store.py`, and use
  `pages` for combined inventory scans. Generic chat searches both corpora. Existing shared
  stores retain the `kind="law"` and `doc_type in (circular, attachment)` predicates until
  the offline `sbpeye split-vectors` migration. Never issue unfiltered vector queries
  against a shared collection. Keep ID scopes and current-edition checks on both layouts.
- Only the version **in force** is searchable; superseded versions stay in SQLite and on disk but are dropped from both indexes. Manifests are never indexed. `RegDocumentVersion.is_vectorized` is the ledger that keeps `laws sync` from re-embedding unchanged documents
- Deterministic circular ↔ regulation links live in `laws_links.py` (models + URL helpers only, so both scrapers can import it). Edges found by URL or by name are recorded as `link_type="references"` — asserting that a circular *amends* a regulation is a judgement about meaning, reserved for the AI pass. Name matching uses top-level documents only (a part's title is a subject line like "EXPORTS"); parts are reached via "Chapter 12 of the FE Manual" near a mention of the container
- Some listing rows *are* circulars SBPEye already holds. Those resolve via `find_circular_by_url()` (link_routing.py) to `RegDocument.circular_id` + a `RegDocumentLink`, and store **no content of their own** — never scrape a circular twice into two records that can drift apart. An unresolvable row stays a stub and retries every sync
- `SyncStatus` rows are shared by both scrapers and discriminated by `kind`; every circular-facing query must filter through `models.circular_sync_only()` so laws runs stay out of the circular sync banner
- `chroma_db/` and `sbpeye.db` are local data and must not be committed to git. The committed
  database is `tests/fixtures/sbpeye_sample.db`, a subset built by `scripts/make_sample_db.py`
  (`cp -n` it to `sbpeye.db` in a fresh clone). It has no vectors and no job history. Rebuild it
  when the schema changes. Pinned by `tests/test_sample_db.py`
- Frontend is a Vue 3 SPA with Vue Router, Pinia stores, and PrimeVue components
- The circular and law readers (`CircularDetailPane.vue`, `LawDetailPane.vue`) share
  `components/documentPane.css`, so change both or neither. A law opens as text when
  `lib/lawText.ts` can read it and as its PDF when it cannot. That parser may join lines and lift
  footnote numbers but must never change or drop a word of the law, so a doubtful section number
  makes the document `readable: false` instead of being guessed at
- Dark mode is implemented via PrimeVue's built-in dark mode class switching
- FastAPI serves the built SPA from `frontend/dist/` at the root route
- PDF links automatically get preview buttons injected by the SPA
- Navigational content from SBP pages is stripped via `clean_sbp_html()` helper in main.py
- AI config: Settings DB takes priority over env vars. Env vars: `AI_PROVIDER`, `AI_BASE_URL`, `AI_API_KEY`, `AI_MODEL`, `AI_CHAT_MODEL`, `AI_OCR_MODEL`, `AI_OCR_REASONING` (off/low/medium/high)
- Circular scraping runs from the CLI (`sbpeye circulars sync`), from the sidebar button, from
  Admin → Home, and **daily at 09:00 Pakistan time** from `_circular_schedule_loop` in the web
  process. All but the CLI go through `/api/circulars/sync` or `_launch_circular_sync`; a scheduled
  run is marked `"trigger": "schedule"` in its parameters. Admin → Settings → Schedule changes the
  time, turns it off, or adds AI analysis of the new circulars; that is stored in the app
  settings and re-read at each poll, so it needs no restart. `SBPEYE_CIRCULAR_SYNC_TIME`
  (`HH:MM` or `off`) applies only until something has been saved (`sync_schedule.py`).
  If another corpus job is running it retries every 10 minutes; a day missed while the server
  was down is not made up. Pinned by `tests/test_circular_schedule.py`
- Economic data has two sources. SBP's homepage gives today's headline rates and needs no account;
  EasyData gives the history of chosen series and needs a key that lasts 90 days. Both are
  refreshed by `_ecodata_refresh_loop` (`SBPEYE_ECODATA_REFRESH_SECONDS`), EasyData every 6 hours,
  and one failing does not stop the other. Where a rate is in both (`SAME_MEASURE`), the newer
  value is shown. EasyData's API refuses the default `python-requests` user agent
- **SBP records the policy rate only on the days it changes** (`HOLDS_UNTIL_CHANGED`), so a period can
  have no rows and still have a rate. Read it with `in_force`, never by filtering `history` by date:
  that once told a user there was "only one observation" for a period that began at 11.5% and ended at
  12%. It is known to the day it was last read, or only to its last change if the homepage already
  shows a different value. Charts draw it as steps. Pinned by `tests/test_economic_data.py`
- The EasyData login is saved in Admin → Settings → EasyData; the password and key are encrypted
  with `SBPEYE_SECRET_KEY`, so changing that key means saving them again. `easydata.py` signs in
  to the portal (Oracle APEX, pages 310 and 350) and presses "Generate API Key" only when the
  key has under 7 days left, was rejected, or the operator asks. A refused login is not tried
  again until it is saved again, so the account is not locked. A Cloudflare check is reported,
  never worked around: paste a key instead. Pinned by `tests/test_easydata.py`
- A row in the semantic index ledger is a claim, not proof: the database can be restored without
  its Chroma directory. `admin_maintenance.assess` compares the ledger's total with the store's
  and, when the store holds less, reads which sources are really there. Pinned by
  `tests/test_admin_console.py`
- Circular sync indexes extracted attachments by default alongside circular bodies. Already
  vectorized attachments are skipped; the full pipeline's explicit `--no-attachment-vectorize`
  opt-out is preserved.
- The per-circular refresh (`POST /api/circulars/{id}/refresh`) and the console's attachment
  repairs re-fetch the circular's page, retry failed annexures, and are the **only** paths that remove
  annexures the page no longer links (`_prune_unlinked_attachments`; the file stays on disk, and
  nothing is removed against a saved page). The refresh has no listing row, so the date comes
  from the page's own `.pdf-date` (`page_date`), then the stored date; the first date in the text is
  usually a cited circular's and is used only when there is no other
- AI batch operations run from the CLI or Admin → Home and Content ("Run AI analysis").
  A sync given `llm_features` generates only selected missing analyses for successfully fetched circulars, through
  `circular_ai.run_sync_generation` and durable generation jobs; none are selected by default.
  Relationships run before chain consolidation. Results and failures are stored in DB.
- `api/admin.py` **reports** and writes nothing. Reading corpus or index state must never mutate either — the audit route calls `reconcile(write=False)` for exactly that reason, and `tests/test_admin_status.py` asserts it. A new admin route that writes belongs behind a POST and an explicit operator action, not on a page that reloads; the job controls live in `main.py` and the console calls across to them, which is what keeps this module's guarantee literally true
- Workspaces belong to one user, as chats do. Load one by id only through `_owned_workspace`, which
  answers 404 for another user's. Everyone's Default is called `default` in the API and in chat
  session ids (`workspace:<user_id>:default`), whatever its row's id, so resolving an id proves
  nothing about who owns the conversation: check `_owned_chat_session` too. They were shared until
  2027-01; `claim_shared_workspaces` gives every user a copy of the shared ones at the first start
  after that. Pinned by `tests/test_workspace_ownership.py`
- A route handler that touches the database is a plain **`def`**, never `async def`. FastAPI runs `async def` *on the event loop* and `def` in a threadpool, and this application's ORM is synchronous — so `async def` around a query does not make it concurrent, it stops every other request in the process until the query returns. Measured through this app: five concurrent 300 ms requests took 1.50 s and served 1 other request as `async def`, against 0.30 s and 39 as `def`. `async def` is right only when the body genuinely `await`s (`/api/chat/stream`, anything reading `await request.json()`). This was the default for all 34 routes in the initial commit and took until P6 to undo; `tests/test_route_concurrency.py` now fails the build rather than letting it drift back. Middleware cannot drop its `async`, so blocking work there goes through `run_in_threadpool` — see `require_authentication`
- The databases run in **WAL** (`database.py`), so `sbpeye.db` alone is not the whole database — recent commits sit in `sbpeye.db-wal` until checkpointed. Anything that *copies* the corpus (the volume upload, `scripts/sync_volume.py`) must checkpoint first; `checkpoint_sqlite()` runs on clean shutdown, a killed process leaves the sidecar full

## Known issues on the SBP site

Quirks in what SBP publishes, not in our parse. Mirrored rather than corrected, so a citation
reads the same in SBPEye as on sbp.org.pk. Where one is genuinely unusable, normalize at the
point of display and leave the stored value alone.

1. **Duplicated year in a circular reference** — the listing serves
   `SH&SFD Circular No. 05 of 2026 of 2026`. 42 of 3,653 rows, and 17% of the most recent 90,
   so it keeps arriving. Display-only: identity and search both reparse the reference
   structurally, so the tail is ignored; it shows up only in the label. *Mirrored for now* —
   see `docs/ANSWER_QUALITY_DEFECTS.md` (D15).
2. **Titles in capitals** — 568 of 3,788 circular and law titles arrive shouting
   ("IMPLEMENTATION OF INTERNATIONAL FINANCIAL REPORTING STANDARD 9 (IFRS 9)"). *Normalized at
   display* (`docs/REDESIGN_PLAN.md` FN8): `frontend/src/lib/displayTitle.ts` title-cases a title
   only when under 15% of its letters are lowercase, keeping acronyms (vowel-less words plus a
   list), Roman numerals, dotted abbreviations and digit codes. The stored title is untouched,
   so search, identity and export see SBP's text. Every user-facing title goes through
   `displayTitle()`; the admin console shows the raw title, since operators reconcile against
   sbp.org.pk. A title SBP itself mis-cased in mixed case ("(Ifrs 9)") is left alone.
3. **Wrong-case addresses answer with the list of circulars** — slugs are case-sensitive, and an
   unknown one gets a 200 and the newest circulars. SBP's own list links
   `DFIs-and-ecid-circular-no-1-of-2011`, which exists only in lowercase. `fetch_page_cached`
   retries in lowercase and otherwise raises, and `extract_sbp_text` reads no text from the list
   (`is_circular_list`). Pinned by `tests/test_circular_list_page.py`.
4. **Annexure links that only work with JavaScript** — circular pages publish links such as
   `/assets/document/X.pdf`, which answer 200 with SBP's home page, and `circular-inner.js`
   rewrites them to `/assets/documents/circulars/X.pdf` in the reader's browser.
   `_attachment_candidates` (`scraper/circulars.py`) applies the same rules at download, then
   tries `archive.sbp.org.pk` for pre-redesign paths. `detect_attachments` still returns the link
   as published, because attachment ids are derived from it. Rows that failed are retried from
   Admin → Home (missing attachments).
