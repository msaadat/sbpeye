<script setup lang="ts">
/** The current rates, grouped as SBP groups them. A rate with past values opens its chart. */
import { computed, onMounted, ref } from 'vue'
import Button from 'primevue/button'
import Dialog from 'primevue/dialog'
import SelectButton from 'primevue/selectbutton'

import SeriesChart from '@/components/SeriesChart.vue'
import { getEcoHistory, getEcoIndicators, type EcoHistory, type EcoIndicator } from '@/lib/api'
import { inForce } from '@/lib/chartLines'
import { downloadSeriesCsv } from '@/lib/csv'
import { formatDay } from '@/views/admin/adminFormat'

const ORDER = ['Policy rate', 'KIBOR', 'Exchange rate', 'Money market', 'Reserves', 'EasyData', 'Auction cut-offs']
const TITLES: Record<string, string> = { EasyData: 'Other indicators', 'Exchange rate': 'USD/PKR' }

const items = ref<EcoIndicator[]>([])
const failed = ref('')

const groups = computed(() => {
  const found = new Map<string, EcoIndicator[]>()
  for (const item of items.value) found.set(item.category, [...(found.get(item.category) ?? []), item])
  return [...found].sort(([a], [b]) => ORDER.indexOf(a) - ORDER.indexOf(b)).map(([name, rows]) => {
    const dates = new Set(rows.map((row) => row.as_of))
    return {
      name,
      title: TITLES[name] ?? name,
      rows,
      // One date for the card when its rows agree, else one beside each row.
      date: dates.size === 1 ? rows[0].as_of : null,
      undated: rows.every((row) => !row.as_of),
      stale: rows.some((row) => row.stale_note),
    }
  })
})

function figure(item: EcoIndicator): string {
  if (item.value === null) return item.value_text ?? ''
  const text = item.value.toLocaleString(undefined, { maximumFractionDigits: 4 })
  return item.unit?.startsWith('%') || item.unit === 'Percent' ? `${text}%` : text
}

/** The category is the card's title, so a row need not repeat it. */
function short(item: EcoIndicator): string {
  const text = item.name
    .replace(/^KIBOR /, '')
    .replace(item.category === 'Exchange rate' ? /^USD\/PKR exchange rate, / : /, cut-off yield$/, '')
  return text[0].toUpperCase() + text.slice(1)
}

/* ---------------------------------------------------------------------- history */

const RANGES = [{ label: '1 year', years: 1 }, { label: '5 years', years: 5 }, { label: 'All', years: 0 }]
const open = ref(false)
const chosen = ref<EcoIndicator | null>(null)
const history = ref<EcoHistory | null>(null)
const historyError = ref('')
const years = ref(1)

/** The period chosen: what is drawn, and the values with the dates SBP gave them. */
const period = computed(() => {
  const all = history.value?.points ?? []
  const end = history.value?.known_until ?? all[all.length - 1]?.[0]
  if (!end) return { levels: all, observed: all }
  let start = all[0][0]
  if (years.value) {
    const from = new Date(`${end}T00:00:00Z`)
    from.setUTCFullYear(from.getUTCFullYear() - years.value)
    start = [start, from.toISOString().slice(0, 10)].sort()[1]
  }
  if (history.value?.holds) return inForce(all, start, end)
  const shown = all.filter(([day]) => day >= start)
  return { levels: shown, observed: shown }
})
const points = computed(() => period.value.levels)
const lines = computed(() => (history.value ? [{ label: history.value.name, holds: history.value.holds, points: points.value }] : []))

async function show(item: EcoIndicator): Promise<void> {
  chosen.value = item
  history.value = null
  historyError.value = ''
  open.value = true
  try {
    const loaded = await getEcoHistory(item.id)
    if (chosen.value?.id !== item.id) return
    history.value = loaded
    // An annual series has nothing to draw in one year.
    years.value = 1
    if (points.value.length < 12) years.value = 0
  } catch (error) {
    historyError.value = (error as Error).message
  }
}

async function load(): Promise<void> {
  failed.value = ''
  try {
    items.value = await getEcoIndicators()
  } catch (error) {
    failed.value = (error as Error).message
  }
}

onMounted(load)
defineExpose({ load })
</script>

