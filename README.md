# SBPEye

SBPEye is an independent indexer and search engine for State Bank of Pakistan (SBP) circulars and economic data.
It scrapes SBP pages, stores circulars and economic datasets, and provides a modern web UI with hybrid search, AI-powered analysis, PDF preview, and chat.

## Key Features

- Scrapes SBP circulars and EcoData content
- Stores data in SQLite (with a persistent SQLite FTS5 keyword index) plus ChromaDB vector embeddings
- Hybrid search combining SQLite FTS5 keyword ranking with vector similarity
- AI-driven summary, tagging, compliance checklists, and relationship extraction
- Vue 3 + PrimeVue SPA front-end for fast interactive browsing and search
- Localizable AI backend supporting LM Studio, OpenAI, and Google Gemini
- CLI for batch sync, summarization, tagging, relationships, and status updates

## Tech Stack

- Python 3.12+
- FastAPI + Uvicorn
- Vue 3 + TypeScript + Vite + Vue Router + Pinia
- PrimeVue Aura (SBP green/gold accents, light/dark support)
- SQLite via SQLAlchemy
- ChromaDB for embeddings
- BeautifulSoup4, requests for scraping; PyMuPDF for PDFs
- Click for CLI

## Getting Started

### Requirements

- Python 3.12+
- `uv` for dependency management if using the supplied lockfile
- Node.js 18+ and npm (for frontend)

### Install

```bash
# Backend dependencies
uv sync

# Frontend dependencies
cd frontend && npm install
```

### Configure

The app will not start without `SBPEYE_SECRET_KEY`, which signs session cookies and encrypts stored API keys. Put it in `.env.local` at the project root (git-ignored). Generate one once, and keep it: changing it signs everyone out and makes saved API keys unreadable.

```bash
python3 -c 'import secrets; print("SBPEYE_SECRET_KEY=" + secrets.token_urlsafe(48))' >> .env.local
```

To sign in you also need a first admin. Add both of these to `.env.local`; the account is created at startup if no admin exists yet:

```
SBPEYE_ADMIN_EMAIL=you@example.com
SBPEYE_ADMIN_PASSWORD=
```

The password needs at least 8 characters.

### Sample data

The full corpus (`sbpeye.db`) is not in git. A fresh clone can start from a sample of about 300 circulars and 50 laws. `-n` leaves an existing database alone:

```bash
cp -n tests/fixtures/sbpeye_sample.db sbpeye.db
```

The sample has no vectors, so search is keyword-only until you run `uv run sbpeye reindex`. `scripts/make_sample_db.py` rebuilds it from a full corpus.

### Run the app (development)

```bash
# Terminal 1: Backend (FastAPI); add --dev to reload on source changes
uv run python run.py

# Terminal 2: Frontend dev server (Vite)
cd frontend && npm run dev
```

Then open `http://localhost:5173` (Vite dev server proxies API to FastAPI).

### Build frontend for production

```bash
cd frontend && npm run build
```

FastAPI serves the built SPA from `frontend/dist/` at `http://localhost:8000`.

The `chroma_db/` directory is generated locally and is not tracked in git. If it is missing in a fresh clone, the app will still start; run `uv run sbpeye reindex` after syncing circulars to rebuild the vector store.

### Split vector collections

New stores use separate `circulars` (including attachments) and `laws` collections in
`chroma_db/split-v1/`, both with HNSW `ef_search=200`. Generic chat searches both.
Existing shared indexes remain active until explicitly migrated. Running `reindex`
rebuilds the active layout.

To upgrade an existing shared index, stop the server and all corpus jobs. Use the same
`SBPEYE_DATA_DIR` and mounted volume as the application, with room for a second copy of
the vector store. Run these commands in the upgraded environment before restarting.

```bash
sbpeye inventory status
sbpeye split-vectors
sbpeye inventory status
```

Compare stored chunks, missing sources and orphan counts. The migration copies vectors,
IDs, metadata and text without calling an embedding provider. It checks for exclusive
access and verifies both persisted ID sets before activating the new directory by rename.
An interrupted copy leaves the shared collection active. An existing split directory
will never be overwritten. Restart with the upgraded code after verification.

The original collection stays at the root of `chroma_db/` as a point-in-time backup.
For immediate rollback before any further indexing, stop all processes and move
`split-v1/` outside `chroma_db/`, preserving it. Confirm the original
`chroma_db/chroma.sqlite3` exists first. If any writes have occurred since migration,
rebuild the restored shared index from the current corpus with `sbpeye reindex`
before serving traffic. Back up the whole directory for future restores.

## AI Configuration

AI settings can be provided through the app's settings page or environment variables.
Supported providers:

- LM Studio (local): `http://localhost:1234/v1`
- OpenAI
- Google Gemini (`generativelanguage.googleapis.com/v1beta/openai/`)

Environment variables:

- `AI_PROVIDER`
- `AI_BASE_URL`
- `AI_API_KEY`
- `EMBEDDING_PROVIDER` (`fastembed` by default, or `lmstudio`)
- `EMBEDDING_MODEL` (defaults to `BAAI/bge-base-en-v1.5`)
- `EMBEDDING_BASE_URL` (defaults to `http://localhost:1234/v1`)
- `EMBEDDING_API_KEY` (defaults to `lm-studio`)
- `AI_MODEL`
- `AI_CHAT_MODEL`

