<script setup lang="ts">
/**
 * One law, open: its text or its file, and what is known about it beside it.
 *
 * The same reader as a circular's (documentPane.css). The text comes first because it can be
 * read at any width and searched; the PDF is the original and is one button away. Where the
 * text would mislead (lib/lawText.ts), the PDF comes first.
 */
import { computed, defineAsyncComponent, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useToast } from 'primevue/usetoast'
import Button from 'primevue/button'
import Menu from 'primevue/menu'
import type { MenuItem } from 'primevue/menuitem'
import Popover from 'primevue/popover'
import CitedBy from '@/components/CitedBy.vue'
import DocumentLinks, { type DocumentLink } from '@/components/DocumentLinks.vue'
import KeyFigures from '@/components/KeyFigures.vue'
import LawText from '@/components/LawText.vue'
import RegulatoryValueList from '@/components/RegulatoryValueList.vue'
import StateBlock from '@/components/StateBlock.vue'
import { ADMIN_ONLY_EMPTY_HINT, adminOnlyHint, adminOnlyLabel } from '@/lib/adminOnly'
import { displayTitle } from '@/lib/displayTitle'
import { formatDate as formatCalendarDate } from '@/lib/formatDate'
import { splitEntities } from '@/lib/keyFigures'
import { capitalize, editionLabel } from '@/lib/lawEdition'
import { lawPartLabel as partLabelOf, lawTypeLabel as typeLabel } from '@/lib/lawName'
import { SERIES_BY_TITLE } from '@/lib/lawSeries'
import { parseLawText } from '@/lib/lawText'
import { machineReadNote } from '@/lib/machineRead'
import { useAiGeneration } from '@/lib/useAiGeneration'
import { useCurrentUser } from '@/lib/useCurrentUser'
import { useResizablePane } from '@/lib/useResizablePane'
import {
  buildLawFileUrl,
  downloadLawChecklistExcel,
  getLawDetail,
  getLawText,
  pageFromQuery,
  pdfFrameUrl,
  startLawGeneration,
  type LawDetail,
  type LawGenerationAction,
  type LawGenerationFeature,
  type LawSummary,
} from '@/lib/api'

// It brings a markdown parser with it, and most laws have no summary.
const SummarySection = defineAsyncComponent(() => import('@/components/SummarySection.vue'))

const props = defineProps<{ id: string; documents: LawSummary[] }>()
const emit = defineEmits<{ loaded: [detail: LawDetail]; close: [] }>()
const route = useRoute()
const router = useRouter()
const toast = useToast()
// Generation writes the shared corpus and is admin-only on the server; the controls stay
// visible and explain themselves rather than vanishing for a tester.
const { isAdmin, load: loadCurrentUser } = useCurrentUser()

const detail = ref<LawDetail | null>(null)
const loading = ref(false)
const errorMessage = ref('')
let loadController: AbortController | null = null

const detailTab = ref<'document' | 'details'>('document')
const detailRail = useResizablePane('sbp:lawRailWidth', 336, 240, 480, { reverse: true })
const DETAILS_OPEN_KEY = 'sbp:lawDetailsOpen'
const detailsOpen = ref(localStorage.getItem(DETAILS_OPEN_KEY) !== 'false')

function toggleDetails() {
  detailsOpen.value = !detailsOpen.value
  localStorage.setItem(DETAILS_OPEN_KEY, String(detailsOpen.value))
}

const isCollection = computed(() => (detail.value?.children.length ?? 0) > 0)
const currentVersion = computed(() => detail.value?.current_version || null)
const partsHeld = computed(() => detail.value?.children.filter((child) => child.has_content).length || 0)

/* ---- Text or PDF ---- */

const fileUrl = computed(() => (detail.value && currentVersion.value?.has_file
  ? buildLawFileUrl(detail.value.id, currentVersion.value.id) : ''))
const fileType = computed(() => (currentVersion.value?.file_type || '').toLowerCase())
const canFrame = computed(() => Boolean(fileUrl.value) && ['pdf', 'html'].includes(fileType.value))
const isPdf = computed(() => fileType.value === 'pdf')
const fileLabel = computed(() => (isPdf.value ? 'PDF' : 'Original'))

