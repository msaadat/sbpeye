<script setup lang="ts">
/** Laws and regulations: the library on the left, and the open document or the overview. */
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import Select from 'primevue/select'
import LawDetailPane from '@/components/LawDetailPane.vue'
import { displayTitle } from '@/lib/displayTitle'
import { formatMonth } from '@/lib/formatDate'
import { capitalize, editionLabel } from '@/lib/lawEdition'
import { lawPartLabel as partLabelOf, lawTypeLabel as typeLabel } from '@/lib/lawName'
import { buildLawTree, byAuthority, SERIES_BY_TITLE, seriesKey } from '@/lib/lawSeries'
import { useKeepScroll } from '@/lib/useKeepScroll'
import { useResizablePane } from '@/lib/useResizablePane'
import {
  getLaws,
  getMostCitedLaws,
  prefetchLaw,
  type LawDetail,
  type LawSummary,
  type MostCitedLaw,
} from '@/lib/api'

const route = useRoute()
const router = useRouter()

/** Same drag-to-resize rail as the Circulars results pane. */
const libraryPane = useResizablePane('sbp:lawsRailWidth', 300, 220, 560)

/** The API's per-page ceiling. Asking for more is silently clamped server-side. */
const PAGE_SIZE = 100
/** A ceiling on `loadCorpus`, so a corpus that grows unexpectedly cannot fan out without bound. */
const MAX_CORPUS_PAGES = 5

/** The whole corpus, held client-side: 133 documents is small enough to browse, not search. */
const documents = ref<LawSummary[]>([])
const listLoading = ref(false)
const listError = ref('')

const query = ref('')
const matches = ref<LawSummary[] | null>(null)
const matchTotal = ref(0)
const searching = ref(false)
const typeFilter = ref('')
const expanded = ref<Set<string>>(new Set())
const expandedMatches = ref<Set<string>>(new Set())
/** Hits shown per container before the group folds; enough to judge, short enough to scan. */
const MATCH_PREVIEW = 4

/** The overview's list; null until asked for, [] when there are none. */
const mostCited = ref<MostCitedLaw[] | null>(null)

let searchTimer: ReturnType<typeof setTimeout> | null = null
let searchController: AbortController | null = null
let prefetchTimer: ReturnType<typeof setTimeout> | null = null

const selectedId = computed(() => (route.path.startsWith('/laws') ? ((route.params.id as string) || '') : ''))

const childrenByParent = computed(() => {
  const map = new Map<string, LawSummary[]>()
  for (const doc of documents.value) {
    if (!doc.parent_id) continue
    const bucket = map.get(doc.parent_id) || []
    bucket.push(doc)
    map.set(doc.parent_id, bucket)
  }
  // Chapter order, not alphabetical: a manual read A–Z is not a manual.
  for (const bucket of map.values()) {
    bucket.sort((a, b) => (a.part_order ?? Number.MAX_SAFE_INTEGER) - (b.part_order ?? Number.MAX_SAFE_INTEGER))
  }
  return map
})

const topLevel = computed(() => documents.value.filter((doc) => !doc.parent_id))

/** Each type with the number of documents the library lists, which leaves out their parts. */
const typeOptions = computed(() => {
  const counts = new Map<string, number>()
  for (const doc of topLevel.value) {
    const type = doc.doc_type || 'other'
    counts.set(type, (counts.get(type) ?? 0) + 1)
  }
  return [
    { label: 'All types', value: '' },
    ...[...counts].sort(([a], [b]) => byAuthority(a, b))
      .map(([type, count]) => ({ label: `${typeLabel(type)}${count === 1 ? '' : 's'} (${count})`, value: type })),
  ]
})

const searchLabel = computed(() => (topLevel.value.length ? `Search ${topLevel.value.length} documents` : 'Search the documents'))

/**
 * How much of each collection we actually hold. "26 parts" is SBP's claim; `held` is
 * ours, and the two differ — the Reporting Guidelines list 9 parts and every one of
 * them is a dead link, which a bare part count would hide.
 */
const holdingsById = computed(() => {
  const map = new Map<string, { parts: number; held: number }>()
  for (const [parentId, children] of childrenByParent.value) {
    map.set(parentId, {
      parts: children.length,
      held: children.filter((child) => child.current_version?.has_file).length,
    })
  }
  return map
})

