<script setup lang="ts">
/** One series over time, as a line (a level) or columns (a flow), with the value under the pointer. */
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'

const props = defineProps<{ points: Array<[string, number]>; label: string; unit?: string | null; kind?: 'line' | 'bar' }>()

const HEIGHT = 260
const PAD = { top: 12, right: 14, bottom: 28, left: 58 }

const frame = ref<HTMLDivElement | null>(null)
const width = ref(640)
const active = ref<number | null>(null)
let observer: ResizeObserver | undefined

onMounted(() => {
  observer = new ResizeObserver(([entry]) => { width.value = Math.max(260, entry.contentRect.width) })
  if (frame.value) observer.observe(frame.value)
})
onBeforeUnmount(() => observer?.disconnect())

const times = computed(() => props.points.map(([day]) => Date.parse(`${day}T00:00:00Z`)))

/** Round steps of 1, 2 or 5, so gridlines fall on numbers people read. */
const ticks = computed(() => {
  const values = props.points.map(([, value]) => value)
  let low = Math.min(...values)
  let high = Math.max(...values)
  // A column's length is its value, so it has to start at zero. A line may zoom in.
  if (props.kind === 'bar') {
    low = Math.min(low, 0)
    high = Math.max(high, 0)
  }
  if (low === high) {
    const margin = Math.abs(low) * 0.05 || 1
    low -= margin
    high += margin
  }
  const rough = (high - low) / 4
  const power = 10 ** Math.floor(Math.log10(rough))
  const step = [1, 2, 5, 10].map((n) => n * power).find((n) => n >= rough) ?? rough
  const first = Math.floor(low / step)
  const last = Math.ceil(high / step)
  return Array.from({ length: last - first + 1 }, (_, index) => Number(((first + index) * step).toPrecision(12)))
})

const band = computed(() => (width.value - PAD.left - PAD.right) / props.points.length)

const x = (index: number) => {
  if (props.kind === 'bar') return PAD.left + (index + 0.5) * band.value
  const [first, last] = [times.value[0], times.value[times.value.length - 1]]
  return PAD.left + ((times.value[index] - first) / (last - first || 1)) * (width.value - PAD.left - PAD.right)
}
const y = (value: number) => {
  const [low, high] = [ticks.value[0], ticks.value[ticks.value.length - 1]]
  return PAD.top + (1 - (value - low) / (high - low)) * (HEIGHT - PAD.top - PAD.bottom)
}

const path = computed(() => props.points
  .map(([, value], index) => `${index ? 'L' : 'M'}${x(index).toFixed(1)},${y(value).toFixed(1)}`).join(''))

/** Each column: at most 24px wide, 2px apart, rounded only at the end that carries the value. */
const columns = computed(() => {
  if (props.kind !== 'bar') return []
  const wide = Math.max(1, Math.min(24, band.value - 2))
  const base = y(0)
  return props.points.map(([, value], index) => {
    const left = x(index) - wide / 2
    const end = y(value)
    const r = Math.min(4, wide / 2, Math.abs(end - base))
    const back = end < base ? r : -r
    return `M${left},${base}V${end + back}Q${left},${end} ${left + r},${end}H${left + wide - r}`
      + `Q${left + wide},${end} ${left + wide},${end + back}V${base}Z`
  })
})

const day = (value: string, style: Intl.DateTimeFormatOptions) =>
  new Date(`${value}T00:00:00Z`).toLocaleDateString(undefined, { ...style, timeZone: 'UTC' })
const ends = computed(() => {
  const style: Intl.DateTimeFormatOptions = { day: 'numeric', month: 'short', year: 'numeric' }
  return [day(props.points[0][0], style), day(props.points[props.points.length - 1][0], style)]
})

const shown = computed(() => {
  if (active.value === null || !props.points[active.value]) return null
  const [date, value] = props.points[active.value]
  const left = x(active.value)
  return {
    left,
    top: y(value),
    value: `${value.toLocaleString(undefined, { maximumFractionDigits: 4 })}`,
    date: day(date, { day: 'numeric', month: 'short', year: 'numeric' }),
    flip: left > width.value - 150,
  }
})

