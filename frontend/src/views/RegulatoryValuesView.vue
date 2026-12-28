<script setup lang="ts">
import { ref } from 'vue'
import { useRouter } from 'vue-router'
import Button from 'primevue/button'
import InputText from 'primevue/inputtext'
import InputNumber from 'primevue/inputnumber'
import Select from 'primevue/select'
import Checkbox from 'primevue/checkbox'
import Message from 'primevue/message'
import Paginator from 'primevue/paginator'
import ProgressSpinner from 'primevue/progressspinner'
import PageHeader from '@/components/PageHeader.vue'
import {
  queryCircularEntities,
  type CircularEntity,
  type EntityQueryParams,
  type EntityType,
} from '@/lib/api'
import { formatDate } from '@/lib/formatDate'

const router = useRouter()

const ENTITY_TYPE_OPTIONS: Array<{ label: string; value: EntityType | '' }> = [
  { label: 'Any type', value: '' },
  { label: 'Ratio', value: 'ratio' },
  { label: 'Monetary threshold', value: 'monetary_threshold' },
  { label: 'Percentage limit', value: 'percentage_limit' },
  { label: 'Numeric limit', value: 'numeric_limit' },
  { label: 'Deadline', value: 'deadline' },
  { label: 'Effective date', value: 'effective_date' },
]

const UNIT_OPTIONS = [
  { label: 'Any unit', value: '' },
  { label: '% (percent)', value: '%' },
  { label: 'PKR', value: 'PKR' },
  { label: 'USD', value: 'USD' },
  { label: 'times', value: 'times' },
  { label: 'days', value: 'days' },
  { label: 'months', value: 'months' },
]

// The corpus a value came from. "All" is the default because the values people look for
// — CAR, MCR, LTV ceilings — are stated in the Prudential Regulations and only moved by
// circulars; defaulting to circulars would hide the authoritative statement of each.
const SOURCE_OPTIONS: Array<{ label: string; value: 'all' | 'circulars' | 'laws' }> = [
  { label: 'All sources', value: 'all' },
  { label: 'Circulars', value: 'circulars' },
  { label: 'Laws & regulations', value: 'laws' },
]

const COMPARATOR_OPTIONS = [
  { label: 'Any', value: '' },
  { label: 'Minimum (≥)', value: 'min' },
  { label: 'Maximum (≤)', value: 'max' },
  { label: 'Exactly', value: 'exactly' },
  { label: 'Range', value: 'range' },
]

const metric = ref('')
const subject = ref('')
const department = ref('')
const entityType = ref<EntityType | ''>('')
const unit = ref('')
const comparator = ref('')
const minValue = ref<number | null>(null)
const maxValue = ref<number | null>(null)
const currentOnly = ref(false)
const sourceFilter = ref<'all' | 'circulars' | 'laws'>('all')

const results = ref<CircularEntity[]>([])
const total = ref(0)
const loading = ref(false)
const errorMessage = ref('')
const hasSearched = ref(false)

function displayValue(entity: CircularEntity): string {
  const prefix = entity.comparator === 'min' ? '≥ ' : entity.comparator === 'max' ? '≤ ' : ''
  if (entity.value_text) return `${prefix}${entity.value_text}`.trim()
  if (entity.effective_date) return formatDate(entity.effective_date)
  return entity.value_numeric != null ? `${prefix}${entity.value_numeric}` : '—'
}

const pageSize = 50
const page = ref(1)
let submitted: EntityQueryParams = {}

function runQuery() {
  if (loading.value) return
  // Keep paging through the submitted results while filters are being edited.
  submitted = {
    metric: metric.value.trim() || undefined,
    subject: subject.value.trim() || undefined,
    department: department.value.trim() || undefined,
    entity_type: entityType.value || undefined,
    unit: unit.value || undefined,
    comparator: comparator.value || undefined,
    min_value: minValue.value ?? undefined,
    max_value: maxValue.value ?? undefined,
    current_only: currentOnly.value || undefined,
    source: sourceFilter.value,
    per_page: pageSize,
  }
  void loadPage(1)
}

async function loadPage(nextPage: number) {
  if (loading.value) return
  loading.value = true
  errorMessage.value = ''
  hasSearched.value = true
  try {
    const response = await queryCircularEntities({ ...submitted, page: nextPage })
    page.value = response.page
    results.value = response.results
    total.value = response.total
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : 'Query failed.'
    results.value = []
    total.value = 0
  } finally {
    loading.value = false
  }
}

