<script setup lang="ts">
import { displayTitle } from '@/lib/displayTitle'
import { computed, defineAsyncComponent, nextTick, onActivated, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useConfirm } from 'primevue/useconfirm'
import { useToast } from 'primevue/usetoast'
import Button from 'primevue/button'
import Checkbox from 'primevue/checkbox'
import InputText from 'primevue/inputtext'
import Menu from 'primevue/menu'
import type { MenuItem } from 'primevue/menuitem'
import Message from 'primevue/message'
import Popover from 'primevue/popover'
import Select from 'primevue/select'
import CircularFacets from '@/components/CircularFacets.vue'
import CircularFilters from '@/components/CircularFilters.vue'
import CircularResultContent from '@/components/CircularResultContent.vue'
import CircularSearchField from '@/components/CircularSearchField.vue'
import YearChart from '@/components/YearChart.vue'
import { STATUSES } from '@/lib/circularStatus'
import { isHeadingTo } from '@/lib/navigation'
import { useKeepScroll } from '@/lib/useKeepScroll'
import { useResizablePane } from '@/lib/useResizablePane'
import {
  createResearchWorkspace,
  deleteResearchWorkspace,
  downloadBatchZip,
  downloadCsvExport,
  getCircularDepartments,
  getCircularFacets,
  getCircularSearch,
  getCircularTags,
  getResearchWorkspace,
  getResearchWorkspaces,
  pinWorkspaceCircular,
  prefetchCircular,
  updateResearchWorkspace,
  unpinWorkspaceCircular,
  type CircularFacets as Facets,
  type CircularSummary,
  type DepartmentCount,
  type ResearchWorkspace,
  type SearchFilters,
  type TagCount,
} from '@/lib/api'

// Keep Dialog, ProgressSpinner, and detail components off the initial /circulars
// critical path until a circular is actually opened.
const CircularDetailPane = defineAsyncComponent(() => import('@/components/CircularDetailPane.vue'))

interface SelectOption<T = string> { label: string; value: T }

const route = useRoute()
const router = useRouter()
const confirm = useConfirm()
const toast = useToast()

const rows = ref<CircularSummary[]>([])
const selectedIds = ref<string[]>([])
const selectionMode = ref(false)
const workspaces = ref<ResearchWorkspace[]>([])
const activeWorkspaceId = ref('')
const newWorkspaceName = ref('')
const creatingWorkspace = ref(false)
const departments = ref<DepartmentCount[]>([])
const tags = ref<TagCount[]>([])
const loading = ref(false)
const workspacesLoading = ref(false)
const workspaceSaving = ref(false)
const optionsLoading = ref(false)
const exportLoading = ref(false)
const zipLoading = ref(false)
const zipProgress = ref('')
const errorMessage = ref('')
const totalRecords = ref(0)
// False until the first search answers, so the footer doesn't announce "0 results ·
// Page 1 of 1" for the moment before it does.
const resultsLoaded = ref(false)
const page = ref(1)
const perPage = ref(20)
const resultsListRef = ref<HTMLElement | null>(null)

const query = ref('')
const department = ref<string | null>(null)
const tag = ref<string | null>(null)
const startYear = ref<number | null>(null)
const endYear = ref<number | null>(null)
// The stored statuses to show; none chosen means all. A search starts without the superseded.
const USUAL_STATUSES = STATUSES.filter((status) => status !== 'superseded')
const statuses = ref<string[]>(USUAL_STATUSES)
const supersededHidden = computed(() => statuses.value.join() === USUAL_STATUSES.join())
// As the address and a saved workspace hold it, where nothing at all means the usual.
const statusParam = computed(() => (supersededHidden.value ? '' : statuses.value.join(',') || 'all'))
const sortBy = ref('relevance')
let searchController: AbortController | undefined
const facets = ref<Facets | null>(null)
let facetsController: AbortController | undefined
let facetsKey = ''
let prefetchTimer: number | undefined

const selectedCircularId = computed(() =>
  route.path.startsWith('/circulars') && typeof route.params.id === 'string' ? route.params.id : '',
)
const resultsPane = useResizablePane('sbp:resultsPaneWidth', 352, 224, 640)
const totalPages = computed(() => Math.max(1, Math.ceil(totalRecords.value / perPage.value)))
// Shown on the Filters button, so a narrowed search is never silently hidden. The search box
// stays in view, so the query itself is not counted, and the superseded have a line of their own.
const activeFilterCount = computed(() =>
  [department.value, tag.value, startYear.value, endYear.value, statuses.value.length && !supersededHidden.value].filter(Boolean).length)
const filterPopover = ref<InstanceType<typeof Popover> | null>(null)
const filterPopoverOpen = ref(false)
const workspaceMenu = ref<InstanceType<typeof Menu> | null>(null)
const workspaceMenuOpen = ref(false)
const listMenu = ref<InstanceType<typeof Menu> | null>(null)
const listMenuOpen = ref(false)
const activeWorkspace = computed(() => workspaces.value.find((workspace) => workspace.id === activeWorkspaceId.value) || null)
const defaultWorkspace = computed(() => workspaces.value.find((workspace) => workspace.is_default) || workspaces.value[0] || null)
const pinnedCirculars = computed(() => activeWorkspace.value?.pinned_circulars || [])
const pinnedIds = computed(() => new Set(activeWorkspace.value?.pinned_circular_ids || []))
const searchRows = computed(() => rows.value.filter((row) => !pinnedIds.value.has(row.id)))
const allPageSelected = computed(() => Boolean(searchRows.value.length) && searchRows.value.every((row) => selectedIds.value.includes(row.id)))
const canDeleteActiveWorkspace = computed(() => Boolean(activeWorkspace.value && !activeWorkspace.value.is_default))

