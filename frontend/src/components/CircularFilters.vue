<script setup lang="ts">
/**
 * Every filter and the sort, stacked for the popover used where there is no room for the
 * filter column: beside an open circular, and on a narrow screen.
 *
 * A choice from a list searches at once. A year is typed a digit at a time, so it waits for
 * the form to be submitted.
 */
import InputNumber from 'primevue/inputnumber'
import Select from 'primevue/select'
import StandingFilter from '@/components/StandingFilter.vue'

interface Option { label: string; value: string }

defineProps<{
  departments: Option[]
  tags: Option[]
  sorts: Option[]
  loading?: boolean
}>()
const emit = defineEmits<{ search: [] }>()

const department = defineModel<string | null>('department', { required: true })
const tag = defineModel<string | null>('tag', { required: true })
const statuses = defineModel<string[]>('statuses', { required: true })
const startYear = defineModel<number | null>('startYear', { required: true })
const endYear = defineModel<number | null>('endYear', { required: true })
const sortBy = defineModel<string>('sortBy', { required: true })
</script>

<template>
  <div class="circular-filters">
    <span>Department</span>
    <Select
      v-model="department"
      :options="departments"
      option-label="label"
      option-value="value"
      size="small"
      placeholder="Department"
      aria-label="Department"
      :loading="loading"
      @change="emit('search')"
    />

    <span>Standing</span>
    <StandingFilter v-model="statuses" @search="emit('search')" />

    <span>Issued</span>
    <div class="filter-years">
      <InputNumber v-model="startYear" size="small" :use-grouping="false" :min="1900" :max="2100" placeholder="From" aria-label="From year" />
      –
      <InputNumber v-model="endYear" size="small" :use-grouping="false" :min="1900" :max="2100" placeholder="To" aria-label="To year" />
    </div>

    <span>Tag</span>
    <Select
      v-model="tag"
      :options="tags"
      option-label="label"
      option-value="value"
      size="small"
      placeholder="Tag"
      aria-label="Tag"
      :loading="loading"
      @change="emit('search')"
    />

    <span>Sort by</span>
    <Select
      v-model="sortBy"
      :options="sorts"
      option-label="label"
      option-value="value"
      size="small"
      aria-label="Sort by"
      @change="emit('search')"
    />
  </div>
</template>

<style scoped>
.circular-filters {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 0.3rem;
  font-size: var(--sbp-fs-sm);
}

.circular-filters > span {
  color: var(--sbp-muted);
  font-size: var(--sbp-fs-meta);
}

.circular-filters > span:not(:first-child) {
  margin-top: 0.5rem;
}

.filter-years {
  display: flex;
  align-items: center;
  gap: 0.4rem;
}

.filter-years :deep(.p-inputnumber) {
  flex: 1 1 0;
  min-width: 0;
}

.filter-years :deep(.p-inputnumber-input) {
  width: 100%;
}
</style>