const text = ref('')
const textLoading = ref(false)
const parsed = computed(() => (text.value.trim() ? parseLawText(text.value) : null))
const hasText = computed(() => Boolean(parsed.value?.pages.some((page) => page.blocks.length)))
const lawText = ref<InstanceType<typeof LawText> | null>(null)

/** What the reader chose for this document; null until they choose. */
const chosenView = ref<'text' | 'file' | null>(null)
const framePage = ref<number | null>(null)
const PREFERS_FILE_KEY = 'sbp:lawPrefersFile'

const showsText = computed(() => {
  if (!hasText.value) return false
  if (!canFrame.value || chosenView.value === 'text') return true
  if (chosenView.value === 'file') return false
  return parsed.value!.readable && localStorage.getItem(PREFERS_FILE_KEY) !== 'true'
})

const frameUrl = computed(() => pdfFrameUrl(fileUrl.value, framePage.value))

function toggleView() {
  const toFile = showsText.value
  if (toFile) framePage.value = lawText.value?.pageInView() ?? null
  chosenView.value = toFile ? 'file' : 'text'
  // Only a choice against the default says anything about the next law.
  if (toFile) localStorage.setItem(PREFERS_FILE_KEY, 'true')
  else localStorage.removeItem(PREFERS_FILE_KEY)
  detailTab.value = 'document'
  const page = framePage.value
  if (!toFile && page) void nextTick(() => lawText.value?.showPage(page))
}

/** One page looked up in the PDF, which is not a wish to read every law that way. */
function openPage(page: number) {
  framePage.value = page
  chosenView.value = 'file'
}

/* ---- Header ---- */

const headerFacts = computed(() => {
  const doc = detail.value
  if (!doc) return ''
  const version = currentVersion.value
  const edition = editionLabel(doc, version)
  return [
    doc.parent ? displayTitle(doc.parent.display_title) : '',
    typeLabel(doc.doc_type),
    edition ? edition.charAt(0).toLowerCase() + edition.slice(1) : '',
    doc.version_count > 1 ? `${doc.version_count} editions held` : '',
    // The details name the pages; this is what a reader sees without opening them.
    version?.machine_read_pages.length ? 'scan read by AI' : '',
    // An upload was supplied once, by a person; only a file we fetched has been held since.
    version?.first_seen_at
      ? `${version.source === 'upload' ? 'uploaded' : 'held since'} ${formatDate(version.first_seen_at)}` : '',
  ].filter(Boolean).join(' · ')
})

function formatDate(value?: string | null): string {
  return formatCalendarDate(value, 'an unknown date')
}

/**
 * Where the text in force came from, in words that are true of it.
 *
 * "Captured" and "last checked" describe a file we fetched from SBP on a schedule. For an
 * administrator's upload neither is true: there was one act of supply, on one date, from a
 * source only the citation records — and nothing will re-check it, because there is no URL
 * to re-check (LAWS_UPLOADS_PLAN.md §1.2).
 */
const custodyLine = computed(() => {
  const doc = detail.value
  const version = currentVersion.value
  if (!doc || !version) return ''
  const first = formatDate(version.first_seen_at)
  const last = formatDate(version.last_seen_at)

  if (version.source === 'upload') {
    const parts = [`Uploaded by an administrator on ${first}.`]
    if (doc.source_note) parts.push(doc.source_note)
    if (version.pinned) {
      parts.push("Pinned over SBP's own copy, which is still kept.")
    }
    parts.push('SBP publishes no file we can re-check this against.')
    return parts.join(' ')
  }

  if (doc.version_count > 1) {
    return `${doc.version_count} editions seen. The one in force was captured ${first}; last checked ${last}.`
  }
  return `One edition seen. First captured ${first}, and unchanged at the last check on ${last}.`
})

const scanNote = computed(() => {
  const pages = currentVersion.value?.machine_read_pages ?? []
  return pages.length ? machineReadNote(pages) : ''
})