<template>
  <p v-if="failed" class="rates-failed">
    Current rates could not be loaded. {{ failed }} <Button label="Try again" size="small" text @click="load" />
  </p>
  <section v-else-if="groups.length" class="rates" aria-label="Current rates">
    <article v-for="group in groups" :key="group.name" class="rate-card" :class="{ wide: group.rows.length > 8 }">
      <header>
        <h2>{{ group.title }}</h2>
        <span v-if="group.date">{{ formatDay(group.date) }}</span>
      </header>
      <ul>
        <li v-for="item in group.rows" :key="item.id">
          <button type="button" :title="`History of ${item.name}`" @click="show(item)">
            <span class="name">{{ short(item) }}
              <small v-if="!group.date && !group.undated">{{ item.as_of ? formatDay(item.as_of) : 'No date given' }}</small>
            </span>
            <span class="value" :class="{ words: item.value === null }">{{ figure(item) }}</span>
          </button>
        </li>
      </ul>
      <p v-if="group.stale" class="stale"><i class="pi pi-exclamation-triangle" /> May be out of date: SBP has not been read for over two days.</p>
      <p v-else-if="group.name === 'Reserves'" class="unit">USD million</p>
    </article>
  </section>

  <Dialog v-model:visible="open" modal :header="chosen?.name" :style="{ width: 'min(46rem, 94vw)' }">
    <p v-if="historyError">{{ historyError }}</p>
    <p v-else-if="!history" class="muted">Loading…</p>
    <template v-else>
      <div class="history-head">
        <span class="muted">{{ chosen?.unit }}</span>
        <SelectButton v-if="history.points.length > 1" v-model="years" :options="RANGES" option-label="label" option-value="years" :allow-empty="false" size="small" aria-label="Period" />
      </div>
      <SeriesChart v-if="points.length > 1" :lines="lines" :unit="history.unit" />
      <p v-else class="muted">
        {{ history.points.length ? `Only one past value is held, from ${formatDay(history.points[0][0])}. More are added as SBP publishes them.` : 'No past values are held for this yet.' }}
      </p>
      <details v-if="points.length > 1" class="values">
        <summary>{{ history.holds ? 'Values and when each took effect' : `All ${points.length.toLocaleString()} values` }}</summary>
        <div>
          <table>
            <thead><tr><th>Date</th><th>{{ history.unit || 'Value' }}</th></tr></thead>
            <tbody><tr v-for="[day, value] in [...period.observed].reverse()" :key="day"><td>{{ formatDay(day) }}</td><td>{{ value.toLocaleString(undefined, { maximumFractionDigits: 4 }) }}</td></tr></tbody>
          </table>
        </div>
      </details>
      <div class="history-foot">
        <span class="muted">Source: <a :href="chosen?.source_url" target="_blank" rel="noopener noreferrer">{{ history.source }}</a></span>
        <!-- Every value held, whatever period the chart shows; the label says so. -->
        <Button
          v-if="history.points.length"
          label="Download full history (CSV)"
          icon="pi pi-download"
          size="small"
          severity="secondary"
          outlined
          @click="downloadSeriesCsv(history)"
        />
      </div>
    </template>
  </Dialog>
</template>

<style scoped>
.rates {
  /* Columns, not a grid: the cards differ in height, and a grid row leaves the gap. */
  columns: 19rem;
  column-gap: 1rem;
  margin-bottom: -1rem;
}

.rate-card {
  margin-bottom: 1rem;
  break-inside: avoid;
  padding: 1rem 0 0.5rem;
  border: 1px solid var(--sbp-border);
  border-radius: var(--sbp-radius-lg);
  background: var(--sbp-surface);
}

.rate-card.wide {
  column-span: all;
  margin-top: 1rem;
}

.rate-card.wide ul {
  columns: 20rem;
  column-gap: 0;
}

.rate-card header {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 1rem;
  padding: 0 1.1rem 0.4rem;
}

.rate-card h2 {
  margin: 0;
  font-size: var(--sbp-fs-body);
  font-weight: 600;
}

.rate-card header span,
.rate-card small,
.unit,
.muted {
  color: var(--sbp-muted);
  font-size: var(--sbp-fs-meta);
}

.rate-card ul {
  margin: 0;
  padding: 0;
  list-style: none;
}

.rate-card li {
  break-inside: avoid;
}

.rate-card button {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 1rem;
  width: 100%;
  padding: 0.4rem 1.1rem;
  border: 0;
  background: none;
  color: inherit;
  font: inherit;
  font-size: var(--sbp-fs-sm);
  text-align: left;
  cursor: pointer;
}

.rate-card button:hover {
  background: var(--sbp-subtle);
}

.rate-card button:focus-visible {
  outline: 2px solid var(--sbp-green-text);
  outline-offset: -2px;
}

.rate-card small {
  display: block;
}

.value {
  flex: none;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
}

.value.words {
  color: var(--sbp-muted);
  font-weight: 400;
}

.unit,
.stale {
  margin: 0.3rem 1.1rem 0.4rem;
  font-size: var(--sbp-fs-meta);
}

.history-head,
.history-foot {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 0.5rem 1rem;
}

.history-head {
  margin-bottom: 0.75rem;
}

.history-foot {
  margin-top: 0.75rem;
}

.values {
  margin: 0.75rem 0;
}

.values summary {
  cursor: pointer;
  font-size: var(--sbp-fs-sm);
}

.values div {
  max-height: 16rem;
  margin-top: 0.5rem;
  overflow-y: auto;
}

.values table {
  width: 100%;
  border-collapse: collapse;
  font-size: var(--sbp-fs-sm);
  font-variant-numeric: tabular-nums;
}

.values th,
.values td {
  padding: 0.3rem 0.5rem;
  border-bottom: 1px solid var(--sbp-border);
  text-align: left;
}

.values th:last-child,
.values td:last-child {
  text-align: right;
}
</style>
