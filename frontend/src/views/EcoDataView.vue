<script setup lang="ts">
import { computed, defineAsyncComponent, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import Accordion from 'primevue/accordion'
import AccordionPanel from 'primevue/accordionpanel'
import AccordionHeader from 'primevue/accordionheader'
import AccordionContent from 'primevue/accordioncontent'
import Button from 'primevue/button'
import Dialog from 'primevue/dialog'
import InputText from 'primevue/inputtext'
import Message from 'primevue/message'
import ProgressSpinner from 'primevue/progressspinner'
import Tag from 'primevue/tag'
import EcoDataTable from '@/components/EcoDataTable.vue'
import EcoRatesPanel from '@/components/EcoRatesPanel.vue'
import PageHeader from '@/components/PageHeader.vue'
import StateBlock from '@/components/StateBlock.vue'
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

// Active accordion section keys (keyed by section name so toggling stays stable across filters)
const activeSections = ref<string[]>([])
const activeSubsectionIndexes = ref<Record<string, string[]>>({})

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

interface GroupedSection {
  name: string
  entries: EcoDataEntry[]
  subsections: Array<{ name: string; entries: EcoDataEntry[] }>
  totalCount: number
}

const groupedSections = computed<GroupedSection[]>(() => {
  const sectionsMap = new Map<string, {
    entries: EcoDataEntry[]
    subsections: Map<string, EcoDataEntry[]>
    totalCount: number
  }>()

  for (const entry of filteredEntries.value) {
    if (entry.is_quick_link) continue
    let bucket = sectionsMap.get(entry.section)
    if (!bucket) {
      bucket = { entries: [], subsections: new Map(), totalCount: 0 }
      sectionsMap.set(entry.section, bucket)
    }
    if (entry.subsection) {
      let sub = bucket.subsections.get(entry.subsection)
      if (!sub) {
        sub = []
        bucket.subsections.set(entry.subsection, sub)
      }
      sub.push(entry)
    } else {
      bucket.entries.push(entry)
    }
    bucket.totalCount++
  }

  const result: GroupedSection[] = []
  for (const secName of sectionOrdering.value.sections) {
    const bucket = sectionsMap.get(secName)
    if (!bucket) continue
    const subOrder = sectionOrdering.value.subsectionsBySection.get(secName) ?? []
    const orderedSubsections: Array<{ name: string; entries: EcoDataEntry[] }> = []
    for (const subName of subOrder) {
      const items = bucket.subsections.get(subName)
      if (items?.length) orderedSubsections.push({ name: subName, entries: items })
    }
    result.push({
      name: secName,
      entries: bucket.entries,
      subsections: orderedSubsections,
      totalCount: bucket.totalCount,
    })
  }
  return result
})

const allExpanded = computed(() =>
  groupedSections.value.length > 0 && activeSections.value.length >= groupedSections.value.length,
)

function toggleExpandAll() {
  if (allExpanded.value) {
    activeSections.value = []
    activeSubsectionIndexes.value = {}
    return
  }
  activeSections.value = groupedSections.value.map((section) => section.name)
  const nextSub: Record<string, string[]> = {}
  for (const section of groupedSections.value) {
    nextSub[section.name] = section.subsections.map((sub) => sub.name)
  }
  activeSubsectionIndexes.value = nextSub
}

watch(
  [groupedSections, debouncedQuery],
  ([sections, activeQuery]) => {
    if (!sections.length) return
    if (activeQuery.trim()) {
      // Auto-expand matching sections and subsections while actively filtering.
      activeSections.value = sections.map((section) => section.name)
      const nextSub: Record<string, string[]> = {}
      for (const section of sections) {
        nextSub[section.name] = section.subsections.map((sub) => sub.name)
      }
      activeSubsectionIndexes.value = nextSub
      return
    }
    // On initial browse, open only the first section (and its first subsection) so we
    // don't mount every statistical table in the corpus at once.
    if (!activeSections.value.length) {
      const first = sections[0]
      activeSections.value = [first.name]
      if (first.subsections.length && !activeSubsectionIndexes.value[first.name]?.length) {
        activeSubsectionIndexes.value = {
          ...activeSubsectionIndexes.value,
          [first.name]: [first.subsections[0].name],
        }
      }
    }
  },
  { immediate: true },
)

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
  <section class="view-stack eco-data-view">
    <PageHeader
      eyebrow="EcoData"
      title="Economic data"
      description="Current rates, and SBP's statistical releases with when each was last updated."
    >
      <Button
        label="Refresh"
        icon="pi pi-refresh"
        severity="secondary"
        outlined
        size="small"
        :loading="loading"
        @click="refresh"
      />
    </PageHeader>

    <EcoRatesPanel ref="ratesPanel" />

    <h2 class="eco-releases-title">Statistical releases</h2>
    <div class="eco-data-toolbar">
      <span class="eco-data-search">
        <i class="pi pi-search" />
        <InputText
          v-model="searchQuery"
          placeholder="Filter by description, section, or frequency"
        />
        <Button
          v-if="searchQuery"
          icon="pi pi-times"
          severity="secondary"
          text
          rounded
          aria-label="Clear filter"
          title="Clear filter"
          @click="searchQuery = ''"
        />
      </span>

      <div v-if="quickLinks.length" class="toolbar-quick-links">
        <a
          v-for="entry in quickLinks"
          :key="entry.id"
          :href="entry.url || undefined"
          target="_blank"
          rel="noopener noreferrer"
          class="toolbar-quick-link"
          :class="{ 'is-disabled': !entry.url }"
        >
          <span>{{ entry.description }}</span>
          <i v-if="entry.url" class="pi pi-external-link" />
        </a>
      </div>

      <div class="toolbar-actions">
        <Button
          v-if="groupedSections.length > 1"
          :label="allExpanded ? 'Collapse all' : 'Expand all'"
          :icon="allExpanded ? 'pi pi-angle-double-up' : 'pi pi-angle-double-down'"
          size="small"
          text
          @click="toggleExpandAll"
        />
      </div>
    </div>

    <!-- Loading State -->
    <div v-if="loading && !allEntries.length">
      <StateBlock
        state="loading"
        title="Loading Economic Data"
        message="Fetching and parsing SBP statistical indexes..."
      />
    </div>

    <!-- Error State -->
    <div v-else-if="error">
      <StateBlock
        state="error"
        title="Connection Error"
        :message="error"
        action-label="Retry"
        @action="fetchEntries(true)"
      />
    </div>

    <!-- Empty State -->
    <div v-else-if="!allEntries.length">
      <StateBlock
        state="empty"
        title="No Economic Data Available"
        message="The statistical index cache is empty."
        action-label="Reload"
        @action="fetchEntries(true)"
      />
    </div>

    <!-- Filtered Empty State -->
    <div v-else-if="!filteredEntries.length">
      <StateBlock
        state="empty"
        title="No Matching Entries"
        message="Try adjusting your filter text to find what you are looking for."
        action-label="Clear Filter"
        @action="searchQuery = ''"
      />
    </div>

    <!-- Main Content -->
    <div v-else class="eco-data-content">
      <div class="accordion-container">
        <Accordion v-model:value="activeSections" multiple class="section-accordion">
          <AccordionPanel
            v-for="section in groupedSections"
            :key="section.name"
            :value="section.name"
          >
            <AccordionHeader>
              <div class="flex items-center justify-between w-full pr-4">
                <span class="font-semibold text-base md:text-lg text-color">{{ section.name }}</span>
                <Tag :value="`${section.totalCount} items`" severity="secondary" class="ml-auto text-xs" />
              </div>
            </AccordionHeader>
            <AccordionContent>
              <div v-if="section.entries.length" class="table-shell mb-4">
                <EcoDataTable
                  :entries="section.entries"
                  @preview="openPdfPreview"
                  @summary="openSummary"
                />
              </div>

              <div v-if="section.subsections.length" class="subsection-container space-y-4">
                <Accordion
                  v-model:value="activeSubsectionIndexes[section.name]"
                  multiple
                  class="subsection-accordion"
                >
                  <AccordionPanel
                    v-for="sub in section.subsections"
                    :key="sub.name"
                    :value="sub.name"
                  >
                    <AccordionHeader>
                      <div class="flex items-center justify-between w-full pr-4">
                        <span class="font-semibold text-sm md:text-base text-color">{{ sub.name }}</span>
                        <Tag :value="`${sub.entries.length} items`" severity="secondary" class="ml-auto text-xs" />
                      </div>
                    </AccordionHeader>
                    <AccordionContent>
                      <div class="table-shell">
                        <EcoDataTable
                          :entries="sub.entries"
                          @preview="openPdfPreview"
                          @summary="openSummary"
                        />
                      </div>
                    </AccordionContent>
                  </AccordionPanel>
                </Accordion>
              </div>
            </AccordionContent>
          </AccordionPanel>
        </Accordion>
      </div>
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
.eco-releases-title {
  margin: 0;
  font-size: var(--sbp-fs-title);
  font-weight: 600;
}

.eco-data-toolbar {
  display: grid;
  grid-template-columns: minmax(25rem, 1.35fr) minmax(0, 3fr) auto;
  align-items: center;
  gap: 0.5rem;
}

/* Pinned to the last track. Auto-placed, it slid into the 3fr quick-links track
   whenever there were no quick links and stretched ~900px wide. */
.toolbar-actions {
  grid-column: -2 / -1;
  display: inline-flex;
  align-items: center;
  gap: 0.35rem;
}

.eco-data-search {
  position: relative;
  display: flex;
  align-items: center;
}

.eco-data-search > .pi-search {
  position: absolute;
  z-index: 1;
  left: 0.75rem;
  color: var(--sbp-muted);
  pointer-events: none;
}

.eco-data-search :deep(.p-inputtext) {
  width: 100%;
  padding-left: 2.25rem;
  padding-right: 2.4rem;
}

.eco-data-search :deep(.p-button) {
  position: absolute;
  right: 0.15rem;
}

.toolbar-quick-links {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 0.35rem;
  min-width: 0;
}

.toolbar-quick-link {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 0.35rem;
  min-width: 0;
  min-height: 2.65rem;
  padding: 0.4rem 0.55rem;
  border: 1px solid var(--sbp-border);
  border-radius: var(--sbp-radius);
  background: var(--sbp-surface);
  color: var(--sbp-text);
  font-size: var(--sbp-fs-sm);
  font-weight: 600;
  line-height: 1.15;
  transition: border-color 0.15s ease, background 0.15s ease;
}

.toolbar-quick-link span {
  overflow: hidden;
  text-overflow: ellipsis;
}

.toolbar-quick-link .pi {
  color: var(--sbp-green-text);
  font-size: var(--sbp-fs-meta);
  flex: 0 0 auto;
}

.toolbar-quick-link:hover {
  border-color: var(--sbp-green);
  background: color-mix(in srgb, var(--sbp-green) 6%, var(--sbp-surface));
}

.toolbar-quick-link.is-disabled {
  pointer-events: none;
  color: var(--sbp-muted);
}

.eco-data-content {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 0.5rem;
}

.eco-data-view :deep(.p-accordionheader) {
  min-height: 0;
  padding: 0.42rem 0.6rem;
}

.eco-data-view :deep(.p-accordioncontent-content) {
  padding: 0.35rem 0.45rem 0.45rem;
}

.section-accordion > :deep(.p-accordionpanel > .p-accordionheader) {
  border: 1px solid color-mix(in srgb, var(--sbp-green) 28%, var(--sbp-border));
  background: color-mix(in srgb, var(--sbp-green) 10%, var(--sbp-surface));
}

.section-accordion > :deep(.p-accordionpanel > .p-accordionheader:hover) {
  background: color-mix(in srgb, var(--sbp-green) 15%, var(--sbp-surface));
}

.subsection-accordion > :deep(.p-accordionpanel > .p-accordionheader) {
  border: 1px solid var(--sbp-border);
  background: color-mix(in srgb, var(--sbp-green) 5%, var(--sbp-surface));
}

.eco-data-view :deep(.p-tag) {
  padding: 0.15rem 0.38rem;
  font-size: var(--sbp-fs-meta);
}

.eco-data-view :deep(.p-button-sm) {
  padding: 0.28rem 0.48rem;
  font-size: var(--sbp-fs-meta);
}

.eco-data-view .table-shell {
  border-radius: var(--sbp-radius);
}

.eco-data-view .subsection-container {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 0.35rem;
}

.summary-body {
  max-height: 60vh;
  overflow-y: auto;
  line-height: 1.6;
}

@media (max-width: 760px) {
  .eco-data-toolbar {
    grid-template-columns: 1fr auto;
  }

  .toolbar-quick-links {
    grid-column: 1 / -1;
    grid-row: 2;
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}
</style>