function resetFilters() {
  results.value = []
  total.value = 0
  hasSearched.value = false
  errorMessage.value = ''
  metric.value = ''
  subject.value = ''
  department.value = ''
  entityType.value = ''
  unit.value = ''
  comparator.value = ''
  minValue.value = null
  maxValue.value = null
  currentOnly.value = false
  sourceFilter.value = 'all'
}

function openCircular(id?: string) {
  if (!id) return
  void router.push({ path: `/circulars/${id}` })
}

/** A value stated by a regulation opens the regulation, not a circular. */
function openSource(entity: CircularEntity) {
  if (entity.document) {
    void router.push({ path: `/laws/${encodeURIComponent(entity.document.id)}` })
    return
  }
  openCircular(entity.circular?.id)
}

function sourceLabel(entity: CircularEntity): string {
  if (entity.document) {
    // A part never appears without its container.
    const part = entity.document.part_label
    const name = entity.document.display_title
    return entity.document.parent_title
      ? `${entity.document.parent_title} — ${part || name}`
      : name
  }
  return entity.circular?.reference || entity.circular?.title || 'Open'
}

/** The one-word caveat next to a source: superseded circular, or superseded edition. */
function sourceFlag(entity: CircularEntity): string {
  if (entity.document) return entity.document.in_force ? '' : 'superseded edition'
  const status = entity.circular?.status
  return status && status !== 'active' ? status : ''
}
</script>

<template>
  <section class="view-stack">
    <PageHeader
      eyebrow="Values"
      title="Regulatory values"
      description="Ratios, thresholds, limits and deadlines extracted from circulars and regulations."
    />

    <form class="values-filters" @submit.prevent="runQuery">
      <div class="filter-field">
        <label>Metric</label>
        <InputText v-model="metric" placeholder="CAR, LCR, Paid-up Capital…" />
      </div>
      <div class="filter-field">
        <label>Applies to</label>
        <InputText v-model="subject" placeholder="MFB, banks, DFIs…" />
      </div>
      <div class="filter-field">
        <label>Type</label>
        <Select v-model="entityType" :options="ENTITY_TYPE_OPTIONS" option-label="label" option-value="value" />
      </div>
      <div class="filter-field">
        <label>Unit</label>
        <Select v-model="unit" :options="UNIT_OPTIONS" option-label="label" option-value="value" />
      </div>
      <div class="filter-field">
        <label>Comparator</label>
        <Select v-model="comparator" :options="COMPARATOR_OPTIONS" option-label="label" option-value="value" />
      </div>
      <div class="filter-field">
        <label>Min value</label>
        <InputNumber v-model="minValue" :use-grouping="false" placeholder="e.g. 10" />
      </div>
      <div class="filter-field">
        <label>Max value</label>
        <InputNumber v-model="maxValue" :use-grouping="false" />
      </div>
      <div class="filter-field">
        <label>Department</label>
        <InputText v-model="department" placeholder="BPRD, Exchange Policy…" />
      </div>
      <div class="filter-field">
        <label>Source</label>
        <Select v-model="sourceFilter" :options="SOURCE_OPTIONS" option-label="label" option-value="value" />
      </div>
      <div class="filter-field filter-checkbox">
        <Checkbox v-model="currentOnly" input-id="current-only" binary />
        <label for="current-only">Current only (exclude superseded; latest per metric)</label>
      </div>
      <div class="filter-actions">
        <Button type="submit" label="Search" icon="pi pi-search" :loading="loading" />
        <Button type="button" label="Reset" :disabled="loading" icon="pi pi-times" severity="secondary" text @click="resetFilters" />
      </div>
    </form>

    <Message v-if="errorMessage" severity="error" :closable="false">{{ errorMessage }}</Message>

    <div v-if="loading" class="values-loading"><ProgressSpinner /><span>Querying…</span></div>

    <template v-else-if="hasSearched">
      <p class="values-count">{{ total.toLocaleString() }} value{{ total === 1 ? '' : 's' }} found</p>
      <div v-if="results.length" class="values-table-wrap">
        <table class="values-table">
          <thead>
            <tr>
              <th>Metric</th>
              <th>Value</th>
              <th>Applies to</th>
              <th>Effective</th>
              <th>Source</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="entity in results" :key="entity.id">
              <td class="col-metric">{{ entity.metric || '—' }}</td>
              <td class="col-value">
                {{ displayValue(entity) }}
                <span v-if="entity.unit && entity.unit !== '%' && !entity.value_text?.includes(entity.unit)" class="unit">{{ entity.unit }}</span>
              </td>
              <td>{{ entity.subject || '' }}</td>
              <td class="col-date">{{ entity.effective_date ? formatDate(entity.effective_date) : '' }}</td>
              <td>
                <button type="button" class="circular-link" @click="openSource(entity)">
                  {{ sourceLabel(entity) }}
                </button>
                <!-- Which corpus stated it: a Prudential Regulation and a circular that
                     moved it by a point are different kinds of authority. -->
                <span v-if="entity.document" class="source-kind">{{ entity.document.doc_type || 'regulation' }}</span>
                <span v-if="sourceFlag(entity)" class="status-flag">{{ sourceFlag(entity) }}</span>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      <Message v-else severity="info" :closable="false">
        No values matched. Try broadening the filters, or generate "Regulatory Values" on more circulars and regulations.
      </Message>
      <Paginator
        v-if="total > pageSize"
        :first="(page - 1) * pageSize"
        :rows="pageSize"
        :total-records="total"
        @page="loadPage($event.page + 1)"
      />
    </template>

    <Message v-else severity="info" :closable="false">
      Set filters and search. Examples: unit "%", comparator "Minimum", min value 10 → thresholds above 10%.
      Or metric "Paid-up Capital", applies to "MFB", current only → the current minimum capital for MFBs.
    </Message>
  </section>
