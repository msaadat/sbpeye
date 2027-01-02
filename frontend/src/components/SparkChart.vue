<script setup lang="ts">
/** The shape of one series without axes: behind the policy rate on the green band, and in the
    tiles under it. The full chart, with axes and values, opens from the button beside it. */
import { computed } from 'vue'
import type { ChartConfiguration, ScriptableContext } from 'chart.js'
import ChartCanvas from '@/components/ChartCanvas.vue'
import { tooltipStyle, type ChartTheme } from '@/lib/chartJs'
import { alignLines, dayTime, type Point } from '@/lib/chartLines'
import { formatDate } from '@/lib/formatDate'

const props = defineProps<{
  points: Point[]
  label: string
  height: string
  unit?: string
  kind?: 'line' | 'bar'
  holds?: boolean
  /** On the green band, in either theme. */
  band?: boolean
  decorative?: boolean
}>()

const aligned = computed(() => alignLines([{ label: props.label, points: props.points, holds: props.holds }]))

const configure = computed(() => {
  const { unit, kind, holds, band } = props
  const { days, values: [values] } = aligned.value
  const times = days.map(dayTime)
  const bar = kind === 'bar'
  // Set, or the scale rounds outwards and leaves half the height empty.
  const shown = values.filter((value): value is number => value !== null)
  const [low, high] = [Math.min(...shown), Math.max(...shown)]
  const room = (high - low || 1) * 0.06
  // On the band the years are printed along the bottom, under the line.

  return (theme: ChartTheme): ChartConfiguration => {
    const own = band ? '#e3b341' : theme.color('--sbp-green-text')
    const faded = (context: ScriptableContext<'line'>) => {
      const { ctx, chartArea } = context.chart
      if (!chartArea) return 'transparent'
      const fill = ctx.createLinearGradient(0, chartArea.top, 0, chartArea.bottom)
      fill.addColorStop(0, `${own}33`)
      fill.addColorStop(1, `${own}00`)
      return fill
    }
    return {
      type: bar ? 'bar' : 'line',
      data: {
        labels: days,
        datasets: [bar
          ? { type: 'bar', data: values, backgroundColor: own, borderRadius: 2, categoryPercentage: 1, barPercentage: 0.78 }
          : {
              type: 'line',
              data: times.map((x, index) => ({ x, y: values[index] as number })),
              borderColor: own,
              borderWidth: 2,
              borderJoinStyle: 'round',
              stepped: holds ? 'before' : false,
              fill: 'start',
              backgroundColor: band ? 'rgba(255, 255, 255, 0.1)' : faded,
              pointRadius: 0,
              pointHoverRadius: 4,
              pointHoverBackgroundColor: own,
            }],
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        animation: false,
        interaction: { mode: 'index', intersect: false, axis: 'x' },
        layout: { padding: { top: 3 } },
        scales: {
          x: bar ? { type: 'category', display: false } : { type: 'linear', display: false, min: times[0], max: times[times.length - 1] },
          y: bar ? { display: false, beginAtZero: true, suggestedMax: high } : { display: false, min: low - room * (band ? 5 : 1), max: high + room },
        },
        plugins: {
          tooltip: {
            ...tooltipStyle(theme),
            displayColors: false,
            callbacks: {
              title: (items) => (items.length ? formatDate(days[items[0].dataIndex]) : ''),
              label: (item) => `${(item.parsed.y ?? 0).toLocaleString(undefined, { maximumFractionDigits: 4 })}${unit ?? ''}`,
            },
          },
        },
      },
    }
  }
})
</script>

<template>
  <ChartCanvas :configure="configure" :label="label" :height="height" :stops="aligned.stops" :decorative="decorative" />
</template>
