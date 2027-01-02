<script setup lang="ts">
import { computed, defineAsyncComponent, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { useToast } from 'primevue/usetoast'
import Button from 'primevue/button'
import Dialog from 'primevue/dialog'
import Menu from 'primevue/menu'
import type { MenuItem } from 'primevue/menuitem'
import Message from 'primevue/message'
import Popover from 'primevue/popover'
import ProgressSpinner from 'primevue/progressspinner'
import {
  buildDocumentContentUrl,
  getCircularDetail,
  getCircularSource,
  downloadChecklistExcel,
  refreshCircular as refreshCircularSource,
  startCircularGeneration,
  type CircularDetail,
  type CircularAttachment,
  type GenerationAction,
  type GenerationFeature,
  type CircularSourceContent,
  type LawSummary,
} from '@/lib/api'
import { useResizablePane } from '@/lib/useResizablePane'
import { circularStanding, standingLabel } from '@/lib/circularStatus'
import { displayTitle } from '@/lib/displayTitle'
import { machineReadNote } from '@/lib/machineRead'
import { formatLongDate } from '@/lib/formatDate'
import { splitEntities } from '@/lib/keyFigures'
import { useAiGeneration } from '@/lib/useAiGeneration'
import { ADMIN_ONLY_EMPTY_HINT, adminOnlyHint, adminOnlyLabel } from '@/lib/adminOnly'
import { useCurrentUser } from '@/lib/useCurrentUser'
import KeyFigures from '@/components/KeyFigures.vue'
import LineageTimeline from '@/components/LineageTimeline.vue'
import RegulatoryValueList from '@/components/RegulatoryValueList.vue'

// It drags marked + DOMPurify (84 KB) in behind it, and most circulars have no summary, so
// the parser is fetched only for one that does.
const SummarySection = defineAsyncComponent(() => import('@/components/SummarySection.vue'))
const PdfPreviewDialog = defineAsyncComponent(() => import('@/components/PdfPreviewDialog.vue'))
const CircularGraph = defineAsyncComponent(() => import('@/components/CircularGraph.vue'))
const ConsolidatedView = defineAsyncComponent(() => import('@/components/ConsolidatedView.vue'))

type PreviewAttachment = Pick<CircularAttachment, 'id' | 'filename' | 'file_type'>

const props = defineProps<{ id: string, isPinned: boolean, pinPending: boolean }>()
const emit = defineEmits<{ close: [], 'toggle-pin': [] }>()
const router = useRouter()
const toast = useToast()
// Generation and re-fetching write the shared corpus, so the server allows them only to
// an admin. The controls stay on the page for everyone and say why they are inert.
const { isAdmin, load: loadCurrentUser } = useCurrentUser()

const circular = ref<CircularDetail | null>(null)
const source = ref<CircularSourceContent | null>(null)
const loading = ref(false)
const sourceLoading = ref(false)
const errorMessage = ref('')
const sourceError = ref('')
const refreshingSource = ref(false)
const exportingChecklist = ref(false)
const pdfDialogVisible = ref(false)
const attachmentDialogVisible = ref(false)
const selectedAttachment = ref<PreviewAttachment | null>(null)
const generationPopover = ref<InstanceType<typeof Popover> | null>(null)
const graphVisible = ref(false)
const consolidatedVisible = ref(false)
const graphFocusLabel = ref<string | null>(null)
watch(graphVisible, visible => { if (visible) graphFocusLabel.value = null })
const graphHeader = computed(
  () => `Related — ${graphFocusLabel.value || circular.value?.reference || displayTitle(circular.value?.title) || ''}`,
)
const moreMenu = ref<InstanceType<typeof Menu> | null>(null)
const moreMenuOpen = ref(false)
let moreButton: HTMLElement | null = null
const detailTab = ref<'document' | 'details'>('document')
const detailRail = useResizablePane('sbp:detailRailWidth', 336, 240, 480, { reverse: true })
const DETAILS_OPEN_KEY = 'sbp:detailRailOpen'
const detailsOpen = ref(localStorage.getItem(DETAILS_OPEN_KEY) !== 'false')

function toggleDetails() {
  detailsOpen.value = !detailsOpen.value
  localStorage.setItem(DETAILS_OPEN_KEY, String(detailsOpen.value))
}

let loadController: AbortController | null = null
let loadEpoch = 0

const generationFeatures: Array<{ feature: GenerationFeature; label: string; icon: string }> = [
  { feature: 'summary', label: 'Summary', icon: 'pi pi-align-left' },
  { feature: 'tags', label: 'Tags', icon: 'pi pi-tags' },
  { feature: 'checklist', label: 'Checklist', icon: 'pi pi-list-check' },
  { feature: 'relationships', label: 'Relationships', icon: 'pi pi-share-alt' },
  { feature: 'entities', label: 'Regulatory Values', icon: 'pi pi-percentage' },
]

const values = computed(() => splitEntities(circular.value?.entities ?? []))

const headerFacts = computed(() => {
  const { reference, department, date } = circular.value ?? {}
  // "BPRD Circular No. 05 of 2024" already names its department; an older one may not.
  const named = department && reference?.startsWith(department)
  return [reference, named ? '' : department, formatLongDate(date)].filter(Boolean).join(' · ')
})

const sourceUrl = computed(() => source.value?.url || circular.value?.url || '')
const sourceWebsiteUrl = computed(() => source.value?.original_url || circular.value?.url || source.value?.url || '')
const isPdf = computed(() => source.value?.type === 'pdf' || sourceUrl.value.toLowerCase().split('?', 1)[0].endsWith('.pdf'))

const CONSOLIDATION_RELATION_TYPES = new Set(['amends', 'adds_to'])

function openRelationship(id?: string | null) {
  if (!id) return
  void router.push({ path: `/circulars/${id}`, query: router.currentRoute.value.query })
}

/** Into the laws corpus, not the circulars list — a different destination entirely. */
function openRegulation(id: string) {
  void router.push(`/laws/${encodeURIComponent(id)}`)
}

/** Some parts are titled with their own label ("NBFCs"); prefixing it reads as a stutter. */
function regulationPartLabel(document: LawSummary): string {
  const label = document.part_label
  return !label || label === document.display_title ? '' : label
}

const scanNotes = computed(() => (circular.value?.attachments ?? [])
  .filter((item) => item.machine_read_pages.length)
  .map((item) => machineReadNote(item.machine_read_pages, item.filename)))

function openAttachment(attachment: PreviewAttachment) {
  if (attachment.file_type?.toLowerCase() === 'pdf') {
    selectedAttachment.value = attachment
    attachmentDialogVisible.value = true
    return
  }
  window.open(buildDocumentContentUrl(attachment.id), '_blank', 'noopener,noreferrer')
}

function handleSourceClick(event: MouseEvent) {
  const target = event.target instanceof Element ? event.target.closest<HTMLAnchorElement>('a[data-document-link="true"]') : null
  if (!target) return
  event.preventDefault()
  const href = target.getAttribute('href') || '/'
  if (href.startsWith('/documents/open')) {
    const id = new URL(href, window.location.origin).searchParams.get('id')
    const attachment = circular.value?.attachments.find((item) => item.id === id)
    if (attachment) {
      openAttachment(attachment)
    } else if (id) {
      openAttachment({
        id,
        filename: target.textContent?.trim() || 'Attachment',
        file_type: target.dataset.documentKind?.toLowerCase() || null,
      })
    }
    return
  }
  void router.push(href)
}

function handoffToChat() {
  void router.push({ path: '/chat', query: { circular_ids: props.id } })
}

function hasGenerated(feature: GenerationFeature): boolean {
  return Boolean(circular.value?.generation?.[feature])
}

function generationLabel(feature: GenerationFeature, label: string): string {
  return `${hasGenerated(feature) ? 'Regenerate' : 'Generate'} ${label}`
}

/**
 * What "Generate All" covers on the backend. The checklist is the priciest feature — one
 * model call per chunk — so `all` skips it and it is generated on request instead.
 */
const BULK_FEATURES: GenerationFeature[] = generationFeatures
  .map(({ feature }) => feature)
  .filter((feature) => feature !== 'checklist')

const allGenerated = computed(() => BULK_FEATURES.every((feature) => hasGenerated(feature)))
const hasRelationships = computed(() =>
  Boolean(circular.value?.relationships.outgoing.length || circular.value?.relationships.incoming.length),
)
const hasConsolidationChain = computed(() => {
  const relationships = circular.value?.relationships
  if (!relationships) return false
  return (
    relationships.outgoing.some((relation) => CONSOLIDATION_RELATION_TYPES.has(relation.type) && relation.target?.id) ||
    relationships.incoming.some((relation) => CONSOLIDATION_RELATION_TYPES.has(relation.type) && relation.source?.id)
  )
})
const hasIntelligence = computed(() =>
  Boolean(
    circular.value?.summary ||
      hasRelationships.value ||
      circular.value?.entities?.length ||
      circular.value?.tags?.length ||
      // Regulations cited are deterministic — URL scans and SBP's own listing, no model
      // involved — so a circular with no AI pass must still show them rather than fall
      // through to "No AI analysis yet". Attachments are in here for the same reason.
      circular.value?.regulations.length ||
      circular.value?.attachments.length,
  ),
)

function navigateFromGraph(id: string) {
  graphVisible.value = false
  void router.push({ path: `/circulars/${id}`, query: router.currentRoute.value.query })
}

function navigateFromConsolidated(id: string) {
  consolidatedVisible.value = false
  void router.push({ path: `/circulars/${id}`, query: router.currentRoute.value.query })
}

async function refreshCircular() {
  circular.value = await getCircularDetail(props.id, { force: true })
}

const { activeJob, generate: startGeneration, stop: stopPolling } = useAiGeneration({
  start: (feature) => startCircularGeneration(props.id, feature as GenerationAction),
  refresh: refreshCircular,
  subject: 'circular',
})

const moreItems = computed<MenuItem[]>(() => [
  {
    label: 'View on SBP website',
    icon: 'pi pi-external-link',
    url: sourceWebsiteUrl.value,
    target: '_blank',
    visible: Boolean(sourceWebsiteUrl.value),
  },
  {
    label: 'Relationship graph',
    icon: 'pi pi-sitemap',
    visible: hasRelationships.value,
    command: () => { graphVisible.value = true },
  },
  {
    label: 'Consolidated view',
    icon: 'pi pi-history',
    visible: hasConsolidationChain.value,
    command: () => { consolidatedVisible.value = true },
  },
  {
    label: 'Checklist in Excel',
    icon: 'pi pi-file-excel',
    visible: Boolean(circular.value?.compliance_checklist),
    disabled: exportingChecklist.value,
    command: () => void exportChecklist(),
  },
  { separator: true },
  {
    label: isAdmin.value ? 'Refresh from SBP' : adminOnlyLabel('Refresh from SBP'),
    icon: 'pi pi-refresh',
    disabled: !isAdmin.value || refreshingSource.value,
    command: () => void refreshFromSbp(),
  },
  {
    label: isAdmin.value ? 'Generate AI analysis' : adminOnlyLabel('Generate AI analysis'),
    icon: 'pi pi-sparkles',
    disabled: !isAdmin.value,
    // After this click has finished: the popover closes on any click outside itself, and
    // the one that chose this item is still on its way up the document.
    command: ({ originalEvent }) => {
      window.setTimeout(() => generationPopover.value?.show(originalEvent, moreButton))
    },
  },
])

function toggleMore(event: MouseEvent) {
  moreButton = event.currentTarget as HTMLElement
  moreMenu.value?.toggle(event)
}

function generate(feature: GenerationAction) {
  generationPopover.value?.hide()
  void startGeneration(feature)
}

async function loadCircular(force = false) {
  loadController?.abort()
  const controller = new AbortController()
  loadController = controller
  const epoch = ++loadEpoch
  const targetId = props.id

  stopPolling()
  activeJob.value = null
  consolidatedVisible.value = false
  detailTab.value = 'document'
  loading.value = true
  sourceLoading.value = true
  errorMessage.value = ''
  sourceError.value = ''
  // Another circular's letter must never sit under this one's title, nor its PDF behind
  // this one's preview button.
  if (circular.value?.id !== targetId) source.value = null

  // Fire both reads in parallel. `/detail` finishes in ~2 ms and carries the header,
  // metadata, summary, relationships, values, and attachments, so the user sees the
  // circular immediately while `/source` arrives on its own schedule. The letter waits for
  // the header, never the other way round, so the two always belong to the same circular.
  const detailPromise = getCircularDetail(targetId, { signal: controller.signal, force })
    .then((detail) => {
      if (epoch !== loadEpoch || controller.signal.aborted) return
      circular.value = detail
      loading.value = false
    })
    .catch((reason) => {
      if (epoch !== loadEpoch || controller.signal.aborted) return
      circular.value = null
      source.value = null
      errorMessage.value = reason instanceof Error
        ? reason.message
        : 'Unable to load circular detail.'
      loading.value = false
    })

  const sourcePromise = getCircularSource(targetId, { signal: controller.signal, force })
    .then(async (sourceContent) => {
      await detailPromise
      if (epoch !== loadEpoch || controller.signal.aborted) return
      source.value = sourceContent
      sourceError.value = sourceContent.error || ''
      sourceLoading.value = false
    })
    .catch(async (reason) => {
      await detailPromise
      if (epoch !== loadEpoch || controller.signal.aborted) return
      source.value = null
      sourceError.value = reason instanceof Error
        ? reason.message
        : 'Unable to load circular source.'
      sourceLoading.value = false
    })

  await Promise.all([detailPromise, sourcePromise])
}

async function refreshFromSbp() {
  refreshingSource.value = true
  try {
    await refreshCircularSource(props.id)
    await loadCircular(true)
    toast.add({ severity: 'success', summary: 'Circular refreshed', detail: 'The local copy was updated from SBP.', life: 3500 })
  } catch (error) {
    toast.add({ severity: 'error', summary: 'Refresh failed', detail: error instanceof Error ? error.message : 'Unable to refresh the circular.', life: 6000 })
  } finally {
    refreshingSource.value = false
  }
}

async function exportChecklist() {
  if (!circular.value?.compliance_checklist) return
  exportingChecklist.value = true
  try {
    await downloadChecklistExcel(circular.value.id, circular.value.reference)
  } catch (error) {
    toast.add({ severity: 'error', summary: 'Export failed', detail: error instanceof Error ? error.message : 'Unable to export the checklist.', life: 5000 })
  } finally {
    exportingChecklist.value = false
  }
}

onMounted(() => {
  // Deduplicated at the composable, so this costs nothing when the sidebar already
  // loaded it — but a deep link straight to a circular must not race it.
  void loadCurrentUser()
  void loadCircular()
})
onBeforeUnmount(() => {
  loadController?.abort()
})
watch(() => props.id, () => void loadCircular())
</script>

<template>
  <aside class="circular-detail-pane" aria-label="Circular detail">
    <div v-if="loading && !circular" class="preview-loading compact-loading">
      <ProgressSpinner aria-label="Loading circular detail" />
      <span>Loading circular</span>
    </div>

    <Message v-else-if="errorMessage && !circular" severity="error" :closable="false">{{ errorMessage }}</Message>

    <div v-else-if="circular" class="detail-pane-layout" :class="{ 'is-loading': loading }">
      <header class="doc-header">
        <div class="doc-heading">
          <p class="doc-meta">
            <span
              v-if="circular.status"
              class="status-chip"
              :class="`status-${circularStanding(circular.status)}`"
            >{{ standingLabel(circular.status) }}</span>
            <span>{{ headerFacts }}</span>
          </p>
          <h1>{{ displayTitle(circular.title) }}</h1>
        </div>

        <div class="doc-actions">
          <!-- Phone only: on that tier the detail replaces the results list rather
               than sitting under it, so leaving is "back", not "close". The X is
               hidden there and this takes its place; both clear the selection. -->
          <button type="button" class="detail-back" aria-label="Back to results" @click="emit('close')">
            <i class="pi pi-arrow-left" />
            <span>Results</span>
          </button>
          <Button class="doc-ask" label="Ask" icon="pi pi-comments" title="Ask about this circular" @click="handoffToChat" />
          <Button
            :label="isPinned ? 'Pinned' : 'Pin'"
            :icon="isPinned ? 'pi pi-bookmark-fill' : 'pi pi-bookmark'"
            outlined
            severity="secondary"
            :loading="pinPending"
            :aria-pressed="isPinned"
            :title="isPinned ? 'Unpin circular' : 'Pin circular'"
            @click="emit('toggle-pin')"
          />
          <Button v-if="isPdf" label="PDF" icon="pi pi-file-pdf" outlined severity="secondary" title="Preview PDF" @click="pdfDialogVisible = true" />
          <Button
            class="doc-details-toggle"
            label="Details"
            outlined
            severity="secondary"
            :aria-pressed="detailsOpen"
            :title="detailsOpen ? 'Hide the details panel' : 'Show the details panel'"
            @click="toggleDetails"
          />
          <Button
            icon="pi pi-ellipsis-h"
            outlined
            severity="secondary"
            class="doc-more"
            :loading="refreshingSource || exportingChecklist"
            aria-label="More actions"
            title="More actions"
            aria-haspopup="menu"
            :aria-expanded="moreMenuOpen"
            @click="toggleMore"
          />
          <Menu ref="moreMenu" :model="moreItems" popup @show="moreMenuOpen = true" @hide="moreMenuOpen = false" />
          <Button icon="pi pi-times" text severity="secondary" class="detail-close" aria-label="Close circular" title="Close" @click="emit('close')" />
        </div>

        <div v-if="activeJob" class="generation-progress" role="status">
          <i class="pi pi-sparkles" />
          Generating {{ activeJob.feature === 'all' ? 'all AI analysis' : activeJob.feature }} in the background
          <span v-if="activeJob.progress_total">
            <!-- Checklist and entity progress both count LLM calls, not units of text:
                 blocks are packed into as few calls as the context window allows. -->
            ({{ activeJob.progress_completed }}/{{ activeJob.progress_total }}
            {{ activeJob.feature === 'consolidation' ? 'circulars' : 'steps' }})
          </span>
        </div>
      </header>

      <Popover ref="generationPopover" class="generation-popover">
        <div class="generation-menu">
          <span class="generation-menu-title">AI analysis</span>
          <Button
            v-for="item in generationFeatures"
            :key="item.feature"
            :icon="item.icon"
            :label="generationLabel(item.feature, item.label)"
            text
            size="small"
            :disabled="Boolean(activeJob)"
            @click="generate(item.feature)"
          />
          <template v-if="hasConsolidationChain">
            <div class="generation-menu-divider" />
            <Button
              icon="pi pi-history"
              label="Generate Consolidated View"
              text
              size="small"
              :disabled="Boolean(activeJob)"
              @click="generate('consolidation')"
            />
          </template>
          <div class="generation-menu-divider" />
          <Button
            icon="pi pi-sparkles"
            :label="allGenerated ? 'Regenerate All' : 'Generate All'"
            size="small"
            :disabled="Boolean(activeJob)"
            @click="generate('all')"
          />
        </div>
      </Popover>

      <div v-if="hasIntelligence" class="detail-tabbar" role="tablist" aria-label="Detail view">
        <button
          type="button"
          role="tab"
          :aria-selected="detailTab === 'document'"
          :class="{ active: detailTab === 'document' }"
          @click="detailTab = 'document'"
        >
          Letter
        </button>
        <button
          type="button"
          role="tab"
          :aria-selected="detailTab === 'details'"
          :class="{ active: detailTab === 'details' }"
          @click="detailTab = 'details'"
        >
          Details
        </button>
      </div>

      <div class="detail-body" :class="{ 'details-hidden': !detailsOpen }" :data-tab="detailTab" :style="{ '--detail-rail-width': `${detailRail.size.value}px` }">
        <div class="detail-main">
          <section
            v-if="sourceLoading || sourceError || (source?.type === 'html' && source.content) || isPdf"
            class="source-section"
            :class="{ 'is-loading': sourceLoading && Boolean(source) }"
          >
            <Message v-if="sourceError" severity="warn" :closable="false">{{ sourceError }}</Message>
            <div v-if="sourceLoading && !source" class="preview-loading compact-loading"><ProgressSpinner /><span>Loading source</span></div>
            <div v-else-if="source?.type === 'html' && source.content" class="source-frame">
              <div class="sbp-source-content" v-html="source.content" @click="handleSourceClick" />
            </div>
            <button v-else-if="isPdf" type="button" class="pdf-source-compact" @click="pdfDialogVisible = true">
              <i class="pi pi-file-pdf" /><span><strong>PDF source</strong><small>Open the document preview</small></span><i class="pi pi-angle-right" />
            </button>
          </section>
          <div v-else class="detail-source-empty">
            <i class="pi pi-file-o" />
            <span>No source content available for this circular.</span>
          </div>
        </div>

        <div
          class="pane-resizer detail-resizer"
          role="separator"
          aria-orientation="vertical"
          aria-label="Resize details panel"
          :class="{ resizing: detailRail.resizing.value }"
          @pointerdown="detailRail.startDrag"
          @dblclick="detailRail.resetToDefault"
        />

        <aside class="detail-rail" aria-label="Circular details">
          <template v-if="hasIntelligence">
          <KeyFigures
            v-if="values.figures.length || values.dates.length"
            :figures="values.figures"
            :dates="values.dates"
          />

          <SummarySection v-if="circular.summary" :summary="circular.summary" label="In short" default-open />

          <section v-if="hasRelationships" class="detail-section">
            <h2>Related circulars</h2>
            <LineageTimeline :circular="circular" @select="openRelationship" />
          </section>

          <!-- The reverse of a law's "cited by": circular first, regulation second, which
               is the direction people actually read. -->
          <section v-if="circular.regulations.length" class="detail-section">
            <h2>Regulations cited</h2>
            <ul class="regulation-list">
              <li v-for="link in circular.regulations" :key="link.document.id">
                <button
                  type="button"
                  class="regulation-item"
                  @click="openRegulation(link.document.id)"
                >
                  <!-- A part never appears without its container. -->
                  <span v-if="link.document.parent_title" class="regulation-crumb">
                    {{ displayTitle(link.document.parent_title) }}
                  </span>
                  <span class="regulation-title">
                    <span v-if="regulationPartLabel(link.document)" class="regulation-part">
                      {{ regulationPartLabel(link.document) }}
                    </span>
                    {{ displayTitle(link.document.display_title) }}
                  </span>
                  <span class="regulation-type">{{ link.document.doc_type || 'document' }}</span>
                </button>
              </li>
            </ul>
          </section>

          <RegulatoryValueList :entities="values.rest" />

          <section v-if="circular.attachments.length" class="detail-section">
            <h2>Documents</h2>
            <ul class="document-list">
              <li v-for="attachment in circular.attachments" :key="attachment.id">
                <button type="button" @click="openAttachment(attachment)">
                  <i :class="attachment.file_type === 'pdf' ? 'pi pi-file-pdf' : 'pi pi-file'" />
                  <span>{{ attachment.filename }}</span>
                </button>
              </li>
            </ul>
            <p v-for="line in scanNotes" :key="line" class="scan-note">{{ line }}</p>
          </section>

          <section v-if="circular.tags?.length" class="detail-section">
            <h2>Tags</h2>
            <p class="tag-line">{{ circular.tags.join(', ') }}</p>
          </section>
          </template>

          <div v-else class="detail-rail-empty">
            <i class="pi pi-sparkles" />
            <p class="detail-rail-empty-title">No AI analysis yet</p>
            <p class="detail-rail-empty-text">
              A summary, tags, relationships, and regulatory values can be generated for
              this circular.
              <template v-if="!isAdmin">{{ ADMIN_ONLY_EMPTY_HINT }}</template>
            </p>
            <span class="admin-gate" :title="isAdmin ? '' : adminOnlyHint('AI analysis')">
              <Button
                icon="pi pi-sparkles"
                label="Generate analysis"
                size="small"
                :loading="Boolean(activeJob)"
                :disabled="!isAdmin"
                @click="generate('all')"
              />
            </span>
          </div>
        </aside>
      </div>
    </div>

    <PdfPreviewDialog
      v-if="pdfDialogVisible && isPdf"
      v-model:visible="pdfDialogVisible"
      :title="displayTitle(circular?.title) || 'Circular'"
      :url="sourceUrl"
    />
    <PdfPreviewDialog
      v-if="attachmentDialogVisible && selectedAttachment"
      v-model:visible="attachmentDialogVisible"
      :title="selectedAttachment.filename"
      :document-id="selectedAttachment.id"
    />

    <Dialog
      v-if="circular"
      v-model:visible="graphVisible"
      :header="graphHeader"
      modal
      :style="{ width: '90vw', maxWidth: '1100px', height: '75vh' }"
      :content-style="{ height: 'calc(75vh - 60px)', padding: 0 }"
      :draggable="false"
    >
      <CircularGraph :circular="circular" @navigate="navigateFromGraph" @focuschange="graphFocusLabel = $event" />
    </Dialog>

    <Dialog
      v-if="circular"
      v-model:visible="consolidatedVisible"
      :header="`Consolidated view — ${circular.reference || displayTitle(circular.title)}`"
      modal
      :style="{ width: '90vw', maxWidth: '900px', height: '80vh' }"
      :content-style="{ height: 'calc(80vh - 60px)', padding: 0 }"
      :draggable="false"
    >
      <ConsolidatedView :circular-id="circular.id" @navigate="navigateFromConsolidated" />
    </Dialog>
  </aside>
</template>

<style scoped>
.circular-detail-pane {
  background: var(--sbp-bg);
}

/* ---- Header ---- */
.doc-header {
  display: flex;
  flex: 0 0 auto;
  flex-wrap: wrap;
  align-items: flex-start;
  justify-content: space-between;
  gap: 0.75rem 1.5rem;
  padding: 1.15rem 1.75rem 1.1rem;
  border-bottom: 1px solid var(--sbp-border);
  background: var(--sbp-surface);
}

.doc-heading {
  display: grid;
  flex: 1 1 22rem;
  gap: 0.45rem;
  min-width: 0;
}

.doc-meta {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.25rem 0.7rem;
  margin: 0;
  color: var(--sbp-muted);
  font-size: var(--sbp-fs-meta);
  font-variant-numeric: tabular-nums;
}

.doc-heading h1 {
  margin: 0;
  overflow-wrap: anywhere;
  font-family: var(--sbp-font-serif);
  font-size: 1.75rem;
  font-weight: 600;
  line-height: 1.2;
  text-wrap: balance;
}

.doc-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 0.4rem;
}

