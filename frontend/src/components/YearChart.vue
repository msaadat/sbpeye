<script setup lang="ts">
/**
 * Circulars per year, and the way to pick the years: click one, or drag across several.
 *
 * The bars are always the whole range, with the chosen years marked behind them, so what was
 * left out stays in view. The mark is an element under the canvas, which lets it follow a drag
 * without painting the chart again.
 */
import { computed, ref } from 'vue'
import type { ChartConfiguration } from 'chart.js'
import ChartCanvas from '@/components/ChartCanvas.vue'
import { tooltipStyle, type ChartTheme } from '@/lib/chartJs'

const props = defineProps<{
  years: { year: number; count: number }[]
  start: number | null
  end: number | null
}>()
const emit = defineEmits<{ change: [start: number | null, end: number | null] }>()

// SBP's list is continuous from here. The few older ones share a bar, or they would be a
// third of the chart's width for fourteen circulars.
const FIRST_YEAR = 1992

interface Bar { label: string; start: number | null; end: number; count: number }

const bars = computed<Bar[]>(() => {
  const counts = new Map(props.years.map((item) => [item.year, item.count]))
  const last = Math.max(new Date().getFullYear(), ...counts.keys())
  const result: Bar[] = []
  for (let year = FIRST_YEAR; year <= last; year += 1) {
    result.push({ label: String(year), start: year, end: year, count: counts.get(year) ?? 0 })
  }
  const earlier = props.years.reduce((sum, item) => sum + (item.year < FIRST_YEAR ? item.count : 0), 0)
  if (earlier || (props.start ?? props.end ?? FIRST_YEAR) < FIRST_YEAR) {
    result.unshift({ label: `Before ${FIRST_YEAR}`, start: null, end: FIRST_YEAR - 1, count: earlier })
  }
  return result
})

const configure = computed(() => {
  const shown = bars.value
  return (theme: ChartTheme): ChartConfiguration => ({
    type: 'bar',
    data: {
      labels: shown.map((bar) => bar.label),
      datasets: [{
        data: shown.map((bar) => bar.count),
        backgroundColor: shown.map((bar) => (bar.count ? '#d9a520' : 'rgba(255, 255, 255, 0.22)')),
        hoverBackgroundColor: '#f0c75a',
        borderRadius: 3,
        borderSkipped: false,
        minBarLength: 3,
        categoryPercentage: 1,
        barPercentage: 0.86,
      }],
    },
    options: {
      animation: false,
      maintainAspectRatio: false,
      interaction: { mode: 'index', intersect: false },
      scales: { x: { display: false }, y: { display: false, beginAtZero: true } },
      plugins: {
        tooltip: {
          ...tooltipStyle(theme),
          displayColors: false,
          callbacks: {
            label: ({ raw }) => `${Number(raw).toLocaleString()} circular${raw === 1 ? '' : 's'}`,
          },
        },
      },
    },
  })
})

const plot = ref<HTMLElement | null>(null)
const drag = ref<{ from: number; to: number } | null>(null)
let anchor: number | null = null

/** First and last bar chosen, or null when every year is. */
const chosen = computed<[number, number] | null>(() => {
  if (drag.value) return [Math.min(drag.value.from, drag.value.to), Math.max(drag.value.from, drag.value.to)]
  if (props.start === null && props.end === null) return null
  const inside = bars.value.flatMap((bar, index) =>
    bar.end >= (props.start ?? -Infinity) && (bar.start ?? -Infinity) <= (props.end ?? Infinity) ? [index] : [])
  return inside.length ? [inside[0], inside[inside.length - 1]] : null
})

const mark = computed(() => {
  if (!chosen.value) return null
  const [from, to] = chosen.value
  return { left: `${(from / bars.value.length) * 100}%`, width: `${((to - from + 1) / bars.value.length) * 100}%` }
})

const caption = computed(() => {
  if (drag.value && chosen.value) {
    const [from, to] = chosen.value.map((index) => bars.value[index].label)
    return from === to ? from : `${from} to ${to}`
  }
  if (props.start && props.end) return props.start === props.end ? String(props.start) : `${props.start} to ${props.end}`
  if (props.start) return `${props.start} onwards`
  return props.end ? `Up to ${props.end}` : ''
})

function choose(from: number, to: number) {
  const [first, last] = [bars.value[Math.min(from, to)], bars.value[Math.max(from, to)]]
  const again = first.start === props.start && last.end === props.end
  emit('change', again ? null : first.start, again ? null : last.end)
}

function barAt(event: PointerEvent): number {
  const box = plot.value!.getBoundingClientRect()
  const index = Math.floor(((event.clientX - box.left) / box.width) * bars.value.length)
  return Math.min(bars.value.length - 1, Math.max(0, index))
}

function startDrag(event: PointerEvent) {
  if (event.button !== 0) return
  plot.value!.setPointerCapture(event.pointerId)
  const index = barAt(event)
  drag.value = { from: index, to: index }
}

function moveDrag(event: PointerEvent) {
  if (drag.value) drag.value = { from: drag.value.from, to: barAt(event) }
}

function endDrag() {
  if (!drag.value) return
  const { from, to } = drag.value
  drag.value = null
  anchor = from
  choose(from, to)
}

function pick(index: number, extend: boolean) {
  if (extend && anchor !== null) return choose(anchor, index)
  anchor = index
  choose(index, index)
}
</script>

<template>
  <div class="year-chart">
    <div
      ref="plot"
      class="year-plot"
      @pointerdown="startDrag"
      @pointermove="moveDrag"
      @pointerup="endDrag"
      @pointercancel="drag = null"
    >
      <span v-if="mark" class="year-mark" :style="mark" />
      <ChartCanvas
        :configure="configure"
        height="4rem"
        :label="`Circulars per year, ${bars[0].label} to ${bars[bars.length - 1].label}. Left and right arrows move between years, Enter chooses one, Shift and Enter chooses up to another.`"
        @pick="pick"
      />
    </div>
    <div class="year-caption">
      <span>{{ bars[0].label }}</span>
      <span v-if="caption" class="year-chosen" aria-live="polite">
        <strong>{{ caption }}</strong>
        <button v-if="!drag" type="button" @click="emit('change', null, null)">Show all years</button>
      </span>
      <span v-else class="year-hint">Circulars per year. Drag across to narrow.</span>
      <span>{{ bars[bars.length - 1].label }}</span>
    </div>
  </div>
</template>

<style scoped>
.year-plot {
  position: relative;
  cursor: pointer;
  user-select: none;
}

.year-mark {
  position: absolute;
  inset-block: -0.35rem;
  border-radius: 0.35rem;
  background: rgb(255 255 255 / 0.16);
  box-shadow: inset 0 0 0 1px rgb(255 255 255 / 0.35);
}

.year-caption {
  display: flex;
  justify-content: space-between;
  gap: 1rem;
  padding-top: 0.45rem;
  color: var(--sbp-rail-text);
  font-size: var(--sbp-fs-meta);
  font-variant-numeric: tabular-nums;
}

.year-chosen {
  display: flex;
  gap: 0.75rem;
}

.year-chosen strong {
  color: #fff;
  font-weight: 600;
}

.year-chosen button {
  padding: 0;
  border: 0;
  color: inherit;
  background: none;
  font: inherit;
  text-decoration: underline;
  text-underline-offset: 0.18em;
  cursor: pointer;
}

.year-chosen button:hover {
  color: #fff;
}
</style>
