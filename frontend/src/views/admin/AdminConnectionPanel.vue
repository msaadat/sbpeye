<script setup lang="ts">
/** Measure, from this server, how often SBP answers. Slow on purpose, and writes nothing. */
import { computed, ref } from 'vue'
import Button from 'primevue/button'
import Message from 'primevue/message'

import { runSbpReachability, type SbpReachability } from '@/lib/api'
import { ABSENT } from './adminFormat'

const probe = ref<SbpReachability | null>(null)
const testing = ref(false)
const error = ref('')

const VERDICTS: Record<string, { severity: 'success' | 'warn' | 'error'; text: string }> = {
  reachable: { severity: 'success', text: 'SBP answers this server.' },
  intermittent: { severity: 'warn', text: 'SBP answers only some requests. Downloads work, with retries.' },
  'intermittent-client-dependent': { severity: 'warn', text: 'SBP answers some kinds of request and refuses others.' },
  blocked: { severity: 'error', text: 'SBP is refusing this server. Downloads will fail until that changes.' },
  'no-outbound-http': { severity: 'error', text: 'This server cannot reach the internet at all.' },
}
const verdict = computed(() => probe.value
  && (VERDICTS[probe.value.verdict] ?? { severity: 'warn' as const, text: probe.value.verdict }))

async function test(): Promise<void> {
  testing.value = true
  error.value = ''
  try {
    probe.value = await runSbpReachability()
  } catch (err) {
    error.value = (err as Error).message
  } finally {
    testing.value = false
  }
}
</script>

<template>
  <p class="adm-note">Sends a few requests, one at a time, and takes about 20 seconds.</p>
  <div><Button label="Test" severity="secondary" outlined :loading="testing" @click="test" /></div>
  <Message v-if="error" severity="error" :closable="false">{{ error }}</Message>
  <template v-if="probe && verdict">
    <Message :severity="verdict.severity" :closable="false">{{ verdict.text }}</Message>
    <p class="adm-note">This server’s address: {{ probe.egress.ok ? probe.egress.ip : probe.egress.error || ABSENT }}</p>
    <div class="adm-scroll">
      <table class="adm-table">
        <thead>
          <tr>
            <th scope="col">Page</th><th scope="col">Client</th><th scope="col">Answered</th>
            <th scope="col">Refused</th><th scope="col">Errors</th><th scope="col">Typical time</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="cell in probe.summary" :key="cell.target + cell.arm">
            <th scope="row">{{ cell.target }}</th><td>{{ cell.arm }}</td><td>{{ cell.ok }} of {{ cell.attempts }}</td>
            <td>{{ cell.forbidden + cell.challenged }}</td><td>{{ cell.errors }}</td>
            <td>{{ cell.median_ms === null ? ABSENT : `${cell.median_ms} ms` }}</td>
          </tr>
        </tbody>
      </table>
    </div>
  </template>
</template>