.doc-actions .p-button {
  min-height: 2.35rem;
}

.doc-actions .p-button.p-button-outlined {
  border-color: var(--sbp-border);
  color: var(--sbp-text);
}

.doc-actions .p-button.p-button-outlined[aria-pressed='true'] {
  background: color-mix(in srgb, var(--sbp-green) 10%, var(--sbp-surface));
}

.doc-actions .p-button.p-button-icon-only {
  width: 2.35rem !important;
  height: 2.35rem !important;
  border-radius: var(--sbp-radius);
}

.generation-progress {
  flex: 1 1 100%;
}

/* ---- Letter / Details tabs, for a pane too narrow for both ---- */
.detail-tabbar {
  gap: 0;
  padding: 0;
}

.detail-tabbar button {
  min-height: 2.75rem;
  border: 0;
  border-bottom: 3px solid transparent;
  border-radius: 0;
  background: none;
  font: inherit;
  font-size: var(--sbp-fs-body);
  font-weight: 600;
}

.detail-tabbar button.active {
  border-bottom-color: var(--sbp-green-text);
  background: none;
  color: var(--sbp-text);
}

/* ---- Letter ---- */
.source-section {
  padding: 1.5rem 1.75rem;
  background: none;
}

.source-section .source-frame {
  max-width: 46rem;
  margin-inline: auto;
  border: 0;
  border-radius: 0.75rem;
  background: var(--sbp-surface);
  box-shadow: var(--sbp-shadow-paper);
}