function track(event: PointerEvent): void {
  const box = (event.currentTarget as Element).getBoundingClientRect()
  if (props.kind === 'bar') {
    const index = Math.floor((event.clientX - box.left - PAD.left) / band.value)
    active.value = Math.min(props.points.length - 1, Math.max(0, index))
    return
  }
  const [first, last] = [times.value[0], times.value[times.value.length - 1]]
  const share = (event.clientX - box.left - PAD.left) / (width.value - PAD.left - PAD.right)
  const wanted = first + share * (last - first)
  // The series is sorted, so halve towards the pointer instead of measuring every point.
  let [low, high] = [0, times.value.length - 1]
  while (high - low > 1) {
    const middle = (low + high) >> 1
    if (times.value[middle] < wanted) low = middle
    else high = middle
  }
  active.value = wanted - times.value[low] < times.value[high] - wanted ? low : high
}

function step(by: number): void {
  const from = active.value ?? props.points.length - 1
  active.value = Math.min(props.points.length - 1, Math.max(0, from + by))
}
</script>

<template>
  <div ref="frame" class="chart">
    <svg
      :width="width"
      :height="HEIGHT"
      role="img"
      :aria-label="`${label}, ${ends[0]} to ${ends[1]}`"
      tabindex="0"
      @pointermove="track"
      @pointerdown="track"
      @pointerleave="active = null"
      @blur="active = null"
      @keydown.left.prevent="step(-1)"
      @keydown.right.prevent="step(1)"
    >
      <g v-for="tick in ticks" :key="tick">
        <line class="grid" :x1="PAD.left" :x2="width - PAD.right" :y1="y(tick)" :y2="y(tick)" />
        <text class="axis" :x="PAD.left - 8" :y="y(tick) + 4" text-anchor="end">{{ tick.toLocaleString() }}</text>
      </g>
      <text class="axis" :x="PAD.left" :y="HEIGHT - 8">{{ ends[0] }}</text>
      <text class="axis" :x="width - PAD.right" :y="HEIGHT - 8" text-anchor="end">{{ ends[1] }}</text>
      <template v-if="kind === 'bar'">
        <path v-for="(column, index) in columns" :key="index" class="column" :class="{ dim: active !== null && active !== index }" :d="column" />
        <line class="zero" :x1="PAD.left" :x2="width - PAD.right" :y1="y(0)" :y2="y(0)" />
      </template>
      <path v-else class="line" :d="path" />
      <template v-if="shown && kind !== 'bar'">
        <line class="cross" :x1="shown.left" :x2="shown.left" :y1="PAD.top" :y2="HEIGHT - PAD.bottom" />
        <circle class="dot" :cx="shown.left" :cy="shown.top" r="5" />
      </template>
    </svg>
    <div
      v-if="shown"
      class="tip"
      :style="{ left: `${shown.left}px`, transform: `translateX(${shown.flip ? 'calc(-100% - 12px)' : '12px'})` }"
    >
      <strong>{{ shown.value }}</strong> {{ unit }}
      <span>{{ shown.date }}</span>
    </div>
  </div>
</template>

<style scoped>
.chart {
  position: relative;
  min-width: 0;
}

svg {
  display: block;
  touch-action: pan-y;
}

svg:focus-visible {
  outline: 2px solid var(--sbp-green-text);
  outline-offset: 2px;
}

.grid {
  stroke: var(--sbp-border);
}

.axis {
  fill: var(--sbp-muted);
  font-size: 0.75rem;
  font-variant-numeric: tabular-nums;
}

.line {
  fill: none;
  stroke: var(--sbp-green-text);
  stroke-width: 2;
  stroke-linejoin: round;
}

.column {
  fill: var(--sbp-green-text);
}

.column.dim {
  opacity: 0.45;
}

.zero {
  stroke: var(--sbp-muted);
}

.cross {
  stroke: var(--sbp-muted);
}

.dot {
  fill: var(--sbp-green-text);
  stroke: var(--sbp-surface);
  stroke-width: 2;
}

.tip {
  position: absolute;
  top: 0.75rem;
  left: 0;
  padding: 0.4rem 0.6rem;
  border: 1px solid var(--sbp-border);
  border-radius: var(--sbp-radius);
  background: var(--sbp-surface);
  font-size: var(--sbp-fs-meta);
  white-space: nowrap;
  pointer-events: none;
}

.tip span {
  display: block;
  color: var(--sbp-muted);
}
</style>
