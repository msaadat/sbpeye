<script setup lang="ts">
/**
 * Limits, rates and deadlines read out of circulars and laws, grouped under the document that
 * states them. Everything held is shown at first; the search and filters narrow it.
 */
import { computed, onMounted, reactive, ref, watch } from 'vue'
import Button from 'primevue/button'
import Checkbox from 'primevue/checkbox'
import InputNumber from 'primevue/inputnumber'
import InputText from 'primevue/inputtext'
import Select from 'primevue/select'
import StateBlock from '@/components/StateBlock.vue'
import { queryCircularEntities, type CircularEntity, type EntityQueryParams, type EntityType } from '@/lib/api'
import { circularStanding, standingColor, standingLabel } from '@/lib/circularStatus'
import { displayTitle } from '@/lib/displayTitle'
import { formatDate } from '@/lib/formatDate'
import { valueBound, valueFigure, valueWording } from '@/lib/regulatoryValue'
import { useKeepScroll } from '@/lib/useKeepScroll'

const TYPES: Array<{ label: string; value: EntityType | '' }> = [
  { label: 'All', value: '' },
  { label: 'Amounts', value: 'monetary_threshold' },
  { label: 'Percentages', value: 'percentage_limit' },
  { label: 'Limits', value: 'numeric_limit' },
  { label: 'Deadlines', value: 'deadline' },
  { label: 'Effective dates', value: 'effective_date' },
  { label: 'Ratios', value: 'ratio' },
]

const UNITS = [
  { label: 'Any', value: '' },
  { label: 'Percent', value: '%' },
  { label: 'PKR', value: 'PKR' },
  { label: 'USD', value: 'USD' },
  { label: 'Times', value: 'times' },
  { label: 'Days', value: 'days' },
  { label: 'Months', value: 'months' },
]

const COMPARISONS = [
  { label: 'Any', value: '' },
  { label: 'At least', value: 'min' },
  { label: 'At most', value: 'max' },
  { label: 'Exactly', value: 'exactly' },
  { label: 'A range', value: 'range' },
]

// Both by default: the values people look for (CAR, MCR, loan-to-value ceilings) are stated in
// the Prudential Regulations and only moved by circulars.
const SOURCES: Array<{ label: string; value: 'all' | 'circulars' | 'laws' }> = [
  { label: 'Any', value: 'all' },
  { label: 'Circulars', value: 'circulars' },
  { label: 'Laws and regulations', value: 'laws' },
]

const PAGE_SIZE = 50

const blank = () => ({
  subject: '',
  unit: '',
  comparator: '',
  minValue: null as number | null,
  maxValue: null as number | null,
  department: '',
  source: 'all' as 'all' | 'circulars' | 'laws',
})

/** What is typed in the search box, and what was last searched for. */
const query = ref('')
const metric = ref('')
const type = ref<EntityType | ''>('')
const currentOnly = ref(false)
const filters = reactive(blank())
const filtersOpen = ref(false)

const results = ref<CircularEntity[]>([])
const total = ref(0)
/** Everything held, whatever is being looked for. */
const held = ref(0)
const counts = ref<Partial<Record<EntityType | 'all', number>>>({})
const page = ref(1)
const loading = ref(false)
const loadingMore = ref(false)
const loaded = ref(false)
const errorMessage = ref('')

const activeFilters = computed(() => {
  const unset = blank()
  return (Object.keys(unset) as Array<keyof typeof unset>).filter((key) => filters[key] !== unset[key]).length
})
const narrowed = computed(() => Boolean(activeFilters.value || metric.value || type.value || currentOnly.value))

const params = computed<EntityQueryParams>(() => ({
  metric: metric.value || undefined,
  entity_type: type.value || undefined,
  subject: filters.subject.trim() || undefined,
  department: filters.department.trim() || undefined,
  unit: filters.unit || undefined,
  comparator: filters.comparator || undefined,
  min_value: filters.minValue ?? undefined,
  max_value: filters.maxValue ?? undefined,
  current_only: currentOnly.value || undefined,
  source: filters.source,
  group: true,
  per_page: PAGE_SIZE,
}))

