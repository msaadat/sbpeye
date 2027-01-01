<script setup lang="ts">
/** One chart in an answer: stored series, derived series, scatter/regression, bars, or a pie. */
import { computed, ref, watch } from 'vue'
import Button from 'primevue/button'
import ItemsChart from '@/components/ItemsChart.vue'
import ScatterChart from '@/components/ScatterChart.vue'
import SeriesChart from '@/components/SeriesChart.vue'
import { getEcoDerived, getEcoHistory, getEcoScatter, type EcoScatter } from '@/lib/api'
import { alignLines, inForce, type ChartLine, type Point } from '@/lib/chartLines'
import {
  figure, isDerived, isItems, isScatter, isSeries, seriesLines, withUnit,
  type ChartSpec,
} from '@/lib/chatCharts'
import { downloadCsv, downloadSeriesCsv } from '@/lib/csv'

const props = defineProps<{ chart: ChartSpec | null; pending?: boolean }>()

// ------------------------------------------------------------------ stored & analytical series

/** What is drawn, and beside it the values with the dates SBP gave them. */
const lines = ref<Array<ChartLine & { observed: Point[]; unit: string; source: string }>>([])
const notes = ref<string[]>([])
const scatterData = ref<EcoScatter | null>(null)
const loading = ref(false)
const failed = ref(false)

const series = computed(() => (props.chart && isSeries(props.chart) ? props.chart : null))
const derived = computed(() => (props.chart && isDerived(props.chart) ? props.chart : null))
const scatter = computed(() => (props.chart && isScatter(props.chart) ? props.chart : null))
const items = computed(() => (props.chart && isItems(props.chart) ? props.chart : null))

let latest = 0

async function load() {
  const request = ++latest
  lines.value = []
  scatterData.value = null
  notes.value = []
  failed.value = false

  if (series.value) {
    const wanted = series.value
    loading.value = true
    try {
      const loaded = await Promise.all(seriesLines(wanted).map(async (line) => {
        const history = await getEcoHistory(line.indicator)
        // By what the history says: a chart saved before steps existed is drawn with them too.
        if (history.holds) {
          const { observed, levels } = inForce(history.points, line.start, line.end)
          return { label: line.title, holds: true, points: levels, observed, unit: line.unit, source: line.source }
        }
        const points = history.points.filter(([day]) => day >= line.start && day <= line.end)
        return { label: line.title, points, observed: points, unit: line.unit, source: line.source }
      }))
      if (request !== latest) return
      failed.value = loaded.some((line) => line.points.length < 2)
      if (!failed.value) lines.value = loaded
    } catch {
      if (request === latest) failed.value = true
    } finally {
      if (request === latest) loading.value = false
    }
    return
  }

  if (derived.value) {
    const wanted = derived.value
    loading.value = true
    try {
      const computedSeries = await getEcoDerived({
        kind: wanted.derived,
        indicators: wanted.indicators,
        start: wanted.start,
        end: wanted.end,
        freq: wanted.freq,
        agg: wanted.agg,
        window: wanted.window,
        through: wanted.through,
      })
      if (request !== latest) return
      const loaded = computedSeries.lines.map((line) => ({
        label: line.label,
        points: line.points,
        observed: line.points.filter((point): point is Point => point[1] !== null),
        unit: line.unit,
        source: computedSeries.source,
      }))
      failed.value = !loaded.length || loaded.some((line) => line.observed.length < 2)
      if (!failed.value) {
        lines.value = loaded
        notes.value = computedSeries.notes
      }
    } catch {
      if (request === latest) failed.value = true
    } finally {
      if (request === latest) loading.value = false
    }
    return
  }

  if (scatter.value) {
    const wanted = scatter.value
    loading.value = true
    try {
      const result = await getEcoScatter({
        x: wanted.x.id,
        y: wanted.y.id,
        start: wanted.start,
        end: wanted.end,
        freq: wanted.freq,
        agg: wanted.agg,
        transform: wanted.transform,
        lag: wanted.lag,
        fit: wanted.fit,
        through: wanted.through,
      })
      if (request !== latest) return
      failed.value = result.points.length < 2
      if (!failed.value) {
        scatterData.value = result
        notes.value = result.notes
      }
    } catch {
      if (request === latest) failed.value = true
    } finally {
      if (request === latest) loading.value = false
    }
  }
}

// By content: re-parsing an unchanged answer makes a new object, not a new chart.
watch(() => JSON.stringify(series.value ?? derived.value ?? scatter.value), load, { immediate: true })

const day = (value: string) => new Date(`${value}T00:00:00Z`)
  .toLocaleDateString(undefined, { day: 'numeric', month: 'short', year: 'numeric', timeZone: 'UTC' })

const subtitle = computed(() => {
  if (series.value) return [series.value.unit, `${day(series.value.start)} to ${day(series.value.end)}`].filter(Boolean).join(' · ')
  if (derived.value) return [derived.value.unit, `${day(derived.value.start)} to ${day(derived.value.end)}`, derived.value.freq].filter(Boolean).join(' · ')
  if (scatter.value) {
    const bits = [`${day(scatter.value.start)} to ${day(scatter.value.end)}`, scatter.value.freq]
    if (scatter.value.transform && scatter.value.transform !== 'level') bits.push(scatter.value.transform)
    if (scatter.value.lag) bits.push(`lag ${scatter.value.lag}`)
    return bits.join(' · ')
  }
  return items.value?.unit || ''
})

