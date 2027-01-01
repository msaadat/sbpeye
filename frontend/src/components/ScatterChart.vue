<script setup lang="ts">
/** Scatter plot of two aligned series with an optional OLS regression line. */
import { computed } from 'vue'
import type { ChartConfiguration, TooltipItem } from 'chart.js'
import ChartCanvas from '@/components/ChartCanvas.vue'
import type { EcoScatter } from '@/lib/api'
import { chartColor, tooltipStyle, type ChartTheme } from '@/lib/chartJs'
import { coefficient, figure, withUnit } from '@/lib/chatCharts'

const props = defineProps<{ scatter: EcoScatter }>()

const formatDate = (value: string) =>
  new Date(`${value}T00:00:00Z`).toLocaleDateString(undefined, { day: 'numeric', month: 'short', year: 'numeric', timeZone: 'UTC' })

const formatP = (p: number | null | undefined) => {
  if (p == null) return null
  if (p < 0.0001) return 'p < 0.0001'
  return `p = ${p.toLocaleString(undefined, { maximumFractionDigits: 4 })}`
}

const regressionSummary = computed(() => {
  const reg = props.scatter.regression
  if (!reg) return null
  const sign = reg.intercept >= 0 ? '+' : '-'
  const parts = [
    `y = ${coefficient(reg.slope)}x ${sign} ${coefficient(Math.abs(reg.intercept))}`,
    `R² = ${figure(reg.r_squared)}`,
  ]
  if (reg.r != null) parts.push(`r = ${figure(reg.r)}`)
  const pText = formatP(reg.p_value)
  if (pText) parts.push(pText)
  parts.push(`n = ${reg.n.toLocaleString()}`)
  return parts.join(' · ')
})

const description = computed(() => {
  const { title, start, end, count } = props.scatter
  return `${title}, ${count.toLocaleString()} observations from ${formatDate(start)} to ${formatDate(end)}`
})

const axisTitle = (name: string, unit: string) => (unit ? `${name} (${unit})` : name)

const configure = computed(() => {
  const { x, y, points, regression } = props.scatter
  const scatterData = points.map(([date, xv, yv]) => ({ x: xv, y: yv, date }))
  const lineData = regression?.line?.map(([xv, yv]) => ({ x: xv, y: yv })) ?? []

  return (theme: ChartTheme): ChartConfiguration => {
    const { color, font } = theme
    const text = { color: color('--sbp-muted'), font }
    const pointColor = color(chartColor(0))
    const lineColor = color(chartColor(1))

    const datasets: ChartConfiguration['data']['datasets'] = [
      {
        type: 'scatter' as const,
        label: 'Observations',
        data: scatterData,
        backgroundColor: pointColor,
        borderColor: color('--sbp-surface'),
        borderWidth: 1,
        pointRadius: points.length > 250 ? 2.5 : 4,
        pointHoverRadius: 6,
      },
    ]

    if (lineData.length === 2) {
      datasets.push({
        type: 'line' as const,
        label: 'OLS fit',
        data: lineData,
        borderColor: lineColor,
        borderWidth: 2,
        borderDash: [6, 4],
        pointRadius: 0,
        pointHoverRadius: 0,
        fill: false,
      })
    }

    return {
      type: 'scatter',
      data: { datasets },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        animation: false,
        interaction: { mode: 'nearest', intersect: false },
        scales: {
          x: {
            type: 'linear',
            grace: '5%',
            grid: { color: color('--sbp-border') },
            border: { display: false },
            ticks: { ...text, maxTicksLimit: 6 },
            title: { display: true, text: axisTitle(x.label, x.unit), ...text },
          },
          y: {
            type: 'linear',
            grace: '5%',
            grid: { color: color('--sbp-border') },
            border: { display: false },
            ticks: { ...text, maxTicksLimit: 6 },
            title: { display: true, text: axisTitle(y.label, y.unit), ...text },
          },
        },
        plugins: {
          tooltip: {
            ...tooltipStyle(theme),
            displayColors: false,
            filter: (item: TooltipItem<'scatter'>) => item.datasetIndex === 0,
            callbacks: {
              title: (items: TooltipItem<'scatter'>[]) => {
                const raw = items[0]?.raw as { date?: string } | undefined
                return raw?.date ? formatDate(raw.date) : ''
              },
              label: (item: TooltipItem<'scatter'>) => {
                const raw = item.raw as { x: number; y: number }
                const lines = [
                  `${x.label}: ${withUnit(raw.x, x.unit)}`,
                  `${y.label}: ${withUnit(raw.y, y.unit)}`,
                ]
                if (regression) {
                  const fitted = regression.intercept + regression.slope * raw.x
                  lines.push(`Fitted: ${withUnit(fitted, y.unit)} (residual ${figure(raw.y - fitted)})`)
                }
                return lines
              },
            },
          },
        },
      },
    }
  }
})
</script>

<template>
  <div class="scatter-chart">
    <p v-if="regressionSummary" class="regression-summary">{{ regressionSummary }}</p>
    <ChartCanvas
      :configure="configure"
      :label="description"
      :stops="scatter.points.map((_, index) => index)"
      height="280px"
    />
  </div>
</template>

<style scoped>
.scatter-chart {
  min-width: 0;
}

.regression-summary {
  margin: 0 0 0.5rem;
  color: var(--sbp-muted);
  font-size: var(--sbp-fs-meta);
  font-variant-numeric: tabular-nums;
}
</style>