let latest = 0

async function load(next = 1): Promise<void> {
  const request = ++latest
  loading.value = next === 1
  loadingMore.value = next > 1
  errorMessage.value = ''
  try {
    const response = await queryCircularEntities({ ...params.value, page: next })
    if (request !== latest) return
    page.value = next
    results.value = next === 1 ? response.results : [...results.value, ...response.results]
    total.value = response.total
    counts.value = response.types ?? {}
    if (!narrowed.value) held.value = response.total
    loaded.value = true
  } catch (error) {
    if (request !== latest) return
    errorMessage.value = error instanceof Error ? error.message : 'The values could not be loaded.'
  } finally {
    if (request === latest) loading.value = loadingMore.value = false
  }
}

watch(params, () => void load())
onMounted(() => void load())
useKeepScroll(['.app-body'])

function search(): void {
  metric.value = query.value.trim()
}

function clearSearch(): void {
  query.value = metric.value = ''
}

function clearFilters(): void {
  clearSearch()
  type.value = ''
  currentOnly.value = false
  Object.assign(filters, blank())
}

interface Group {
  key: string
  to: string
  title: string
  /** The circular's reference, or what kind of law it is. */
  kind: string
  date: string
  standing: string
  standingColor: string
  /** Said once for the document when every value in it is about the same people. */
  subject: string
  values: CircularEntity[]
}

const capital = (text: string) => text.charAt(0).toUpperCase() + text.slice(1)

function describe(entity: CircularEntity): Omit<Group, 'key' | 'subject' | 'values'> {
  const { circular, document } = entity
  if (document) {
    // A part never appears without the document it belongs to.
    const title = document.parent_title
      ? `${displayTitle(document.parent_title)}: ${document.part_label || displayTitle(document.display_title)}`
      : displayTitle(document.display_title)
    return {
      to: `/laws/${encodeURIComponent(document.id)}`,
      title,
      kind: capital(document.doc_type || 'regulation'),
      date: '',
      standing: document.in_force ? '' : 'Earlier edition',
      standingColor: standingColor('superseded'),
    }
  }
  const changed = circular && circularStanding(circular.status) !== 'in-force'
  return {
    to: `/circulars/${encodeURIComponent(circular?.id ?? entity.circular_id ?? '')}`,
    title: displayTitle(circular?.title || circular?.reference || 'Open the circular'),
    kind: circular?.reference ?? '',
    date: formatDate(circular?.date),
    standing: changed ? standingLabel(circular.status) : '',
    standingColor: standingColor(circular?.status),
  }
}

const groups = computed<Group[]>(() => {
  const found = new Map<string, Group>()
  for (const entity of results.value) {
    const key = entity.circular_id ?? entity.document_id ?? String(entity.id)
    let group = found.get(key)
    if (!group) {
      group = { key, ...describe(entity), subject: '', values: [] }
      found.set(key, group)
    }
    group.values.push(entity)
  }
  for (const group of found.values()) {
    const [first, ...rest] = group.values
    if (rest.length && first.subject && rest.every((entity) => entity.subject === first.subject)) group.subject = first.subject
  }
  return [...found.values()]
})

const summary = computed(() => {
  const word = `value${total.value === 1 ? '' : 's'}`
  return metric.value
    ? `${total.value.toLocaleString()} ${word} for “${metric.value}”`
    : `${total.value.toLocaleString()} ${word}`
})
</script>

