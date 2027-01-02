<script setup lang="ts">
/**
 * What is set once and left alone. Each section says its current value while closed, and
 * its contents load when it is opened. The troubleshooting tools are folded under Advanced.
 */
import { computed, nextTick, onMounted, reactive, ref } from 'vue'
import { useRoute } from 'vue-router'
import { useToast } from 'primevue/usetoast'
import Button from 'primevue/button'
import InputText from 'primevue/inputtext'
import Message from 'primevue/message'
import ToggleSwitch from 'primevue/toggleswitch'

import DeploymentAiSettings from '@/components/DeploymentAiSettings.vue'
import {
  getAdminSchedule,
  getEasyData,
  getSettings,
  listApiTokens,
  listUsers,
  refreshEcoDataIndex,
  saveAdminSchedule,
  type AdminSchedule,
  type EasyDataStatus,
  type SettingsPayload,
} from '@/lib/api'
import AdminConnectionPanel from './AdminConnectionPanel.vue'
import AdminEasyDataPanel from './AdminEasyDataPanel.vue'
import AdminIndexPanel from './AdminIndexPanel.vue'
import AdminStoragePanel from './AdminStoragePanel.vue'
import AdminTokensPanel from './AdminTokensPanel.vue'
import AdminTracingPanel from './AdminTracingPanel.vue'
import AdminUsersPanel from './AdminUsersPanel.vue'
import IdentityMigrationPanel from './IdentityMigrationPanel.vue'
import { formatCount, formatDay, formatWhen, plural } from './adminFormat'
import { useAdminJobs } from './useAdminJobs'

const toast = useToast()
const route = useRoute()

const TOOLS = ['search', 'connection', 'ecodata', 'storage', 'ai-log', 'old-ids']

/** Opened at least once. Contents stay afterwards, so half-typed forms survive a fold. */
const opened = reactive(new Set<string>(['schedule']))
const linked = typeof route.query.open === 'string' ? route.query.open : ''
if (linked) {
  opened.add(linked)
  if (TOOLS.includes(linked)) opened.add('advanced')
}
const startsOpen = (name: string) => (linked ? name === linked || (name === 'advanced' && TOOLS.includes(linked)) : name === 'schedule')

function onToggle(name: string, event: Event): void {
  if ((event.target as HTMLDetailsElement).open) opened.add(name)
}

/* ------------------------------------------------------------------ summaries */

const schedule = ref<AdminSchedule | null>(null)
const settings = ref<SettingsPayload | null>(null)
const people = ref('')
const tokens = ref('')

const scheduleText = computed(() => {
  if (!schedule.value) return ''
  if (schedule.value.time_of_day === 'off') return 'Off'
  return `Daily at ${schedule.value.time_of_day}, Pakistan time${schedule.value.run_ai ? ', with AI analysis' : ''}`
})
const easyData = ref<EasyDataStatus | null>(null)
const easyDataText = computed(() => {
  const state = easyData.value
  if (!state) return ''
  if (state.login_refused) return 'Login refused'
  if (!state.has_key) return state.has_password ? 'No key yet' : 'Not connected'
  if ((state.key_days_left ?? 0) < 0) return 'Key expired'
  const day = formatDay(state.key_expires)
  return state.has_password ? `Connected, key renews before ${day}` : `Key expires ${day}`
})
const providerText = computed(() => (settings.value ? `${settings.value.provider}, ${settings.value.model}` : ''))

const { maintenance, refresh } = useAdminJobs()
/** The rest of the console opens again as soon as the tool is done, not at the next poll. */
function aiLogSummary(saved: SettingsPayload): string {
  if (!saved.llm_debug_effective) return 'Off'
  return saved.llm_debug_level === 'full' && saved.llm_debug_ceiling === 'full'
    ? 'Full prompts and answers' : 'Calls only'
}

function onMaintenance(active: boolean): void {
  if (active !== maintenance.value) void refresh()
}

/* ------------------------------------------------------------------- schedule */

const daily = ref(true)
const time = ref('09:00')
const runAi = ref(false)
const saving = ref(false)
const scheduleError = ref('')