const sourceText = computed(() => series.value?.source ?? derived.value?.source ?? scatter.value?.source ?? '')
const canDownload = computed(() => Boolean(items.value || lines.value.length || scatterData.value))

// ------------------------------------------------------------------ accessible data table

const tableColumns = computed<string[]>(() => {
  if (scatterData.value) {
    const cols = ['Date', scatterData.value.x.label, scatterData.value.y.label]
    if (scatterData.value.regression) cols.push('Fitted')
    return cols
  }
  if (lines.value.length > 1) return ['Date', ...lines.value.map((line) => line.label)]
  return []
})

/** Every value, for a reader who cannot see the chart or point at it. */
const table = computed<Array<{ label: string; values: Array<number | null> }>>(() => {
  if (scatterData.value) {
    const reg = scatterData.value.regression
    return scatterData.value.points.map(([date, xv, yv]) => ({
      label: day(date),
      values: reg ? [xv, yv, reg.intercept + reg.slope * xv] : [xv, yv],
    })).reverse()
  }
  if (lines.value.length > 1) {
    const { days, values } = alignLines(lines.value)
    return days.map((date, at) => ({ label: day(date), values: values.map((column) => column[at]) })).reverse()
  }
  if (series.value || derived.value) {
    return (lines.value[0]?.observed ?? []).map(([date, value]) => ({ label: day(date), values: [value] })).reverse()
  }
  return (items.value?.data ?? []).map((row) => ({ label: row.label, values: [row.value] }))
})

/** A holding rate has few values, each in force from its date. */
const tableTitle = computed(() => {
  if (scatterData.value) return `All ${table.value.length.toLocaleString()} aligned observations`
  if (lines.value.length === 1 && lines.value[0].holds) return 'Values and when each took effect'
  return lines.value.length > 1 ? `Values on all ${table.value.length.toLocaleString()} days` : `All ${table.value.length.toLocaleString()} values`
})

/** What the chart was drawn from, including the slices a pie folds into "Other". */
function saveCsv() {
  if (scatterData.value) {
    const s = scatterData.value
    const reg = s.regression
    const xHead = s.x.unit ? `${s.x.label} (${s.x.unit})` : s.x.label
    const yHead = s.y.unit ? `${s.y.label} (${s.y.unit})` : s.y.label
    const header = reg ? ['Date', xHead, yHead, 'Fitted', 'Residual', 'Source'] : ['Date', xHead, yHead, 'Source']
    const rows = s.points.map(([date, xv, yv]) => {
      if (!reg) return [date, xv, yv, s.source]
      const fitted = reg.intercept + reg.slope * xv
      return [date, xv, yv, Number(fitted.toFixed(6)), Number((yv - fitted).toFixed(6)), s.source]
    })
    downloadCsv(`${s.title} ${s.start} to ${s.end}`, header, rows)
  } else if (series.value || derived.value) {
    downloadSeriesCsv(...lines.value.map(({ label, unit, source, observed }) => (
      { name: label, unit, source, points: observed })))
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
        v-if="canDownload"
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
      <span v-if="subtitle">{{ subtitle }}</span>
    </figcaption>

    <template v-if="series || derived">
      <SeriesChart v-if="lines.length" :lines="lines" :unit="(series ?? derived)!.unit" :kind="(series ?? derived)!.type" />
      <p v-else-if="failed" class="chart-note">
        The values could not be loaded.
        <template v-if="series">
          <template v-for="line in seriesLines(series)" :key="line.indicator">
            {{ 'series' in series ? `${line.title} was last` : 'The last was' }} {{ withUnit(line.last.value, line.unit) }} on {{ day(line.last.date) }}.
          </template>
        </template>
        <Button label="Try again" size="small" text @click="load" />
      </p>
      <p v-else-if="loading" class="chart-note loading"><i class="pi pi-spin pi-spinner" /> Loading values…</p>
    </template>

    <template v-else-if="scatter">
      <ScatterChart v-if="scatterData" :scatter="scatterData" />
      <p v-else-if="failed" class="chart-note">
        The observations could not be loaded.
        <Button label="Try again" size="small" text @click="load" />
      </p>
      <p v-else-if="loading" class="chart-note loading"><i class="pi pi-spin pi-spinner" /> Loading observations…</p>
    </template>

    <ItemsChart v-else-if="items" :chart="items" />

    <details v-if="table.length" class="chart-values">
      <summary>{{ tableTitle }}</summary>
      <div>
        <table>
          <thead v-if="tableColumns.length"><tr><th v-for="col in tableColumns" :key="col">{{ col }}</th></tr></thead>
          <tbody><tr v-for="(row, index) in table" :key="index"><td>{{ row.label }}</td><td v-for="(value, column) in row.values" :key="column">{{ value === null ? '' : figure(value) }}</td></tr></tbody>
        </table>
      </div>
    </details>
    <p v-for="note in notes" :key="note" class="chart-note">{{ note }}</p>
    <p v-if="sourceText" class="chart-source">Source: {{ sourceText }}</p>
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
