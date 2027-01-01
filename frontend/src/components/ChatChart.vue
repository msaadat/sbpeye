<script setup lang="ts">
/** One chart in an answer: a stored series, bars, or a pie. */
import { computed, ref, watch } from 'vue'
import Button from 'primevue/button'
import SeriesChart from '@/components/SeriesChart.vue'
import { getEcoHistory } from '@/lib/api'
import { figure, isSeries, withUnit, type ChartSpec } from '@/lib/chatCharts'
import { downloadCsv, downloadSeriesCsv } from '@/lib/csv'

const props = defineProps<{ chart: ChartSpec | null; pending?: boolean }>()

// ------------------------------------------------------------------ a stored series

const points = ref<Array<[string, number]>>([])
const loading = ref(false)
const failed = ref(false)
const series = computed(() => (props.chart && isSeries(props.chart) ? props.chart : null))

let latest = 0

async function load() {
  const request = ++latest
  const wanted = series.value
  points.value = []
  failed.value = false
  if (!wanted) return
  loading.value = true
  try {
    const history = await getEcoHistory(wanted.indicator)
    if (request !== latest) return
    points.value = history.points.filter(([day]) => day >= wanted.start && day <= wanted.end)
    failed.value = points.value.length < 2
  } catch {
    if (request === latest) failed.value = true
  } finally {
    if (request === latest) loading.value = false
  }
}
// By content: re-parsing an unchanged answer makes a new object, not a new chart.
watch(() => JSON.stringify(series.value), load, { immediate: true })

const day = (value: string) => new Date(`${value}T00:00:00Z`)
  .toLocaleDateString(undefined, { day: 'numeric', month: 'short', year: 'numeric', timeZone: 'UTC' })

// ------------------------------------------------------------------ bars and pies

const items = computed(() => (props.chart && !isSeries(props.chart) ? props.chart : null))

const bars = computed(() => {
  const rows = items.value?.type === 'bar' ? items.value.data : []
  const low = Math.min(0, ...rows.map((row) => row.value))
  const span = Math.max(0, ...rows.map((row) => row.value)) - low || 1
  return rows.map((row) => ({
    ...row,
    left: ((Math.min(row.value, 0) - low) / span) * 100,
    width: (Math.abs(row.value) / span) * 100,
  }))
})

/** Six slices at most: past that the smallest are one, and the table has them all. */
const MAX_SLICES = 6
const slices = computed(() => {
  const chart = items.value
  if (chart?.type !== 'pie') return []
  const sorted = [...chart.data].sort((a, b) => b.value - a.value)
  const kept = sorted.length > MAX_SLICES ? sorted.slice(0, MAX_SLICES - 1) : sorted
  const rest = sorted.slice(kept.length)
  const parts = kept.map((row, index) => ({ ...row, color: `var(--sbp-chart-${index + 1})` }))
  if (rest.length) {
    parts.push({
      label: `Other (${rest.length})`,
      value: rest.reduce((sum, row) => sum + row.value, 0),
      color: 'var(--sbp-muted)',
    })
  }
  const total = parts.reduce((sum, row) => sum + row.value, 0)
  let turned = 0
  return parts.map((row) => {
    const share = row.value / total
    const [from, to] = [turned, turned + share]
    turned = to
    return { ...row, share, percent: `${(share * 100).toFixed(1)}%`, path: wedge(from, to) }
  })
})

function wedge(from: number, to: number): string {
  // An arc that ends where it starts draws nothing, so a whole is two halves.
  if (to - from > 0.9999) return 'M0,-100A100,100 0 1 1 0,100A100,100 0 1 1 0,-100Z'
  const at = (turn: number) => `${(100 * Math.sin(turn * 2 * Math.PI)).toFixed(3)},${(-100 * Math.cos(turn * 2 * Math.PI)).toFixed(3)}`
  return `M0,0L${at(from)}A100,100 0 ${to - from > 0.5 ? 1 : 0} 1 ${at(to)}Z`
}

const active = ref<number | null>(null)

/** Every value, where the drawing does not already print them all. */
const table = computed(() => {
  if (series.value) return [...points.value].reverse().map(([date, value]) => ({ label: day(date), value }))
  return items.value?.type === 'pie' && items.value.data.length > MAX_SLICES ? items.value.data : []
})

/** What the chart was drawn from, including the slices a pie folds into "Other". */
function saveCsv() {
  if (series.value) {
    downloadSeriesCsv({ name: series.value.title, unit: series.value.unit, source: series.value.source }, points.value)
  } else if (items.value) {
    const { title, unit, data } = items.value
    downloadCsv(title, ['Item', 'Value', 'Unit', 'Chart'], data.map((row) => [row.label, row.value, unit, title]))
  }
}
</script>