/** One line per edition held, said in terms of where it came from. */
const editions = computed(() => {
  const doc = detail.value
  if (!doc || doc.versions.length < 2) return []
  return [...doc.versions]
    .sort((a, b) => (b.first_seen_at || '').localeCompare(a.first_seen_at || ''))
    .map((version) => {
      const origin = version.source === 'upload' ? 'Uploaded'
        : version.source === 'wayback' ? 'Backfilled from the Wayback Machine' : "SBP's own copy"
      return {
        id: version.id,
        url: version.has_file ? buildLawFileUrl(doc.id, version.id) : '',
        label: version.version_label ? capitalize(version.version_label) : formatDate(version.first_seen_at),
        note: [
          version.is_current ? (version.pinned ? 'Pinned, in force' : 'In force') : '',
          version.pending ? 'Not yet in force' : '',
          origin,
          version.version_label ? formatDate(version.first_seen_at) : '',
        ].filter(Boolean).join(' · '),
      }
    })
})

/**
 * The rest of the series the open document belongs to.
 *
 * This is the half of grouping the tree cannot deliver: reading the SME Financing
 * regulations, its own FAQ document is thirty rows away under "F", and nothing on
 * the page says it exists. A part resolves through its container, so a chapter of
 * the Foreign Exchange Manual offers the FE Regulation Act rather than its own
 * sibling chapters — those are already one click away in the tree.
 */
const seriesSiblings = computed(() => {
  const doc = detail.value
  if (!doc) return null
  const anchorTitle = doc.parent?.display_title || doc.display_title
  const anchorId = doc.parent?.id || doc.id
  const found = SERIES_BY_TITLE.get(anchorTitle)
  if (!found) return null
  const items = found.series.titles
    .map((title) => props.documents.find((item) => item.display_title === title))
    .filter((item): item is LawSummary => !!item && item.id !== anchorId)
  return items.length
    ? { label: found.series.label, items: items.map((item) => ({ id: item.id, label: displayTitle(item.display_title) })) }
    : null
})

/* ---- Analysis ---- */

const generationPopover = ref<InstanceType<typeof Popover> | null>(null)
const exportingChecklist = ref(false)
const values = computed(() => splitEntities(detail.value?.entities ?? []))

const { activeJob, generate: startGeneration, stop: stopGeneration } = useAiGeneration({
  start: (feature) => startLawGeneration(props.id, feature as LawGenerationAction),
  refresh: async () => {
    detail.value = await getLawDetail(props.id, { force: true })
  },
  subject: 'document',
})

/** A collection has no wording of its own, so only these can be built from its parts. */
const CONTAINER_FEATURES: LawGenerationFeature[] = ['summary', 'tags', 'relationships']

const generationFeatures = computed(() => {
  const all: Array<{ feature: LawGenerationFeature; label: string; icon: string }> = [
    { feature: 'summary', label: 'Summary', icon: 'pi pi-align-left' },
    { feature: 'tags', label: 'Tags', icon: 'pi pi-tags' },
    { feature: 'checklist', label: 'Checklist', icon: 'pi pi-list-check' },
    { feature: 'relationships', label: 'Relationships', icon: 'pi pi-share-alt' },
    { feature: 'entities', label: 'Regulatory Values', icon: 'pi pi-percentage' },
  ]
  // Offering a checklist on the FE Manual would be offering a button that always fails.
  return isCollection.value
    ? all.filter((item) => CONTAINER_FEATURES.includes(item.feature))
    : all
})

function hasGenerated(feature: LawGenerationFeature): boolean {
  return Boolean(detail.value?.generation?.[feature])
}

function generationLabel(feature: LawGenerationFeature, label: string): string {
  return `${hasGenerated(feature) ? 'Regenerate' : 'Generate'} ${label}`
}

/**
 * What "Generate All" covers on the backend. The checklist is the priciest feature — one
 * model call per chunk of a document that can run to hundreds of pages — so `all` skips it
 * and it is generated on request instead.
 */
const allGenerated = computed(() =>
  generationFeatures.value
    .filter(({ feature }) => feature !== 'checklist')
    .every(({ feature }) => hasGenerated(feature)),
)

