<script setup lang="ts">
/** The latest auction yields by how long the paper runs: Treasury bills, then fixed-rate bonds.
    Two lines, because they are two auctions held on different days. */
import { computed } from 'vue'
import type { ChartConfiguration, Plugin } from 'chart.js'
import ChartCanvas from '@/components/ChartCanvas.vue'
import { chartColor, tooltipStyle, type ChartTheme } from '@/lib/chartJs'

export interface AuctionYield { tenor: string; name: string; value: number; kind: 'bill' | 'bond' }

const props = defineProps<{ yields: AuctionYield[] }>()

const label = computed(() => `Auction yields by maturity: ${props.yields.map((row) => `${row.tenor} ${row.value.toFixed(2)}%`).join(', ')}`)

/** Each yield above its point, so there is no axis to read it from. */
const printed = ({ color, font }: ChartTheme): Plugin => ({
  id: 'printed',
  afterDatasetsDraw(chart) {
    const { ctx } = chart
    ctx.save()
    ctx.font = `600 ${chart.width < 420 ? 11 : 13}px ${font.family}`
    ctx.fillStyle = color('--sbp-text')
    ctx.textAlign = 'center'
    // A steep line runs through the number beside it, so each has an edge of the card's colour.
    ctx.strokeStyle = color('--sbp-surface')
    ctx.lineWidth = 4
    ctx.lineJoin = 'round'
    chart.data.datasets.forEach((dataset, at) => {
      chart.getDatasetMeta(at).data.forEach((point, index) => {
        const value = dataset.data[index] as number | null
        if (value === null) return
        ctx.strokeText(value.toFixed(2), point.x, point.y - 12)
        ctx.fillText(value.toFixed(2), point.x, point.y - 12)
      })
    })
    ctx.restore()
  },
})

const configure = computed(() => {
  const { yields } = props
  return (theme: ChartTheme): ChartConfiguration => {
    const { color, font } = theme
    return {
      type: 'line',
      data: {
        labels: yields.map((row) => row.tenor),
        datasets: (['bill', 'bond'] as const).map((kind, index) => ({
          data: yields.map((row) => (row.kind === kind ? row.value : null)),
          borderColor: color(chartColor(index)),
          backgroundColor: color(chartColor(index)),
          borderWidth: 2,
          pointRadius: 4,
          pointHoverRadius: 6,
        })),
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        animation: false,
        interaction: { mode: 'index', intersect: false },
        layout: { padding: { top: 24, left: 8, right: 8 } },
        scales: {
          x: { offset: true, grid: { display: false }, border: { color: color('--sbp-border') }, ticks: { color: color('--sbp-muted'), font, maxRotation: 0, autoSkip: false } },
          y: { display: false, grace: '12%' },
        },
        plugins: {
          tooltip: {
            ...tooltipStyle(theme),
            displayColors: false,
            filter: (item) => item.raw !== null,
            callbacks: {
              title: (items) => (items.length ? yields[items[0].dataIndex].name : ''),
              label: (item) => `${item.raw}%`,
            },
          },
        },
      },
      plugins: [printed(theme)],
    }
  }
})
</script>

<template>
  <ChartCanvas :configure="configure" :label="label" height="11.5rem" />
</template>