<template>
  <p v-if="!chart" class="chart-note">
    <template v-if="pending"><i class="pi pi-spin pi-spinner" /> Preparing chart…</template>
    <template v-else>This chart was not finished.</template>
  </p>
  <figure v-else class="chat-chart">
    <figcaption>
      <Button
        v-if="items || points.length > 1"
        class="chart-csv"
        label="CSV"
        icon="pi pi-download"
        size="small"
        severity="secondary"
        text
        :aria-label="`Download the values of ${chart.title} as CSV`"
        title="Download these values as CSV"
        @click="saveCsv"
      />
      <strong>{{ chart.title }}</strong>
      <span v-if="series">{{ [series.unit, `${day(series.start)} to ${day(series.end)}`].filter(Boolean).join(' · ') }}</span>
      <span v-else-if="chart.unit">{{ chart.unit }}</span>
    </figcaption>

    <template v-if="series">
      <SeriesChart v-if="points.length > 1" :points="points" :label="series.title" :unit="series.unit" :kind="series.type" />
      <p v-else-if="failed" class="chart-note">
        The values could not be loaded. The last was {{ withUnit(series.last.value, series.unit) }} on {{ day(series.last.date) }}.
        <Button label="Try again" size="small" text @click="load" />
      </p>
      <p v-else-if="loading" class="chart-note loading"><i class="pi pi-spin pi-spinner" /> Loading values…</p>
    </template>

    <ul v-else-if="chart.type === 'bar'" class="bars">
      <li v-for="(bar, index) in bars" :key="index">
        <span class="bar-label">{{ bar.label }}</span>
        <span class="bar-track" aria-hidden="true">
          <span class="bar" :class="{ negative: bar.value < 0 }" :style="{ left: `${bar.left}%`, width: `${bar.width}%` }" />
        </span>
        <span class="bar-value">{{ figure(bar.value) }}</span>
      </li>
    </ul>

    <div v-else class="pie">
      <svg viewBox="-102 -102 204 204" aria-hidden="true" @pointerleave="active = null">
        <path
          v-for="(slice, index) in slices"
          :key="index"
          :d="slice.path"
          :style="{ fill: slice.color }"
          :class="{ dim: active !== null && active !== index }"
          @pointerenter="active = index"
        />
      </svg>
      <ul>
        <li
          v-for="(slice, index) in slices"
          :key="index"
          :class="{ dim: active !== null && active !== index }"
          @pointerenter="active = index"
          @pointerleave="active = null"
        >
          <i :style="{ background: slice.color }" />
          <span>{{ slice.label }}</span>
          <strong>{{ slice.percent }}</strong>
          <span class="slice-value">{{ figure(slice.value) }}</span>
        </li>
      </ul>
    </div>

    <details v-if="table.length" class="chart-values">
      <summary>All {{ table.length.toLocaleString() }} values</summary>
      <div>
        <table>
          <tbody><tr v-for="(row, index) in table" :key="index"><td>{{ row.label }}</td><td>{{ figure(row.value) }}</td></tr></tbody>
        </table>
      </div>
    </details>
    <p v-if="series" class="chart-source">Source: {{ series.source }}</p>
  </figure>
</template>

<style scoped>
.chat-chart {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 0.6rem;
  margin: 0;
  padding: 0.85rem;
  border: 1px solid var(--sbp-border);
  border-radius: var(--sbp-radius);
  background: var(--sbp-surface);
}

figcaption {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto;
  gap: 0.1rem 0.75rem;
  font-size: var(--sbp-fs-sm);
}

.chart-csv {
  grid-area: 1 / 2 / span 2;
  align-self: start;
}

figcaption > strong,
figcaption > span {
  grid-column: 1;
}

figcaption > span,
.chart-note,
.chart-source,
.chart-values {
  color: var(--sbp-muted);
  font-size: var(--sbp-fs-meta);
}

.chart-note,
.chart-source {
  margin: 0;
}

/* The height of the chart that replaces it, so the thread does not jump. */
.chart-note.loading {
  min-height: 260px;
}

ul {
  margin: 0;
  padding: 0;
  list-style: none;
}

.bars {
  display: grid;
  grid-template-columns: minmax(3rem, max-content) minmax(4rem, 1fr) max-content;
  gap: 0.45rem 0.7rem;
  align-items: center;
  font-size: var(--sbp-fs-meta);
}

.bars li {
  display: contents;
}

.bar-label {
  max-width: 13rem;
  overflow-wrap: break-word;
}

.bar-track {
  position: relative;
  height: 1.1rem;
}

.bar {
  position: absolute;
  inset-block: 0;
  min-width: 1px;
  border-radius: 0 4px 4px 0;
  background: var(--sbp-chart-1);
}

.bar.negative {
  border-radius: 4px 0 0 4px;
}

.bar-value,
.chart-values td:last-child {
  text-align: right;
  font-variant-numeric: tabular-nums;
}

.pie {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 1rem 1.5rem;
}

.pie svg {
  flex: 0 0 auto;
  width: 11rem;
  height: 11rem;
}

.pie path {
  stroke: var(--sbp-surface);
  stroke-width: 2;
}

.pie ul {
  display: grid;
  flex: 1 1 14rem;
  gap: 0.35rem;
  font-size: var(--sbp-fs-meta);
}

.pie li {
  display: grid;
  grid-template-columns: 0.7rem minmax(0, 1fr) max-content minmax(3.5rem, max-content);
  gap: 0.55rem;
  align-items: baseline;
}

.pie li i {
  align-self: center;
  width: 0.7rem;
  height: 0.7rem;
  border-radius: 2px;
}

.pie li strong,
.slice-value {
  text-align: right;
  font-variant-numeric: tabular-nums;
}

.slice-value {
  color: var(--sbp-muted);
}

.dim {
  opacity: 0.4;
}

.chart-values summary {
  cursor: pointer;
}

.chart-values div {
  max-height: 15rem;
  margin-top: 0.4rem;
  overflow-y: auto;
}

.chart-values table {
  width: 100%;
  border-collapse: collapse;
}

.chart-values td {
  padding: 0.2rem 0.4rem;
  border-bottom: 1px solid var(--sbp-border);
}

@media (forced-colors: active) {
  .bar,
  .pie path,
  .pie li i {
    forced-color-adjust: none;
  }
}
</style>
