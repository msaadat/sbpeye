<script setup lang="ts">
import { computed, defineAsyncComponent, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import Button from 'primevue/button'
import Dialog from 'primevue/dialog'
import Message from 'primevue/message'
import ProgressSpinner from 'primevue/progressspinner'
import EcoDataTable from '@/components/EcoDataTable.vue'
import EcoRatesPanel from '@/components/EcoRatesPanel.vue'
import StateBlock from '@/components/StateBlock.vue'
import { displayTitle } from '@/lib/displayTitle'
import { useKeepScroll } from '@/lib/useKeepScroll'
import {
  getEcoDataEntries,
  getEcoDataPdfSummary,
  type EcoDataEntry,
} from '@/lib/api'

// Asynchronous component for PDF preview dialog
const PdfPreviewDialog = defineAsyncComponent(() => import('@/components/PdfPreviewDialog.vue'))

const allEntries = ref<EcoDataEntry[]>([])
const loading = ref(false)
const error = ref('')
const searchQuery = ref('')
const debouncedQuery = ref('')
let filterTimer: ReturnType<typeof setTimeout> | null = null

/** The headings that are open. None at first: the list of them is the contents of the page. */
const openGroups = ref(new Set<string>())
/** What was open before filtering, to go back to when the filter is cleared. */
let openBefore: Set<string> | null = null

// Dialog visibility states
const pdfDialogVisible = ref(false)
const pdfTitle = ref('')
const pdfUrl = ref('')

const summaryDialogVisible = ref(false)
const summaryTitle = ref('')
const summaryUrl = ref('')
const renderedSummary = ref('')
const summaryLoading = ref(false)
const summaryError = ref('')

let markdownConfigured = false

async function renderSummaryMarkdown(markdown: string): Promise<string> {
  const [{ marked }, { default: DOMPurify }] = await Promise.all([
    import('marked'),
    import('dompurify'),
  ])
  if (!markdownConfigured) {
    marked.use({ breaks: true, gfm: true })
    markdownConfigured = true
  }
  return DOMPurify.sanitize(marked.parse(markdown) as string, { USE_PROFILES: { html: true } })
}

async function fetchEntries(force = false) {
  loading.value = true
  error.value = ''
  try {
    allEntries.value = await getEcoDataEntries(force)
  } catch (err) {
    error.value = err instanceof Error ? err.message : 'Failed to load EcoData entries'
  } finally {
    loading.value = false
  }
}

watch(searchQuery, (next) => {
  if (filterTimer) clearTimeout(filterTimer)
  if (!next.trim()) {
    debouncedQuery.value = ''
    return
  }
  filterTimer = setTimeout(() => {
    debouncedQuery.value = next
  }, 180)
})

const filteredEntries = computed(() => {
  const query = debouncedQuery.value.trim().toLowerCase()
  if (!query) {
    return allEntries.value
  }
  return allEntries.value.filter((e) =>
    e.description?.toLowerCase().includes(query) ||
    e.section?.toLowerCase().includes(query) ||
    e.subsection?.toLowerCase().includes(query) ||
    e.frequency?.toLowerCase().includes(query),
  )
})

const quickLinks = computed(() => filteredEntries.value.filter((e) => e.is_quick_link))

/** Precompute DB order of sections and subsections once per load in O(N) instead of O(S * N). */
const sectionOrdering = computed(() => {
  const sections: string[] = []
  const seenSections = new Set<string>()
  const subsectionsBySection = new Map<string, string[]>()
  const seenSubsections = new Map<string, Set<string>>()

  for (const entry of allEntries.value) {
    if (entry.is_quick_link) continue
    if (!seenSections.has(entry.section)) {
      seenSections.add(entry.section)
      sections.push(entry.section)
    }
    if (entry.subsection) {
      let seen = seenSubsections.get(entry.section)
      if (!seen) {
        seen = new Set()
        seenSubsections.set(entry.section, seen)
        subsectionsBySection.set(entry.section, [])
      }
      if (!seen.has(entry.subsection)) {
        seen.add(entry.subsection)
        subsectionsBySection.get(entry.section)!.push(entry.subsection)
      }
    }
  }

  return { sections, subsectionsBySection }
})

interface ReleaseGroup { key: string; name: string; entries: EcoDataEntry[] }

const sections = computed<Array<{ name: string; groups: ReleaseGroup[] }>>(() => {
  const entries = new Map<string, EcoDataEntry[]>()
  const keyOf = (section: string, name: string) => `${section}|${name}`
  for (const entry of filteredEntries.value) {
    if (entry.is_quick_link) continue
    const key = keyOf(entry.section, entry.subsection ?? '')
    entries.set(key, [...(entries.get(key) ?? []), entry])
  }
  return sectionOrdering.value.sections.flatMap((section) => {
    const names = ['', ...(sectionOrdering.value.subsectionsBySection.get(section) ?? [])]
    const groups = names.flatMap((name) => {
      const key = keyOf(section, name)
      const found = entries.get(key)
      return found ? [{ key, name: name || 'General', entries: found }] : []
    })
    return groups.length ? [{ name: section, groups }] : []
  })
})

const groupKeys = computed(() => sections.value.flatMap(({ groups }) => groups.map(({ key }) => key)))
const allExpanded = computed(() => groupKeys.value.length > 0 && groupKeys.value.every((key) => openGroups.value.has(key)))
const releaseCount = computed(() => allEntries.value.filter((entry) => !entry.is_quick_link).length)
const matchCount = computed(() => filteredEntries.value.filter((entry) => !entry.is_quick_link).length)

function toggleGroup(key: string) {
  const next = new Set(openGroups.value)
  if (!next.delete(key)) next.add(key)
  openGroups.value = next
}

function toggleExpandAll() {
  openGroups.value = allExpanded.value ? new Set() : new Set(groupKeys.value)
}

// A filter opens everything it finds, and clearing it puts back what was open.
watch(debouncedQuery, (query) => {
  if (query.trim()) {
    openBefore ??= openGroups.value
    openGroups.value = new Set(groupKeys.value)
  } else if (openBefore) {
    openGroups.value = openBefore
    openBefore = null
  }
})

function openPdfPreview(entry: EcoDataEntry) {
  if (!entry.url) return
  pdfTitle.value = entry.description
  pdfUrl.value = entry.url
  pdfDialogVisible.value = true
}

async function openSummary(entry: EcoDataEntry) {
  if (!entry.url) return

  summaryTitle.value = entry.description
  summaryUrl.value = entry.url
  renderedSummary.value = ''
  summaryError.value = ''
  summaryDialogVisible.value = true
  summaryLoading.value = true

  try {
    const res = await getEcoDataPdfSummary(entry.url)
    if (res.error) {
      summaryError.value = res.error
    } else if (res.summary) {
      renderedSummary.value = await renderSummaryMarkdown(res.summary)
    } else {
      summaryError.value = 'No summary content returned from server.'
    }
  } catch (err) {
    summaryError.value = err instanceof Error ? err.message : 'An error occurred while generating summary.'
  } finally {
    summaryLoading.value = false
  }
}

// This view scrolls with the app body rather than in a pane of its own.
useKeepScroll(['.app-body'])

onMounted(() => {
  void fetchEntries()
})

onBeforeUnmount(() => {
  if (filterTimer) clearTimeout(filterTimer)
})
const ratesPanel = ref<InstanceType<typeof EcoRatesPanel> | null>(null)
function refresh(): void {
  void fetchEntries(true)
  void ratesPanel.value?.load()
}
</script>

<template>
  <section class="eco-data-view">
    <EcoRatesPanel ref="ratesPanel" :refreshing="loading" @refresh="refresh" />

    <div class="releases-head">
      <h2>Statistical releases</h2>
      <p>SBP's own files, and when each was last updated.</p>
      <div v-if="quickLinks.length" class="quick-links">
        <template v-for="entry in quickLinks" :key="entry.id">
          <a v-if="entry.url" :href="entry.url" target="_blank" rel="noopener noreferrer">{{ entry.description }}</a>
          <span v-else>{{ entry.description }}</span>
        </template>
      </div>
      <div class="releases-tools">
        <span class="sbp-search-field">
          <i class="pi pi-search" />
          <input v-model="searchQuery" type="search" placeholder="Filter by name, section or frequency" aria-label="Filter the releases">
          <button v-if="searchQuery" type="button" class="sbp-search-clear" aria-label="Clear filter" title="Clear filter" @click="searchQuery = ''">
            <i class="pi pi-times" />
          </button>
        </span>
        <span v-if="releaseCount" class="releases-count" aria-live="polite">{{ debouncedQuery.trim() ? `${matchCount} of ${releaseCount}` : `${releaseCount} releases` }}</span>
        <Button v-if="groupKeys.length > 1" :label="allExpanded ? 'Close all' : 'Open all'" text size="small" @click="toggleExpandAll" />
      </div>
    </div>

    <!-- Loading State -->
    <div v-if="loading && !allEntries.length" class="releases-state">
      <StateBlock
        state="loading"
        title="Loading Economic Data"
        message="Fetching and parsing SBP statistical indexes..."
      />
    </div>

    <!-- Error State -->
    <div v-else-if="error" class="releases-state">
      <StateBlock
        state="error"
        title="Connection Error"
        :message="error"
        action-label="Retry"
        @action="fetchEntries(true)"
      />
    </div>

    <!-- Empty State -->
    <div v-else-if="!allEntries.length" class="releases-state">
      <StateBlock
        state="empty"
        title="No Economic Data Available"
        message="The statistical index cache is empty."
        action-label="Reload"
        @action="fetchEntries(true)"
      />
    </div>

    <!-- Filtered Empty State -->
    <div v-else-if="!filteredEntries.length" class="releases-state">
      <StateBlock
        state="empty"
        title="No Matching Entries"
        message="Try adjusting your filter text to find what you are looking for."
        action-label="Clear Filter"
        @action="searchQuery = ''"
      />
    </div>

    <!-- Main Content -->
    <div v-else class="sections">
      <section v-for="section in sections" :key="section.name">
        <h3>{{ section.name }}</h3>
        <div v-for="group in section.groups" :key="group.key" class="release-group">
          <h4>
            <button type="button" :aria-expanded="openGroups.has(group.key)" @click="toggleGroup(group.key)">
              <i class="pi" :class="openGroups.has(group.key) ? 'pi-chevron-down' : 'pi-chevron-right'" />
              <span>{{ displayTitle(group.name) }}</span>
              <span class="releases-count">{{ group.entries.length }}</span>
            </button>
          </h4>
          <EcoDataTable v-if="openGroups.has(group.key)" :entries="group.entries" @preview="openPdfPreview" @summary="openSummary" />
        </div>
      </section>
    </div>

    <!-- PDF Preview Dialog -->
    <PdfPreviewDialog
      v-if="pdfDialogVisible"
      v-model:visible="pdfDialogVisible"
      :title="pdfTitle"
      :url="pdfUrl"
    />

    <!-- AI Document Summary Dialog -->
    <Dialog
      v-model:visible="summaryDialogVisible"
      modal
      header="Document Intelligence Summary"
      :style="{ width: '50rem' }"
      :breakpoints="{ '960px': '75vw', '640px': '90vw' }"
    >
      <div class="summary-dialog-content">
        <div class="flex items-center justify-between gap-3 mb-4">
          <h3 class="text-sm md:text-base font-semibold m-0 text-color">{{ summaryTitle }}</h3>
          <Button
            as="a"
            :href="summaryUrl"
            target="_blank"
            rel="noopener noreferrer"
            icon="pi pi-external-link"
            label="Open Source"
            size="small"
            outlined
            class="flex-shrink-0"
          />
        </div>

        <div v-if="summaryLoading" class="flex flex-col items-center justify-center py-12 gap-3 text-muted-color">
          <ProgressSpinner />
          <span>Generating AI summary...</span>
        </div>

        <Message v-else-if="summaryError" severity="error" :closable="false">
          {{ summaryError }}
        </Message>

        <div
          v-else-if="renderedSummary"
          class="markdown-body summary-body mt-2 border border-surface rounded p-4 bg-surface-card"
          v-html="renderedSummary"
        />

        <Message v-else severity="info" :closable="false">
          No summary was loaded.
        </Message>
      </div>
    </Dialog>
  </section>
</template>

<style scoped>
.eco-data-view {
  min-height: 100%;
  padding-bottom: 2rem;
  background: var(--sbp-bg);
}

.releases-head,
.sections,
.releases-state {
  margin-inline: 1.75rem;
}

.releases-head {
  padding: 2rem 0 0.9rem;
}

h2 {
  margin: 0;
  font-family: var(--sbp-font-serif);
  font-size: var(--sbp-fs-heading);
  font-weight: 600;
  line-height: 1.25;
}

.releases-head p,
.releases-count {
  margin: 0;
  color: var(--sbp-muted);
  font-size: var(--sbp-fs-sm);
}

.quick-links {
  display: flex;
  flex-wrap: wrap;
  gap: 0.25rem 1.25rem;
  padding-top: 0.5rem;
}

.quick-links a {
  color: var(--sbp-green-text);
  text-decoration: underline;
  text-underline-offset: 0.18em;
}

.releases-tools {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.5rem 1rem;
  padding-top: 0.9rem;
}

.releases-tools .sbp-search-field {
  flex: 1 1 18rem;
  max-width: 34rem;
  min-height: 2.5rem;
}

.sections {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 1rem;
}

.sections > section {
  padding: 1.1rem 1.25rem 0.5rem;
  border-radius: 0.75rem;
  background: var(--sbp-surface);
  box-shadow: var(--sbp-shadow-paper);
}

h3,
h4 {
  margin: 0;
  font-size: var(--sbp-fs-body);
  font-weight: 600;
}

h3 {
  padding-bottom: 0.6rem;
}

.release-group {
  border-top: 1px solid var(--sbp-border);
}

h4 button {
  display: flex;
  align-items: baseline;
  gap: 0.7rem;
  width: 100%;
  min-height: 2.5rem;
  padding: 0.5rem 0;
  border: 0;
  color: inherit;
  background: none;
  font: inherit;
  font-weight: 400;
  text-align: left;
  cursor: pointer;
}

h4 button[aria-expanded='true'] {
  font-weight: 600;
}

h4 button:hover > span:not(.releases-count) {
  text-decoration: underline;
  text-underline-offset: 0.18em;
}

h4 button:focus-visible {
  outline: 2px solid var(--sbp-green-text);
  outline-offset: 2px;
  border-radius: 0.25rem;
}

h4 i {
  color: var(--sbp-muted);
  font-size: 0.7rem;
}

h4 .releases-count {
  margin-left: auto;
  font-weight: 400;
  font-variant-numeric: tabular-nums;
}

.release-group > table {
  margin: 0 0 0.75rem 1.4rem;
  width: calc(100% - 1.4rem);
}

.summary-body {
  max-height: 60vh;
  overflow-y: auto;
  line-height: 1.6;
}

@media (max-width: 960px) {
  .releases-head,
  .sections,
  .releases-state {
    margin-inline: 1rem;
  }
}

@media (max-width: 768px) {
  h4 button,
  .quick-links a {
    min-height: 2.75rem;
  }

  .release-group > table {
    width: 100%;
    margin-left: 0;
  }
}
</style>