/** The second line of a cited document: its edition, its size, and how lately it was cited. */
function citedMeta(item: MostCitedLaw): string {
  const doc = item.document
  const edition = editionLabel(doc, doc.current_version)
  return [
    typeLabel(doc.doc_type),
    edition ? edition.charAt(0).toLowerCase() + edition.slice(1) : '',
    item.part_count ? `${item.part_count} parts`
      : doc.circular_id ? 'is a circular'
        : doc.current_version ? '' : doc.is_external ? 'hosted externally' : 'no file held',
    item.latest_cited_at ? `last cited ${formatMonth(item.latest_cited_at)}` : '',
  ].filter(Boolean).join(' · ')
}

const mostCitations = computed(() => Math.max(1, ...(mostCited.value ?? []).map((item) => item.circular_count)))

function loadMostCited() {
  if (mostCited.value) return
  // The landing page reads fine without the cards; failing to load them costs only them.
  getMostCitedLaws()
    .then((items) => {
      mostCited.value = items
    })
    .catch(() => {
      mostCited.value = []
    })
}

interface MatchGroup {
  key: string
  /** The container's own hit, when the container itself matched. */
  self: LawSummary | null
  containerId: string
  containerTitle: string
  /** Matching parts, in relevance order. */
  hits: LawSummary[]
}

/**
 * Search hits, folded back into the hierarchy (plan §1.2).
 *
 * Flat, a search for "export proceeds" is 49 rows of which 20-odd are Foreign Exchange
 * Manual chapters sitting as siblings of unrelated documents — the container is the
 * document, so its chapters belong under it. Groups keep the server's relevance order:
 * a group takes the position of its best-ranked hit, so the most relevant thing is still
 * at the top whether it is a whole document or one chapter of one.
 */
const matchGroups = computed<MatchGroup[]>(() => {
  const list = matches.value
  if (!list) return []
  const groups = new Map<string, MatchGroup>()
  const order: string[] = []

  for (const item of list) {
    const key = item.parent_id || item.id
    let group = groups.get(key)
    if (!group) {
      group = {
        key,
        self: null,
        containerId: item.parent_id || item.id,
        containerTitle: item.parent_title || item.display_title,
        hits: [],
      }
      groups.set(key, group)
      order.push(key)
    }
    if (item.parent_id) {
      group.hits.push(item)
    } else {
      group.self = item
      // A container that matched on its own title knows its real name; a group built
      // from a part only knows what `parent_title` told it.
      group.containerTitle = item.display_title
    }
  }
  return order.map((key) => groups.get(key) as MatchGroup)
})

const searchSummary = computed(() => {
  if (searching.value) return 'Searching…'
  const shown = matches.value?.length || 0
  if (!shown) return 'No matches'
  const documents = matchGroups.value.length
  const summary =
    `${matchTotal.value} match${matchTotal.value === 1 ? '' : 'es'}` +
    ` in ${documents} document${documents === 1 ? '' : 's'}`
  // Say so rather than quietly showing a slice of the answer.
  return shown < matchTotal.value ? `${summary} · showing the top ${shown}` : summary
})

/** The one muted line under a document: what kind it is, what we hold, and which edition. */
function subLine(doc: LawSummary): string {
  // Under a type filter every row would only repeat the filter.
  const type = doc.doc_type === typeFilter.value ? '' : typeLabel(doc.doc_type)
  const held = holdingsById.value.get(doc.id)
  if (held) {
    const holding = !held.held ? 'none held' : held.held === held.parts ? '' : `${held.held} held`
    return [type, `${held.parts} part${held.parts === 1 ? '' : 's'}`, holding].filter(Boolean).join(' · ')
  }
  const state = doc.circular_id ? 'is a circular'
    : doc.current_version ? '' : doc.is_external ? 'hosted externally' : 'no file held'
  return capitalize([type, state, editionLabel(doc, doc.current_version)].filter(Boolean).join(' · '))
}

/* ---- Rows ----
   The tree and the search results are one list of rows at different depths. */

interface Row {
  key: string
  depth: number
  title: string
  part?: string
  sub?: string
  count?: number
  /** Whether it opens in place; undefined for a row that does not. */
  open?: boolean
  isSeries?: boolean
  isMore?: boolean
  doc?: LawSummary
  choose: () => void
}