/**
 * Why this document can never be analysed, or '' when it can.
 *
 * The backend says the same thing on a 422, but a button that explains itself only after
 * being pressed is a button that should not have been offered. 33 of the 133 documents in
 * the corpus are in this state, for six different reasons.
 */
const analysisBlocker = computed(() => {
  const doc = detail.value
  if (!doc) return ''
  if (doc.circular_id) return 'This entry is a circular — its analysis lives with the circular.'
  if (isCollection.value) return ''
  if (!doc.current_version) {
    // Holding no text is the fact; being hosted off-site is only one reason for it. Asked
    // the other way round this refused an external Act whose text an admin had uploaded,
    // because the flag stays true after an upload (LAWS_UPLOADS_PLAN.md §1.2).
    return doc.is_external
      ? 'Published outside SBP, so we hold no copy to analyse.'
      : "SBP's link to this file is broken, so there is nothing to analyse."
  }
  const fileType = (doc.current_version.file_type || '').toLowerCase()
  // A manifest is bookkeeping over a container's parts, not a file we failed to read, so
  // it gets the server's own words for it rather than the unreadable-file ones. Reached
  // only for a container with no children yet, since `isCollection` returns above.
  if (fileType === 'manifest') {
    return 'This is a collection with no text of its own. Analyse its parts individually.'
  }
  // Mirrors laws_ai.PARSEABLE_LAW_FILE_TYPES: pdf is parsed as a file, html and txt
  // as text. Anything else is a real file with no parser behind it.
  if (!['pdf', 'html', 'txt'].includes(fileType)) {
    return 'We cannot read this file type.'
  }
  return ''
})

/** A collection can be summarised only once its parts have been. */
const rollupPending = computed(
  () => isCollection.value && !detail.value?.children.some((child) => child.has_content),
)

const LAW_RELATION_LABELS: Record<string, string> = {
  made_under: 'Made under',
  amends: 'Amends',
  repeals: 'Repeals',
  references: 'References',
}

/** The same edge read from the other end. "Made under" becomes "Issued under it". */
const LAW_RELATION_INCOMING: Record<string, string> = {
  made_under: 'Issued under this',
  amends: 'Amended by',
  repeals: 'Repealed by',
  references: 'Referenced by',
}

// Authority order: what this instrument sits under matters more than what it mentions.
const LAW_RELATION_ORDER = ['made_under', 'amends', 'repeals', 'references']

interface RelatedGroup { key: string; heading: string; rank: number; items: DocumentLink[] }

const related = computed<RelatedGroup[]>(() => {
  const groups = new Map<string, RelatedGroup>()
  const edges = detail.value?.relationships
  for (const direction of ['outgoing', 'incoming'] as const) {
    const labels = direction === 'incoming' ? LAW_RELATION_INCOMING : LAW_RELATION_LABELS
    for (const edge of edges?.[direction] ?? []) {
      const type = edge.type || 'references'
      const key = `${direction}:${type}`
      const order = LAW_RELATION_ORDER.indexOf(type)
      const group = groups.get(key) ?? {
        key,
        heading: labels[type] ?? type,
        rank: (direction === 'incoming' ? 10 : 0) + (order < 0 ? LAW_RELATION_ORDER.length : order),
        items: [],
      }
      group.items.push({
        id: edge.document?.id ?? null,
        label: displayTitle(edge.document?.display_title) || edge.target_reference || 'Unresolved',
        note: edge.document?.part_label === edge.document?.display_title ? null : edge.document?.part_label,
      })
      groups.set(key, group)
    }
  }
  return [...groups.values()].sort((a, b) => a.rank - b.rank)
})

/** A listing row that is a circular is linked to that circular, which does not cite itself. */
const citing = computed(() => (detail.value?.linked_circulars ?? [])
  .filter((link) => link.circular.id !== detail.value?.circular_id))

/** Whether a model has been over this document, which citations alone do not show. */
const hasAiAnalysis = computed(() => Boolean(
  detail.value?.summary
    || detail.value?.tags?.length
    || detail.value?.entities?.length
    || related.value.length
    || Object.values(detail.value?.generation ?? {}).some(Boolean),
))