function accept(value: AdminSchedule): void {
  schedule.value = value
  daily.value = value.time_of_day !== 'off'
  if (daily.value) time.value = value.time_of_day
  runAi.value = value.run_ai
}

async function saveSchedule(): Promise<void> {
  saving.value = true
  scheduleError.value = ''
  try {
    accept(await saveAdminSchedule(daily.value ? time.value : 'off', daily.value && runAi.value))
    toast.add({
      severity: 'success',
      summary: 'Schedule saved',
      detail: schedule.value?.next_run ? `Next run ${formatWhen(schedule.value.next_run)}.` : 'New circulars will not download by themselves.',
      life: 5000,
    })
  } catch (error) {
    scheduleError.value = (error as Error).message
  } finally {
    saving.value = false
  }
}

/* -------------------------------------------------------------------- ecodata */

const refreshing = ref(false)
async function refreshEcoData(): Promise<void> {
  refreshing.value = true
  try {
    const result = await refreshEcoDataIndex()
    toast.add({ severity: 'success', summary: 'EcoData refreshed', detail: `${formatCount(result.entries)} entries listed.`, life: 4000 })
  } catch (error) {
    toast.add({ severity: 'error', summary: 'EcoData was not refreshed', detail: (error as Error).message, life: 6000 })
  } finally {
    refreshing.value = false
  }
}

onMounted(async () => {
  // Each on its own: during maintenance only the old-ID tool answers, and it must still show.
  void getAdminSchedule().then(accept).catch((error: Error) => { scheduleError.value = error.message })
  void getSettings().then((value) => { settings.value = value }).catch(() => {})
  void getEasyData().then((value) => { easyData.value = value }).catch(() => {})
  void listUsers().then((users) => {
    people.value = `${plural(users.length, 'person', 'people')}, ${plural(users.filter((user) => user.is_admin).length, 'administrator')}`
  }).catch(() => {})
  void listApiTokens().then((items) => {
    const active = items.filter((token) => !token.revoked_at).length
    tokens.value = active ? `${active} active` : 'None'
  }).catch(() => {})
  if (linked) {
    await nextTick()
    document.getElementById(`setting-${linked}`)?.scrollIntoView({ block: 'start' })
  }
})
</script>