function documentRows(doc: LawSummary, depth: number): Row[] {
  const parts = childrenByParent.value.get(doc.id) ?? []
  const open = parts.length ? expanded.value.has(doc.id) : undefined
  return [
    { key: doc.id, depth, title: doc.display_title, sub: subLine(doc), open, doc, choose: () => select(doc) },
    ...(open ? parts.map((part) => ({
      key: part.id,
      depth: depth + 1,
      title: part.display_title,
      part: partLabelOf(part),
      sub: part.current_version?.has_file ? '' : 'Not held',
      doc: part,
      choose: () => select(part),
    })) : []),
  ]
}

const treeRows = computed<Row[]>(() => buildLawTree(documents.value, typeFilter.value).flatMap((entry) => {
  if (entry.kind !== 'series') return documentRows(entry.doc, 0)
  const key = seriesKey(entry.key)
  const open = expanded.value.has(key)
  return [
    { key, depth: 0, title: entry.label, count: entry.items.length, open, isSeries: true, choose: () => toggle(key) },
    ...(open ? entry.items.flatMap((doc) => documentRows(doc, 1)) : []),
  ]
}))

const matchRows = computed<Row[]>(() => matchGroups.value.flatMap((group) => {
  const container = group.self ?? documents.value.find((item) => item.id === group.containerId)
  const hits = group.hits.length
  const all = expandedMatches.value.has(group.key) || hits <= MATCH_PREVIEW
  const rows: Row[] = [{
    key: group.key,
    depth: 0,
    title: group.containerTitle,
    sub: hits ? `${hits} matching part${hits === 1 ? '' : 's'}${group.self ? ', and the document itself' : ''}`
      : container ? subLine(container) : '',
    doc: container,
    choose: () => { if (container) select(container) },
  }]
  for (const hit of all ? group.hits : group.hits.slice(0, MATCH_PREVIEW)) {
    rows.push({ key: hit.id, depth: 1, title: hit.display_title, part: partLabelOf(hit), doc: hit, choose: () => select(hit) })
  }
  if (hits > MATCH_PREVIEW) {
    rows.push({
      key: `${group.key}:more`,
      depth: 1,
      title: all ? 'Show fewer' : `Show ${hits - MATCH_PREVIEW} more`,
      isMore: true,
      choose: () => toggleIn(expandedMatches, group.key),
    })
  }
  return rows
}))

const rows = computed(() => (matches.value ? matchRows.value : treeRows.value))

function toggleIn(set: typeof expanded, key: string) {
  const next = new Set(set.value)
  if (!next.delete(key)) next.add(key)
  set.value = next
}

const toggle = (key: string) => toggleIn(expanded, key)

function select(doc: LawSummary) {
  if (holdingsById.value.has(doc.id)) toggle(doc.id)
  if (doc.id === selectedId.value) return
  void router.push(`/laws/${encodeURIComponent(doc.id)}`)
}

/**
 * Scroll the selected row into the rail. Opening `/laws/{id}` directly used to leave
 * the rail at the top with the selection several screens below the fold — the tree
 * expanded correctly, you just could not see it. `nearest` makes this a no-op when
 * the row is already visible, so clicking around the tree does not jump the view.
 */
async function revealSelected() {
  await nextTick()
  const row = document.querySelector('.library-tree .is-selected')
  row?.scrollIntoView({ block: 'nearest' })
}

async function loadCorpus() {
  listLoading.value = true
  listError.value = ''
  try {
    // The first page reports `total`, so the rest are known up front and go out together
    // rather than one after the other. The tree cannot render until the last one lands,
    // so serializing them put a whole round trip of latency in front of every visit for
    // no reason — the pages do not depend on each other.
    const first = await getLaws({ page: 1, per_page: PAGE_SIZE })
    const pageCount = Math.min(
      MAX_CORPUS_PAGES,
      Math.max(1, Math.ceil(first.total / PAGE_SIZE)),
    )
    const rest = await Promise.all(
      Array.from({ length: pageCount - 1 }, (_, index) =>
        getLaws({ page: index + 2, per_page: PAGE_SIZE }),
      ),
    )
    documents.value = [first, ...rest].flatMap((response) => response.items)
    // A deep link resolves its detail before the tree has any rows to scroll to,
    // so the reveal has to be re-tried once the corpus is actually rendered.
    if (selectedId.value) void revealSelected()
  } catch (error) {
    listError.value = (error as Error).message || 'Could not load the corpus'
  } finally {
    listLoading.value = false
  }
}