function generate(feature: LawGenerationAction) {
  generationPopover.value?.hide()
  void startGeneration(feature)
}

/* ---- Actions ---- */

const moreMenu = ref<InstanceType<typeof Menu> | null>(null)
const moreMenuOpen = ref(false)
let moreButton: HTMLElement | null = null

const sbpUrl = computed(() => (currentVersion.value?.source === 'upload' ? '' : currentVersion.value?.file_url)
  || detail.value?.source_url || '')

const moreItems = computed<MenuItem[]>(() => [
  { label: 'Open in a new tab', icon: 'pi pi-external-link', url: fileUrl.value, target: '_blank', visible: Boolean(fileUrl.value) },
  {
    label: detail.value?.is_external ? 'Open the published page' : 'View on SBP website',
    icon: 'pi pi-globe',
    url: sbpUrl.value,
    target: '_blank',
    visible: Boolean(sbpUrl.value),
  },
  {
    label: 'Checklist in Excel',
    icon: 'pi pi-file-excel',
    visible: Boolean(detail.value?.checklist_available),
    disabled: exportingChecklist.value,
    command: () => void exportChecklist(),
  },
  {
    label: isAdmin.value ? 'Generate AI analysis' : adminOnlyLabel('Generate AI analysis'),
    icon: 'pi pi-sparkles',
    visible: !analysisBlocker.value,
    disabled: !isAdmin.value,
    // After this click has finished, or the popover takes it for one outside itself.
    command: ({ originalEvent }) => {
      window.setTimeout(() => generationPopover.value?.show(originalEvent, moreButton))
    },
  },
])
const hasMore = computed(() => moreItems.value.some((item) => item.visible))

function toggleMore(event: MouseEvent) {
  moreButton = event.currentTarget as HTMLElement
  moreMenu.value?.toggle(event)
}

function askAbout() {
  void router.push({ path: '/chat', query: { law_ids: props.id } })
}

function openCircular(id: string) {
  void router.push(`/circulars/${id}`)
}

function openLaw(id: string) {
  void router.push(`/laws/${encodeURIComponent(id)}`)
}

async function exportChecklist() {
  if (!detail.value) return
  exportingChecklist.value = true
  try {
    await downloadLawChecklistExcel(detail.value.id, detail.value.display_title)
  } catch (error) {
    toast.add({
      severity: 'error',
      summary: 'Export failed',
      detail: error instanceof Error ? error.message : 'Unable to export the checklist.',
      life: 5000,
    })
  } finally {
    exportingChecklist.value = false
  }
}

/* ---- Loading ---- */

async function loadText(doc: LawDetail, controller: AbortController) {
  const version = doc.current_version
  text.value = ''
  if (!version || version.file_type === 'manifest' || doc.circular_id) return
  textLoading.value = true
  try {
    const content = await getLawText(doc.id, version.id, controller.signal)
    if (controller === loadController) text.value = content
  } catch {
    // The file is still there to read, and the reader falls back to it.
  } finally {
    if (controller === loadController) textLoading.value = false
  }
}

async function load() {
  loadController?.abort()
  const controller = new AbortController()
  loadController = controller
  loading.value = true
  errorMessage.value = ''
  // A job polling for the document we just left must not write its result onto this one.
  stopGeneration()
  try {
    const loaded = await getLawDetail(props.id, controller.signal)
    if (controller !== loadController) return
    // A citation in a chat answer names the page it was read from, as the PDF counts them.
    framePage.value = pageFromQuery(route.query.page)
    chosenView.value = framePage.value ? 'file' : null
    detailTab.value = 'document'
    textLoading.value = false
    detail.value = loaded
    emit('loaded', loaded)
    await Promise.all([loadText(loaded, controller), nextTick(() => {
      document.querySelectorAll('.law-pane :is(.detail-main, .detail-rail)').forEach((pane) => { pane.scrollTop = 0 })
    })])
  } catch (error) {
    if (controller !== loadController || (error as Error).name === 'AbortError') return
    detail.value = null
    errorMessage.value = (error as Error).message || 'Could not load this document'
  } finally {
    if (controller === loadController) loading.value = false
  }
}