const sortOptions: SelectOption[] = [
  { label: 'Most relevant first', value: 'relevance' },
  { label: 'Newest first', value: 'date' },
]
const departmentOptions = computed<SelectOption[]>(() => [
  { label: 'All departments', value: '' },
  ...departments.value.filter((item) => item.department).map((item) => ({
    label: `${item.department} (${item.count.toLocaleString()})`, value: item.department || '',
  })),
])
// 0 until the departments answer, and then the heading has its number.
const corpusTotal = computed(() => departments.value.reduce((sum, item) => sum + item.count, 0))
// What the shown results answer, which the search box may already have moved on from.
const searchedFor = ref('')
const resultsLabel = computed(() => {
  if (!searchedFor.value && !activeFilterCount.value) return 'Latest circulars'
  return `${totalRecords.value.toLocaleString()} circular${totalRecords.value === 1 ? '' : 's'}`
})
const supersededCount = computed(() => (
  supersededHidden.value ? facets.value?.superseded_hidden
    : statuses.value.length ? 0 : facets.value?.statuses.superseded) ?? 0)
const workspaceLabel = computed(() => {
  const workspace = activeWorkspace.value
  if (!workspace) return 'Workspace'
  return workspace.is_default ? 'Default workspace' : workspace.name
})
const tagOptions = computed<SelectOption[]>(() => [
  { label: 'All tags', value: '' },
  ...tags.value.map((item) => ({ label: `${item.tag} (${item.count.toLocaleString()})`, value: item.tag })),
])
const filters = computed<SearchFilters>(() => ({
  q: query.value.trim(), start_year: startYear.value, end_year: endYear.value,
  department: department.value || null, sort_by: sortBy.value, tag: tag.value || null,
  status: supersededHidden.value ? null : statuses.value.join(',') || null,
  hide_superseded: supersededHidden.value,
  page: page.value, per_page: perPage.value,
}))

function queryString(value: unknown): string {
  return Array.isArray(value) ? String(value[0] || '') : typeof value === 'string' ? value : ''
}

function parseStatuses(value: unknown): string[] {
  if (typeof value !== 'string' || !value) return USUAL_STATUSES
  const chosen = STATUSES.filter((status) => value.split(',').includes(status))
  return chosen.length === STATUSES.length ? [] : chosen
}

function readRouteFilters() {
  query.value = queryString(route.query.q)
  department.value = queryString(route.query.department) || null
  tag.value = queryString(route.query.tag) || null
  statuses.value = parseStatuses(queryString(route.query.status))
  startYear.value = Number(queryString(route.query.start_year)) || null
  endYear.value = Number(queryString(route.query.end_year)) || null
  sortBy.value = queryString(route.query.sort_by) || 'relevance'
  page.value = Math.max(1, Number(queryString(route.query.page)) || 1)
  perPage.value = [20, 50, 100].includes(Number(queryString(route.query.per_page))) ? Number(queryString(route.query.per_page)) : 20
}

function routeHasSearchState(): boolean {
  return Boolean(
    queryString(route.query.q)
    || queryString(route.query.department)
    || queryString(route.query.tag)
    || queryString(route.query.status)
    || queryString(route.query.start_year)
    || queryString(route.query.end_year)
    || queryString(route.query.sort_by)
    || queryString(route.query.page)
    || queryString(route.query.per_page),
  )
}

function applySearchState(state: SearchFilters = {}) {
  query.value = typeof state.q === 'string' ? state.q : ''
  department.value = typeof state.department === 'string' && state.department ? state.department : null
  tag.value = typeof state.tag === 'string' && state.tag ? state.tag : null
  // A workspace saved before this was a choice has no `hide_superseded`, and gets the usual.
  statuses.value = parseStatuses(state.status || (state.hide_superseded === false ? 'all' : ''))
  startYear.value = Number(state.start_year) || null
  endYear.value = Number(state.end_year) || null
  sortBy.value = typeof state.sort_by === 'string' && state.sort_by ? state.sort_by : 'relevance'
  page.value = Math.max(1, Number(state.page) || 1)
  perPage.value = [20, 50, 100].includes(Number(state.per_page)) ? Number(state.per_page) : 20
}

function routeQuery(): Record<string, string> {
  const result: Record<string, string> = {}
  if (activeWorkspaceId.value && !activeWorkspace.value?.is_default) result.workspace = activeWorkspaceId.value
  if (query.value.trim()) result.q = query.value.trim()
  if (department.value) result.department = department.value
  if (tag.value) result.tag = tag.value
  if (statusParam.value) result.status = statusParam.value
  if (startYear.value) result.start_year = String(startYear.value)
  if (endYear.value) result.end_year = String(endYear.value)
  if (sortBy.value !== 'relevance') result.sort_by = sortBy.value
  if (page.value > 1) result.page = String(page.value)
  if (perPage.value !== 20) result.per_page = String(perPage.value)
  return result
}

