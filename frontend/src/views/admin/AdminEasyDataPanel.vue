<script setup lang="ts">
/**
 * The EasyData account: a saved login that keeps the API key renewed, or a pasted key, and
 * which series are copied. The server never sends the password or the key back.
 */
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { useToast } from 'primevue/usetoast'
import Button from 'primevue/button'
import InputText from 'primevue/inputtext'
import Message from 'primevue/message'
import Textarea from 'primevue/textarea'

import {
  forgetEasyDataLogin,
  getEasyData,
  renewEasyDataKey,
  saveEasyDataKey,
  saveEasyDataLogin,
  saveEasyDataSeries,
  syncEasyData,
  type EasyDataStatus,
} from '@/lib/api'
import { formatDay, formatWhen, plural } from './adminFormat'

const emit = defineEmits<{ changed: [value: EasyDataStatus] }>()
const toast = useToast()

const state = ref<EasyDataStatus | null>(null)
const error = ref('')
const busy = ref('')
const editingLogin = ref(false)
const email = ref('')
const password = ref('')
const key = ref('')
const seriesText = ref('')
const editingSeries = ref(false)

const showLoginForm = computed(() => !state.value?.has_password || state.value.login_refused || editingLogin.value)
const keyText = computed(() => {
  const value = state.value
  if (!value?.has_key) return 'None'
  const left = value.key_days_left ?? 0
  return left < 0 ? `Expired ${formatDay(value.key_expires)}` : `Expires ${formatDay(value.key_expires)}, in ${plural(left, 'day')}`
})

function accept(value: EasyDataStatus): void {
  state.value = value
  if (!editingLogin.value) email.value = value.email
  if (!editingSeries.value) seriesText.value = value.series.map((item) => item.key).join('\n')
  emit('changed', value)
}

async function run(name: string, action: () => Promise<EasyDataStatus>, done: string): Promise<boolean> {
  busy.value = name
  error.value = ''
  try {
    accept(await action())
    toast.add({ severity: 'success', summary: done, life: 4000 })
    watchSync()
    return true
  } catch (failure) {
    error.value = (failure as Error).message
    // The server may have recorded the refusal, which changes what this panel offers.
    void getEasyData().then(accept).catch(() => {})
    return false
  } finally {
    busy.value = ''
  }
}

async function saveLogin(): Promise<void> {
  if (await run('login', () => saveEasyDataLogin(email.value, password.value), 'Signed in to EasyData')) {
    editingLogin.value = false
  }
  password.value = ''
}

async function forget(): Promise<void> {
  if (!window.confirm('Forget the EasyData login? The current key keeps working until it expires, and is not renewed.')) return
  await run('forget', forgetEasyDataLogin, 'Login forgotten')
}

async function renew(): Promise<void> {
  if (!window.confirm('Generate a new key now? Anything else using the current key will stop working.')) return
  await run('renew', renewEasyDataKey, 'New key generated')
}

async function saveKey(): Promise<void> {
  if (await run('key', () => saveEasyDataKey(key.value), 'Key saved')) key.value = ''
}

async function saveSeries(): Promise<void> {
  if (await run('series', () => saveEasyDataSeries(seriesText.value.split(/[\s,]+/).filter(Boolean)), 'Series saved')) {
    editingSeries.value = false
  }
}

/* A sync runs on the server after the request returns; follow it until it ends. */
let timer: ReturnType<typeof setTimeout> | undefined
function watchSync(): void {
  clearTimeout(timer)
  timer = setTimeout(async () => {
    const value = await getEasyData().catch(() => null)
    if (value) accept(value)
    if (value?.syncing) watchSync()
  }, 2000)
}

onMounted(async () => {
  try {
    accept(await getEasyData())
    if (state.value?.syncing) watchSync()
  } catch (failure) {
    error.value = (failure as Error).message
  }
})
onBeforeUnmount(() => clearTimeout(timer))
</script>