onMounted(() => {
  void loadCurrentUser()
  void load()
})
onBeforeUnmount(() => loadController?.abort())
watch(() => props.id, () => void load())
// The same law cited at another page: nothing to load, only somewhere else to look.
watch(() => route.query.page, (value) => {
  const page = pageFromQuery(value)
  if (route.path.startsWith('/laws') && page && !loading.value) openPage(page)
})
</script>

<template>
  <section class="document-pane law-pane" aria-label="Law">
    <StateBlock v-if="loading && !detail" state="loading" title="Opening the document" />
    <StateBlock v-else-if="errorMessage" state="error" title="Could not open this document" :message="errorMessage" />

    <div v-else-if="detail" class="detail-pane-layout" :class="{ 'is-loading': loading && detail.id !== id }">
      <header class="doc-header">
        <div class="doc-heading">
          <p class="doc-meta">
            <span v-if="currentVersion && !isCollection" class="status-chip status-in-force">In force</span>
            <span>{{ headerFacts }}</span>
          </p>
          <h1>
            <span v-if="partLabelOf(detail)" class="law-part">{{ partLabelOf(detail) }}</span>
            {{ displayTitle(detail.display_title) }}
          </h1>
        </div>

        <div class="doc-actions">
          <button type="button" class="detail-back" aria-label="Back to the library" @click="emit('close')">
            <i class="pi pi-arrow-left" />
            <span>Library</span>
          </button>
          <Button v-if="currentVersion || isCollection" class="doc-ask" label="Ask" icon="pi pi-comments" title="Ask about this document" @click="askAbout" />
          <Button
            v-if="canFrame && hasText"
            :label="showsText ? fileLabel : 'Text'"
            :icon="showsText ? 'pi pi-file-pdf' : 'pi pi-align-left'"
            outlined
            severity="secondary"
            :title="showsText ? 'Show the original file' : 'Show the text'"
            @click="toggleView"
          />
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
            v-if="hasMore"
            icon="pi pi-ellipsis-h"
            outlined
            severity="secondary"
            class="doc-more"
            :loading="exportingChecklist"
            aria-label="More actions"
            title="More actions"
            aria-haspopup="menu"
            :aria-expanded="moreMenuOpen"
            @click="toggleMore"
          />
          <Menu ref="moreMenu" :model="moreItems" popup @show="moreMenuOpen = true" @hide="moreMenuOpen = false" />
          <Button icon="pi pi-times" text severity="secondary" class="detail-close" aria-label="Close document" title="Close" @click="emit('close')" />
        </div>

        <div v-if="activeJob" class="generation-progress" role="status">
          <i class="pi pi-sparkles" />
          Generating {{ activeJob.feature === 'all' ? 'all AI analysis' : activeJob.feature }} in the background
          <span v-if="activeJob.progress_total">
            ({{ activeJob.progress_completed }}/{{ activeJob.progress_total }} steps)
          </span>
        </div>
      </header>

      <Popover ref="generationPopover" class="generation-popover">
        <div class="generation-menu">
          <span class="generation-menu-title">AI analysis</span>
          <p v-if="isCollection" class="law-note">A collection is summarised from its parts.</p>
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

      <div class="detail-tabbar" role="tablist" aria-label="Detail view">
        <button type="button" role="tab" :aria-selected="detailTab === 'document'" :class="{ active: detailTab === 'document' }" @click="detailTab = 'document'">
          {{ isCollection ? 'Parts' : 'Document' }}
        </button>
        <button type="button" role="tab" :aria-selected="detailTab === 'details'" :class="{ active: detailTab === 'details' }" @click="detailTab = 'details'">
          Details
        </button>
      </div>

      <div class="detail-body" :class="{ 'details-hidden': !detailsOpen }" :data-tab="detailTab" :style="{ '--detail-rail-width': `${detailRail.size.value}px` }">
        <div class="detail-main">
          <!-- Nothing until the text is here: the PDF would flash up and be replaced by it. -->
          <StateBlock v-if="textLoading && !chosenView" state="loading" title="Loading the text" />

          <div v-else-if="showsText" class="law-source">
            <LawText
              ref="lawText"
              :pages="parsed!.pages"
              :machine-read="currentVersion?.machine_read_pages ?? []"
              :from-pdf="isPdf && canFrame"
              @open-page="openPage"
            />
          </div>

          <!--
            The archived file, straight from our disk. Its title is all a screen reader gets
            about it, so it is the display title: SBP's "(being updated)" is a claim about
            SBP's page, not about the edition shown here, which may be an upload.
          -->
          <iframe v-else-if="canFrame" :key="frameUrl" class="law-frame" :src="frameUrl" :title="displayTitle(detail.display_title)" />

          <div v-else class="law-source">
            <div class="law-card">
              <template v-if="detail.circular_id">
                <h2>This entry is a circular</h2>
                <p>SBP lists it among the regulations, but the document behind it lives with the circulars.</p>
                <RouterLink class="sbp-ghost-button" :to="`/circulars/${detail.circular_id}`">Open the circular</RouterLink>
              </template>
              <template v-else-if="fileUrl">
                <h2>This file opens in another program</h2>
                <p>It is {{ fileType ? `an ${fileType.toUpperCase()} file` : 'a file' }}, which cannot be shown here.</p>
                <a class="sbp-ghost-button" :href="fileUrl" target="_blank" rel="noreferrer">Download the file</a>
              </template>
              <!--
                Reached only when no version is held: an external Act whose text an
                administrator uploaded reads like any other document, though `is_external`
                stays true because SBP does still publish it elsewhere.
              -->
              <template v-else-if="detail.is_external">
                <h2>Hosted outside SBP</h2>
                <p>This one is published elsewhere, so we hold no copy of it, but the circulars that cite it are here.</p>
                <div class="law-card-actions">
                  <a v-if="detail.source_url" class="sbp-ghost-button" :href="detail.source_url" target="_blank" rel="noreferrer">Open the external page</a>
                  <RouterLink v-if="isAdmin" class="sbp-ghost-button" :to="{ path: '/admin/content/laws', query: { document_id: detail.id } }">Add its text</RouterLink>
                  <span v-else class="law-note">{{ adminOnlyHint('Adding a document\u2019s text') }}</span>
                </div>
              </template>
              <template v-else-if="isCollection">
                <h2>{{ detail.children.length }} parts</h2>
                <p v-if="!partsHeld">SBP's link is broken for every one of them, so we hold none. We retry on every sync.</p>
                <p v-else-if="partsHeld < detail.children.length">We hold {{ partsHeld }} of them. SBP's link is broken for the rest.</p>
                <ol class="law-parts">
                  <li v-for="child in detail.children" :key="child.id">
                    <button type="button" @click="openLaw(child.id)">
                      <span v-if="partLabelOf(child)" class="law-part">{{ partLabelOf(child) }}</span>
                      <span>{{ displayTitle(child.display_title) }}</span>
                      <span v-if="!child.has_content" class="law-note">Not held</span>
                    </button>
                  </li>
                </ol>
              </template>
              <template v-else>
                <h2>SBP's link to this file is broken</h2>
                <p>The listing points at a file we could not retrieve, so there is nothing to show. We retry on every sync.</p>
              </template>
            </div>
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

        <aside class="detail-rail" aria-label="Document details">
          <KeyFigures v-if="values.figures.length || values.dates.length" :figures="values.figures" :dates="values.dates" />
          <SummarySection v-if="detail.summary" :summary="detail.summary" />
          <CitedBy
            v-if="citing.length"
            :links="citing"
            :is-collection="isCollection"
            :noun="detail.doc_type === 'law' ? 'law' : detail.doc_type || 'document'"
            @select="openCircular"
          />
          <DocumentLinks v-for="group in related" :key="group.key" :heading="group.heading" :items="group.items" @select="openLaw" />
          <RegulatoryValueList :entities="values.rest" />
          <DocumentLinks v-if="seriesSiblings" :heading="`More in ${seriesSiblings.label}`" :items="seriesSiblings.items" @select="openLaw" />

          <section v-if="editions.length" class="detail-section">
            <h2>Editions held</h2>
            <ul class="law-editions">
              <li v-for="edition in editions" :key="edition.id">
                <a v-if="edition.url" :href="edition.url" target="_blank" rel="noreferrer">{{ edition.label }}</a>
                <span v-else>{{ edition.label }}</span>
                <span class="law-note">{{ edition.note }}</span>
              </li>
            </ul>
          </section>

          <section v-if="detail.tags?.length" class="detail-section">
            <h2>Tags</h2>
            <p class="tag-line">{{ detail.tags.join(', ') }}</p>
          </section>

          <section v-if="custodyLine || scanNote" class="detail-section">
            <h2>Our copy</h2>
            <p v-if="custodyLine" class="scan-note">{{ custodyLine }}</p>
            <p v-if="scanNote" class="scan-note">{{ scanNote }}</p>
          </section>

          <section v-if="!hasAiAnalysis" class="detail-section">
            <h2>AI analysis</h2>
            <p v-if="analysisBlocker" class="scan-note">{{ analysisBlocker }}</p>
            <p v-else-if="rollupPending" class="scan-note">A collection is summarised from its parts, and none of this one's are held.</p>
            <template v-else>
              <p class="scan-note">
                None yet. A summary, tags, relationships and the regulatory values can be generated; the
                checklist is generated separately.
                <template v-if="!isAdmin">{{ ADMIN_ONLY_EMPTY_HINT }}</template>
              </p>
              <span class="admin-gate" :title="isAdmin ? '' : adminOnlyHint('AI analysis')">
                <Button icon="pi pi-sparkles" label="Generate analysis" size="small" outlined :loading="Boolean(activeJob)" :disabled="!isAdmin" @click="generate('all')" />
              </span>
            </template>
          </section>
        </aside>
      </div>
    </div>
  </section>