<template>
  <section class="values-view">
    <header class="values-band">
      <h1>{{ held ? `${held.toLocaleString()} limits, rates and deadlines` : 'Limits, rates and deadlines' }}</h1>

      <form class="values-search" role="search" @submit.prevent="search">
        <span class="sbp-search-field">
          <i class="pi pi-search" />
          <input v-model="query" type="search" placeholder="Search a limit, ratio or deadline" aria-label="Search a limit, ratio or deadline">
          <button v-if="query" type="button" class="sbp-search-clear" aria-label="Clear search" title="Clear search" @click="clearSearch">
            <i class="pi pi-times" />
          </button>
        </span>
        <button
          type="button"
          class="filters-button"
          aria-controls="values-filters"
          :aria-expanded="filtersOpen"
          @click="filtersOpen = !filtersOpen"
        >
          <i class="pi pi-sliders-h" />Filters<span v-if="activeFilters" class="filters-on"><span class="sr-only">, </span>{{ activeFilters }} on</span>
        </button>
      </form>

      <div v-show="filtersOpen" id="values-filters" class="filters">
        <label>Applies to
          <InputText :model-value="filters.subject" placeholder="Banks, MFBs, DFIs" @change="filters.subject = ($event.target as HTMLInputElement).value" />
        </label>
        <div><span id="values-unit">Unit</span>
          <Select v-model="filters.unit" :options="UNITS" option-label="label" option-value="value" placeholder="Any" aria-labelledby="values-unit" />
        </div>
        <div><span id="values-comparison">Comparison</span>
          <Select v-model="filters.comparator" :options="COMPARISONS" option-label="label" option-value="value" placeholder="Any" aria-labelledby="values-comparison" />
        </div>
        <label>From
          <InputNumber v-model="filters.minValue" :use-grouping="false" :max-fraction-digits="4" placeholder="Lowest value" />
        </label>
        <label>To
          <InputNumber v-model="filters.maxValue" :use-grouping="false" :max-fraction-digits="4" placeholder="Highest value" />
        </label>
        <label>Department
          <InputText :model-value="filters.department" placeholder="BPRD" @change="filters.department = ($event.target as HTMLInputElement).value" />
        </label>
        <div><span id="values-source">Source</span>
          <Select v-model="filters.source" :options="SOURCES" option-label="label" option-value="value" aria-labelledby="values-source" />
        </div>
      </div>

      <div class="types" role="group" aria-label="Kind of value">
        <template v-for="option in TYPES" :key="option.value">
          <button
            v-if="!option.value || counts[option.value] || type === option.value"
            type="button"
            :aria-pressed="type === option.value"
            @click="type = option.value"
          >{{ option.label }} <span v-if="loaded">{{ (counts[option.value || 'all'] ?? 0).toLocaleString() }}</span></button>
        </template>
      </div>
    </header>

    <div class="values-body">
      <div class="values-line">
        <span aria-live="polite">{{ loaded ? summary : 'Loading…' }}<template v-if="loaded && total">, newest document first</template></span>
        <button v-if="narrowed" type="button" class="values-clear" @click="clearFilters">Clear search and filters</button>
        <label title="Leaves out superseded and withdrawn documents and earlier editions, and keeps the latest of each limit">
          <Checkbox v-model="currentOnly" binary /> Current values only
        </label>
      </div>

      <StateBlock
        v-if="errorMessage"
        state="error"
        title="The values could not be loaded"
        :message="errorMessage"
        action-label="Try again"
        @action="load()"
      />
      <StateBlock v-else-if="!loaded" state="loading" title="Loading values" />
      <StateBlock
        v-else-if="!total && narrowed"
        state="empty"
        title="No values match"
        message="Try a broader search or fewer filters."
        action-label="Clear search and filters"
        @action="clearFilters"
      />
      <StateBlock
        v-else-if="!total"
        state="empty"
        title="No values yet"
        message="They appear here once circulars or regulations have been analysed for regulatory values."
      />

      <template v-else>
        <div class="groups" :class="{ 'is-loading': loading }">
          <section v-for="group in groups" :key="group.key" class="group">
            <div class="group-source">
              <h2><RouterLink :to="group.to">{{ group.title }}</RouterLink></h2>
              <p>{{ group.kind }}</p>
              <p v-if="group.date">{{ group.date }}<template v-if="group.standing"> · <span :style="{ color: group.standingColor }">{{ group.standing }}</span></template></p>
              <p v-else-if="group.standing" :style="{ color: group.standingColor }">{{ group.standing }}</p>
              <p v-if="group.subject" class="group-subject">Applies to {{ group.subject }}</p>
            </div>
            <ul>
              <li v-for="entity in group.values" :key="entity.id">
                <strong :class="{ long: valueFigure(entity).length > 18 }">{{ valueFigure(entity) }}</strong>
                <span v-if="valueBound(entity)" class="bound">{{ valueBound(entity) }}</span>
                <span>{{ entity.metric || 'Not named' }}<template v-if="entity.subject && !group.subject">, <span class="bound">{{ entity.subject }}</span></template></span>
                <q v-if="valueWording(entity)">{{ valueWording(entity) }}</q>
              </li>
            </ul>
          </section>
        </div>

        <div v-if="results.length < total" class="values-more">
          <Button label="Show more" severity="secondary" outlined :loading="loadingMore" @click="load(page + 1)" />
          <span>{{ results.length.toLocaleString() }} of {{ total.toLocaleString() }}</span>
        </div>
        <p class="values-note">Read from the documents by AI. Open the source before relying on a value.</p>
      </template>
    </div>
  </section>
