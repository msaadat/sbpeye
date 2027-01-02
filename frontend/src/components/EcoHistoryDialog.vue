<script setup lang="ts">
/** Every stored value of one rate or series: its chart, its values, and the file of them. */
import { computed, ref } from 'vue'
import Button from 'primevue/button'
import Dialog from 'primevue/dialog'
import SelectButton from 'primevue/selectbutton'

import SeriesChart from '@/components/SeriesChart.vue'
import { getEcoHistory, type EcoHistory, type EcoIndicator } from '@/lib/api'
import { inForce } from '@/lib/chartLines'
import { downloadSeriesCsv } from '@/lib/csv'
import { formatDay } from '@/views/admin/adminFormat'

const RANGES = [{ label: '1 year', years: 1 }, { label: '5 years', years: 5 }, { label: 'All', years: 0 }]
const open = ref(false)
const chosen = ref<EcoIndicator | null>(null)
const history = ref<EcoHistory | null>(null)
const historyError = ref('')
const years = ref(1)

/** The period chosen: what is drawn, and the values with the dates SBP gave them. */
const period = computed(() => {
  const all = history.value?.points ?? []
  const end = history.value?.known_until ?? all[all.length - 1]?.[0]
  if (!end) return { levels: all, observed: all }
  let start = all[0][0]
  if (years.value) {
    const from = new Date(`${end}T00:00:00Z`)
    from.setUTCFullYear(from.getUTCFullYear() - years.value)
    start = [start, from.toISOString().slice(0, 10)].sort()[1]
  }
  if (history.value?.holds) return inForce(all, start, end)
  const shown = all.filter(([day]) => day >= start)
  return { levels: shown, observed: shown }
})
const points = computed(() => period.value.levels)
const lines = computed(() => (history.value ? [{ label: history.value.name, holds: history.value.holds, points: points.value }] : []))

/** `from` is the period to start with, where the caller was already showing one. */
async function show(item: EcoIndicator, from = 1): Promise<void> {
  chosen.value = item
  history.value = null
  historyError.value = ''
  open.value = true
  try {
    const loaded = await getEcoHistory(item.id)
    if (chosen.value?.id !== item.id) return
    history.value = loaded
    // An annual series has nothing to draw in one year.
    years.value = from
    if (points.value.length < 12) years.value = 0
  } catch (error) {
    historyError.value = (error as Error).message
  }
}

defineExpose({ show })
</script>

<template>
  <Dialog v-model:visible="open" modal :header="chosen?.name" :style="{ width: 'min(46rem, 94vw)' }">
    <p v-if="historyError">{{ historyError }}</p>
    <p v-else-if="!history" class="muted">Loading…</p>
    <template v-else>
      <div class="history-head">
        <span class="muted">{{ chosen?.unit }}</span>
        <SelectButton v-if="history.points.length > 1" v-model="years" :options="RANGES" option-label="label" option-value="years" :allow-empty="false" size="small" aria-label="Period" />
      </div>
      <SeriesChart v-if="points.length > 1" :lines="lines" :unit="history.unit" />
      <p v-else class="muted">
        {{ history.points.length ? `Only one past value is held, from ${formatDay(history.points[0][0])}. More are added as SBP publishes them.` : 'No past values are held for this yet.' }}
      </p>
      <details v-if="points.length > 1" class="values">
        <summary>{{ history.holds ? 'Values and when each took effect' : `All ${points.length.toLocaleString()} values` }}</summary>
        <div>
          <table>
            <thead><tr><th>Date</th><th>{{ history.unit || 'Value' }}</th></tr></thead>
            <tbody><tr v-for="[day, value] in [...period.observed].reverse()" :key="day"><td>{{ formatDay(day) }}</td><td>{{ value.toLocaleString(undefined, { maximumFractionDigits: 4 }) }}</td></tr></tbody>
          </table>
        </div>
      </details>
      <div class="history-foot">
        <span class="muted">Source: <a :href="chosen?.source_url" target="_blank" rel="noopener noreferrer">{{ history.source }}</a></span>
        <!-- Every value held, whatever period the chart shows; the label says so. -->
        <Button
          v-if="history.points.length"
          label="Download full history (CSV)"
          icon="pi pi-download"
          size="small"
          severity="secondary"
          outlined
          @click="downloadSeriesCsv(history)"
        />
      </div>
    </template>
  </Dialog>
</template>

<style scoped>
.muted {
  color: var(--sbp-muted);
  font-size: var(--sbp-fs-meta);
}

.history-head,
.history-foot {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 0.5rem 1rem;
}

.history-head {
  margin-bottom: 0.75rem;
}

.history-foot {
  margin-top: 0.75rem;
}

.values {
  margin: 0.75rem 0;
}

.values summary {
  cursor: pointer;
  font-size: var(--sbp-fs-sm);
}

.values div {
  max-height: 16rem;
  margin-top: 0.5rem;
  overflow-y: auto;
}

.values table {
  width: 100%;
  border-collapse: collapse;
  font-size: var(--sbp-fs-sm);
  font-variant-numeric: tabular-nums;
}

.values th,
.values td {
  padding: 0.3rem 0.5rem;
  border-bottom: 1px solid var(--sbp-border);
  text-align: left;
}

.values th:last-child,
.values td:last-child {
  text-align: right;
}
</style>