</template>

<style scoped src="./documentPane.css"></style>
<style scoped>
/* Wraps beside the chip, not under it. */
.doc-meta > span:last-child {
  flex: 1 1 12rem;
}

.law-part {
  color: var(--sbp-muted);
  font-variant-numeric: tabular-nums;
}

.law-note {
  margin: 0;
  color: var(--sbp-muted);
  font-size: var(--sbp-fs-meta);
  line-height: 1.45;
}

.law-source {
  padding: 1.5rem 1.75rem;
}

/* An iframe does not stretch on its own, and would be 150px tall. */
.law-frame {
  display: block;
  width: 100%;
  height: 100%;
  border: 0;
  background: var(--sbp-subtle);
}

.law-card {
  display: grid;
  justify-items: start;
  gap: 0.75rem;
  max-width: 46rem;
  margin-inline: auto;
  padding: 2rem clamp(1.25rem, 6cqw, 3rem);
  border-radius: 0.75rem;
  background: var(--sbp-surface);
  box-shadow: var(--sbp-shadow-paper);
}

.law-card h2 {
  margin: 0;
  font-family: var(--sbp-font-serif);
  font-size: var(--sbp-fs-heading);
  font-weight: 600;
}

.law-card p {
  margin: 0;
  color: var(--sbp-muted);
}

.law-card-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.5rem;
}

.law-parts,
.law-editions {
  display: grid;
  width: 100%;
  margin: 0;
  padding: 0;
  list-style: none;
}

.law-editions {
  gap: 0.6rem;
}

.law-editions .law-note {
  display: block;
}

.law-editions a {
  color: var(--sbp-green-text);
}

.law-parts li + li {
  border-top: 1px solid var(--sbp-border);
}

.law-parts button {
  display: flex;
  flex-wrap: wrap;
  gap: 0.15rem 0.6rem;
  align-items: baseline;
  width: 100%;
  min-height: 2.75rem;
  padding: 0.65rem 0;
  border: 0;
  color: inherit;
  background: none;
  font: inherit;
  text-align: left;
  cursor: pointer;
}

.law-parts button:hover {
  color: var(--sbp-green-text);
}

.law-parts .law-note {
  margin-left: auto;
}

@container detail-pane (max-width: 860px) {
  .law-source {
    padding: 1rem;
  }
}
</style>
