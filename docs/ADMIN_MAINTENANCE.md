# The admin console

`/admin` has four sections. Only one corpus job can run at a time, so the running one is shown
above all of them, with its progress and a Cancel button.

| Section | What it is for |
|---|---|
| Home | New circulars on SBP, what needs attention, the last few jobs |
| Content | Every circular and law, with what is wrong with each, and repairs for a selection |
| Activity | Every job that ran, its result, why items failed, and Retry |
| Settings | Schedule, AI provider, users, API tokens. Diagnostics are under Advanced |

## New circulars

**Check for new** reads SBP's newest page. **Download** fetches what is new, plus anything the
last full check found missing and anything that failed before. **Full check** compares SBP's
whole list with what is held; it downloads nothing. The count on Home joins the two sources by
identity, so a circular known to both is counted once.

The daily download is set in Settings → Schedule. A saved value replaces
`SBPEYE_CIRCULAR_SYNC_TIME`, and takes effect without a restart.

## Repairs

Home counts and Content filters use the same rule (`FILTERS` in `admin_console.py`), so a count
matches the list behind it. The two pages share a read-only snapshot for up to 30 seconds.
Changes to the corpus database or its WAL, the vector count or the embedding configuration
trigger a fresh assessment. A file changed outside SBPEye can take up to 30 seconds to show
up. Job selection and index audits always read live state.

- **No text**: fetches the circular's page again.
- **Missing attachments**: scans the page for links, fetches missing and failed files, and
  indexes them. An annexure the page no longer links is removed from the list; its file stays on
  disk. A circular that was scanned and has no attachments is complete; one never scanned is not.
- **Outdated search entries**: rebuilds entries from stored text. If the index was built with
  another embedding model, targeted repairs are refused and `sbpeye reindex` is needed.
- **Fix problems** (Content) runs whichever of these each selected circular needs.

Unsupported formats, and files with no readable text, are not offered as repairs: trying again
would not help. Neither can a repair recover a file SBP no longer publishes.

Whether search entries exist comes from the ledger: text hash, embedding fingerprint and chunker
version against the current ones, and the ledger's total against the store's. Settings →
Advanced → Search index compares every entry and changes nothing.

## Scanned pages

Some annexures and laws are pictures of paper, so there is no text in them to search. Home counts
the ones nobody has read, and **Read pages** sends those pages to a vision model as pictures. Choose
the model first in Settings → AI provider → Scanned pages; it uses the same provider and token, and
must accept images. The provider charges for every page, so this never runs by itself and "Fix
problems" does not include it. Circulars and laws are two separate jobs.

What comes back is saved page by page, added to the document's text and put in both search indexes.
Pages already read are never sent again, even if the file is downloaded again, unless SBP replaces
it. A page that fails is left for the next run; Activity says why. If the provider refuses outright
(bad key, no credit, a limit reached, a model that takes no images) the job stops there.

A model can misread a figure. The document's page, chat and MCP all say which pages were read this
way, regulatory values are not taken from them, and a scanned list of withdrawn circulars withdraws
nothing. To compare models, change the setting and run `sbpeye circulars ocr --url … --force`.

An analysis written before the pages were read does not include them; generate it again if it matters.

## AI analysis

Started from Home (newest 50, newest 500, or all that need it) or from a selection in Content.
Only missing or failed analyses are generated; existing results are kept, including results that
are empty but valid. Links between circulars run before merged requirements, which depend on them.
An analysis is not marked out of date when its circular's text changes.

## Jobs

`POST /api/circulars/maintenance/jobs` takes `ids`, or `newest` and lets the server choose. The
server rechecks what each circular needs, freezes the ids in `SyncStatus.selection`, and saves
each outcome in `progress`. A worker thread inside the web process does the work under the
corpus lock, so closing the browser stops nothing. Cancel finishes the current item, and the job
is recorded as cancelled rather than failed. Retry takes the unfinished and failed ids and
rechecks them. A restart marks running jobs as interrupted and keeps what they had finished.

Batch size, request spacing and stop-after-failures are still accepted by the API and have no
control on screen. The same is true of skipping a circular that can never be downloaded
(the `/api/circulars/mirror` routes).

## Old circular IDs

Some databases hold circulars saved under an older kind of ID, and no circular job can start
while they do. Home says so. Settings → Advanced → Old circular IDs backs them up and removes
them; a full check and a download then bring back fresh copies. The rest of SBPEye is paused
meanwhile, apart from the console's own pages and sign-in.