<template>
  <p class="adm-note">
    <a href="https://easydata.sbp.org.pk" target="_blank" rel="noopener noreferrer">EasyData</a> is SBP's data portal. It
    supplies the history behind the economic data page and chat. Its key lasts 90 days.
  </p>
  <Message v-if="error" severity="error" :closable="false">{{ error }}</Message>
  <Message v-else-if="state?.message" severity="warn" :closable="false">{{ state.message }}</Message>

  <template v-if="state">
    <dl class="facts">
      <dt>Key</dt>
      <dd>{{ keyText }}</dd>
      <template v-if="state.has_password">
        <dt>Login</dt>
        <dd>{{ state.email }}{{ state.login_refused ? ', refused by EasyData' : ', renews the key a week before it expires' }}</dd>
      </template>
      <dt>Last update</dt>
      <dd>{{ state.syncing ? 'Updating now' : state.synced_at ? formatWhen(state.synced_at) : 'Never' }}</dd>
    </dl>

    <div v-if="state.has_key || state.has_password" class="adm-actions">
      <Button v-if="state.has_key || !state.login_refused" label="Update now" :loading="busy === 'sync' || state.syncing" @click="run('sync', syncEasyData, 'Update started')" />
      <template v-if="state.has_password && !state.login_refused">
        <Button label="Renew key" severity="secondary" outlined :loading="busy === 'renew'" @click="renew" />
        <Button v-if="!editingLogin" label="Change login" severity="secondary" text @click="editingLogin = true" />
      </template>
      <Button v-if="state.has_password" label="Forget login" severity="danger" text :loading="busy === 'forget'" @click="forget" />
    </div>

    <form v-if="showLoginForm" class="block" @submit.prevent="saveLogin">
      <h3>EasyData login</h3>
      <p class="adm-note">Used only to sign in to EasyData and fetch the key. The password is stored encrypted.</p>
      <div class="fields">
        <label class="adm-field">Email
          <InputText v-model="email" type="email" required autocomplete="off" />
        </label>
        <label class="adm-field">Password
          <InputText v-model="password" type="password" required autocomplete="new-password" />
        </label>
        <Button type="submit" label="Save and sign in" :loading="busy === 'login'" />
        <Button v-if="editingLogin" label="Cancel" severity="secondary" text @click="editingLogin = false" />
      </div>
    </form>

    <details class="block">
      <summary>Paste a key instead</summary>
      <form class="fields" @submit.prevent="saveKey">
        <label class="adm-field wide">API key, from My Account on EasyData
          <InputText v-model="key" type="password" required autocomplete="off" />
        </label>
        <Button type="submit" label="Save key" severity="secondary" outlined :loading="busy === 'key'" />
      </form>
    </details>

    <details class="block" @toggle="editingSeries = ($event.target as HTMLDetailsElement).open">
      <summary>Series ({{ state.series.length }})</summary>
      <ul class="series">
        <li v-for="item in state.series" :key="item.key">
          <span>{{ item.name }}</span>
          <span class="adm-note">{{ item.error || (item.synced_at ? `Updated ${formatWhen(item.synced_at)}` : 'Not copied yet') }}</span>
        </li>
      </ul>
      <form class="series-form" @submit.prevent="saveSeries">
        <label class="adm-field">Series keys, one per line
          <Textarea v-model="seriesText" rows="8" spellcheck="false" />
        </label>
        <p class="adm-note">A series' key is on its page on EasyData, such as TS_GP_BAM_SIRKIBOR_D.KIBOR0030.</p>
        <div><Button type="submit" label="Save series" severity="secondary" outlined :loading="busy === 'series'" /></div>
      </form>
    </details>
  </template>
</template>

<style scoped>
.facts {
  display: grid;
  grid-template-columns: max-content minmax(0, 1fr);
  gap: 0.35rem 1.25rem;
  margin: 0;
  font-size: var(--sbp-fs-sm);
}

.facts dt {
  color: var(--sbp-muted);
}

.facts dd {
  margin: 0;
  overflow-wrap: anywhere;
}

.block {
  display: grid;
  gap: 0.6rem;
}

.block h3 {
  margin: 0;
  font-size: var(--sbp-fs-body);
  font-weight: 600;
}

.block > summary {
  cursor: pointer;
  font-size: var(--sbp-fs-sm);
  font-weight: 500;
}

.fields {
  display: flex;
  flex-wrap: wrap;
  align-items: flex-end;
  gap: 0.75rem;
}

.fields .adm-field {
  flex: 1 1 14rem;
  max-width: 22rem;
}

details .fields,
.series-form {
  margin-top: 0.75rem;
}

.series {
  margin: 0.75rem 0 0;
  padding: 0;
  list-style: none;
}

.series li {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  gap: 0.1rem 1rem;
  padding: 0.4rem 0;
  border-bottom: 1px solid var(--sbp-border);
  font-size: var(--sbp-fs-sm);
}

.series-form {
  display: grid;
  gap: 0.6rem;
}

.series-form textarea {
  font-family: 'IBM Plex Mono', monospace;
  font-size: var(--sbp-fs-meta);
}
</style>