async function scrollResultsToTop() {
  await nextTick()
  resultsListRef.value?.scrollTo({ top: 0 })
}

async function syncRoute() {
  if (!isHeadingTo('/circulars')) return
  await router.replace({ path: selectedCircularId.value ? `/circulars/${selectedCircularId.value}` : '/circulars', query: routeQuery() })
}

function orderWorkspaces(items: ResearchWorkspace[]): ResearchWorkspace[] {
  return [...items].sort((a, b) => {
    const defaultDelta = Number(Boolean(b.is_default)) - Number(Boolean(a.is_default))
    if (defaultDelta !== 0) return defaultDelta
    const createdA = Date.parse(a.created_at || '') || 0
    const createdB = Date.parse(b.created_at || '') || 0
    if (createdA !== createdB) return createdA - createdB
    return a.id.localeCompare(b.id)
  })
}

function upsertWorkspace(workspace: ResearchWorkspace) {
  const index = workspaces.value.findIndex((item) => item.id === workspace.id)
  if (index >= 0) {
    workspaces.value = orderWorkspaces([
      ...workspaces.value.slice(0, index),
      workspace,
      ...workspaces.value.slice(index + 1),
    ])
  } else {
    workspaces.value = orderWorkspaces([workspace, ...workspaces.value])
  }
}

async function saveActiveWorkspaceState(overrides: {
  name?: string
  search_state?: SearchFilters
  last_circular_id?: string | null
} = {}) {
  if (!activeWorkspaceId.value) return
  try {
    const workspace = await updateResearchWorkspace(activeWorkspaceId.value, {
      search_state: filters.value,
      last_circular_id: selectedCircularId.value || null,
      ...overrides,
    })
    upsertWorkspace(workspace)
  } catch (error) {
    toast.add({ severity: 'warn', summary: 'Workspace not saved', detail: error instanceof Error ? error.message : 'Unable to save workspace state.', life: 4000 })
  }
}

/** True when the list payload knows of pins it did not send summaries for. */
function needsPinnedCirculars(workspace: ResearchWorkspace): boolean {
  return workspace.pinned_count > 0 && workspace.pinned_circulars.length !== workspace.pinned_count
}

/** Fill in the pinned rail behind the results, without a toast if it fails. */
async function loadPinnedCirculars(workspaceId: string) {
  try {
    upsertWorkspace(await getResearchWorkspace(workspaceId))
  } catch {
    // The list just told us this workspace exists, so a failure here is transient and
    // costs the pinned rail its rows until the next activation. Not worth interrupting
    // someone reading search results over.
  }
}

async function activateWorkspace(workspaceId: string, restoreState = true) {
  if (!workspaceId) {
    workspaceId = defaultWorkspace.value?.id || ''
    if (!workspaceId) return
  }

  // `/api/workspaces` already sends every field activation reads — search_state,
  // last_circular_id, the pin ids — so re-fetching a workspace the list just delivered
  // put a whole round trip in front of the search that follows it. The one thing the
  // list withholds is the pinned circulars' summaries; that rail sits beside the
  // results rather than gating them, so it is filled in afterwards, and only when
  // there is something to fill.
  const listed = workspaces.value.find((item) => item.id === workspaceId)

  workspacesLoading.value = true
  try {
    const workspace = listed || await getResearchWorkspace(workspaceId)
    if (!listed) upsertWorkspace(workspace)
    activeWorkspaceId.value = workspace.id
    localStorage.setItem('sbpeye-active-workspace', workspace.id)
    if (restoreState) {
      applySearchState(workspace.search_state)
      if (isHeadingTo('/circulars')) {
        await router.replace({
          path: workspace.last_circular_id ? `/circulars/${workspace.last_circular_id}` : '/circulars',
          query: routeQuery(),
        })
      }
    } else {
      await syncRoute()
    }
    if (listed && needsPinnedCirculars(listed)) void loadPinnedCirculars(workspace.id)
  } catch (error) {
    activeWorkspaceId.value = defaultWorkspace.value?.id || ''
    localStorage.removeItem('sbpeye-active-workspace')
    toast.add({ severity: 'error', summary: 'Workspace unavailable', detail: error instanceof Error ? error.message : 'Unable to open workspace.', life: 6000 })
  } finally {
    workspacesLoading.value = false
  }
}

async function loadWorkspaces() {
  workspacesLoading.value = true
  // Read before the await: the user may be on another view by the time the list arrives.
  const requestedWorkspaceId = queryString(route.query.workspace)
  const shouldRestoreWorkspaceState = !routeHasSearchState() && !selectedCircularId.value
  try {
    workspaces.value = orderWorkspaces(await getResearchWorkspaces())
    const storedWorkspaceId = localStorage.getItem('sbpeye-active-workspace') || ''
    const defaultId = defaultWorkspace.value?.id || ''
    const requestedExists = requestedWorkspaceId && workspaces.value.some((workspace) => workspace.id === requestedWorkspaceId)
    const storedExists = storedWorkspaceId && workspaces.value.some((workspace) => workspace.id === storedWorkspaceId)
    const workspaceId = requestedExists
      ? requestedWorkspaceId
      : (shouldRestoreWorkspaceState && storedExists ? storedWorkspaceId : defaultId)
    if (workspaceId) await activateWorkspace(workspaceId, shouldRestoreWorkspaceState)
  } catch (error) {
    toast.add({ severity: 'warn', summary: 'Workspaces unavailable', detail: error instanceof Error ? error.message : 'Unable to load research workspaces.', life: 5000 })
  } finally {
    workspacesLoading.value = false
  }
}

