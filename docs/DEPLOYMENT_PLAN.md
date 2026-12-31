# Multi-User Web Deployment

SBPEye runs as a shared, authenticated web application on a Contabo server managed by
Coolify. The build-out is done and the service is live; this document is now **what is left, and
how to operate what exists**.

Scope is still a **test deploy** — a small set of known testers, not a production service.
Decisions that would be wrong for production were taken anyway where they bought a materially
faster path to feedback; those that are still outstanding are in §1.3.

The implementation narrative for the sections that are complete — the database split, the data
root, the cache paths, ecodata scheduling, authentication, the container, and the file tree
consolidation — has been removed from this document. It is in git history, commits `f87a67a`
through `984893d`.

---

## 0. Where this stands

### 0.1 Live

| Piece | State |
|---|---|
| Service | Coolify pulls the GitHub repo on each push and builds the `Dockerfile` |
| Version | The admin console header shows the running commit, from the `SOURCE_COMMIT` Coolify sets |
| Image | 1.51 GB before PyMuPDF4LLM was added (about 120 MB more, §3.11) |
| Volume | Mounted at `/data`, `SBPEYE_DATA_DIR=/data` |
| Corpus | `sbpeye.db` 70 MB, `chroma_db/` 522 MB, `files/` 963 MB (local sizes, 2026-08-22) |
| Health check | `GET /healthz` — `corpus_db`, `app_db`, `vector_store` |

`chromadb.PersistentClient` is constructed at import (`database.py:88`), so the process has to
start after the store is in place. Started before it, search returns nothing against a full
store sitting on the volume.

### 0.2 Test baseline

Diff against the baseline on the machine you are actually running, measured by stashing the
change rather than taken from this document.

| Machine | Clean `main` |
|---|---|
| Linux | **1 failed / 575 passed** — `test_attachments::test_fetch_page_cached_uses_uuid_filename` |
| Windows (`.venv/Scripts/python.exe`) | **6 failed / 569 passed** — the above plus `test_llm_debug::test_only_gateway_calls_chat_completions_create` and four in `test_routes_smoke` around document redownload |

Last measured on the working tree: 1 failed / 582 passed, the baseline failure only.

---

## 1. Remaining work

### 1.1 Verification against the live deployment

Three items are outstanding, all of which need the running service.

1. **Cold start on the server.** `/healthz` green on all three checks, and a search returning
   correct results — the latter is the proof that the container's `chromadb>=1.5.9` opened a
   store built on the development machine. This passed locally against the same image
   (boot ~6 s, correct semantically relevant hits) but has not been confirmed on the
   server itself.

   Check PDFs from both halves separately: a law PDF, which must come from the volume, and a
   circular attachment, which falls back to a refetch from SBP when the file is not there
   (§2.3).

2. **Redeploy test.** Change a setting through the UI, redeploy the same image, confirm the
   setting survived and the uploaded corpus was untouched. This is what proves `DATA_ROOT`
   and the volume are doing their job.

3. **Git cleanliness.** After a full session of real use against the deployed instance,
   `git status` in a local checkout must show `sbpeye.db` unmodified. That was the original
   symptom the whole database split existed to fix, and it is the clearest single signal it
   worked. Note the file is legitimately dirty from local corpus work — the check is that a
   session spent *only* on the deployment leaves it clean.

Already verified and not repeated here: the test suite against baseline, the corpus/app
database boundary, the authentication boundary in a container, and the local cold start.

### 1.2 Open decision — `sync_status` / `ai_generation_jobs` placement

The only decision still open. Both tables are operational runtime state and would normally
live in `sbpeye_app.db`, but they are still on `Base` in the corpus.

They were left there because their writers — `circular_ai._run_generation_job`,
`laws_ai.run_law_generation_job`, `main._run_circular_sync` — interleave job-row commits with
corpus writes inside a single session. `update_progress` (`circular_ai.py:203`) commits the
job row and the circular together. Moving them is not a `Depends` change; it is a rework of
transaction boundaries in three of the most failure-sensitive functions in the codebase, with
no shared transaction available across two SQLite files.

The cost of leaving them is that job history from the build machine ships inside the uploaded
corpus. Low consequence; should not block anything.

### 1.3 Hardening carried forward

