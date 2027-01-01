<script setup lang="ts">
/** Named amounts in one unit: bars to compare them, or a pie for the parts of a whole. */
import { computed } from 'vue'
import type { ChartConfiguration, Plugin, TooltipItem } from 'chart.js'
import ChartCanvas from '@/components/ChartCanvas.vue'
import { figure, withUnit, type ItemsChartSpec } from '@/lib/chatCharts'
import { chartColor, tooltipStyle, type ChartTheme } from '@/lib/chartJs'

const props = defineProps<{ chart: ItemsChartSpec }>()

/** Six slices at most: past that the smallest are one, and the table has them all. */
const MAX_SLICES = 6
const slices = computed(() => {
  const sorted = [...props.chart.data].sort((a, b) => b.value - a.value)
  const kept = sorted.length > MAX_SLICES ? sorted.slice(0, MAX_SLICES - 1) : sorted
  const rest = sorted.slice(kept.length)
  const total = sorted.reduce((sum, row) => sum + row.value, 0)
  const parts = kept.map((row, index) => ({ ...row, color: chartColor(index) }))
  if (rest.length) parts.push({ label: `Other (${rest.length})`, value: rest.reduce((sum, row) => sum + row.value, 0), color: '--sbp-muted' })
  return parts.map((row) => ({ ...row, percent: `${((row.value / total) * 100).toFixed(1)}%` }))
})

/** A label in lines of about `wide` letters, since a canvas does not wrap text. */
function wrapped(label: string, most = 3, wide = 22): string[] {
  const lines = ['']
  for (const word of label.split(' ')) {
    const last = lines.length - 1
    if (lines[last] && lines[last].length + word.length >= wide) lines.push(word)
    else lines[last] = `${lines[last]} ${word}`.trim()
  }
  return lines.length > most ? [...lines.slice(0, most - 1), `${lines[most - 1]}…`] : lines
}

const height = computed(() => {
  if (props.chart.type === 'pie') return '11rem'
  const tallest = Math.max(...props.chart.data.map((row) => wrapped(row.label).length))
  return `${props.chart.data.length * (16 + 16 * tallest) + 12}px`
})

/** Each bar's value past its end, so that none has to be looked up. */
const barValues = ({ color, font }: ChartTheme): Plugin => ({
  id: 'barValues',
  afterDatasetsDraw(chart) {
    const { ctx, data } = chart
    ctx.save()
    ctx.font = `${font.size}px ${font.family}`
    ctx.fillStyle = color('--sbp-text')
    ctx.textBaseline = 'middle'
    chart.getDatasetMeta(0).data.forEach((bar, index) => {
      const value = data.datasets[0].data[index] as number
      ctx.textAlign = value < 0 ? 'right' : 'left'
      ctx.fillText(figure(value), bar.x + (value < 0 ? -6 : 6), bar.y)
    })
    ctx.restore()
  },
})

const configure = computed(() => {
  const { type, unit, data } = props.chart
  const parts = slices.value

  return (theme: ChartTheme): ChartConfiguration => {
    const { color, font } = theme
    const shared = { responsive: true, maintainAspectRatio: false, animation: false as const }
    if (type === 'pie') {
      return {
        type: 'pie',
        data: {
          labels: parts.map((row) => row.label),
          datasets: [{
            data: parts.map((row) => row.value),
            backgroundColor: parts.map((row) => color(row.color)),
            borderColor: color('--sbp-surface'),
            borderWidth: 2,
          }],
        },
        options: {
          ...shared,
          plugins: {
            tooltip: {
              ...tooltipStyle(theme),
              displayColors: false,
              callbacks: {
                title: (found: TooltipItem<'pie'>[]) => found.flatMap((item) => wrapped(parts[item.dataIndex].label, Infinity)),
                label: (item: TooltipItem<'pie'>) => {
                  const { percent, value } = parts[item.dataIndex]
                  // Shares given in per cent are already the percentage.
                  return unit === '%' && parseFloat(percent) === value ? percent : `${percent} · ${withUnit(value, unit)}`
                },
              },
            },
          },
        },
      }
    }
    const widest = Math.max(...data.map((row) => figure(row.value).length)) * 7 + 10
    return {
      type: 'bar',
      data: {
        labels: data.map((row) => row.label),
        datasets: [{ data: data.map((row) => row.value), backgroundColor: color(chartColor(0)), maxBarThickness: 20, borderRadius: 4 }],
      },
      options: {
        ...shared,
        indexAxis: 'y',
        interaction: { mode: 'index', intersect: false, axis: 'y' },
        layout: { padding: { right: data.some((row) => row.value >= 0) ? widest : 0 } },
        scales: {
          // The values are printed, so all the axis adds is the line they start from.
          x: {
            beginAtZero: true,
            bounds: 'data',
            // Room for the value printed to the left of the longest negative bar. The labels take
            // up to half the width, so the bars have about the other half.
            afterDataLimits(axis) {
              if (axis.min < 0) axis.min -= (axis.max - axis.min) * (widest / Math.max(axis.chart.width / 2 - widest, widest))
            },
            border: { display: false },
            afterBuildTicks(axis) { axis.ticks = [{ value: 0 }] },
            grid: { drawTicks: false, color: color('--sbp-muted') },
            ticks: { display: false },
          },
          y: {
            grid: { display: false },
            border: { display: false },
            ticks: { autoSkip: false, color: color('--sbp-text'), font,
              callback(_, index) { return wrapped(data[index].label, 3, this.chart.width < 420 ? 14 : 22) } },
          },
        },
        plugins: {
          tooltip: {
            ...tooltipStyle(theme),
            displayColors: false,
            callbacks: {
              title: (found: TooltipItem<'bar'>[]) => found.flatMap((item) => wrapped(data[item.dataIndex].label, Infinity)),
              label: (item: TooltipItem<'bar'>) => withUnit(data[item.dataIndex].value, unit),
            },
          },
        },
      },
      plugins: [barValues(theme)],
    }
  }
})
</script>

<template>
  <div :class="chart.type">
    <ChartCanvas :configure="configure" :label="chart.title" :height="height" />
    <ul v-if="chart.type === 'pie'">
      <li v-for="(slice, index) in slices" :key="index">
        <i :style="{ background: `var(${slice.color})` }" />
        <span>{{ slice.label }}</span>
        <strong>{{ slice.percent }}</strong>
        <span class="slice-value">{{ figure(slice.value) }}</span>
      </li>
    </ul>
  </div>
</template>

<style scoped>
.pie {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 1rem 1.5rem;
}

.pie > :first-child {
  flex: 0 0 auto;
  width: 11rem;
}

ul {
  display: grid;
  flex: 1 1 14rem;
  gap: 0.35rem;
  margin: 0;
  padding: 0;
  list-style: none;
  font-size: var(--sbp-fs-meta);
}

li {
  display: grid;
  grid-template-columns: 0.7rem minmax(0, 1fr) max-content minmax(3.5rem, max-content);
  gap: 0.55rem;
  align-items: baseline;
}

i {
  align-self: center;
  width: 0.7rem;
  height: 0.7rem;
  border-radius: 2px;
}

strong,
.slice-value {
  text-align: right;
  font-variant-numeric: tabular-nums;
}

.slice-value {
  color: var(--sbp-muted);
}

@media (forced-colors: active) {
  i {
    forced-color-adjust: none;
  }
}
</style>