async function loadOptions() {
  optionsLoading.value = true
  try {
    ;[departments.value, tags.value] = await Promise.all([getCircularDepartments(), getCircularTags()])
  } catch (error) {
    toast.add({ severity: 'warn', summary: 'Filters unavailable', detail: error instanceof Error ? error.message : 'Unable to load filters.', life: 5000 })
  } finally { optionsLoading.value = false }
}

/** Show the superseded with the rest, or leave them out again. */
function toggleSuperseded() {
  statuses.value = supersededHidden.value ? [] : USUAL_STATUSES
  void loadCirculars(true, true)
}

/**
 * The counts beside the full list. Asked for apart from the results, which never wait for
 * them. While a circular is open only a narrowed list needs them, to say what it left out.
 * A failure leaves the last counts: they help choose a filter, and every filter works without them.
 */
async function loadFacets() {
  if (selectedCircularId.value && !filters.value.q && !activeFilterCount.value) return
  const { page: _page, per_page: _perPage, sort_by: _sortBy, ...scope } = filters.value
  const key = JSON.stringify(scope)
  if (key === facetsKey) return
  facetsController?.abort()
  const controller = new AbortController()
  facetsController = controller
  facetsKey = key
  try {
    const counts = await getCircularFacets(scope, controller.signal)
    if (controller === facetsController) facets.value = counts
  } catch {
    if (controller === facetsController) facetsKey = ''
  }
}

async function loadCirculars(resetPage = false, scrollToTop = false) {
  if (resetPage) page.value = 1
  searchController?.abort()
  const controller = new AbortController()
  searchController = controller
  const timeout = window.setTimeout(() => controller.abort('timeout'), 30_000)
  loading.value = true
  errorMessage.value = ''
  void loadFacets()
  const asked = filters.value.q || ''
  try {
    const response = await getCircularSearch(filters.value, controller.signal)
    if (controller !== searchController) return
    rows.value = response.items
    totalRecords.value = response.total
    searchedFor.value = asked
    resultsLoaded.value = true
    page.value = response.page
    perPage.value = response.per_page
    if (scrollToTop) await scrollResultsToTop()
    await syncRoute()
    // A PATCH recording where the user got to. Nobody is waiting on it, and awaiting it
    // held the results spinner open for an extra round trip on every single search.
    // Skipped from another view, where no circular is selected and it would record that.
    if (isHeadingTo('/circulars')) void saveActiveWorkspaceState()
  } catch (error) {
    if (controller !== searchController) return
    rows.value = []
    totalRecords.value = 0
    resultsLoaded.value = true
    errorMessage.value = controller.signal.aborted
      ? 'Search timed out. Refine the query and try again.'
      : error instanceof Error ? error.message : 'Unable to load circulars.'
  } finally {
    window.clearTimeout(timeout)
    if (controller === searchController) loading.value = false
  }
}

async function createWorkspace() {
  const name = newWorkspaceName.value.trim()
  if (!name || workspaceSaving.value) return
  workspaceSaving.value = true
  try {
    let workspace = await createResearchWorkspace({
      name,
      search_state: filters.value,
      last_circular_id: selectedCircularId.value || null,
    })
    upsertWorkspace(workspace)
    activeWorkspaceId.value = workspace.id
    localStorage.setItem('sbpeye-active-workspace', workspace.id)
    newWorkspaceName.value = ''
    creatingWorkspace.value = false

    if (selectedIds.value.length) {
      const pinned = await Promise.all(
        selectedIds.value.map((circularId) => pinWorkspaceCircular(workspace.id, circularId)),
      )
      workspace = selectedIds.value.length > 1
        ? await getResearchWorkspace(workspace.id)
        : pinned[0]
    }
    upsertWorkspace(workspace)
    await syncRoute()
    toast.add({ severity: 'success', summary: 'Workspace created', life: 2200 })
  } catch (error) {
    toast.add({ severity: 'error', summary: 'Workspace not created', detail: error instanceof Error ? error.message : 'Unable to create workspace.', life: 6000 })
  } finally {
    workspaceSaving.value = false
  }
}

function beginCreateWorkspace() {
  creatingWorkspace.value = true
}

function cancelCreateWorkspace() {
  creatingWorkspace.value = false
  newWorkspaceName.value = ''
}

async function openWorkspaceTab(workspaceId: string) {
  if (workspaceId === activeWorkspaceId.value || workspacesLoading.value) return
  await activateWorkspace(workspaceId, true)
  await loadCirculars(false, true)
}

function confirmDeleteWorkspace() {
  const workspace = activeWorkspace.value
  if (!workspace || workspace.is_default || workspaceSaving.value) return
  confirm.require({
    message: `Delete "${workspace.name}"? Pinned circulars stay in the SBPEye index.`,
    header: 'Delete workspace',
    icon: 'pi pi-trash',
    rejectProps: { label: 'Cancel', severity: 'secondary', outlined: true },
    acceptProps: { label: 'Delete', severity: 'danger' },
    accept: () => { void removeWorkspace(workspace.id) },
  })
}

