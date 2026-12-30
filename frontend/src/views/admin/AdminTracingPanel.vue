<script setup lang="ts">
/** The switch for recording every AI request, and the way to the recordings. */
import { onMounted, ref } from 'vue'
import { useToast } from 'primevue/usetoast'
import Message from 'primevue/message'
import ToggleSwitch from 'primevue/toggleswitch'

import { getSettings, saveSettings, type SettingsPayload } from '@/lib/api'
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

async function save(value: boolean): Promise<void> {
  if (!settings.value) return
  saving.value = true
  try {
    settings.value = (await saveSettings({ ...settings.value, llm_debug_enabled: value })).settings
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
  <label class="switch">
    <ToggleSwitch
      :model-value="Boolean(settings?.llm_debug_enabled)"
      :disabled="saving || !settings || settings.llm_debug_allowed === false"
      @update:model-value="save"
    />
    Record AI requests
  </label>
  <Message severity="warn" :closable="false">
    Records full prompts and answers, including other users’ chats, and keeps them until you delete them.
  </Message>
  <p v-if="settings?.llm_debug_allowed === false" class="adm-note">
    Set <code>LLM_DEBUG_ALLOWED=true</code> on the server to allow this.
  </p>
  <p v-if="state.effective" class="adm-note">
    <RouterLink to="/debug">Open the log</RouterLink>
    <template v-if="state.trace_count !== undefined"> {{ state.trace_count.toLocaleString() }} requests recorded</template>
  </p>
</template>

<style scoped>
.switch {
  display: flex;
  align-items: center;
  gap: 0.75rem;
}
</style>