</template>

<style scoped>
.values-filters {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 0.75rem 1rem;
  align-items: end;
  padding: 1rem;
  border: 1px solid var(--sbp-border);
  border-radius: var(--sbp-radius-lg);
  background: var(--sbp-surface);
}

.filter-field {
  display: flex;
  flex-direction: column;
  gap: 0.3rem;
}

.filter-field > label {
  font-size: var(--sbp-fs-meta);
  font-weight: 600;
  text-transform: uppercase;
  letter-spacing: 0.03em;
  color: var(--sbp-muted);
}

.filter-field :deep(.p-inputtext),
.filter-field :deep(.p-select),
.filter-field :deep(.p-inputnumber) {
  width: 100%;
}

.filter-checkbox {
  flex-direction: row;
  align-items: center;
  gap: 0.5rem;
  grid-column: 1 / -1;
}

.filter-checkbox > label {
  text-transform: none;
  font-weight: 500;
  font-size: var(--sbp-fs-body);
  color: var(--p-text-color, inherit);
}

.filter-actions {
  grid-column: 1 / -1;
  display: flex;
  gap: 0.5rem;
}

.values-loading {
  display: flex;
  align-items: center;
  gap: 0.75rem;
  color: var(--sbp-muted);
}

.values-count {
  margin: 0;
  font-weight: 600;
}

/* On a phone the columns still need more than the screen, so the table scrolls, not the page. */
.values-table-wrap {
  overflow-x: auto;
}

.values-table {
  width: 100%;
  border-collapse: collapse;
  font-size: var(--sbp-fs-body);
}

.values-table tbody tr {
  content-visibility: auto;
  contain-intrinsic-size: auto 42px;
}

.values-table th,
.values-table td {
  padding: 0.5rem 0.6rem;
  text-align: left;
  vertical-align: top;
  border-bottom: 1px solid var(--sbp-border);
}

.values-table thead th {
  font-size: var(--sbp-fs-meta);
  text-transform: uppercase;
  letter-spacing: 0.04em;
  color: var(--sbp-muted);
}

/* Both wrap: held to one line, a long metric pushed the Source column off the screen. */
.col-metric { font-weight: 600; }
.col-value { font-variant-numeric: tabular-nums; }
.col-date { white-space: nowrap; color: var(--sbp-muted); }
.unit { color: var(--sbp-muted); margin-left: 0.2rem; }

.circular-link {
  background: none;
  border: none;
  padding: 0;
  color: var(--p-primary-color, #2563eb);
  cursor: pointer;
  text-align: left;
  font: inherit;
}

.circular-link:hover { text-decoration: underline; }

.status-flag {
  margin-left: 0.4rem;
  font-size: var(--sbp-fs-meta);
  text-transform: uppercase;
  color: #b45309;
}

.source-kind {
  margin-left: 0.4rem;
  font-size: var(--sbp-fs-eyebrow);
  letter-spacing: 0.06em;
  text-transform: uppercase;
  color: var(--sbp-muted);
}

@media (max-width: 820px) {
  .values-filters {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}

/* Two columns on a phone left each field ~124px, which clipped every placeholder
   ("MFB, ban…", "BPRD, Excha…") and truncated the Source select to "All so…". */
@media (max-width: 768px) {
  .values-filters {
    grid-template-columns: minmax(0, 1fr);
  }

  .filter-actions {
    flex-wrap: wrap;
  }

  .values-table {
    min-width: 44rem;
  }
}
</style>
