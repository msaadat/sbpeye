<script setup lang="ts">
/**
 * What search can reach. The first figures are what the last indexing recorded; the check
 * re-reads the store and compares, and changes nothing. Repairs are on Home.
 */
import { computed, onMounted, ref } from 'vue'
import Button from 'primevue/button'
import Message from 'primevue/message'

import { getAdminIndexStatus, runAdminIndexAudit, type AdminIndexAudit, type AdminIndexStatus } from '@/lib/api'
import { facetRows, formatCount, humanize } from './adminFormat'

const status = ref<AdminIndexStatus | null>(null)
const audit = ref<AdminIndexAudit | null>(null)
const checking = ref(false)
const error = ref('')

const unsearchable = computed(() => facetRows(audit.value?.unsearchable))

async function check(): Promise<void> {
  checking.value = true
  error.value = ''
  try {
    audit.value = await runAdminIndexAudit()
  } catch (err) {
    error.value = (err as Error).message
  } finally {
    checking.value = false
  }
}

onMounted(async () => {
  try {
    status.value = await getAdminIndexStatus()
  } catch (err) {
    error.value = (err as Error).message
  }
})
</script>

<template>
  <Message v-if="error" severity="error" :closable="false">{{ error }}</Message>
  <Message v-if="status?.drift.fingerprint_matches === false" severity="error" :closable="false">
    The index was built with a different embedding model than the one set now, so results can be wrong.
    Put the earlier model back, or run <code>sbpeye reindex</code> on the server.
  </Message>
  <dl v-if="status" class="adm-facts">
    <dt>Passages stored</dt>
    <dd>{{ formatCount(status.vector_store.chunks) }}<template v-if="status.vector_store.state !== 'ok'"> ({{ status.vector_store.state }})</template></dd>
    <dt>Keyword entries</dt>
    <dd>{{ formatCount(status.fts.circulars) }} circulars, {{ formatCount(status.fts.laws) }} laws</dd>
    <dt>Embedding model</dt>
    <dd>{{ status.embedding.provider }}, {{ status.embedding.model }}</dd>
    <dt>Stored at</dt>
    <dd class="adm-path">{{ status.vector_store.path }}</dd>
  </dl>
  <div><Button label="Run check" severity="secondary" outlined :loading="checking" @click="check" /></div>
  <template v-if="audit">
    <Message :severity="audit.is_complete ? 'success' : 'warn'" :closable="false">
      {{ audit.is_complete ? 'Everything with text can be found by search.' : 'Some documents cannot be found by search.' }}
    </Message>
    <dl class="adm-facts">
      <dt>Up to date</dt><dd>{{ formatCount(audit.status_counts.indexed || 0) }} documents</dd>
      <dt>Out of date</dt><dd>{{ formatCount(audit.stale_sources) }} documents</dd>
      <dt>Leftover passages</dt><dd>{{ formatCount(audit.orphan_chunks) }}</dd>
      <template v-for="row in unsearchable" :key="row.label">
        <dt>{{ humanize(row.label) }}</dt><dd>{{ formatCount(row.count) }}, not searchable</dd>
      </template>
    </dl>
  </template>
</template>
