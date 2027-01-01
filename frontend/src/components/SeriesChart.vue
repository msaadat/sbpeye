<script setup lang="ts">
/** Dated values in one unit: lines for levels, stepped where a rate holds until changed, or
    columns for a flow. Several lines share the axis, and the pointer reads all of them at once. */
import { computed } from 'vue'
import type { ChartConfiguration, Plugin, TooltipItem } from 'chart.js'
import ChartCanvas from '@/components/ChartCanvas.vue'
import { chartColor, tooltipStyle, type ChartTheme } from '@/lib/chartJs'
import { alignLines, dateTicks, dayTime, type ChartLine, type Point } from '@/lib/chartLines'

const props = defineProps<{ lines: ChartLine[]; unit?: string | null; kind?: 'line' | 'bar' }>()

const several = computed(() => props.lines.length > 1)
const aligned = computed(() => alignLines(props.lines))

const date = (value: number | string, style: Intl.DateTimeFormatOptions) =>
  new Date(typeof value === 'string' ? dayTime(value) : value).toLocaleDateString(undefined, { ...style, timeZone: 'UTC' })
const FULL: Intl.DateTimeFormatOptions = { day: 'numeric', month: 'short', year: 'numeric' }

const description = computed(() => {
  const { days } = aligned.value
  if (!days.length) return ''
  return `${props.lines.map((line) => line.label).join(', ')}, ${date(days[0], FULL)} to ${date(days[days.length - 1], FULL)}`
})

const colorName = (index: number) => (several.value ? chartColor(index) : '--sbp-green-text')

const crosshair = (color: string): Plugin => ({
  id: 'crosshair',
  beforeDatasetsDraw(chart) {
    const { ctx, chartArea } = chart
    const [active] = chart.getActiveElements()
    if (!active) return
    ctx.save()
    ctx.strokeStyle = color
    ctx.beginPath()
    ctx.moveTo(active.element.x, chartArea.top)
    ctx.lineTo(active.element.x, chartArea.bottom)
    ctx.stroke()
    ctx.restore()
  },
})

const configure = computed(() => {
  const { lines, unit, kind } = props
  const { days, values } = aligned.value
  const bar = kind === 'bar'
  const times = days.map(dayTime)
  const amount = (value: number) => `${value.toLocaleString(undefined, { maximumFractionDigits: 4 })} ${unit ?? ''}`.trim()

  return (theme: ChartTheme): ChartConfiguration => {
    const { color, font } = theme
    const text = { color: color('--sbp-muted'), font }
    let tickStyle = FULL
    return {
      type: bar ? 'bar' : 'line',
      data: {
        labels: days,
        datasets: lines.map((line, index) => {
          const own = color(colorName(index))
          return bar
            ? { type: 'bar' as const, label: line.label, data: values[index], backgroundColor: own, maxBarThickness: 24, borderRadius: 4 }
            : {
                type: 'line' as const,
                label: line.label,
                data: times.map((x, at) => ({ x, y: values[index][at] as number })),
                borderColor: own,
                borderWidth: 2,
                borderJoinStyle: 'round' as const,
                // Level until the next value, then straight up or down to it.
                stepped: line.holds ? 'before' as const : false as const,
                // Across days only another line has, but not across this line's own gaps.
                spanGaps: line.points.every(([, value]) => value !== null),
                pointRadius: 0,
                pointHoverRadius: 5,
                pointHoverBorderWidth: 2,
                pointHoverBackgroundColor: own,
                pointHoverBorderColor: color('--sbp-surface'),
              }
        }),
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        animation: false,
        interaction: { mode: 'index', intersect: false, axis: 'x' },
        scales: {
          x: bar
            ? { type: 'category', grid: { display: false }, ticks: { ...text, maxRotation: 0, autoSkipPadding: 16, callback: (_, index) => date(days[index], { month: 'short', year: 'numeric' }) } }
            : {
                type: 'linear',
                min: times[0],
                max: times[times.length - 1],
                grid: { display: false },
                ticks: { ...text, maxRotation: 0, autoSkip: false, callback: (value) => date(Number(value), tickStyle) },
                afterBuildTicks(axis) {
                  const { times: at, yearly, daily } = dateTicks(axis.min, axis.max, Math.max(2, Math.floor(axis.chart.width / 90)))
                  tickStyle = yearly ? { year: 'numeric' } : daily ? { day: 'numeric', month: 'short' } : { month: 'short', year: 'numeric' }
                  axis.ticks = at.map((value) => ({ value }))
                },
              },
          y: {
            beginAtZero: bar,
            // So that a flat line does not lie along the edge.
            grace: bar ? 0 : '5%',
            grid: { color: color('--sbp-border') },
            border: { display: false },
            ticks: { ...text, maxTicksLimit: 6 },
          },
        },
        plugins: {
          tooltip: {
            ...tooltipStyle(theme),
            displayColors: several.value,
            callbacks: {
              title: (items: TooltipItem<'line' | 'bar'>[]) => (items.length ? date(days[items[0].dataIndex], FULL) : ''),
              label: (item: TooltipItem<'line' | 'bar'>) => {
                const value = amount(item.parsed.y ?? 0)
                return several.value ? `${item.dataset.label}: ${value}` : value
              },
              // A monthly line has no value on most days of a daily one: its last, with its own date.
              footer: (items: TooltipItem<'line' | 'bar'>[]) => (items.length ? lines.flatMap((line, index) => {
                const at = items[0].dataIndex
                const past = line.points.filter((point): point is Point => point[1] !== null && point[0] <= days[at])
                if (values[index][at] !== null || !past.length || past.length === line.points.length) return []
                const [day, value] = past[past.length - 1]
                return [`${line.label}: ${amount(value)} on ${date(day, FULL)}`]
              }) : []),
              labelColor: (item: TooltipItem<'line' | 'bar'>) => {
                const own = color(colorName(item.datasetIndex))
                return { borderColor: own, backgroundColor: own }
              },
            },
          },
        },
      },
      plugins: bar ? [] : [crosshair(color('--sbp-muted'))],
    }
  }
})
</script>

<template>
  <div class="series-chart">
    <ul v-if="several" class="legend">
      <li v-for="(line, index) in lines" :key="line.label">
        <i :style="{ background: `var(${colorName(index)})` }" />{{ line.label }}
      </li>
    </ul>
    <!-- The arrow keys go from one real value to the next, past the days a rate merely held. -->
    <ChartCanvas :configure="configure" :label="description" :stops="aligned.stops" height="260px" />
  </div>
</template>

<style scoped>
.series-chart {
  min-width: 0;
}

.legend {
  display: flex;
  flex-wrap: wrap;
  gap: 0.25rem 1rem;
  margin: 0 0 0.5rem;
  padding: 0;
  list-style: none;
  font-size: var(--sbp-fs-meta);
}

.legend li {
  display: flex;
  align-items: center;
  gap: 0.45rem;
}

.legend i {
  width: 1rem;
  height: 3px;
  border-radius: 2px;
}

@media (forced-colors: active) {
  .legend i {
    forced-color-adjust: none;
  }
}
</style>