<template>
  <div class="admin-tab-body">
    <div class="adm-card">
      <details id="setting-schedule" class="setting" :open="startsOpen('schedule')" @toggle="onToggle('schedule', $event)">
        <summary><strong>Schedule</strong><span>{{ scheduleText }}</span></summary>
        <form class="inside" @submit.prevent="saveSchedule">
          <label class="switch"><ToggleSwitch v-model="daily" /> Download new circulars every day</label>
          <label class="adm-field time">At, Pakistan time
            <InputText v-model="time" type="time" required :disabled="!daily" />
          </label>
          <div>
            <label class="switch"><ToggleSwitch v-model="runAi" :disabled="!daily" /> Run AI analysis on new circulars</label>
            <p class="adm-note">Uses your AI provider, which may charge for it.</p>
          </div>
          <Message v-if="scheduleError" severity="error" :closable="false">{{ scheduleError }}</Message>
          <div><Button type="submit" label="Save" :loading="saving" :disabled="!schedule" /></div>
        </form>
      </details>

      <details id="setting-provider" class="setting" :open="startsOpen('provider')" @toggle="onToggle('provider', $event)">
        <summary><strong>AI provider</strong><span>{{ providerText }}</span></summary>
        <div v-if="opened.has('provider')" class="inside"><DeploymentAiSettings /></div>
      </details>

      <details id="setting-easydata" class="setting" :open="startsOpen('easydata')" @toggle="onToggle('easydata', $event)">
        <summary><strong>EasyData</strong><span>{{ easyDataText }}</span></summary>
        <div v-if="opened.has('easydata')" class="inside"><AdminEasyDataPanel @changed="easyData = $event" /></div>
      </details>

      <details id="setting-users" class="setting" :open="startsOpen('users')" @toggle="onToggle('users', $event)">
        <summary><strong>Users</strong><span>{{ people }}</span></summary>
        <div v-if="opened.has('users')" class="inside"><AdminUsersPanel /></div>
      </details>

      <details id="setting-tokens" class="setting" :open="startsOpen('tokens')" @toggle="onToggle('tokens', $event)">
        <summary><strong>API tokens</strong><span>{{ tokens }}</span></summary>
        <div v-if="opened.has('tokens')" class="inside"><AdminTokensPanel /></div>
      </details>
    </div>

    <div class="adm-card">
      <details class="setting" :open="startsOpen('advanced')" @toggle.self="onToggle('advanced', $event)">
        <summary><strong>Advanced</strong><span>Troubleshooting tools you should rarely need</span></summary>
        <div v-if="opened.has('advanced')" class="tools">
          <details id="setting-search" class="setting" :open="startsOpen('search')" @toggle="onToggle('search', $event)">
            <summary><strong>Search index</strong><span>Compare what is stored with what should be there</span></summary>
            <div v-if="opened.has('search')" class="inside"><AdminIndexPanel /></div>
          </details>
          <details id="setting-connection" class="setting" :open="startsOpen('connection')" @toggle="onToggle('connection', $event)">
            <summary><strong>Connection to SBP</strong><span>Test how often SBP answers this server</span></summary>
            <div v-if="opened.has('connection')" class="inside"><AdminConnectionPanel /></div>
          </details>
          <details id="setting-ecodata" class="setting" :open="startsOpen('ecodata')" @toggle="onToggle('ecodata', $event)">
            <summary><strong>EcoData</strong><span>Refresh the publication list and homepage rates now</span></summary>
            <div class="inside">
              <p class="adm-note">Updates the list of publications and the rates on SBP's homepage. It downloads no files.</p>
              <div><Button label="Refresh now" severity="secondary" outlined :loading="refreshing" @click="refreshEcoData" /></div>
            </div>
          </details>
          <details id="setting-storage" class="setting" :open="startsOpen('storage')" @toggle="onToggle('storage', $event)">
            <summary><strong>Storage</strong><span>Database and file sizes</span></summary>
            <div v-if="opened.has('storage')" class="inside"><AdminStoragePanel /></div>
          </details>
          <details id="setting-ai-log" class="setting" :open="startsOpen('ai-log')" @toggle="onToggle('ai-log', $event)">
            <summary><strong>AI request log</strong><span>{{ settings ? aiLogSummary(settings) : '' }}</span></summary>
            <div v-if="opened.has('ai-log')" class="inside"><AdminTracingPanel @changed="settings = $event" /></div>
          </details>
          <details id="setting-old-ids" class="setting" :open="startsOpen('old-ids')" @toggle="onToggle('old-ids', $event)">
            <summary><strong>Old circular IDs</strong><span>Remove circulars that stop other jobs from running</span></summary>
            <div v-if="opened.has('old-ids')" class="inside"><IdentityMigrationPanel @maintenance="onMaintenance" /></div>
          </details>
        </div>
      </details>
    </div>
  </div>
</template>

<style scoped>
.setting + .setting {
  border-top: 1px solid var(--sbp-border);
}

.setting > summary {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 0.15rem 0.75rem;
  padding: 0.9rem 1.25rem;
  cursor: pointer;
  list-style: none;
}

.setting > summary::-webkit-details-marker {
  display: none;
}

.setting > summary::before {
  content: '\e932';
  align-self: center;
  color: var(--sbp-muted);
  font-family: primeicons;
  font-size: 0.7rem;
  transition: transform 0.15s ease;
}

.setting[open] > summary::before {
  transform: rotate(90deg);
}

.setting > summary:hover strong {
  color: var(--sbp-green-text);
}

.setting > summary:focus-visible {
  outline: 2px solid var(--sbp-green-text);
  outline-offset: -2px;
}

.setting > summary strong {
  font-weight: 600;
}

.setting > summary span {
  color: var(--sbp-muted);
  font-size: var(--sbp-fs-sm);
}

.inside {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 1rem;
  padding: 0.25rem 1.25rem 1.5rem;
}

.tools {
  margin: 0 1.25rem 1rem;
  border: 1px solid var(--sbp-border);
  border-radius: var(--sbp-radius);
}

.switch {
  display: flex;
  align-items: center;
  gap: 0.75rem;
}

.time {
  width: 10rem;
}
</style>