### LLM debug console

Every AI request is recorded in `sbpeye_debug.db` and shown at `/debug` (admins only). Admin →
Settings → AI request log sets how much:

- **Calls only** (the default): model, timing, tokens, tool names, retries and errors. No prompts
  or answers, though an error message can quote a few words of either.
- **Full prompts and answers**: everything sent and received, including other users' chats.
- **Off**: nothing. Traces already saved stay readable.

Known API keys are removed from everything recorded. Each trace also names the commit, process,
user and chat message it belongs to. A failed chat answer is written to the server log with its
trace ID, at every level.

`LLM_DEBUG_ALLOWED` is the operator's limit: `true` (the default) allows any level, `calls` never
records prompts or answers whatever Settings says, and `false` records nothing and hides the console.

Prompts and answers are removed after `LLM_DEBUG_PAYLOAD_DAYS` (14) and whole traces after
`LLM_DEBUG_TRACE_DAYS` (180); 0 keeps them for good. The server prunes once a day. Traces left
running by a process that has gone are marked failed when the server starts.

## CLI Usage

The package exposes a CLI entry point as `sbpeye`. Run it through `uv run` (for example `uv run sbpeye stats`), or activate `.venv` first and use the commands as written.

Example commands:

```bash
sbpeye circulars sync --dept bprd --year 2025 --limit 10 -v
sbpeye circulars summarize
sbpeye circulars tags
sbpeye circulars checklist
sbpeye circulars checklist --id ATTACHMENT_ID --verbose --delay 0
sbpeye circulars reextract --dept bprd --year 2025 --reindex
sbpeye circulars relationships
sbpeye circulars status
sbpeye circulars all --dept bprd --year 2025
sbpeye stats
sbpeye dry-run --dept bprd --year 2025
```

Common options:

- `--force` to reprocess existing items
- `--limit N` to restrict processing
- `--delay SECONDS` to throttle API calls
- `--verbose` / `-v`

## Project Layout

```
SBPEye/
├── run.py
├── pyproject.toml
├── uv.lock
├── sbpeye.db                        # Full corpus, not in git (see Sample data)
├── chroma_db/
├── frontend/                        # Vue 3 + PrimeVue SPA
│   ├── index.html
│   ├── vite.config.ts
│   ├── tsconfig.json
│   ├── package.json
│   ├── src/
│   │   ├── App.vue
│   │   ├── main.ts
│   │   ├── router/
│   │   ├── stores/
│   │   ├── lib/                     # API client, law grouping, chat rendering
│   │   ├── views/
│   │   ├── components/
│   │   └── assets/
│   └── public/
└── src/sbpeye/
    ├── __init__.py
    ├── main.py                      # App, middleware, router order, sync and uploads
    ├── api/                         # HTTP routes and serializers
    ├── models.py
    ├── database.py
    ├── search.py                    # Search orchestration and result assembly
    ├── retrieval/                   # Terms, lexical and vector retrieval, ranking, evidence
    ├── ai.py                        # Model calls, tool rounds and answer verification
    ├── intelligence/                # Providers, generation, prompts and input budgets
    ├── corpus/                      # Shared readers, regulatory values, files and ZIPs
    ├── corpus_tools.py              # MCP sessions, budgets and analysis tools
    ├── mcp_server.py
    ├── scraper/
    └── cli/                         # Command registration and command groups
```

## Code paths

- Register routers in `main.py`. Put literal paths before parameterized routes such as `/api/laws/{document_id}`. Use synchronous handlers for synchronous ORM work. The CLI and admin console can both initiate sync.
- Chat and MCP share `corpus/readers.py`. Keep provider configuration in `intelligence/providers.py`. Chat estimates the serialized request size at four characters per token, trims older exchanges and falls back to a tool-free answer when another round would overflow.
- The browser, chat and MCP share `corpus/values.py`. For current values, filter eligible editions first, rank within each metric and subject, then page the results.
- A sync batch publishes the combined keyword row after attachment processing. Standalone attachment changes also need to publish the parent row. Preserve the per-attachment vector updates.

## Batch downloads

The browser posts circular IDs to `/api/circulars/batch_download?background=true`, polls `/api/exports/{job_id}/status` and downloads the ZIP once from `/api/exports/{job_id}/download`. Omitting the query option returns the archive directly. Only the signed-in owner can check status or claim a download.

The server holds up to four jobs, including active downloads. Each archive allows up to 100 circulars, 1,000 source files and 256 MiB of source data, with a ten-minute build deadline. Partial archives include `missing-files.txt`. An export fails if no files are available.

Jobs live in one server process and use temporary files. An unclaimed archive expires ten minutes after completion. Restarting the process discards pending exports. A multi-worker deployment would need shared job storage or routing to the worker that owns each job.

## Development Commands

| Task | Command |
|------|---------|
| Backend server | `uv run python run.py` |
| Full backend suite | `uv run --locked pytest tests` |
| Frontend dev server | `cd frontend && npm run dev` |
| Frontend build | `cd frontend && npm run build` |
| Frontend typecheck | `cd frontend && npm run typecheck` |

## License

Add license details here if needed.