</template>

<style scoped>
.values-view {
  min-height: 100%;
  background: var(--sbp-bg);
}

/* ---- Band ---- */
.values-band {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 1rem;
  padding: 1.35rem 1.75rem;
  color: #fff;
  background: var(--sbp-rail);
}

h1 {
  margin: 0;
  font-family: var(--sbp-font-serif);
  font-size: 1.75rem;
  font-weight: 600;
  line-height: 1.2;
}

.values-band :is(.filters-button, .types button):focus-visible {
  outline: 2px solid #e8bf63;
  outline-offset: 2px;
}

.values-search {
  display: flex;
  gap: 0.5rem;
}

.values-search .sbp-search-field {
  flex: 1 1 auto;
  min-height: 2.6rem;
}

.filters-button {
  display: inline-flex;
  align-items: center;
  gap: 0.5rem;
  flex: none;
  padding: 0 0.9rem;
  border: 1px solid var(--sbp-border);
  border-radius: var(--sbp-radius);
  color: var(--sbp-text);
  background: var(--sbp-surface);
  font: inherit;
  cursor: pointer;
}

.filters-button:hover {
  background: var(--sbp-subtle);
}

.filters-on {
  color: var(--sbp-green-text);
  font-weight: 600;
}

.filters {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(9rem, 1fr));
  gap: 0.75rem;
}

.filters > * {
  display: grid;
  gap: 0.25rem;
  align-content: start;
  min-width: 0;
  color: var(--sbp-rail-text);
  font-size: var(--sbp-fs-meta);
}

.filters :deep(:is(.p-inputtext, .p-select, .p-inputnumber)) {
  width: 100%;
  min-width: 0;
}

.types {
  display: flex;
  flex-wrap: wrap;
  gap: 0.5rem;
}

.types button {
  flex: none;
  min-height: 2.25rem;
  padding: 0 0.9rem;
  border: 0;
  border-radius: var(--sbp-radius-pill);
  color: #fff;
  background: rgb(255 255 255 / 0.12);
  font: inherit;
  font-size: var(--sbp-fs-sm);
  font-variant-numeric: tabular-nums;
  cursor: pointer;
}

.types button:hover {
  background: rgb(255 255 255 / 0.2);
}

.types button[aria-pressed='true'] {
  color: #0c3f31;
  background: #fff;
  font-weight: 600;
}

/* ---- Values ---- */
.values-body {
  padding: 1rem 1.75rem 2rem;
}