Each is a knowing trade for a test deploy, and each is wrong for production.

| Item | Detail |
|---|---|
| **Password floor is 8** | `auth.MIN_PASSWORD_LENGTH`, relaxed from 12 on request. Twelve is the better number; it belongs back there before this stops being a test, and it is one constant. It governs every account including the seeded admin, which is the right way round |
| **The container runs as root** | So files it creates on the volume are root-owned |
| **No backup of `sbpeye_app.db`** | It holds every user, their encrypted provider keys and all chat history, and nothing else has a copy. A dependency-override leak once had the test suite writing to the developer's real copy, and chat rows were lost with no way to establish when. Worth a scheduled copy off the volume |
| **`.env.local` is writable in production** | `MANAGED_ENV_FILE` is `DATA_ROOT / ".env.local"`, so the Settings UI persists across redeploys. The more correct answer is provider config from Coolify's environment variables only, with the secret-writing paths refusing. Those already win over file values either way |
| **`DATA_ROOT` is not self-creating** | Nothing creates the directory. A mounted volume always exists, so it only bites a run that points `SBPEYE_DATA_DIR` somewhere new, but making `env.py` create it is worth doing on its own merits |
| **Keys in the local `.env.local`** | Rotate them. Hygiene rather than a deployment prerequisite — since per-user keys (§3.5) the deployment does not need those values in its environment at all |

---

## 2. Operating the deployment

### 2.1 Reaching SBP from the deployment

**Resolved 2026-08-22. This section previously said SBP blocked the deployment's IP. That
was wrong**, and the mistake is worth keeping on the page because it cost months of manual
corpus syncing. The address was never the problem — `cloudscraper` was.

The symptom was real enough:

```
403 Client Error: Forbidden for url: https://www.sbp.org.pk/circulars/bprd-circular-letter-no-16-of-2026
```

and intermittent, which is what made "IP reputation" look like the answer. Measured from
the host in use at the time, 20 attempts per client against `/circulars/`:

| client | ok | median |
|---|---|---|
| `cloudscraper`, fresh per call | 9/20 | 54ms |
| `cloudscraper`, session reused | 0/20 | 7ms |
| `requests` | 20/20 | 2440ms |
| `curl_cffi` (chrome131) | 20/20 | 2381ms |

The latencies give it away. A success takes ~2400ms because Cloudflare has to fetch from
the origin in Karachi; the failures come back in 7-54ms, which is an edge WAF refusing at
the door with nothing reaching Pakistan at all. And plain `requests` — no challenge
solving, no impersonation — never once saw it.

The cause is that `cloudscraper` rolls a **random browser profile per
`create_scraper()` call** (six calls returned five different profiles, among them Firefox
52, Goanna 4.1 and an Android 3.1 tablet) and emits Chrome's cipher list over HTTP/1.1:

| client | JA4 | ALPN |
|---|---|---|
| `requests` | `t13d1712h1_ab0a1bf427ad_882d495ac381` | HTTP/1.1 |
| `cloudscraper` | `t13d1513h1_`**`8daaf6152771`**`_8e6e362c5eac` | HTTP/1.1 |
| real Chrome / `curl_cffi` | `t13d1516h2_`**`8daaf6152771`**`_02713d6af862` | HTTP/2 |

Note the shared middle field: `cloudscraper` copies Chrome's ciphers but delivers them
with non-Chrome extensions and no HTTP/2, so it reads as *something imitating Chrome and
failing*. Cloudflare flags the imitation. Generic Python it lets through. Every call site
also passed its own `HEADERS`, overriding whatever User-Agent the rolled profile wanted —
so the profile varied per request and so did the verdict. That is the whole of the
"sometimes it works".

`cloudscraper` was built for the 2016-era JavaScript challenge. It does not address
fingerprinting, and here it was not failing to help — it was the thing being blocked.

**Every SBP call site now uses plain `requests`** (`_get_sbp` and `fetch_page` in
`scraper/circulars.py`, `scrape_sbp_news`, `scrape_ecodata_index`, `_download_pdf`, and
three in `main.py`), and the dependency is gone. Two things to keep in mind:

