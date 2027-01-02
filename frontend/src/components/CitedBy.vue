<script setup lang="ts">
/** The circulars acting on a law: how many, when, and which. */
import { computed } from 'vue'
import type { ChartConfiguration } from 'chart.js'
import ChartCanvas from '@/components/ChartCanvas.vue'
import DocumentLinks, { type DocumentLink } from '@/components/DocumentLinks.vue'
import { tooltipStyle, type ChartTheme } from '@/lib/chartJs'
import { displayTitle } from '@/lib/displayTitle'
import type { LawLinkedCircular } from '@/lib/api'

const props = defineProps<{ links: LawLinkedCircular[]; noun: string; isCollection: boolean }>()
const emit = defineEmits<{ select: [id: string] }>()

// What a circular does to the law matters more than that it mentions it, so those come first.
const HEADINGS: Record<string, string> = {
  amends: 'Amended by',
  implements: 'Implemented by',
  clarifies: 'Clarified by',
  annexure_of: 'Annexure of',
  listing: 'Listed with',
}

const newestFirst = computed(() => [...props.links].sort((a, b) =>
  (b.circular.date || '').localeCompare(a.circular.date || '')))

function toLink({ circular }: LawLinkedCircular): DocumentLink {
  const title = displayTitle(circular.title)
  return { id: circular.id, label: circular.reference || title, note: circular.reference ? title : null }
}

const acting = computed(() => Object.entries(HEADINGS)
  .map(([type, heading]) => ({
    heading, items: newestFirst.value.filter((link) => link.link_type === type).map(toLink),
  }))
  .filter((group) => group.items.length))

const citing = computed(() => newestFirst.value
  .filter((link) => !HEADINGS[link.link_type || '']).map(toLink))

const total = computed(() => new Set(props.links.map((link) => link.circular.id)).size)

const years = computed(() => {
  const counts = new Map<number, number>()
  for (const { circular } of props.links) {
    const year = Number(circular.date?.slice(0, 4))
    if (year) counts.set(year, (counts.get(year) ?? 0) + 1)
  }
  if (counts.size < 3) return []
  const first = Math.min(...counts.keys())
  const last = Math.max(...counts.keys())
  return Array.from({ length: last - first + 1 }, (_, index) => ({
    year: first + index, count: counts.get(first + index) ?? 0,
  }))
})

const configure = computed(() => {
  const shown = years.value
  return (theme: ChartTheme): ChartConfiguration => ({
    type: 'bar',
    data: {
      labels: shown.map((item) => String(item.year)),
      datasets: [{
        data: shown.map((item) => item.count),
        backgroundColor: shown.map((item) => theme.color(item.count ? '--sbp-green-text' : '--sbp-border')),
        borderRadius: 2,
        borderSkipped: false,
        minBarLength: 2,
        maxBarThickness: 18,
        categoryPercentage: 1,
        barPercentage: 0.8,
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
          callbacks: { label: ({ raw }) => `${raw} circular${raw === 1 ? '' : 's'}` },
        },
      },
    },
  })
})
</script>

<template>
  <section class="cited-card" aria-label="Citations">
    <p class="cited-total">
      <strong>{{ total.toLocaleString() }} circular{{ total === 1 ? '' : 's' }}</strong>
      cite{{ total === 1 ? 's' : '' }} this {{ noun }}
    </p>
    <p v-if="isCollection" class="cited-note">Circulars that cite only one of its parts are listed with that part.</p>
    <div v-if="years.length">
      <ChartCanvas
        :configure="configure"
        height="4rem"
        :label="`Citing circulars per year, ${years[0].year} to ${years[years.length - 1].year}. Left and right arrows move between years.`"
      />
      <p class="cited-years"><span>{{ years[0].year }}</span><span>{{ years[years.length - 1].year }}</span></p>
    </div>
  </section>
  <DocumentLinks
    v-for="group in acting"
    :key="group.heading"
    :heading="group.heading"
    :items="group.items"
    @select="emit('select', $event)"
  />
  <DocumentLinks
    v-if="citing.length"
    :heading="acting.length ? 'Also cited by' : citing.length > 1 ? 'Most recent' : 'Cited by'"
    :items="citing"
    :limit="4"
    @select="emit('select', $event)"
  />
</template>

<style scoped>
.cited-card {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 0.75rem;
  padding: 1rem 1.1rem;
  border-radius: 0.75rem;
  background: var(--sbp-surface);
  box-shadow: var(--sbp-shadow-paper);
}

.cited-total,
.cited-note {
  margin: 0;
  color: var(--sbp-muted);
  font-size: var(--sbp-fs-meta);
}

.cited-total strong {
  display: block;
  color: var(--sbp-text);
  font-family: var(--sbp-font-serif);
  font-size: 1.75rem;
  font-weight: 600;
  line-height: 1.2;
}

.cited-years {
  display: flex;
  justify-content: space-between;
  margin: 0.25rem 0 0;
  color: var(--sbp-muted);
  font-size: var(--sbp-fs-meta);
  font-variant-numeric: tabular-nums;
}
</style>