.values-line {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.25rem 1rem;
  min-height: 2.25rem;
  padding-bottom: 0.75rem;
  color: var(--sbp-muted);
}

.values-line label {
  display: flex;
  align-items: center;
  gap: 0.5rem;
  margin-left: auto;
  color: var(--sbp-text);
  cursor: pointer;
}

.values-clear {
  padding: 0;
  border: 0;
  color: var(--sbp-green-text);
  background: none;
  font: inherit;
  text-decoration: underline;
  text-underline-offset: 0.18em;
  cursor: pointer;
}

.groups {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 0.9rem;
  transition: opacity 0.15s ease;
}

.groups.is-loading {
  opacity: 0.55;
}

.group {
  display: grid;
  grid-template-columns: minmax(14rem, 20rem) minmax(0, 1fr);
  gap: 1rem 2rem;
  padding: 1.25rem 1.5rem;
  border-radius: 0.75rem;
  background: var(--sbp-surface);
  box-shadow: var(--sbp-shadow-paper);
}

h2 {
  margin: 0 0 0.25rem;
  font-size: var(--sbp-fs-body);
  font-weight: 600;
  line-height: 1.4;
  overflow-wrap: anywhere;
}

h2 a {
  color: inherit;
  text-decoration: none;
}

h2 a:hover {
  text-decoration: underline;
  text-underline-offset: 0.18em;
}

/* Stays beside its values when there are more of them than fit on the screen. */
.group-source {
  position: sticky;
  top: 1.25rem;
  align-self: start;
}

.group-source p {
  margin: 0;
  color: var(--sbp-muted);
  font-size: var(--sbp-fs-meta);
}

.group-source .group-subject {
  margin-top: 0.5rem;
  color: var(--sbp-text);
}

ul {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(11.5rem, 1fr));
  gap: 1.25rem 1.5rem;
  margin: 0;
  padding: 0;
  list-style: none;
}

li {
  display: grid;
  gap: 0.15rem;
  align-content: start;
  min-width: 0;
  font-size: var(--sbp-fs-sm);
  line-height: 1.4;
  overflow-wrap: anywhere;
}

li strong {
  color: var(--sbp-green-text);
  font-family: var(--sbp-font-serif);
  font-size: 1.75rem;
  font-weight: 600;
  line-height: 1.15;
}

/* Words rather than a figure. */
li strong.long {
  font-size: var(--sbp-fs-title);
  line-height: 1.35;
}

.bound,
li q,
.values-note,
.values-more {
  color: var(--sbp-muted);
}

li q {
  font-size: var(--sbp-fs-meta);
}

.values-more {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.5rem 1rem;
  padding-top: 1rem;
  font-size: var(--sbp-fs-sm);
}

.values-note {
  margin: 1rem 0 0;
  font-size: var(--sbp-fs-meta);
}

.sr-only {
  position: absolute;
  width: 1px;
  height: 1px;
  overflow: hidden;
  clip-path: inset(50%);
}

@media (max-width: 960px) {
  .values-band,
  .values-body {
    padding-inline: 1rem;
  }

  .group {
    grid-template-columns: minmax(0, 1fr);
    padding: 1rem 1.1rem;
  }

  .group-source {
    position: static;
  }
}

@media (max-width: 768px) {
  .types {
    flex-wrap: nowrap;
    margin-inline: -1rem;
    padding-inline: 1rem;
    overflow-x: auto;
    scrollbar-width: none;
  }

  .types button,
  .filters-button,
  .values-line label {
    min-height: 2.75rem;
  }

  .values-line label {
    margin-left: 0;
  }

  .values-clear,
  .filters :deep(:is(.p-inputtext, .p-select)) {
    min-height: 2.75rem;
  }

  ul {
    grid-template-columns: repeat(auto-fill, minmax(8rem, 1fr));
  }

  li strong {
    font-size: 1.5rem;
  }
}
</style>
