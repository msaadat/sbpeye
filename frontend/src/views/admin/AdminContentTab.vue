<script setup lang="ts">
/** Everything the collection holds: circulars here, laws in their own panel. */
import { computed, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import Button from 'primevue/button'
import Checkbox from 'primevue/checkbox'
import InputText from 'primevue/inputtext'
import Message from 'primevue/message'
import Select from 'primevue/select'

import {
  getAdminCirculars,
  startMaintenance,
  type AdminCircularPage,
  type AdminCircularRow,
  type CircularSyncFeature,
} from '@/lib/api'
import AdminAiDialog from './AdminAiDialog.vue'
import AdminLawsPanel from './AdminLawsPanel.vue'
import { formatDay, humanize, plural } from './adminFormat'
import { useAdminJobs } from './useAdminJobs'

const route = useRoute()
const router = useRouter()
const { busy, finished, start } = useAdminJobs()

const data = ref<AdminCircularPage | null>(null)
const lawTotal = ref<number | null>(null)
const loading = ref(false)
const error = ref('')
const picked = ref<string[]>([])
const aiOpen = ref(false)

const isLaws = computed(() => route.path === '/admin/content/laws')

// The filters live in the address, so Home can link to a list and a reload keeps it.
const text = (value: unknown) => (typeof value === 'string' ? value : '')
const show = computed(() => text(route.query.show) || 'all')
const department = computed(() => text(route.query.department) || 'all')
const page = computed(() => Math.max(1, Number(text(route.query.page)) || 1))
const search = ref(text(route.query.q))

const SHOW = [
  { value: 'all', label: 'Everything' },
  { value: 'attachments', label: 'Missing attachments' },
  { value: 'search', label: 'Outdated search entries' },
  { value: 'body', label: 'No text' },
  { value: 'scans', label: 'Unread scanned pages' },
  { value: 'no_summary', label: 'No AI summary' },
] as const
const showOptions = computed(() => SHOW.map((option) => ({
  value: option.value,
  label: data.value ? `${option.label} (${data.value.counts[option.value].toLocaleString()})` : option.label,
})))
const departmentOptions = computed(() => [
  { value: 'all', label: 'All' }, ...(data.value?.departments ?? []).map((name) => ({ value: name, label: name })),
])

function setQuery(change: Record<string, string | number | undefined>): void {
  const query: Record<string, string> = {}
  for (const [key, value] of Object.entries({ ...route.query, page: undefined, ...change })) {
    if (value && value !== 'all') query[key] = String(value)
  }
  void router.replace({ query })
}

let requested = 0
async function load(): Promise<void> {
  if (isLaws.value && data.value) return
  const request = ++requested
  loading.value = true
  try {
    const next = await getAdminCirculars({
      show: show.value, q: text(route.query.q), department: text(route.query.department), page: page.value,
    })
    if (request !== requested) return
    data.value = next
    error.value = ''
    picked.value = picked.value.filter((id) => next.items.some((row) => row.id === id))
  } catch (err) {
    if (request === requested) error.value = (err as Error).message || 'Could not load the circulars.'
  } finally {
    if (request === requested) loading.value = false
  }
}

let typing: ReturnType<typeof setTimeout> | undefined
watch(search, (value) => {
  clearTimeout(typing)
  typing = setTimeout(() => { if (value !== text(route.query.q)) setQuery({ q: value.trim() }) }, 300)
})
watch(() => route.query, () => {
  if (isLaws.value) return
  if (text(route.query.q) !== search.value.trim()) search.value = text(route.query.q)
  picked.value = []
  void load()
})
watch(finished, () => void load())
onMounted(load)

const rows = computed(() => data.value?.items ?? [])
const pickedRows = computed(() => rows.value.filter((row) => picked.value.includes(row.id)))
// Reading scans costs money, so "Fix problems" leaves it to its own button.
const broken = computed(() => pickedRows.value.filter((row) => row.problems.some((problem) => problem !== 'scans')))
const scanned = computed(() => pickedRows.value.filter((row) => row.problems.includes('scans')))
const allPicked = computed({
  get: () => rows.value.length > 0 && pickedRows.value.length === rows.value.length,
  set: (all: boolean) => { picked.value = all ? rows.value.map((row) => row.id) : [] },
})
const pages = computed(() => Math.max(1, Math.ceil((data.value?.total ?? 0) / (data.value?.per_page ?? 25))))

const FEATURES: CircularSyncFeature[] = ['summary', 'tags', 'checklist', 'relationships', 'entities', 'consolidation']
const missing = computed(() => Object.fromEntries(FEATURES.map((feature) => [
  feature, pickedRows.value.filter((row) => ['missing', 'failed'].includes(row.ai[feature])).length,
])) as Record<CircularSyncFeature, number>)

const PROBLEM = { body: 'No text', attachments: 'Missing attachments', search: 'Outdated search entry', scans: 'Unread scanned pages' }
function statusOf(row: AdminCircularRow): string {
  return row.problems.map((problem) => PROBLEM[problem]).join(', ') || 'Good'
}
function fileNote(row: AdminCircularRow): string {
  if (!row.problems.includes('attachments')) return ''
  if (row.attachments === 'unscanned') return 'Its page has not been checked for files.'
  return row.files.map((file) => `${file.filename || 'File'}: ${file.error || humanize(file.state)}`).join('\n')
}
function aiNote(row: AdminCircularRow): string {
  if (!row.ai_done) return 'No AI analysis'
  return row.ai_done === row.ai_total ? 'AI analysis complete' : `AI analysis: ${row.ai_done} of ${row.ai_total}`
}

async function fixPicked(): Promise<void> {
  const ids = broken.value.map((row) => row.id)
  if (await start(() => startMaintenance({ action: 'repair', ids }))) picked.value = []
}

async function readPicked(): Promise<void> {
  const ids = scanned.value.map((row) => row.id)
  if (await start(() => startMaintenance({ action: 'ocr', ids }))) picked.value = []
}
</script>

<template>
  <div class="admin-tab-body">
    <div class="kinds">
      <RouterLink to="/admin/content" class="adm-chip" :class="{ 'is-on': !isLaws }" :aria-current="!isLaws ? 'page' : undefined">
        Circulars<span v-if="data">{{ data.counts.all.toLocaleString() }}</span>
      </RouterLink>
      <RouterLink to="/admin/content/laws" class="adm-chip" :class="{ 'is-on': isLaws }" :aria-current="isLaws ? 'page' : undefined">
        Laws<span v-if="lawTotal !== null">{{ lawTotal.toLocaleString() }}</span>
      </RouterLink>
    </div>

    <AdminLawsPanel v-if="isLaws" @total="lawTotal = $event" />

    <template v-else>
      <Message v-if="error" severity="error" :closable="false">{{ error }}</Message>
      <div class="filters">
        <label class="adm-field find">Find a circular
          <InputText v-model="search" type="search" placeholder="Reference or title" autocomplete="off" />
        </label>
        <label class="adm-field">Show
          <Select :model-value="show" :options="showOptions" option-label="label" option-value="value" @update:model-value="setQuery({ show: $event })" />
        </label>
        <label class="adm-field">Department
          <Select :model-value="department" :options="departmentOptions" option-label="label" option-value="value" @update:model-value="setQuery({ department: $event })" />
        </label>
      </div>

      <div class="adm-card">
        <div class="bar">
          <span class="adm-note">{{ pickedRows.length ? `${pickedRows.length} selected` : 'Select circulars to act on them' }}</span>
          <div class="adm-actions">
            <Button label="Fix problems" severity="secondary" outlined :disabled="busy || !broken.length" @click="fixPicked" />
            <Button label="Read scanned pages" severity="secondary" outlined :disabled="busy || !scanned.length" @click="readPicked" />
            <Button label="Run AI analysis" severity="secondary" outlined :disabled="busy || !pickedRows.length" @click="aiOpen = true" />
          </div>
        </div>
        <div class="adm-scroll">
          <table class="adm-table adm-stack" :aria-busy="loading">
            <thead>
              <tr>
                <th scope="col" class="pick"><Checkbox v-model="allPicked" binary :disabled="!rows.length" aria-label="Select every circular on this page" /></th>
                <th scope="col">Circular</th>
                <th scope="col" class="date">Date</th>
                <th scope="col" class="status">Status</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="row in rows" :key="row.id">
                <td class="tick"><Checkbox v-model="picked" :value="row.id" :aria-label="`Select ${row.reference || row.title}`" /></td>
                <th scope="row">
                  <RouterLink :to="`/circulars/${row.id}`">{{ row.reference || 'No reference' }}</RouterLink>
                  <div class="adm-note">{{ row.title }}</div>
                </th>
                <td>{{ formatDay(row.date) }}</td>
                <td>
                  <div :class="{ 'is-warn': row.problems.length }" :title="fileNote(row) || undefined">{{ statusOf(row) }}</div>
                  <div class="adm-note">{{ aiNote(row) }}</div>
                </td>
              </tr>
              <tr v-if="data && !rows.length"><td colspan="4" class="adm-note">No circulars match.</td></tr>
              <tr v-if="!data && loading"><td colspan="4" class="adm-note">Loading</td></tr>
            </tbody>
          </table>
        </div>
        <div v-if="data" class="bar foot">
          <span class="adm-note">{{ plural(data.total, 'circular') }}<template v-if="pages > 1">, page {{ page }} of {{ pages }}</template></span>
          <div v-if="pages > 1" class="adm-actions">
            <Button label="Previous" severity="secondary" outlined :disabled="page <= 1" @click="setQuery({ page: page - 1 })" />
            <Button label="Next" severity="secondary" outlined :disabled="page >= pages" @click="setQuery({ page: page + 1 })" />
          </div>
        </div>
      </div>

      <AdminAiDialog v-model:visible="aiOpen" :missing="missing" :ids="pickedRows.map((row) => row.id)" @started="picked = []" />
    </template>
  </div>
</template>

<style scoped>
.kinds,
.filters {
  display: flex;
  flex-wrap: wrap;
  gap: 0.75rem;
}

.kinds {
  gap: 0.5rem;
}

.filters .adm-field {
  flex: 0 1 17rem;
}

.filters .find {
  flex: 1 1 16rem;
}

.bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 0.5rem 1rem;
  min-height: 3.5rem;
  padding: 0.6rem 1rem;
  border-bottom: 1px solid var(--sbp-border);
}

.bar.foot {
  border-top: 1px solid var(--sbp-border);
  border-bottom: 0;
}

.pick {
  width: 3.25rem;
}

.date {
  width: 8.5rem;
}

.status {
  width: 17rem;
}
</style>
