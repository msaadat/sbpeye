<script setup lang="ts">
/** Which standings to show. An empty model means all of them, which is how a search starts. */
import { computed } from 'vue'
import Checkbox from 'primevue/checkbox'
import { standingLabel } from '@/lib/circularStatus'

defineProps<{ counts?: Record<string, number> }>()
const chosen = defineModel<string[]>({ required: true })
const emit = defineEmits<{ search: [] }>()

const STATUSES = ['active', 'amended', 'superseded', 'cancelled']

const ticked = computed({
  get: () => (chosen.value.length ? chosen.value : STATUSES),
  set: (next: string[]) => {
    chosen.value = next.length === STATUSES.length ? [] : STATUSES.filter((status) => next.includes(status))
    emit('search')
  },
})
</script>

<template>
  <div class="standing-filter" role="group" aria-label="Standing">
    <label v-for="status in STATUSES" :key="status">
      <!-- The last tick stays: a search for no standing at all finds nothing. -->
      <Checkbox
        v-model="ticked"
        :value="status"
        :disabled="ticked.length === 1 && ticked[0] === status"
      />
      <span>{{ standingLabel(status) }}</span>
      <span v-if="counts" class="count">{{ (counts[status] ?? 0).toLocaleString() }}</span>
    </label>
  </div>
</template>

<style scoped>
.standing-filter {
  display: grid;
}

label {
  display: flex;
  align-items: center;
  gap: 0.65rem;
  min-height: 2.1rem;
  cursor: pointer;
}

.count {
  margin-left: auto;
  color: var(--sbp-muted);
  font-size: var(--sbp-fs-meta);
  font-variant-numeric: tabular-nums;
}

@media (max-width: 768px) {
  label {
    min-height: 2.75rem;
  }
}
</style>
