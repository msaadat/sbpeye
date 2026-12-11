<script setup lang="ts">
/**
 * API tokens for the MCP server, and the audit log of what they called
 * (docs/MCP_SERVER_PLAN.md §4–5). A token's secret is shown once, right after it is
 * issued; only its hash is stored.
 */
import { computed, onMounted, ref } from 'vue'
import { useToast } from 'primevue/usetoast'
import Button from 'primevue/button'
import Card from 'primevue/card'
import Column from 'primevue/column'
import DataTable from 'primevue/datatable'
import InputText from 'primevue/inputtext'
import Message from 'primevue/message'
import Select from 'primevue/select'

import {
  createApiToken,
  listApiTokens,
  listMcpCalls,
  listUsers,
  revokeApiToken,
  type AdminUser,
  type ApiToken,
  type McpToolCall,
} from '@/lib/api'
import { formatDate } from './adminFormat'

const toast = useToast()

const tokens = ref<ApiToken[]>([])
const users = ref<AdminUser[]>([])
const calls = ref<McpToolCall[]>([])
const loading = ref(false)
const loadError = ref('')

const newName = ref('')
const newUserId = ref<string | null>(null)
const creating = ref(false)
const issuedSecret = ref('')
const issuedName = ref('')

const showRevoked = ref(false)
const visibleTokens = computed(() =>
  showRevoked.value ? tokens.value : tokens.value.filter((t) => !t.revoked_at),
)
const tokenNames = computed(() => new Map(tokens.value.map((t) => [t.id, t.name])))
const mcpUrl = computed(() => `${window.location.origin}/mcp`)

async function load(): Promise<void> {
  loading.value = true
  loadError.value = ''
  try {
    const [tokenRows, userRows, callRows] = await Promise.all([
      listApiTokens(),
      listUsers(),
      listMcpCalls(50),
    ])
    tokens.value = tokenRows
    users.value = userRows
    calls.value = callRows
  } catch (error) {
    loadError.value = (error as Error).message || 'Could not load API tokens.'
  } finally {
    loading.value = false
  }
}

async function issue(): Promise<void> {
  creating.value = true
  try {
    const created = await createApiToken({
      name: newName.value,
      user_id: newUserId.value || undefined,
    })
    issuedSecret.value = created.secret
    issuedName.value = created.name
    newName.value = ''
    await load()
  } catch (error) {
    toast.add({
      severity: 'error',
      summary: 'Could not issue token',
      detail: (error as Error).message,
      life: 6000,
    })
  } finally {
    creating.value = false
  }
}

async function copySecret(): Promise<void> {
  try {
    await navigator.clipboard.writeText(issuedSecret.value)
    toast.add({ severity: 'success', summary: 'Copied', life: 2000 })
  } catch {
    toast.add({ severity: 'warn', summary: 'Copy failed', detail: 'Select the token and copy it.', life: 4000 })
  }
}

async function revoke(target: ApiToken): Promise<void> {
  const ok = window.confirm(
    `Revoke "${target.name}"? Anything using it loses access on its next request. This cannot be undone.`,
  )
  if (!ok) return
  try {
    await revokeApiToken(target.id)
    toast.add({ severity: 'success', summary: 'Token revoked', detail: target.name, life: 4000 })
    await load()
  } catch (error) {
    toast.add({
      severity: 'error',
      summary: 'Could not revoke token',
      detail: (error as Error).message,
      life: 6000,
    })
  }
}

function argumentSummary(call: McpToolCall): string {
  const args = call.arguments || {}
  const main = args.query ?? args.document ?? args.circular ?? args.kind ?? ''
  return String(main).slice(0, 80)
}

onMounted(load)
</script>