function scheduleLawPrefetch(id: string) {
  if (prefetchTimer) clearTimeout(prefetchTimer)
  prefetchTimer = setTimeout(() => {
    prefetchLaw(id)
  }, 80)
}

function cancelLawPrefetch() {
  if (prefetchTimer) clearTimeout(prefetchTimer)
}

/** Open the folders around a document, so it is never shown without its context. */
function revealOpened(detail: LawDetail) {
  const next = new Set(expanded.value)
  const container = detail.parent?.id || (detail.children.length ? detail.id : '')
  if (container) next.add(container)
  const series = SERIES_BY_TITLE.get(detail.parent?.display_title || detail.display_title)
  if (series) next.add(seriesKey(series.series.key))
  expanded.value = next
  void revealSelected()
}

function runSearch() {
  const value = query.value.trim()
  searchController?.abort()

  if (!value) {
    searchController = null
    matches.value = null
    matchTotal.value = 0
    searching.value = false
    return
  }

  searching.value = true
  expandedMatches.value = new Set()
  const controller = new AbortController()
  searchController = controller
  // 100 is the API's ceiling. Worth asking for now that hits fold into their container —
  // "bank" matches all 133 documents, and 50 flat rows was a silent truncation.
  getLaws({ q: value, doc_type: typeFilter.value || undefined, per_page: 100 }, controller.signal)
    .then((response) => {
      if (controller !== searchController) return
      matches.value = response.items
      matchTotal.value = response.total
    })
    .catch((error) => {
      if (controller !== searchController) return
      if ((error as Error).name !== 'AbortError') {
        matches.value = []
        matchTotal.value = 0
      }
    })
    .finally(() => {
      if (controller === searchController) {
        searching.value = false
      }
    })
}

watch(query, () => {
  if (searchTimer) clearTimeout(searchTimer)
  searchTimer = setTimeout(runSearch, 250)
})

// The filter narrows the tree client-side, but a search runs server-side and has to be
// re-asked with the new type.
watch(typeFilter, () => {
  if (query.value.trim()) runSearch()
})

// Fetched the first time the overview is shown, so a deep link never pays for it.
watch(selectedId, (id) => {
  if (!id) loadMostCited()
}, { immediate: true })

useKeepScroll(['.library-tree', '.laws-overview', '.law-pane .detail-main'])

onMounted(() => void loadCorpus())

onBeforeUnmount(() => {
  if (searchTimer) clearTimeout(searchTimer)
  if (prefetchTimer) clearTimeout(prefetchTimer)
  searchController?.abort()
})
</script>

