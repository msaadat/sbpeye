<script setup lang="ts">
/** Where this deployment keeps its data, how much there is, and what it can do. */
import { onMounted, ref } from 'vue'
import Message from 'primevue/message'

import { getAdminEnvironment, type AdminEnvironment } from '@/lib/api'
import { formatBytes, formatCount, humanize } from './adminFormat'

const environment = ref<AdminEnvironment | null>(null)
const error = ref('')

onMounted(async () => {
  try {
    environment.value = await getAdminEnvironment()
  } catch (err) {
    error.value = (err as Error).message
  }
})
</script>

<template>
  <Message v-if="error" severity="error" :closable="false">{{ error }}</Message>
  <template v-if="environment">
    <dl class="adm-facts">
      <template v-for="entry in environment.databases" :key="entry.name">
        <dt>{{ humanize(entry.name) }} database</dt>
        <dd>{{ formatBytes(entry.bytes) }}<span class="adm-path">{{ entry.path }}</span></dd>
      </template>
      <template v-for="tree in environment.file_trees" :key="tree.name">
        <dt>{{ humanize(tree.name) }}</dt>
        <dd>
          {{ tree.exists ? `${formatBytes(tree.bytes)}, ${formatCount(tree.files)} files` : 'Not present' }}
          <span class="adm-path">{{ tree.path }}</span>
        </dd>
      </template>
      <dt>Compliance checklists</dt>
      <dd>{{ environment.capabilities.checklist_generation ? 'Available' : 'Not available: docling is not installed on this server' }}</dd>
    </dl>
    <p class="adm-note">Only the cache may be deleted. The laws archive holds older editions that SBP no longer publishes.</p>
  </template>
</template>