.source-section .sbp-source-content {
  max-width: none;
  padding: 2.5rem clamp(1.25rem, 6cqw, 3rem) 2rem;
  line-height: 1.62;
}

.pdf-source-compact {
  max-width: 46rem;
  margin-inline: auto;
  padding: 1rem 1.1rem;
  border: 0;
  border-radius: 0.75rem;
  background: var(--sbp-surface);
  box-shadow: var(--sbp-shadow-paper);
  font: inherit;
}

/* ---- Details ---- */
.detail-body.details-hidden {
  grid-template-columns: minmax(0, 1fr);
}

.detail-body.details-hidden .detail-rail,
.detail-body.details-hidden .detail-resizer {
  display: none;
}

.detail-resizer:not(:hover, .resizing) {
  background: none;
}

.detail-rail {
  gap: 1.5rem;
  padding: 1.5rem 1.5rem 2rem 1rem;
  border: 0;
  font-size: var(--sbp-fs-sm);
}

.detail-rail > :deep(*) {
  flex: 0 0 auto;
}

.detail-rail > .detail-rail-empty {
  flex: 1 1 auto;
}

.detail-rail :deep(.detail-section) {
  gap: 0.6rem;
  padding: 0;
  border: 0;
}

.detail-rail :deep(.detail-section h2) {
  color: var(--sbp-text);
  font-size: var(--sbp-fs-body);
  font-weight: 600;
  letter-spacing: 0;
  text-transform: none;
}