* **Send `HEADERS`.** Without them `requests` announces itself as `python-requests/2.x`,
  which is a louder signal than the one that was getting refused. `scraper/ecodata.py` was
  the one call site passing none, because `cloudscraper` had been supplying a User-Agent
  of its own; it passes `HEADERS` now.
* **`_get_sbp` validates redirects again.** It passes `allow_redirects=False` and walks
  each hop through `normalize_sbp_url`. Under `cloudscraper`, which follows redirects
  itself, the loop never saw a 3xx and every hop was taken unchecked — the docstring
  promised validation that was not happening.

#### Confirming it, here or anywhere else

`sbp_reachability` is what produced the table above and is the tool to re-run if this ever
regresses. It measures a *rate*: N attempts, a control host so "no outbound HTTP at all"
is not mistaken for a block, body checks so a Cloudflare interstitial served as `200` is
not scored as success, and two arms — `requests` (what the scrapers use) and `curl_cffi`
(Chrome's real fingerprint). If they ever diverge, the fix is a client change and
`curl_cffi` is where to go; if they fail alike, it is the address.

`curl_cffi` is **not** a dependency — 38 MB of libcurl-impersonate for a diagnostic arm,
against a Dockerfile that already turns down weight it does not need (§9.1.3). Its arm
skips itself when absent, so run `uv add curl-cffi` and redeploy if an investigation wants
the comparison back.

It has to run from the address SBP sees, so inside the container rather than on a
maintainer's machine: from the application's Terminal in Coolify, or on the server:

```bash
docker exec <container> python -m sbpeye.sbp_reachability --attempts 20
```

or, without a shell, `GET /api/admin/sbp-reachability?attempts=5` (admin-only, serialized,
capped at 20 attempts per cell). Same code behind both. It reports the Cloudflare ray IDs,
which are what SBP's side needs to look up a specific refusal.

It probes `/circulars/` only unless given `-t`, and it is serial, so budget roughly three
seconds per request: the default run is 6 requests. Progress goes to stderr as each one
lands — a silent run of this is a bug, not patience, because "hung" and "the network is
being blocked" are precisely the two things it has to tell apart.

#### What this unblocks

The rest of this section described an operating model built on the block: corpus updates
performed on a maintainer's machine and re-uploaded, `SBPEYE_ECODATA_REFRESH_SECONDS=0` to
stop the scheduler throwing hourly, and on-demand fetches failing for users. **None of
that is forced any more.** Before lifting any of it, re-run the probe from the deployment
and confirm `requests` still scores 20/20 — the measurement is cheap and the failure mode
is silent. The paths that were affected:

| Path | Who reaches it |
|---|---|
| `GET /api/circulars/{id}/source` on a cache miss | Any user — the visible failure |
| Attachment download-on-miss | Any user opening a PDF not already on the volume |
| Law archive refetch | Any user opening a law document |
| Circular sync, refresh, open-by-link | Admin only |
| The scheduled EcoData refresh | Nobody — it fails on a timer and logs |

**The mitigation is a volume that already holds everything fetchable.** `cache/html` alone covers 3649 of 3653 circulars (99%),
because `fetch_page_cached` consults the cache before the network and the key is
`uuid5(NAMESPACE_URL, url)`, stable across machines.

**Set `SBPEYE_ECODATA_REFRESH_SECONDS=0`** unless the block is lifted, or the scheduler throws
hourly into the logs for a scrape that cannot succeed.

#### The operating model this replaces

The block forced corpus updates onto a machine whose IP was not blocked: sync locally, then
re-upload `sbpeye.db`, `chroma_db/` (§2.4) and whatever new cache and attachment files the sync
produced (§2.5). Re-upload was a routine operation, and the admin console could report but
never write.

**Sync now runs on the deployment**, from the admin console's Home page (§2.8). Uploading is the
fallback, not the path. The one tree that keeps the old model is `files/laws`: it is an archive
nothing may re-fetch (invariant 3.7), so it is copied to the server by hand
(§2.5) and only ever that way.

### 2.2 Environment

| Variable | Purpose |
|---|---|
| `SBPEYE_DATA_DIR` | `/data`, which is also the image's default |
| `SBPEYE_SECRET_KEY` | Cookie signing and key encryption. The container refuses to start without it; 32 characters minimum |
| `SBPEYE_ADMIN_EMAIL` / `SBPEYE_ADMIN_PASSWORD` | First-admin seeding. Only consulted when no admin exists, so leaving them set does not resurrect a deleted account |
| `SBPEYE_ECODATA_REFRESH_SECONDS` | Default 3600. **Currently unset in production**, so the scheduler runs hourly — see §2.8 for what that writes |
| `SBPEYE_CIRCULAR_SYNC_TIME` | Daily circular sync, `HH:MM` **Pakistan time** whatever the container's clock says. Default `09:00`; `off` disables it (§2.8) |
| `AI_PROVIDER`, `AI_BASE_URL`, `AI_MODEL`, `AI_CHAT_MODEL` | Deployment-level config for admin corpus generation. Defaults to `mistral`, so a missing value is a provider error rather than a localhost connection error. Testers' chat uses their own keys (§3.5) |
| Provider key (`OPENAI_API_KEY`, `GROQ_API_KEY`, …) | Per chosen provider |
| `EMBEDDING_PROVIDER` | Leave at `fastembed`. It must match the model the uploaded Chroma index was built with (`BAAI/bge-base-en-v1.5`) or search returns nonsense rather than an error |
| `FASTEMBED_CACHE_PATH` | `/opt/models` — the weights baked into the image. Set in the `Dockerfile`; must stay in step with `EMBEDDING_MODEL` |
| `SOURCE_COMMIT` | Set by Coolify, not by hand. The commit shown in the admin console header |
| `LLM_DEBUG_ALLOWED` | `false` unless actively debugging — traces store full prompts, including other users' chat turns |

**Only the first three rows are required.** Since per-user provider keys, the AI variables are
optional: the admin signs in, sets their own provider under Settings, and presses **Use my
provider** in the admin console to copy it into the deployment configuration.

### 2.3 What lives where

| On the volume | In the image | Nowhere — created on demand |
|---|---|---|
| `sbpeye.db` (70 MB) | The SPA bundle, `src/` | `sbpeye_app.db` — first boot |
| `chroma_db/` (522 MB) | `models/` → `/opt/models` (209 MB) | `sbpeye_debug.db` |
| `files/` (963 MB) | | `.env.local` — written by the Settings UI |

`files/` splits by how much it costs to lose, and that split is load-bearing:

```
files/
├── laws/       76 MB   archive — irreplaceable, nothing may delete from here
├── circulars/ 570 MB   re-fetchable
└── cache/     318 MB   disposable — `rm -rf files/cache` is ALWAYS safe
    ├── html/
    └── parses/
```

**`files/circulars` may be missing from a volume without anything looking broken.** The ledger in
`sbpeye.db` says those attachments exist whether or not the disk agrees, and every open quietly
becomes a download from SBP. Check what is there with `du -sh /data/files/*` in the container.
A **Re-download** sync from the console (§2.8) fills the gap without an upload.

No data ships in the image: `sbpeye.db`, `chroma_db/` and `files/` are all excluded by
`.dockerignore`, which takes the build context from 7.5 GB to 17.9 MB.

### 2.4 Re-uploading the corpus

**Checkpoint first.** The databases run in WAL mode (invariant 3.14), which means recent commits
sit in `sbpeye.db-wal` until something folds them back into `sbpeye.db`. Uploading is a file
copy, so a `.db` taken from a running or killed app ships without them. This is not theoretical
and not subtle in size: an interrupted sync left `sbpeye.db` at 4 KB with 869 KB stranded in the
sidecar — a file that reads correctly through SQLite locally and arrives on the volume empty.

Stopping the app cleanly is enough; `checkpoint_sqlite()` runs on lifespan shutdown and leaves a
zero-length `-wal`. If the process was killed, reopen the database once and close it, or run:

```bash
sqlite3 sbpeye.db 'PRAGMA wal_checkpoint(TRUNCATE);'
```

Then check `ls -l sbpeye.db-wal` reads 0 before uploading anything.

**Pull first.** The server's `sbpeye.db` may hold admin uploads that exist nowhere else, and this
procedure replaces it whole. See §2.5.

The volume is a directory on the server, `<data>` below; [VOLUME_SYNC.md](VOLUME_SYNC.md) says
how to find it. Copy next to the live files while the app runs, then swap with it stopped.

```bash
rsync -tv --partial sbpeye.db root@<server>:<data>/_staging/
```

```bash
rsync -rtv --partial --delete chroma_db/ root@<server>:<data>/_staging/chroma_db/
```

Then **stop the application in Coolify**, and on the server, in `<data>`:

```bash
mkdir -p _previous && mv sbpeye.db chroma_db _previous/ && rm -f sbpeye.db-wal sbpeye.db-shm && mv _staging/sbpeye.db _staging/chroma_db .
```

Start it again, confirm `/healthz` and a search, then delete `_previous`.

- **Chroma must never be written under a live process.** `PersistentClient` is single-process
  and `/healthz` calls `collection.count()`, so the store is open from the moment the container
  is ready. Copying into it while the app runs is the one way to corrupt it on this route.
- **The old `-wal` must not outlive the old database.** It belongs to the file being replaced,
  so it goes at the same moment.

### 2.5 Pushing the file trees

**This is the fallback path, with one exception.** With SBP reachable, `circulars` and `cache`
are cheaper for the deployment to fetch than for a maintainer to upload, so they come from a
console sync (§2.8). `files/laws` is the exception and stays upload-only: SBP replaces law PDFs
in place and keeps no history, two superseded editions already exist nowhere else, and a
re-fetch cannot reproduce them (invariant 3.7).

It is `rsync` over SSH. **Commands: [VOLUME_SYNC.md](VOLUME_SYNC.md).**

#### Pulling before a database push

Admin-uploaded law documents (`docs/LAWS_UPLOADS_PLAN.md`) make the volume a writer of
`files/laws`, not only a reader of it. That inverts the direction for one case: pull `files/laws` before replacing `sbpeye.db`
([VOLUME_SYNC.md](VOLUME_SYNC.md) §"Pulling").

| Risk | Detail |
|---|---|
| **Uploaded law files and rows exist only on the volume until pulled** | An upload made through the console lands on the volume and in the volume's `sbpeye.db`. This runbook re-uploads `sbpeye.db` wholesale — doing that without pulling first orphans the files and loses the documents. Pulling recovers the bytes; nothing recovers the rows. Invariants 3.7a and 3.7b. |

The operating rule, in full, is in [VOLUME_SYNC.md](VOLUME_SYNC.md) §"Two writers, one
archive": **production is the writer, local is for seeding before a push.** The pull
command never deletes and never overwrites, so running it when in doubt costs nothing.

### 2.6 Rebuilding the vector store

If the uploaded store is ever lost or unopenable, it rebuilds from `sbpeye.db` alone — no file
trees needed.

```bash
sbpeye reindex
```

44,106 chunks (27,740 attachment, 8,486 circular, 8,169 law). `attachment_document()`
(`scraper/circulars.py:925`) feeds the chunker `attachment.content_text` and nothing else — no
`local_path`, no file read — and indexing routes to `prepare_reference_chunks`, which chunks
without invoking the PDF pipeline. So the input is 16 MB of `content_text` already inside the
corpus; the 570 MB of circular PDFs is irrelevant to a rebuild.

Cost is time: roughly 18 chunks/s once warm on a desktop CPU puts it near 40 minutes, and a
container will be slower. One rough measurement, not a benchmark.

If this is ever wired in as automatic recovery rather than run by hand, note the hazard:
`reset_collection()` (`database.py:100`) drops the collection and rebinds the module-level
handle that `search`, `chat_retrieval` and `scraper.circulars` bound at import. The CLI can
assume it is alone; a rebuild inside the serving process has readers arriving mid-swap.

### 2.7 Standing the service up from scratch

Kept because it is the recovery procedure, not because anything here is pending.

1. **Create the application** in Coolify from the GitHub repo, with the Dockerfile build pack and
   port 8000, and leave automatic deployment on.
2. **Add persistent storage, mount path `/data`.**
3. **Turn on Consistent container names**, so a deploy stops the old container before starting the
   new one (invariant 3.10).
4. **Set the required variables** (§2.2). Generate the secret with
   `python -c "import secrets; print(secrets.token_urlsafe(48))"`.
5. **Health check.** Coolify runs it inside the container with `curl` or `wget`, and the
   `Dockerfile` installs neither, so leave it off or add `curl` to the image before pointing it
   at `/healthz`.
6. **Deploy and let the first boot finish.** It comes up with an empty corpus and reports
   `vector_store: "ok (empty)"` — the un-uploaded state, not a fault.
7. **Upload the corpus** (§2.4), then **push `files/`** (§2.5).
8. **Start it again**, and confirm `/healthz` reports `vector_store: "ok"` rather than `"ok (empty)"`.
   A search returning results is the proof the container opened a store built elsewhere.
9. **Sign in as the admin**, set your own provider key under Settings, then press **Use my
   provider** in the admin console so corpus generation has credentials too.
10. **Add testers** from the admin console. Each sets their own provider key on first sign-in;
    chat does not work for them until they do, by design (§3.5).

### 2.8 Syncing from the admin console

**Admin → Sync.** Three controls, in the order the tab presents them, because that is the order
the questions arrive in.

**Can this server reach SBP?** runs `sbp_reachability` from the container and reports a verdict,
the egress IP and the per-arm success rate. It is a button rather than a page load because it
costs ~2.5 s per attempt and talks to SBP; it writes nothing. Run it before a large sync — the
block was silent once and would be again.

**Circular sync** posts to `POST /api/circulars/sync`, which is where it always lived. Pressed
with defaults it is the same incremental run as the sidebar button: newest first, stopping at
the latest date the corpus already holds, one worker. The options that matter:

| Option | What it is for |
|---|---|
| **Workers** | Concurrent writers against the database this deployment serves from. 2–3 shortens a backfill; 8 is for a machine with no users on it |
| **Walk the full listing** | Ignores the stop-at-date, reads every listing page. Needed to backfill older years |
| **Re-download files already held** | Refetches attachments the ledger claims exist. **This is how to close the `files/circulars` gap in §2.3** |

There is no progress on the wire — `SyncStatus` gets its counts written once, at the end — so
the tab shows a state, not a bar. A run killed by a redeploy is released as `failed` on the next
boot by `fail_interrupted_sync_jobs`, so nothing stays "running" for ever.

**EcoData index** re-scrapes the economic-data index: entry rows only, no files and no vectors.
It is a `DELETE` of `ecodata_entries` followed by a re-insert of whatever parsed, so a refresh
against a partial page leaves a partial index until the next good one. The scheduler runs this
too, hourly, and `SBPEYE_ECODATA_REFRESH_SECONDS` is unset in production (§2.2) — meaning the
deployment already rewrites that table on its own, unattended. Set the variable to `0` if that
is not wanted.

**The daily circular sync** is the other unattended corpus writer. At 09:00 Pakistan time the web
process starts the same run as the sidebar button: new circulars, their attachments and the
indexes, no LLM analysis. It shows in the job history as `Trigger: schedule`. If another corpus
job is running it retries every 10 minutes until it can start. A day missed because the server was
down at 09:00 is not made up; the next run is incremental and covers it. Every running instance
does this, a local checkout included, so set `SBPEYE_CIRCULAR_SYNC_TIME=off` where that is not
wanted.

**What did not move.** `api/admin.py` is still read-only, all of it. The writes stayed on
`/circulars/sync` and `/ecodata/refresh` in `main.py`, where they already held the process-wide
lock and already wrote the `SyncStatus` rows the Runs tab reads; the console calls across.
Re-indexing, laws sync and corpus-wide AI generation are still CLI commands.

---

## 3. Invariants

Things that must stay true. Each was learned the expensive way, and each is a latent bug on the
next edit that forgets it.

**3.1 `db` is the corpus session, `app_db` is runtime state.** A helper that takes `db` and
receives an app session is a silent 500 — `/api/debug/status` logged `no such table: settings`
and reported tracing as disabled for exactly this reason. Grepping for `db.query(...)` against
the five app models finds violations; hits inside helpers whose session is a parameter are
fine, so check their callers instead.

**3.2 A corpus session must raise on app tables.** Asserted by
`test_corpus_session_cannot_see_runtime_tables`. If it ever succeeds, the relocation has not
run against that file and the two databases are out of sync.

**3.3 Every mutable path derives from `DATA_ROOT`.** This grep must return exactly one hit, the
`CODE_ROOT` definition in `env.py` — four modules once re-derived the root inline, which would
have left them writing to the ephemeral image layer, invisible until a redeploy ate the data:

```bash
grep -rn "parents\[2\]" src/
```

`SBPEYE_DATA_DIR` must be a **real process environment variable**. It is read before any env
file loads, because it is what says where those files are; setting it in `.env.local` cannot
work.

**3.4 Authentication is middleware with an allowlist, not a `Depends` per route.** A new route
is therefore private by default, and the cost of getting it wrong is a login prompt rather than
a public endpoint. The allowlist is `/healthz`, `/login`, the login/logout APIs and static
assets. The **admin** gate stays per-route, because it genuinely varies.

**3.5 Every user pays for their own chat.** `get_ai_client_for_user` **refuses to fall back**
to the deployment key — a tester without their own gets "add your API key in Settings", not
somebody else's bill. The deployment-level config drives admin-triggered corpus generation
only. Keys are Fernet-encrypted at rest and write-only through the API.

**3.6 Rotating `SBPEYE_SECRET_KEY` makes every stored user key unreadable.** Encryption is
keyed off a SHA-256 of it, so each user re-enters theirs. Rotation already logs everyone out,
so it is the same event.

**3.7 Exactly one path under `files/` may be deleted by anything: `files/cache/`.** The laws
archive is the least reproducible data in the system — SBP replaces law PDFs in place and keeps
no history, and **2 superseded editions already exist nowhere else**. `cache check-stale` walks
`CIRCULAR_FILES_DIR` and `HTML_CACHE_DIR` into a prunable list and `LAWS_ARCHIVE_DIR` into a
separate report-only list that `--prune` does not iterate. It nearly deleted the archive once,
back when that safety was a matter of every version happening to be present.

**3.7a The archive now holds bytes with no origin URL at all.** Admin-uploaded law
documents (`docs/LAWS_UPLOADS_PLAN.md`) carry `file_url = NULL` on purpose, which is what
tells `_ensure_law_version_cached` there is nothing to re-fetch. Everything 3.7 says about
the archive applies to them more strongly: a superseded SBP edition at least once had a URL,
while an uploaded consolidated text never did. They are the least reproducible bytes in the
system.

**3.7b An upload made on the deployment exists on the volume and nowhere else** — both its
bytes and its database row. Pulling `files/laws` recovers the bytes; no
tool recovers the row, so §2.5's runbook rule is the protection. Re-uploading `sbpeye.db`
without pulling first orphans the files and loses the documents.

**3.8 A law version is served only if the bytes hash to that version's own hash.** `file_url`
always serves whichever edition is current, so for a superseded version those are different
bytes by definition. On a mismatch nothing is re-pointed; the bytes land in the archive under
`_archive_name(content_hash, url)`, so a replaced edition physically cannot overwrite the
historical record.

**3.9 A plain cache miss writes `local_path` and nothing else.** It must never call
`process_attachment`, which commits seven columns including `is_vectorized = 0` — a ledger with
four consumers, one of which tells the chat model a retrievable source is unindexed. Only
`refresh=True` re-ingests. `tests/test_routes_smoke.py` carries a shared `_unexpected_reingest`
guard that fails any test in which a plain miss reaches the re-ingest path.

**3.10 One replica, always.** `chromadb.PersistentClient` is single-process by design and the
sync and remote-check guards in `main.py` are module-level `threading.Lock`s. Nothing on
the host enforces this. Coolify's default is a rolling update, which starts the new container
before stopping the old one, so for a moment two processes hold the same store. Turning on
**Consistent container names** makes it stop the old one first, at the cost of a short outage
per deploy.

**3.11 Checklists use PyMuPDF4LLM, not `docling`.** Docling was the sole path to torch, CUDA,
triton, transformers and opencv — 19.3 GB of image — so the image was built without it and could
not generate checklists or extract regulatory values. PyMuPDF4LLM is an ordinary dependency of
about 120 MB, so the image now does both. PyMuPDF has since replaced `pdfplumber` for search text,
economic data tables and previews too, so nothing reads PDFs without it. Two consequences:

- **Licence.** PyMuPDF is AGPL-3.0 or commercial. This repository is public but carries no
  licence of its own; settle that before relying on the AGPL option for a hosted service.
- **Scanned pages** are read by a vision model, on request (`docs/ADMIN_MAINTENANCE.md`). Until
  then a checklist names them in its coverage gaps (`scanned_pages`) instead of passing over them.

**3.12 An unmigrated checkout needs `cache migrate-layout`, which no longer exists.** The
command was removed after the local corpus was migrated. A checkout that pulls the migrated
`sbpeye.db` while holding an old `attachments/`+`cache/` tree would resolve every path to
nothing and silently re-download ~645 MB. Recover the command from git history if one turns up;
it is idempotent and safe to re-run.

**3.13 The uploaded corpus must carry populated FTS tables.** `_warm_up_search_index` runs
`backfill_fts` in a background thread on every boot and writes to the corpus if they are empty,
which would be a large corpus write on first boot with no admin involved. The current
`sbpeye.db` has them.

**3.14 The databases are WAL, so a `.db` file alone is not the database.** `database.py` sets
`journal_mode=WAL` on all three engines, because sync now runs inside the web process — up to
eight worker sessions writing while users read — and under the default rollback journal that is
`database is locked` on ordinary page loads, not a slow sync. The cost is that recent commits
live in `sbpeye.db-wal` until checkpointed, and **every path that moves this corpus between
machines is a file copy**: §2.4's upload and `git add sbpeye.db`,
which is tracked. `checkpoint_sqlite()` runs on lifespan shutdown so a clean stop leaves a
zero-length `-wal`; a killed process does not. Check `ls -l sbpeye.db-wal` before copying, and
never copy one out from under a running app. The sidecars are gitignored so they cannot be
committed alongside a stale `.db`.

---

## 4. Decisions taken

Recorded so they are not silently re-litigated.

**4.1 A hosted service, not desktop packaging.** Rejected **for now**, not on technical grounds — a
desktop build dissolves the auth requirement, the single-writer constraints and the secrets
problem entirely — but on iteration speed. A fix reaches every tester on the next
deploy and requires re-downloading a ~700 MB bundle on desktop. Desktop remains viable later,
and the data-root work is a prerequisite for it too, so that part is already paid.

**4.2 Two databases, both SQLite.** `sbpeye.db` (corpus, tracked in git) and `sbpeye_app.db`
(users, chat, workspaces, settings — never shipped). Traces have a third, `sbpeye_debug.db`.
`settings` lives with runtime state despite being operator configuration, because the Settings
UI writes it: shipped with the corpus, every saved provider change would be reverted the next
time that file was replaced.

Postgres is not needed. Corpus writes are admin-only, so the corpus has a single writer, and
the app database's write volume is a handful of testers' chat messages.

**4.3 Corpus writes are admin-only.** Sync, AI generation, refresh and link discovery are
admin-gated, which makes the corpus **single-writer by policy** and caps LLM spend from the
corpus side. `POST /api/circulars/open` being admin-only means a tester pasting an unknown SBP
link gets a refusal rather than an indexed circular — accepted deliberately, and the endpoint
says so rather than returning a bare 403.

Two writers do not fit the rule and are handled individually: a plain document cache miss
(§3.9), and the scheduled EcoData refresh, which is the application refreshing its own scraped
index on a timer rather than anyone acting.

**4.4 Workspaces are shared, chat is per-user.** Chat is where the privacy expectation actually
sits, and sharing workspaces avoids the `DEFAULT_WORKSPACE_ID` rework until it buys something.
Because of the combination, the workspace chat session id carries the owner
(`workspace:<user_id>:<workspace_id>`) — derived from the workspace alone, every tester in the
default workspace would have landed in one another's conversation. Revisit before any wider
release.

**4.5 The corpus is uploaded, not shipped.** No seeding code, no `.corpus-seed` marker, no
`SBPEYE_RESEED` opt-in. `chroma_db/` is gitignored and cannot be tracked anyway — `chroma.sqlite3`
is 311 MB and `data_level0.bin` 152 MB, both over GitHub's 100 MB hard limit, and Git LFS was
rejected at 486 MB per corpus version against a 1 GB free quota. Updating the corpus later is
§2.4, run deliberately. The protection against overwriting admin work is that it is manual,
which is stronger than a marker file and is zero code.
