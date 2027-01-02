<script setup lang="ts">
/** How much of every AI request is recorded, and the way to the recordings. */
import { computed, onMounted, ref } from 'vue'
import { useToast } from 'primevue/usetoast'
import Message from 'primevue/message'
import Select from 'primevue/select'

import { getSettings, saveSettings, type LlmDebugLevel, type SettingsPayload } from '@/lib/api'
import { useLlmDebugState } from '@/lib/useLlmDebugState'

const emit = defineEmits<{ changed: [settings: SettingsPayload] }>()
const toast = useToast()
const { state, refreshLlmDebugState } = useLlmDebugState()

const settings = ref<SettingsPayload | null>(null)
const saving = ref(false)
const error = ref('')

onMounted(async () => {
  try {
    settings.value = await getSettings()
  } catch (err) {
    error.value = (err as Error).message
  }
})

const LEVELS: { label: string; value: LlmDebugLevel }[] = [
  { label: 'Off', value: 'off' },
  { label: 'Calls only', value: 'calls' },
  { label: 'Full prompts and answers', value: 'full' },
]
const options = computed(() => LEVELS.slice(0, LEVELS.findIndex(
  (item) => item.value === (settings.value?.llm_debug_ceiling ?? 'full'),
) + 1))
const level = computed<LlmDebugLevel>(() => {
  const saved = settings.value?.llm_debug_level ?? 'off'
  return options.value.some((item) => item.value === saved)
    ? saved
    : options.value[options.value.length - 1]?.value ?? 'off'
})

async function save(value: LlmDebugLevel): Promise<void> {
  if (!settings.value) return
  saving.value = true
  try {
    settings.value = (await saveSettings({ ...settings.value, llm_debug_level: value })).settings
    emit('changed', settings.value)
    await refreshLlmDebugState()
  } catch (err) {
    toast.add({ severity: 'error', summary: 'Could not save', detail: (err as Error).message, life: 6000 })
  } finally {
    saving.value = false
  }
}
</script>

<template>
  <Message v-if="error" severity="error" :closable="false">{{ error }}</Message>
  <label class="level">
    <span>Record</span>
    <Select
      :model-value="level"
      :options="options"
      option-label="label"
      option-value="value"
      :disabled="saving || !settings || settings.llm_debug_allowed === false"
      @update:model-value="save"
    />
  </label>
  <p v-if="level === 'calls'" class="adm-note">
    Keeps the model, timing, tokens, retries and errors of each request, without prompts or answers.
    An error can quote a few words of either.
  </p>
  <Message v-else-if="level === 'full'" severity="warn" :closable="false">
    Records full prompts and answers, including other users’ chats. They are removed after 14 days unless
    the server is set to keep them for longer.
  </Message>
  <p v-if="settings?.llm_debug_allowed === false" class="adm-note">
    Set <code>LLM_DEBUG_ALLOWED=true</code> on the server to allow this.
  </p>
  <p v-if="settings?.llm_debug_ceiling === 'calls'" class="adm-note">
    This server does not allow full recording (<code>LLM_DEBUG_ALLOWED=calls</code>).
  </p>
  <p v-if="state.allowed" class="adm-note">
    <RouterLink to="/debug">Open the log</RouterLink>
    <template v-if="state.trace_count !== undefined">{{ ` · ${state.trace_count.toLocaleString()} recorded` }}</template>
  </p>
</template>

<style scoped>
.level {
  display: flex;
  align-items: center;
  gap: 0.75rem;
}
</style>