.detail-rail :deep(.section-icon) {
  display: none;
}

.detail-rail :deep(.detail-copy) {
  font-size: var(--sbp-fs-sm);
  line-height: 1.5;
}

.scan-note,
.tag-line {
  color: var(--sbp-muted);
  font-size: var(--sbp-fs-meta);
  line-height: 1.5;
}

.regulation-list,
.document-list {
  display: grid;
  gap: 0.1rem;
  margin: 0 -0.5rem;
  padding: 0;
  list-style: none;
}

.regulation-item,
.document-list button {
  display: block;
  width: 100%;
  padding: 0.4rem 0.5rem;
  border: 0;
  border-radius: var(--sbp-radius);
  color: inherit;
  background: none;
  font: inherit;
  line-height: 1.4;
  text-align: left;
  overflow-wrap: anywhere;
  cursor: pointer;
}

.document-list button {
  display: flex;
  gap: 0.55rem;
  align-items: baseline;
}

.document-list i {
  color: var(--sbp-muted);
  font-size: var(--sbp-fs-sm);
}

.regulation-item:hover,
.document-list button:hover {
  background: color-mix(in srgb, var(--sbp-green) 9%, var(--sbp-bg));
}

.regulation-title {
  display: block;
}

.regulation-crumb,
.regulation-type {
  display: block;
  color: var(--sbp-muted);
  font-size: var(--sbp-fs-meta);
}