<template>
  <div
    class="laws-view sbp-pane-view is-resizable"
    :class="{ 'has-detail': selectedId }"
    :style="{ '--sbp-rail-width': `${libraryPane.size.value}px` }"
  >
    <aside class="laws-library sbp-rail" aria-label="Library">
      <div class="library-head">
        <!-- Phone only: the overview, which has the heading everywhere else, is not shown there. -->
        <h1>{{ topLevel.length ? `${topLevel.length} laws and regulations` : 'Laws and regulations' }}</h1>
        <div class="sbp-search-field">
          <i class="pi pi-search" />
          <input v-model="query" type="search" :placeholder="searchLabel" :aria-label="searchLabel">
          <button v-if="query" type="button" class="sbp-search-clear" aria-label="Clear search" title="Clear search" @click="query = ''"><i class="pi pi-times" /></button>
        </div>
        <Select
          v-model="typeFilter"
          :options="typeOptions"
          option-label="label"
          option-value="value"
          size="small"
          placeholder="All types"
          aria-label="Type of document"
        />
      </div>

      <div class="library-tree">
        <p v-if="listLoading" class="library-note">Loading the library…</p>
        <p v-else-if="listError" class="library-note is-error">{{ listError }}</p>
        <template v-else>
          <p v-if="matches || searching" class="library-note" aria-live="polite">{{ searchSummary }}</p>
          <button
            v-for="row in rows"
            :key="row.key"
            type="button"
            class="library-row"
            :class="{ 'is-selected': row.doc && row.doc.id === selectedId, 'is-series': row.isSeries, 'is-more': row.isMore }"
            :style="{ '--depth': row.depth }"
            :aria-expanded="row.open"
            :aria-current="row.doc && row.doc.id === selectedId ? 'true' : undefined"
            @pointerenter="row.doc && scheduleLawPrefetch(row.doc.id)"
            @pointerleave="cancelLawPrefetch"
            @focus="row.doc && scheduleLawPrefetch(row.doc.id)"
            @click="row.choose()"
          >
            <i v-if="row.open !== undefined" class="pi" :class="row.open ? 'pi-chevron-down' : 'pi-chevron-right'" />
            <span class="library-row-text">
              <span class="library-row-title"><span v-if="row.part" class="library-part">{{ row.part }} </span>{{ displayTitle(row.title) }}</span>
              <span v-if="row.sub" class="library-row-sub">{{ row.sub }}</span>
            </span>
            <span v-if="row.count" class="library-row-count" :aria-label="`${row.count} documents`">{{ row.count }}</span>
          </button>
        </template>
      </div>
    </aside>

    <div
      class="pane-resizer"
      role="separator"
      aria-orientation="vertical"
      aria-label="Resize the library panel"
      :class="{ resizing: libraryPane.resizing.value }"
      @pointerdown="libraryPane.startDrag"
      @dblclick="libraryPane.resetToDefault"
    />

    <LawDetailPane v-if="selectedId" :id="selectedId" :documents="documents" @loaded="revealOpened" @close="router.push('/laws')" />

    <section v-else class="laws-overview">
      <header class="overview-band">
        <h1>{{ topLevel.length ? `${topLevel.length} laws and regulations` : 'Laws and regulations' }}</h1>
        <p>
          Copied from SBP's website, with {{ documents.length - topLevel.length }} chapters and appendices inside
          them. SBP replaces these files without keeping the old ones. We keep every edition we have seen.
        </p>
      </header>

      <div v-if="mostCited?.length" class="overview-body">
        <h2>Most cited by circulars</h2>
        <ol class="cited-list">
          <li v-for="item in mostCited" :key="item.document.id">
            <button
              type="button"
              class="cited-row"
              @pointerenter="scheduleLawPrefetch(item.document.id)"
              @pointerleave="cancelLawPrefetch"
              @focus="scheduleLawPrefetch(item.document.id)"
              @click="select(item.document)"
            >
              <span class="cited-text">
                <strong>{{ displayTitle(item.document.display_title) }}</strong>
                <span>{{ citedMeta(item) }}</span>
              </span>
              <span class="cited-count">
                <span class="cited-bar" :style="{ width: `${(item.circular_count / mostCitations) * 100}%` }" />
                <span>{{ item.circular_count.toLocaleString() }} circular{{ item.circular_count === 1 ? '' : 's' }}</span>
              </span>
            </button>
          </li>
        </ol>
        <p class="overview-note">A circular that cites a chapter counts toward the document the chapter is in.</p>
      </div>
    </section>
  </div>
</template>

<style scoped>
/* ---- Library ---- */
.laws-library {
  gap: 0;
  padding: 0;
  overflow: hidden;
}

.laws-view > .pane-resizer:not(:hover, .resizing) {
  background: var(--sbp-bg);
  border-color: var(--sbp-border);
}

.library-head {
  display: grid;
  gap: 0.5rem;
  flex: 0 0 auto;
  padding: 0.85rem 0.85rem 0.6rem;
}

.library-head h1 {
  display: none;
}

.library-head .sbp-search-field {
  min-height: 2.5rem;
}

.library-tree {
  flex: 1 1 auto;
  min-height: 0;
  padding: 0 0.85rem 0.85rem;
  overflow: auto;
  scrollbar-width: thin;
  scrollbar-color: color-mix(in srgb, var(--sbp-muted) 45%, transparent) transparent;
}

.library-note {
  margin: 0 0 0.4rem;
  padding-inline: 0.7rem;
  color: var(--sbp-muted);
  font-size: var(--sbp-fs-meta);
}

.library-note.is-error {
  color: var(--sbp-danger);
}

.library-row {
  display: flex;
  gap: 0.55rem;
  align-items: baseline;
  width: 100%;
  min-height: 2.25rem;
  padding: 0.45rem 0.7rem 0.45rem calc(0.7rem + var(--depth) * 1.25rem);
  border: 0;
  border-radius: 0.6rem;
  color: var(--sbp-text);
  background: none;
  font: inherit;
  font-size: var(--sbp-fs-sm);
  line-height: 1.4;
  text-align: left;
  cursor: pointer;
}

