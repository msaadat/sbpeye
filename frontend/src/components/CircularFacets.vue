<script setup lang="ts">
/** The filters beside the full results list, each saying how many it would leave. */
import { computed, ref, watch } from 'vue'
import InputNumber from 'primevue/inputnumber'
import Select from 'primevue/select'
import StandingFilter from '@/components/StandingFilter.vue'
import type { CircularFacets } from '@/lib/api'

const props = defineProps<{
  facets: CircularFacets | null
  tags: { label: string; value: string }[]
  /** How many the chosen department really has, which a word search counts afresh. */
  total: number
  /** Whether there are search words, and so counts that cover only the best matches. */
  searching: boolean
}>()
const emit = defineEmits<{ search: [] }>()

const department = defineModel<string | null>('department', { required: true })
const tag = defineModel<string | null>('tag', { required: true })
const statuses = defineModel<string[]>('statuses', { required: true })
const startYear = defineModel<number | null>('startYear', { required: true })
const endYear = defineModel<number | null>('endYear', { required: true })

const SHOWN = 7
const showAll = ref(false)

const departments = computed(() => {
  const rows = (props.facets?.departments ?? []).map((row) => (
    row.department === department.value ? { ...row, count: props.total } : row))
  if (department.value && !rows.some((row) => row.department === department.value)) {
    rows.unshift({ department: department.value, count: props.total })
  }
  return rows
})
const visible = computed(() => (showAll.value
  ? departments.value
  : departments.value.filter((row, index) => index < SHOWN || row.department === department.value)))
const largest = computed(() => Math.max(1, ...departments.value.map((row) => row.count)))

function chooseDepartment(name: string) {
  department.value = department.value === name ? null : name
  emit('search')
}

// PrimeVue reports a year every time its box is left, changed or not, and can do it twice.
const years = { start: startYear.value, end: endYear.value }
watch([startYear, endYear], ([start, end]) => { years.start = start; years.end = end })

function chooseYear(which: 'start' | 'end', value: number | null | undefined) {
  const year = value ?? null
  if (years[which] === year) return
  years[which] = year
  if (which === 'start') startYear.value = year
  else endYear.value = year
  emit('search')
}
</script>

<template>
  <aside class="circular-facets" aria-label="Narrow the results">
    <section v-if="departments.length">
      <h2>Department</h2>
      <button
        v-for="row in visible"
        :key="row.department"
        type="button"
        class="facet-row"
        :aria-pressed="row.department === department"
        :title="row.department === department ? 'Show every department' : undefined"
        @click="chooseDepartment(row.department)"
      >
        <span class="facet-bar" :style="{ width: `${(row.count / largest) * 100}%` }" />
        <span class="facet-name">{{ row.department }}</span>
        <i v-if="row.department === department" class="pi pi-times" />
        <span class="facet-count">{{ row.count.toLocaleString() }}</span>
      </button>
      <button v-if="departments.length > SHOWN" type="button" class="facet-more" :aria-expanded="showAll" @click="showAll = !showAll">
        {{ showAll ? 'Show fewer' : `Show all ${departments.length}` }}
      </button>
    </section>

    <section>
      <h2>Standing</h2>
      <StandingFilter v-model="statuses" :counts="facets?.statuses" class="facet-inset" @search="emit('search')" />
    </section>

    <p v-if="searching" class="facet-note">
      Counts cover the closest matches. Choosing one searches it in full, so it can find more.
    </p>

    <section>
      <h2 id="facet-issued">Issued</h2>
      <div class="facet-years facet-inset" role="group" aria-labelledby="facet-issued">
        <InputNumber :model-value="startYear" size="small" :use-grouping="false" :min="1900" :max="2100" placeholder="From" aria-label="From year" @update:model-value="chooseYear('start', $event)" />
        <span>–</span>
        <InputNumber :model-value="endYear" size="small" :use-grouping="false" :min="1900" :max="2100" placeholder="To" aria-label="To year" @update:model-value="chooseYear('end', $event)" />
      </div>
    </section>

    <section>
      <h2>Tag</h2>
      <Select
        v-model="tag"
        :options="tags"
        option-label="label"
        option-value="value"
        size="small"
        filter
        placeholder="Any tag"
        aria-label="Tag"
        class="facet-tag facet-inset"
        @change="emit('search')"
      />
    </section>
  </aside>
</template>

<style scoped>
.circular-facets {
  display: grid;
  align-content: start;
  gap: 1.25rem;
  min-height: 0;
  padding-bottom: 1.25rem;
  overflow: auto;
  font-size: var(--sbp-fs-sm);
  scrollbar-width: thin;
  scrollbar-color: color-mix(in srgb, var(--sbp-muted) 45%, transparent) transparent;
}

h2 {
  margin: 0 0 0.35rem;
  padding-inline: 0.65rem;
  font-size: var(--sbp-fs-body);
  font-weight: 600;
}

.facet-inset {
  margin-inline: 0.65rem;
}

.facet-row {
  position: relative;
  display: flex;
  align-items: center;
  gap: 0.5rem;
  width: 100%;
  min-height: 2.1rem;
  padding: 0 0.65rem;
  border: 0;
  border-radius: var(--sbp-radius);
  color: inherit;
  background: none;
  font: inherit;
  text-align: left;
  cursor: pointer;
}

.facet-row:hover {
  background: color-mix(in srgb, var(--sbp-green) 7%, transparent);
}

.facet-bar {
  position: absolute;
  inset-block: 0.15rem;
  left: 0;
  min-width: 3px;
  border-radius: 0.35rem;
  background: color-mix(in srgb, var(--sbp-green-text) 14%, transparent);
}

.facet-row[aria-pressed='true'] .facet-bar {
  width: 100% !important;
  background: color-mix(in srgb, var(--sbp-green-text) 22%, transparent);
  box-shadow: inset 0 0 0 1px var(--sbp-green-text);
}

.facet-row[aria-pressed='true'] .facet-name {
  font-weight: 600;
}

.facet-name,
.facet-count,
.facet-row i {
  position: relative;
}

.facet-name {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.facet-row i {
  font-size: 0.7rem;
}

.facet-count {
  margin-left: auto;
  color: color-mix(in srgb, var(--sbp-muted) 80%, var(--sbp-text));
  font-size: var(--sbp-fs-meta);
  font-variant-numeric: tabular-nums;
}

.facet-more {
  padding: 0.35rem 0.65rem;
  border: 0;
  color: var(--sbp-green-text);
  background: none;
  font: inherit;
  text-decoration: underline;
  text-underline-offset: 0.18em;
  cursor: pointer;
}

.facet-years {
  display: flex;
  align-items: center;
  gap: 0.4rem;
}

.facet-years :deep(.p-inputnumber) {
  flex: 1 1 0;
  min-width: 0;
}

.facet-years :deep(.p-inputnumber-input) {
  width: 100%;
}

.facet-tag {
  display: flex;
}

.facet-note {
  margin: 0;
  padding-inline: 0.65rem;
  color: var(--sbp-muted);
  font-size: var(--sbp-fs-meta);
  line-height: 1.45;
}

/* The same filters are behind the button on the band here. */
@media (max-width: 960px) {
  .circular-facets {
    display: none;
  }
}
</style>