.regulation-type::first-letter {
  text-transform: uppercase;
}

.regulation-part {
  color: var(--sbp-muted);
  font-variant-numeric: tabular-nums;
}

@container detail-pane (max-width: 860px) {
  .doc-header {
    padding: 0.9rem 1.15rem;
  }

  .doc-heading h1 {
    font-size: 1.5rem;
  }

  .doc-details-toggle {
    display: none;
  }

  .source-section {
    padding: 1rem;
  }

  .source-section .sbp-source-content {
    padding-block: 1.5rem;
  }

  /* The toggle is out of reach here and the tabs take over, so a panel hidden on a wide
     screen must still open from its tab. */
  .detail-body.details-hidden[data-tab='details'] .detail-rail {
    display: flex;
  }

  .detail-rail {
    padding: 1rem;
  }
}

@media (max-width: 768px) and (min-height: 480px) {
  .circular-detail-pane {
    position: relative;
  }

  .doc-header {
    flex-direction: column-reverse;
    flex-wrap: nowrap;
    gap: 0.2rem;
    padding: 0.2rem 1rem 0.75rem;
  }

  .doc-heading {
    flex: 0 0 auto;
  }

  .doc-heading h1 {
    font-size: 1.375rem;
  }

  .doc-actions {
    flex-wrap: nowrap;
    align-items: center;
    width: 100%;
  }

  .doc-actions .detail-back {
    margin-right: auto;
  }

  .doc-actions .detail-close {
    display: none;
  }

  .doc-actions .p-button.p-button-outlined {
    min-height: 2.75rem;
    border-color: transparent;
  }

  /* The one action worth a thumb: always in reach, whichever tab is open. */
  .doc-actions .doc-ask {
    position: absolute;
    right: 1rem;
    bottom: 1rem;
    z-index: 2;
    min-height: 3rem;
    padding-inline: 1.15rem;
    border-radius: var(--sbp-radius-pill);
    box-shadow: var(--sbp-shadow-md);
  }

  .detail-main,
  .detail-rail {
    padding-bottom: 5rem;
  }
}
</style>