async function removeWorkspace(workspaceId: string) {
  workspaceSaving.value = true
  try {
    await deleteResearchWorkspace(workspaceId)
    workspaces.value = workspaces.value.filter((workspace) => workspace.id !== workspaceId)
    if (activeWorkspaceId.value === workspaceId) {
      const fallbackId = defaultWorkspace.value?.id || ''
      activeWorkspaceId.value = fallbackId
      if (fallbackId) {
        localStorage.setItem('sbpeye-active-workspace', fallbackId)
        await activateWorkspace(fallbackId, true)
        await loadCirculars(false, true)
      } else {
        localStorage.removeItem('sbpeye-active-workspace')
        await syncRoute()
      }
    }
    toast.add({ severity: 'success', summary: 'Workspace deleted', life: 2200 })
  } catch (error) {
    toast.add({ severity: 'error', summary: 'Delete failed', detail: error instanceof Error ? error.message : 'Unable to delete workspace.', life: 6000 })
  } finally {
    workspaceSaving.value = false
  }
}

function isPinned(id: string): boolean {
  return pinnedIds.value.has(id)
}

function schedulePrefetch(id: string) {
  window.clearTimeout(prefetchTimer)
  prefetchTimer = window.setTimeout(() => {
    prefetchCircular(id)
  }, 80)
}

function cancelPrefetch() {
  window.clearTimeout(prefetchTimer)
}

async function togglePinned(id: string) {
  if (!activeWorkspaceId.value && defaultWorkspace.value) activeWorkspaceId.value = defaultWorkspace.value.id
  const current = activeWorkspace.value
  if (!activeWorkspaceId.value || !current || workspaceSaving.value) return
  const wasPinned = isPinned(id)
  const previousSnapshot = { ...current }

  // Optimistic update so the bookmark icon and pinned rail respond immediately.
  if (wasPinned) {
    upsertWorkspace({
      ...current,
      pinned_circular_ids: current.pinned_circular_ids.filter((item) => item !== id),
      pinned_circulars: current.pinned_circulars.filter((item) => item.id !== id),
      pinned_count: Math.max(0, current.pinned_count - 1),
    })
  } else {
    const summary = rows.value.find((row) => row.id === id)
    upsertWorkspace({
      ...current,
      pinned_circular_ids: [...current.pinned_circular_ids, id],
      pinned_circulars: summary ? [summary, ...current.pinned_circulars] : current.pinned_circulars,
      pinned_count: current.pinned_count + 1,
    })
  }

  workspaceSaving.value = true
  try {
    const workspace = wasPinned
      ? await unpinWorkspaceCircular(activeWorkspaceId.value, id)
      : await pinWorkspaceCircular(activeWorkspaceId.value, id)
    upsertWorkspace(workspace)
  } catch (error) {
    upsertWorkspace(previousSnapshot)
    toast.add({ severity: 'error', summary: 'Workspace update failed', detail: error instanceof Error ? error.message : 'Unable to update pinned circulars.', life: 6000 })
  } finally {
    workspaceSaving.value = false
  }
}

/** The filters only: clearing them must not take the search words with it. */
function clearFilters() {
  department.value = null
  tag.value = null
  startYear.value = null
  endYear.value = null
  statuses.value = USUAL_STATUSES
  sortBy.value = 'relevance'
  void loadCirculars(true, true)
}

function togglePageSelection() {
  if (allPageSelected.value) {
    const pageIds = new Set(searchRows.value.map((row) => row.id))
    selectedIds.value = selectedIds.value.filter((id) => !pageIds.has(id))
  } else {
    selectedIds.value = [...new Set([...selectedIds.value, ...searchRows.value.map((row) => row.id)])]
  }
}

function toggleSelectionMode() {
  selectionMode.value = !selectionMode.value
  if (!selectionMode.value) selectedIds.value = []
}

function openCircular(id: string) {
  // Kick off detail + source fetches immediately so they overlap with the first-click
  // async chunk download of CircularDetailPane.
  prefetchCircular(id, { withSource: true })
  void router.push({ path: `/circulars/${id}`, query: routeQuery() })
  void saveActiveWorkspaceState({ last_circular_id: id })
}

function closeCircular() {
  void router.push({ path: '/circulars', query: routeQuery() })
  void saveActiveWorkspaceState({ last_circular_id: null })
}

async function exportCsv() {
  exportLoading.value = true
  try { await downloadCsvExport(filters.value) }
  catch (error) { toast.add({ severity: 'error', summary: 'CSV export failed', detail: error instanceof Error ? error.message : 'Unable to export CSV.', life: 6000 }) }
  finally { exportLoading.value = false }
}

async function downloadSelectedZip() {
  if (!selectedIds.value.length) return
  zipLoading.value = true
  try {
    const missing = await downloadBatchZip(selectedIds.value, (done, total) => {
      zipProgress.value = `${done}/${total}`
    })
    if (missing) toast.add({
      severity: 'warn', summary: 'Partial ZIP download',
      detail: `${missing} file(s) unavailable. See missing-files.txt in the archive.`, life: 8000,
    })
  }
  catch (error) { toast.add({ severity: 'error', summary: 'ZIP download failed', detail: error instanceof Error ? error.message : 'Unable to download circulars.', life: 6000 }) }
  finally { zipLoading.value = false; zipProgress.value = '' }
}

function handoffToChat() {
  if (selectedIds.value.length) void router.push({ path: '/chat', query: { circular_ids: selectedIds.value.join(',') } })
}

