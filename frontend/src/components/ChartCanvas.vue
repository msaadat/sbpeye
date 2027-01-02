<script setup lang="ts">
/** One Chart.js chart. The parent says what to draw; this loads the library, repaints when the
    chart or the theme changes, and gives the arrow keys what the pointer gets. */
import { onBeforeUnmount, onMounted, ref, watch } from 'vue'
import type { Chart, ChartConfiguration } from 'chart.js'
import { chartTheme, loadChartJs, type ChartTheme } from '@/lib/chartJs'

const props = defineProps<{
  /** A new function means a new drawing, so pass a computed one. */
  configure: (theme: ChartTheme) => ChartConfiguration
  label: string
  height: string
  /** Where the arrow keys stop; every value, unless given. */
  stops?: number[]
  /** Part of a button that says the same in words, so nothing in it takes focus or is read out. */
  decorative?: boolean
}>()

/** Enter on the value the arrow keys reached, for a chart that can be chosen from. */
const emit = defineEmits<{ pick: [index: number, extend: boolean] }>()

const frame = ref<HTMLDivElement | null>(null)
const canvas = ref<HTMLCanvasElement | null>(null)
const failed = ref(false)

let chart: Chart | null = null
let latest = 0

async function draw(): Promise<void> {
  const request = ++latest
  try {
    const ChartJs = await loadChartJs()
    if (request !== latest || !canvas.value || !frame.value) return
    chart?.destroy()
    chart = new ChartJs(canvas.value, props.configure(chartTheme(frame.value)))
    failed.value = false
  } catch (error) {
    if (request !== latest) return
    console.error('The chart could not be drawn', error)
    failed.value = true
  }
}

function point(index: number | undefined): void {
  if (!chart) return
  const active = index === undefined ? [] : chart.data.datasets.flatMap((_, datasetIndex) => {
    const element = chart?.getDatasetMeta(datasetIndex).data[index] as { skip?: boolean } | undefined
    return element && !element.skip ? [{ datasetIndex, index }] : []
  })
  chart.setActiveElements(active)
  chart.tooltip?.setActiveElements(active, { x: 0, y: 0 })
  chart.update('none')
}

function pick(extend: boolean): void {
  const index = chart?.getActiveElements()[0]?.index
  if (index !== undefined) emit('pick', index, extend)
}

function step(by: number): void {
  if (!chart) return
  const stops = props.stops ?? (chart.data.labels ?? []).map((_, index) => index)
  const from = chart.getActiveElements()[0]?.index
  const next = from === undefined ? (by > 0 ? stops[0] : stops[stops.length - 1])
    : by > 0 ? stops.find((index) => index > from) : [...stops].reverse().find((index) => index < from)
  if (next !== undefined) point(next)
}

// A canvas keeps the colours it was painted with, so a change of theme paints it again.
const theme = new MutationObserver(() => void draw())
onMounted(() => {
  theme.observe(document.documentElement, { attributes: true, attributeFilter: ['class'] })
  void draw()
})
watch(() => props.configure, () => void draw())
onBeforeUnmount(() => {
  latest++
  theme.disconnect()
  chart?.destroy()
  chart = null
})
</script>

<template>
  <p v-if="failed" class="failed">The chart could not be drawn. Its values are below.</p>
  <div v-show="!failed" ref="frame" class="frame" :style="{ height }">
    <canvas
      ref="canvas"
      :class="{ decorative }"
      :role="decorative ? undefined : 'img'"
      :aria-label="decorative ? undefined : label"
      :aria-hidden="decorative || undefined"
      :tabindex="decorative ? undefined : 0"
      @blur="point(undefined)"
      @keydown.left.prevent="step(-1)"
      @keydown.right.prevent="step(1)"
      @keydown.enter="pick($event.shiftKey)"
    />
  </div>
</template>

<style scoped>
.frame {
  position: relative;
  min-width: 0;
}

canvas {
  touch-action: pan-y;
}

canvas.decorative {
  pointer-events: none;
}

canvas:focus-visible {
  outline: 2px solid var(--sbp-green-text);
  outline-offset: 2px;
}

.failed {
  color: var(--sbp-muted);
  font-size: var(--sbp-fs-meta);
}
</style>
