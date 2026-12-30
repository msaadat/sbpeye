<script setup lang="ts">
/** The one place AI analysis of circulars is started from, for a selection or for the newest. */
import { computed, ref, watch } from 'vue'
import Button from 'primevue/button'
import Checkbox from 'primevue/checkbox'
import Dialog from 'primevue/dialog'
import Select from 'primevue/select'

import { startMaintenance, type CircularSyncFeature } from '@/lib/api'
import { plural } from './adminFormat'
import { useAdminJobs } from './useAdminJobs'

const props = defineProps<{
  /** How many circulars lack each analysis: across the selection when there is one. */
  missing: Record<CircularSyncFeature, number>
  /** The chosen circulars, or null to offer the newest ones. */
  ids: string[] | null
}>()
const visible = defineModel<boolean>('visible', { required: true })
const emit = defineEmits<{ started: [] }>()

const { busy, start } = useAdminJobs()

const FEATURES: Array<{ value: CircularSyncFeature; label: string }> = [
  { value: 'summary', label: 'Summaries' },
  { value: 'tags', label: 'Tags' },
  { value: 'checklist', label: 'Compliance checklists' },
  { value: 'relationships', label: 'Links between circulars' },
  { value: 'entities', label: 'Regulatory values' },
  { value: 'consolidation', label: 'Merged requirements for amended circulars' },
]
const SIZES = [
  { value: 50, label: 'Newest 50' },
  { value: 500, label: 'Newest 500' },
  { value: 0, label: 'All that need it' },
]

const chosen = ref<CircularSyncFeature[]>([])
const size = ref(50)

watch(visible, (open) => {
  if (!open) return
  chosen.value = props.missing.summary ? ['summary'] : []
  size.value = 50
})

/** An upper bound: a circular already done for one analysis is skipped for that one. */
const analyses = computed(() => chosen.value.reduce((sum, feature) => {
  const missing = props.missing[feature]
  return sum + (props.ids || !size.value ? missing : Math.min(missing, size.value))
}, 0))

async function run(): Promise<void> {
  const features = [...chosen.value]
  const started = await start(() => startMaintenance({
    action: 'ai', features, ...(props.ids ? { ids: props.ids } : { newest: size.value }),
  }))
  if (!started) return
  visible.value = false
  emit('started')
}
</script>

<template>
  <Dialog v-model:visible="visible" modal header="Run AI analysis" :style="{ width: 'min(30rem, 94vw)' }">
    <p class="adm-note intro">
      Uses your AI provider, which may charge for it. Existing results are kept.
    </p>
    <fieldset class="features">
      <legend>What to generate{{ ids ? ` for ${plural(ids.length, 'circular')}` : '' }}</legend>
      <label v-for="feature in FEATURES" :key="feature.value" class="feature">
        <Checkbox v-model="chosen" :value="feature.value" :disabled="!missing[feature.value]" />
        <span class="feature-label">{{ feature.label }}</span>
        <span class="adm-note">{{ missing[feature.value] ? `${missing[feature.value].toLocaleString()} missing` : 'None missing' }}</span>
      </label>
    </fieldset>
    <label v-if="!ids" class="adm-field">
      How many circulars
      <Select v-model="size" :options="SIZES" option-label="label" option-value="value" />
    </label>
    <p v-if="analyses" class="adm-note estimate">Up to {{ plural(analyses, 'analysis', 'analyses') }}.</p>
    <template #footer>
      <Button label="Not now" severity="secondary" outlined @click="visible = false" />
      <Button label="Start" :disabled="!chosen.length || busy" @click="run" />
    </template>
  </Dialog>
</template>

<style scoped>
.intro {
  margin: 0 0 1rem;
}

.features {
  margin: 0 0 1rem;
  padding: 0;
  border: 0;
}

.features legend {
  padding: 0;
  font-weight: 500;
}

.feature {
  display: flex;
  align-items: center;
  gap: 0.75rem;
  min-height: 2.75rem;
}

.feature-label {
  flex: 1;
}

.estimate {
  margin: 0.75rem 0 0;
}
</style>