function handoffWorkspaceToChat() {
  if (activeWorkspace.value) void router.push({ path: '/chat', query: { workspace: activeWorkspace.value.id } })
}

const workspaceItems = computed<MenuItem[]>(() => [
  ...workspaces.value.map((workspace) => ({
    label: workspace.pinned_count ? `${workspace.name} (${workspace.pinned_count} pinned)` : workspace.name,
    icon: workspace.id === activeWorkspaceId.value ? 'pi pi-check' : 'pi pi-folder',
    command: () => void openWorkspaceTab(workspace.id),
  })),
  { separator: true },
  { label: 'New workspace', icon: 'pi pi-plus', command: beginCreateWorkspace },
  {
    label: 'Delete workspace',
    icon: 'pi pi-trash',
    disabled: !canDeleteActiveWorkspace.value || workspaceSaving.value,
    command: confirmDeleteWorkspace,
  },
])

const listItems = computed<MenuItem[]>(() => [
  { label: 'Ask about this workspace', icon: 'pi pi-comments', disabled: !activeWorkspace.value, command: handoffWorkspaceToChat },
  { label: selectionMode.value ? 'Stop selecting' : 'Select several', icon: 'pi pi-check-square', command: toggleSelectionMode },
  { label: 'Export results as CSV', icon: 'pi pi-download', disabled: exportLoading.value, command: () => void exportCsv() },
])

// Beside an open circular there is room for one button, so it holds both menus.
const narrowListItems = computed<MenuItem[]>(() => [
  { label: 'Workspaces', items: workspaceItems.value.filter((item) => !item.separator) },
  { separator: true },
  ...listItems.value,
])

function changeYears(start: number | null, end: number | null) {
  startYear.value = start
  endYear.value = end
  void loadCirculars(true, true)
}

function applyPopoverFilters() {
  filterPopover.value?.hide()
  void loadCirculars(true, true)
}

function changePage(offset: number) {
  page.value = Math.min(totalPages.value, Math.max(1, page.value + offset))
  void loadCirculars(false, true)
}

watch(selectedCircularId, (id) => { if (!id) void loadFacets() })
watch(perPage, () => { if (!loading.value) void loadCirculars(true) })
watch(activeWorkspaceId, (nextWorkspaceId, previousWorkspaceId) => {
  if (nextWorkspaceId && previousWorkspaceId && nextWorkspaceId !== previousWorkspaceId) {
    void scrollResultsToTop()
  }
})

useKeepScroll(['.circular-result-list'])

let mountedOnce = false

onMounted(async () => {
  readRouteFilters()
  void loadOptions()
  // The workspace list feeds the search only when it is going to restore a saved state
  // over the route's, and whether it will is decided from the URL alone — before
  // anything is fetched. When the route already carries the search (a shared link, a
  // reload, a deep link to a circular) the two are independent and the list has no
  // business delaying the results.
  const workspacesLoaded = loadWorkspaces()
  if (!routeHasSearchState() && !selectedCircularId.value) await workspacesLoaded
  void loadCirculars()
  mountedOnce = true
})

onActivated(() => {
  if (!mountedOnce) return
  // If another view linked to /circulars with explicit search params, honour them.
  if (routeHasSearchState()) {
    const nextQ = queryString(route.query.q)
    const nextDept = queryString(route.query.department) || null
    const nextTag = queryString(route.query.tag) || null
    const nextStatus = queryString(route.query.status)
    if (nextQ !== query.value || nextDept !== department.value || nextTag !== tag.value || nextStatus !== statusParam.value) {
      readRouteFilters()
      void loadCirculars()
    }
  } else if (!Object.keys(route.query).length) {
    // Back through the sidebar: the list still holds its search, so the URL says so too.
    void syncRoute()
  }
})

onBeforeUnmount(() => {
  window.clearTimeout(prefetchTimer)
  searchController?.abort()
  facetsController?.abort()
})
</script>