<template>
  <Card class="glass-panel">
    <template #title>API tokens (MCP)</template>
    <template #content>
      <p class="field-hint">
        Another project's agent reads the corpus through the MCP server at
        <code>{{ mcpUrl }}</code>, sending <code>Authorization: Bearer &lt;token&gt;</code>. A token
        acts as its user but reaches only the MCP server and the original files it links to —
        never settings, sync or this console. Every call is logged below.
      </p>
      <Message v-if="loadError" severity="error" :closable="false">{{ loadError }}</Message>

      <Message v-if="issuedSecret" severity="success" :closable="false" class="issued">
        <div>
          Token <strong>{{ issuedName }}</strong> issued. Copy it now — it will not be shown again.
        </div>
        <div class="secret-row">
          <code class="secret">{{ issuedSecret }}</code>
          <Button size="small" icon="pi pi-copy" label="Copy" @click="copySecret" />
          <Button size="small" text label="Done" @click="issuedSecret = ''" />
        </div>
      </Message>

      <form class="add-token-form" @submit.prevent="issue">
        <label>
          Name
          <InputText v-model="newName" placeholder="e.g. compliance-agent" required autocomplete="off" />
        </label>
        <label>
          Acts as
          <Select
            v-model="newUserId"
            :options="users"
            option-label="email"
            option-value="id"
            placeholder="Me"
            show-clear
          />
        </label>
        <Button type="submit" label="Issue token" icon="pi pi-key" :loading="creating" :disabled="!newName" />
      </form>

      <DataTable :value="visibleTokens" :loading="loading" size="small" class="facet-table">
        <Column field="name" header="Name" />
        <Column header="Token">
          <template #body="{ data }"><code>{{ data.prefix }}…</code></template>
        </Column>
        <Column field="user_email" header="Acts as" />
        <Column header="Last used">
          <template #body="{ data }">{{ formatDate(data.last_used_at) }}</template>
        </Column>
        <Column header="Created">
          <template #body="{ data }">{{ formatDate(data.created_at) }}</template>
        </Column>
        <Column header="">
          <template #body="{ data }">
            <span v-if="data.revoked_at" class="revoked">Revoked {{ formatDate(data.revoked_at) }}</span>
            <Button
              v-else
              text
              rounded
              severity="danger"
              icon="pi pi-ban"
              :aria-label="`Revoke ${data.name}`"
              :title="`Revoke ${data.name}`"
              @click="revoke(data)"
            />
          </template>
        </Column>
        <template #empty>No API tokens.</template>
      </DataTable>
      <label class="show-revoked">
        <input v-model="showRevoked" type="checkbox" /> Show revoked tokens
      </label>
    </template>
  </Card>

  <Card class="glass-panel">
    <template #title>Recent MCP calls</template>
    <template #content>
      <DataTable :value="calls" :loading="loading" size="small" class="facet-table">
        <Column header="When">
          <template #body="{ data }">{{ formatDate(data.created_at) }}</template>
        </Column>
        <Column header="Token">
          <template #body="{ data }">{{ tokenNames.get(data.token_id) || data.token_id || '—' }}</template>
        </Column>
        <Column field="tool" header="Tool" />
        <Column header="Argument">
          <template #body="{ data }">{{ argumentSummary(data) }}</template>
        </Column>
        <Column header="Chars">
          <template #body="{ data }">
            {{ data.result_chars ?? '—' }}<span v-if="data.truncated" title="Clipped to max_chars"> ✂</span>
          </template>
        </Column>
        <Column header="ms">
          <template #body="{ data }">{{ data.latency_ms ?? '—' }}</template>
        </Column>
        <Column header="Error">
          <template #body="{ data }"><span class="call-error">{{ data.error || '' }}</span></template>
        </Column>
        <template #empty>No MCP calls yet.</template>
      </DataTable>
      <Button text size="small" icon="pi pi-refresh" label="Refresh" :loading="loading" @click="load" />
    </template>
  </Card>
</template>

<style scoped>
.add-token-form {
  display: flex;
  flex-wrap: wrap;
  gap: 1rem;
  align-items: flex-end;
  margin-bottom: 1rem;
}

.add-token-form label {
  display: flex;
  flex-direction: column;
  gap: 0.375rem;
  font-size: 0.8125rem;
}

.issued {
  margin-bottom: 1rem;
}

.secret-row {
  display: flex;
  flex-wrap: wrap;
  gap: 0.5rem;
  align-items: center;
  margin-top: 0.5rem;
}

.secret {
  user-select: all;
  word-break: break-all;
  padding: 0.25rem 0.5rem;
  border-radius: 0.375rem;
  border: 1px solid var(--sbp-border);
}

.revoked {
  font-size: 0.75rem;
  color: var(--p-text-muted-color);
}

.show-revoked {
  display: inline-flex;
  gap: 0.375rem;
  align-items: center;
  margin-top: 0.5rem;
  font-size: 0.8125rem;
}

.call-error {
  color: var(--p-red-500, #b3261e);
  font-size: 0.75rem;
}
</style>