.library-row:hover {
  background: color-mix(in srgb, var(--sbp-green) 9%, var(--sbp-bg));
}

.library-row:focus-visible {
  outline: 2px solid var(--sbp-green-text);
  outline-offset: -2px;
}

.library-row.is-selected {
  background: var(--sbp-surface);
  box-shadow: var(--sbp-shadow-paper);
}

.library-row.is-selected .library-row-title,
.library-row.is-series[aria-expanded='true'] .library-row-title {
  font-weight: 600;
}

.library-row > i {
  flex: 0 0 auto;
  color: var(--sbp-muted);
  font-size: 0.7rem;
}

.library-row-text {
  flex: 1 1 auto;
  min-width: 0;
  overflow-wrap: anywhere;
}

.library-row-sub {
  display: block;
}

.library-row-sub,
.library-row-count,
.library-part {
  color: var(--sbp-muted);
}

.library-row-sub,
.library-row-count {
  font-size: var(--sbp-fs-meta);
  font-variant-numeric: tabular-nums;
}

.library-row.is-more {
  color: var(--sbp-green-text);
  text-decoration: underline;
  text-underline-offset: 0.18em;
}

/* ---- Overview ---- */
.laws-overview {
  min-width: 0;
  overflow: auto;
  background: var(--sbp-bg);
}

.overview-band {
  padding: 1.5rem 1.75rem 1.6rem;
  color: #fff;
  background: var(--sbp-rail);
}

.overview-band h1,
.library-head h1 {
  margin: 0;
  font-family: var(--sbp-font-serif);
  font-size: 1.75rem;
  font-weight: 600;
  line-height: 1.2;
}

.overview-band p {
  max-width: 46rem;
  margin: 0.5rem 0 0;
  color: var(--sbp-rail-text);
  line-height: 1.5;
}

.overview-body {
  max-width: 64rem;
  padding: 1.25rem 1.75rem 2rem;
}

.overview-body h2 {
  margin: 0 0 0.7rem;
  font-size: var(--sbp-fs-body);
  font-weight: 600;
}

.cited-list {
  margin: 0;
  padding: 0;
  border-radius: 0.75rem;
  background: var(--sbp-surface);
  box-shadow: var(--sbp-shadow-paper);
  overflow: hidden;
  list-style: none;
}

.cited-list li + li {
  border-top: 1px solid var(--sbp-border);
}

.cited-row {
  display: grid;
  grid-template-columns: minmax(0, 1fr) 11rem;
  gap: 0.5rem 1.5rem;
  align-items: center;
  width: 100%;
  padding: 0.8rem 1.25rem;
  border: 0;
  color: inherit;
  background: none;
  font: inherit;
  text-align: left;
  cursor: pointer;
}

.cited-row:hover {
  background: var(--sbp-subtle);
}

.cited-row:focus-visible {
  outline: 2px solid var(--sbp-green-text);
  outline-offset: -2px;
}

.cited-text strong {
  display: block;
  font-weight: 600;
  line-height: 1.35;
}

.cited-text span,
.overview-note {
  color: var(--sbp-muted);
  font-size: var(--sbp-fs-meta);
}

.cited-count {
  position: relative;
  padding: 0.3rem 0.65rem;
  font-size: var(--sbp-fs-meta);
  font-variant-numeric: tabular-nums;
}

.cited-count > span:last-child {
  position: relative;
}

.cited-bar {
  position: absolute;
  inset-block: 0;
  left: 0;
  min-width: 3px;
  border-radius: 0.35rem;
  background: color-mix(in srgb, var(--sbp-green-text) 14%, transparent);
}

.overview-note {
  margin: 0.75rem 0 0;
}

/* The library sits above the document here, and is short. */
@media (max-width: 960px) {
  .library-head {
    grid-template-columns: minmax(0, 1fr) 12rem;
  }

  .library-head .p-select {
    align-items: center;
  }
}

@media (max-width: 768px) and (min-height: 480px) {
  .library-head {
    grid-template-columns: minmax(0, 1fr);
    padding: 0.5rem 1rem 0.85rem;
    color: #fff;
    background: var(--sbp-rail);
  }

  .library-head h1 {
    display: block;
    font-size: 1.375rem;
  }

  .library-tree {
    padding: 0.6rem 0.5rem 1rem;
  }

  .library-row {
    min-height: 2.75rem;
  }
}
</style>