<template>
  <section class="circulars-screen" :class="{ 'is-reading': selectedCircularId }">
    <header v-if="!selectedCircularId" class="circulars-band">
      <div class="band-top">
        <h1>{{ corpusTotal ? `${corpusTotal.toLocaleString()} circulars` : 'Circulars' }}</h1>
        <form v-if="creatingWorkspace" class="workspace-create-form" @submit.prevent="createWorkspace">
          <InputText v-model="newWorkspaceName" size="small" maxlength="120" placeholder="Workspace name" autofocus />
          <Button icon="pi pi-check" type="submit" size="small" text rounded aria-label="Create workspace" :disabled="!newWorkspaceName.trim()" :loading="workspaceSaving" />
          <Button icon="pi pi-times" type="button" size="small" text rounded severity="secondary" aria-label="Cancel workspace creation" @click="cancelCreateWorkspace" />
        </form>
        <div class="band-actions">
          <Button
            :label="workspaceLabel"
            icon="pi pi-bookmark"
            text
            title="Workspaces"
            aria-haspopup="menu"
            :aria-expanded="workspaceMenuOpen"
            @click="workspaceMenu?.toggle($event)"
          />
          <Button
            icon="pi pi-ellipsis-h"
            text
            aria-label="More actions"
            title="More actions"
            :loading="exportLoading"
            aria-haspopup="menu"
            :aria-expanded="listMenuOpen"
            @click="listMenu?.toggle($event)"
          />
        </div>
      </div>
      <form class="results-search" role="search" @submit.prevent="loadCirculars(true, true)">
        <CircularSearchField v-model="query" @clear="loadCirculars(true, true)" />
        <Button
          type="button"
          icon="pi pi-sliders-h"
          outlined
          severity="secondary"
          class="results-filter"
          :class="{ 'has-filters': activeFilterCount }"
          :aria-label="activeFilterCount ? `Filters, ${activeFilterCount} on` : 'Filters'"
          :title="activeFilterCount ? `Filters, ${activeFilterCount} on` : 'Filters'"
          aria-haspopup="dialog"
          :aria-expanded="filterPopoverOpen"
          @click="filterPopover?.toggle($event)"
        />
      </form>
      <YearChart
        class="band-years"
        :years="facets?.years ?? []"
        :start="startYear"
        :end="endYear"
        @change="changeYears"
      />
    </header>

    <section
      class="circular-workspace"
      :class="{ 'has-detail': selectedCircularId }"
      :style="{ '--results-pane-width': `${resultsPane.size.value}px` }"
    >
      <main class="circular-results-pane">
        <div class="results-head">
          <div v-if="!selectedCircularId" class="results-line">
            <span aria-live="polite">
              <template v-if="resultsLoaded">
                <strong>{{ resultsLabel }}</strong><template v-if="searchedFor"> closest to “{{ searchedFor }}”</template>
              </template>
              <template v-else>Searching…</template>
            </span>
            <button v-if="activeFilterCount" type="button" class="results-clear" @click="clearFilters">Clear filters</button>
            <span v-if="resultsLoaded && supersededCount" class="results-superseded">
              {{ supersededCount.toLocaleString() }} superseded {{ supersededHidden ? 'hidden' : 'included' }}
              <button type="button" class="results-clear" @click="toggleSuperseded">{{ supersededHidden ? 'Show' : 'Hide' }}</button>
            </span>
            <!-- Without search words there is nothing to be relevant to, and it is always by date. -->
            <Select
              v-if="query.trim()"
              v-model="sortBy"
              :options="sortOptions"
              option-label="label"
              option-value="value"
              size="small"
              aria-label="Sort by"
              class="results-sort"
              @change="loadCirculars(true, true)"
            />
            <span v-else class="results-sort">Newest first</span>
          </div>
          <template v-else>
            <form class="results-search" @submit.prevent="loadCirculars(true, true)">
              <CircularSearchField v-model="query" @clear="loadCirculars(true, true)" />
              <Button
                type="button"
                icon="pi pi-sliders-h"
                outlined
                severity="secondary"
                class="results-filter"
                :class="{ 'has-filters': activeFilterCount }"
                :aria-label="activeFilterCount ? `Filters, ${activeFilterCount} on` : 'Filters'"
                :title="activeFilterCount ? `Filters, ${activeFilterCount} on` : 'Filters'"
                aria-haspopup="dialog"
                :aria-expanded="filterPopoverOpen"
                @click="filterPopover?.toggle($event)"
              />
            </form>
            <form v-if="creatingWorkspace" class="workspace-create-form" @submit.prevent="createWorkspace">
              <InputText v-model="newWorkspaceName" size="small" maxlength="120" placeholder="Workspace name" autofocus />
              <Button icon="pi pi-check" type="submit" size="small" text rounded aria-label="Create workspace" :disabled="!newWorkspaceName.trim()" :loading="workspaceSaving" />
              <Button icon="pi pi-times" type="button" size="small" text rounded severity="secondary" aria-label="Cancel workspace creation" @click="cancelCreateWorkspace" />
            </form>
            <div class="results-summary">
              <span aria-live="polite">{{ resultsLoaded ? `${totalRecords.toLocaleString()} circular${totalRecords === 1 ? '' : 's'}` : 'Searching…' }}</span>
              <button
                type="button"
                class="results-workspace"
                aria-haspopup="menu"
                :aria-expanded="listMenuOpen"
                title="Workspaces and list actions"
                @click="listMenu?.toggle($event)"
              >
                <span>{{ activeWorkspace?.name || 'Workspace' }}</span><i class="pi pi-angle-down" />
              </button>
            </div>
            <div v-if="resultsLoaded && (searchedFor || activeFilterCount) && supersededCount" class="results-superseded">
              {{ supersededCount.toLocaleString() }} superseded {{ supersededHidden ? 'hidden' : 'included' }}
              <button type="button" class="results-clear" @click="toggleSuperseded">{{ supersededHidden ? 'Show' : 'Hide' }}</button>
            </div>
          </template>
          <Message v-if="errorMessage" severity="error" :closable="false">{{ errorMessage }}</Message>
        </div>
        <div ref="resultsListRef" class="circular-result-list" :class="{ loading }">
          <section v-if="pinnedCirculars.length" class="pinned-results-section" aria-label="Pinned circulars">

            <button
              v-for="circular in pinnedCirculars"
              :key="circular.id"
              type="button"
              class="circular-result-item pinned-result-item"
              :class="{ active: circular.id === selectedCircularId }"
              @pointerenter="schedulePrefetch(circular.id)"
              @pointerleave="cancelPrefetch"
              @focus="schedulePrefetch(circular.id)"
              @click="openCircular(circular.id)"
            >
              <span class="result-select" @click.stop>
                <Checkbox v-if="selectionMode" v-model="selectedIds" :value="circular.id" :input-id="`select-pinned-${circular.id}`" :aria-label="`Select ${displayTitle(circular.title)}`" />
                <Button
                  icon="pi pi-bookmark-fill"
                  text
                  rounded
                  size="small"
                  severity="secondary"
                  :disabled="workspaceSaving"
                  :aria-label="`Unpin ${displayTitle(circular.title)}`"
                  @click="togglePinned(circular.id)"
                />
              </span>
              <CircularResultContent
                :circular="circular"
                :compact="Boolean(selectedCircularId)"
                :max-tags="0"
              />
            </button>
          </section>

          <button
            v-for="row in searchRows"
            :key="row.id"
            type="button"
            class="circular-result-item"
            :class="{ active: row.id === selectedCircularId }"
            @pointerenter="schedulePrefetch(row.id)"
            @pointerleave="cancelPrefetch"
            @focus="schedulePrefetch(row.id)"
            @click="openCircular(row.id)"
          >
            <span v-if="selectionMode" class="result-select" @click.stop>
              <Checkbox v-model="selectedIds" :value="row.id" :input-id="`select-${row.id}`" :aria-label="`Select ${displayTitle(row.title)}`" />
            </span>
            <CircularResultContent
              :circular="row"
              :compact="Boolean(selectedCircularId)"
              :max-tags="0"
            />
          </button>
          <div v-if="!loading && resultsLoaded && !rows.length && !errorMessage" class="empty-table-state"><i class="pi pi-search" /><strong>No circulars found</strong><span>{{ supersededHidden && supersededCount ? 'Only superseded circulars match.' : 'Adjust the filters and try again.' }}</span></div>
        </div>

        <div class="results-toolbar">
          <div class="results-toolbar-actions">
            <Checkbox v-if="selectionMode" :model-value="allPageSelected" binary aria-label="Select page" :disabled="!searchRows.length" @update:model-value="togglePageSelection" />
            <span v-if="selectionMode && selectedIds.length">{{ selectedIds.length }} selected</span>
            <span v-else-if="selectionMode && !selectedCircularId">Tick the circulars you want</span>
            <template v-if="selectedIds.length">
              <Button label="Ask" icon="pi pi-comments" size="small" :text="Boolean(selectedCircularId)" title="Ask about the selected circulars" @click="handoffToChat" />
              <Button :label="zipProgress || 'ZIP'" icon="pi pi-file-zip" size="small" text title="Download selected as ZIP" :loading="zipLoading" @click="downloadSelectedZip" />
            </template>
            <Button v-if="selectionMode && !selectedCircularId" label="Done" size="small" text severity="secondary" @click="toggleSelectionMode" />
            <div class="results-pagination">
              <Button icon="pi pi-angle-left" text rounded aria-label="Previous page" :disabled="page <= 1 || loading" @click="changePage(-1)" />
              <span v-if="resultsLoaded">Page {{ page }} of {{ totalPages }}</span>
              <Button icon="pi pi-angle-right" text rounded aria-label="Next page" :disabled="page >= totalPages || loading" @click="changePage(1)" />
            </div>
          </div>
        </div>
      </main>

      <CircularFacets
        v-if="!selectedCircularId"
        v-model:department="department"
        v-model:tag="tag"
        v-model:statuses="statuses"
        v-model:start-year="startYear"
        v-model:end-year="endYear"
        :facets="facets"
        :tags="tagOptions"
        :total="totalRecords"
        :searching="Boolean(searchedFor)"
        @search="loadCirculars(true, true)"
      />

      <div
        v-if="selectedCircularId"
        class="pane-resizer"
        role="separator"
        aria-orientation="vertical"
        aria-label="Resize results panel"
        :class="{ resizing: resultsPane.resizing.value }"
        @pointerdown="resultsPane.startDrag"
        @dblclick="resultsPane.resetToDefault"
      />

      <CircularDetailPane
        v-if="selectedCircularId"
        :id="selectedCircularId"
        :is-pinned="isPinned(selectedCircularId)"
        :pin-pending="workspaceSaving"
        @close="closeCircular"
        @toggle-pin="togglePinned(selectedCircularId)"
      />
    </section>

    <Popover ref="filterPopover" @show="filterPopoverOpen = true" @hide="filterPopoverOpen = false">
      <form class="filter-popover" @submit.prevent="applyPopoverFilters">
        <CircularFilters
          v-model:department="department"
          v-model:tag="tag"
          v-model:statuses="statuses"
          v-model:start-year="startYear"
          v-model:end-year="endYear"
          v-model:sort-by="sortBy"
          :departments="departmentOptions"
          :tags="tagOptions"
          :sorts="sortOptions"
          :loading="optionsLoading"
          @search="loadCirculars(true)"
        />
        <div class="filter-popover-actions">
          <Button type="button" label="Clear all" text severity="secondary" :disabled="!activeFilterCount" @click="clearFilters" />
          <Button type="submit" label="Done" />
        </div>
      </form>
    </Popover>
    <Menu ref="workspaceMenu" :model="workspaceItems" popup @show="workspaceMenuOpen = true" @hide="workspaceMenuOpen = false" />
    <Menu ref="listMenu" :model="selectedCircularId ? narrowListItems : listItems" popup @show="listMenuOpen = true" @hide="listMenuOpen = false" />
  </section>
</template>
