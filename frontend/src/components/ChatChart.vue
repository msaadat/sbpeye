<script setup lang="ts">
/** One chart in an answer: stored series, bars, or a pie. */
import { computed, ref, watch } from 'vue'
import Button from 'primevue/button'
import ItemsChart from '@/components/ItemsChart.vue'
import SeriesChart from '@/components/SeriesChart.vue'
import { getEcoHistory } from '@/lib/api'
import { alignLines, inForce, type ChartLine, type Point } from '@/lib/chartLines'
import { figure, isSeries, seriesLines, withUnit, type ChartSpec } from '@/lib/chatCharts'
import { downloadCsv, downloadSeriesCsv } from '@/lib/csv'

const props = defineProps<{ chart: ChartSpec | null; pending?: boolean }>()

// ------------------------------------------------------------------ stored series

/** What is drawn, and beside it the values with the dates SBP gave them. */
const lines = ref<Array<ChartLine & { observed: Point[] }>>([])
const loading = ref(false)
const failed = ref(false)
const series = computed(() => (props.chart && isSeries(props.chart) ? props.chart : null))

let latest = 0

async function load() {
  const request = ++latest
  const wanted = series.value
  lines.value = []
  failed.value = false
  if (!wanted) return
  loading.value = true
  try {
    const loaded = await Promise.all(seriesLines(wanted).map(async (line) => {
      const history = await getEcoHistory(line.indicator)
      // By what the history says: a chart saved before steps existed is drawn with them too.
      if (history.holds) {
        const { observed, levels } = inForce(history.points, line.start, line.end)
        return { label: line.title, holds: true, points: levels, observed }
      }
      const points = history.points.filter(([day]) => day >= line.start && day <= line.end)
      return { label: line.title, points, observed: points }
    }))
    if (request !== latest) return
    failed.value = loaded.some((line) => line.points.length < 2)
    if (!failed.value) lines.value = loaded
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

/** Every value, for a reader who cannot see the chart or point at it. */
const table = computed<Array<{ label: string; values: Array<number | null> }>>(() => {
  if (lines.value.length > 1) {
    const { days, values } = alignLines(lines.value)
    return days.map((date, at) => ({ label: day(date), values: values.map((column) => column[at]) })).reverse()
  }
  if (series.value) return (lines.value[0]?.observed ?? []).map(([date, value]) => ({ label: day(date), values: [value] })).reverse()
  return (items.value?.data ?? []).map((row) => ({ label: row.label, values: [row.value] }))
})
/** A holding rate has few values, each in force from its date. */
const tableTitle = computed(() => {
  if (lines.value.length === 1 && lines.value[0].holds) return 'Values and when each took effect'
  return lines.value.length > 1 ? `Values on all ${table.value.length.toLocaleString()} days` : `All ${table.value.length.toLocaleString()} values`
})

/** What the chart was drawn from, including the slices a pie folds into "Other". */
function saveCsv() {
  if (series.value) {
    downloadSeriesCsv(...seriesLines(series.value).map(({ title, unit, source }, index) => (
      { name: title, unit, source, points: lines.value[index].observed })))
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
        v-if="items || lines.length"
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
      <SeriesChart v-if="lines.length" :lines="lines" :unit="series.unit" :kind="series.type" />
      <p v-else-if="failed" class="chart-note">
        The values could not be loaded.
        <template v-for="line in seriesLines(series)" :key="line.indicator">
          {{ 'series' in series ? `${line.title} was last` : 'The last was' }} {{ withUnit(line.last.value, line.unit) }} on {{ day(line.last.date) }}.
        </template>
        <Button label="Try again" size="small" text @click="load" />
      </p>
      <p v-else-if="loading" class="chart-note loading"><i class="pi pi-spin pi-spinner" /> Loading values…</p>
    </template>

    <ItemsChart v-else-if="items" :chart="items" />

    <details v-if="table.length" class="chart-values">
      <summary>{{ tableTitle }}</summary>
      <div>
        <table>
          <thead v-if="lines.length > 1"><tr><th>Date</th><th v-for="line in lines" :key="line.label">{{ line.label }}</th></tr></thead>
          <tbody><tr v-for="(row, index) in table" :key="index"><td>{{ row.label }}</td><td v-for="(value, column) in row.values" :key="column">{{ value === null ? '' : figure(value) }}</td></tr></tbody>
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

.chart-values :is(td, th):not(:first-child) {
  text-align: right;
  font-variant-numeric: tabular-nums;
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

.chart-values th {
  font-weight: 600;
  text-align: left;
}

.chart-values :is(td, th) {
  padding: 0.2rem 0.4rem;
  border-bottom: 1px solid var(--sbp-border);
}
</style>
