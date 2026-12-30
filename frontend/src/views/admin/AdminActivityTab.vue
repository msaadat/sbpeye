<script setup lang="ts">
/** Everything that ran, newest first, each job once and its result in words. */
import { onMounted, ref, watch } from 'vue'
import Button from 'primevue/button'
import Dialog from 'primevue/dialog'
import Message from 'primevue/message'

import {
  getAdminActivity,
  getJobFailures,
  retryJob,
  startCircularSync,
  type AdminJob,
  type AdminJobFailure,
} from '@/lib/api'
import { capitalize, formatWhen, humanize } from './adminFormat'
import { useAdminJobs } from './useAdminJobs'

const PAGE = 25
const { busy, job: running, finished, start } = useAdminJobs()

const jobs = ref<AdminJob[] | null>(null)
const more = ref(false)
const limit = ref(PAGE)
const error = ref('')
const loadingMore = ref(false)
const detail = ref<AdminJob | null>(null)
const detailOpen = ref(false)
const failures = ref<AdminJobFailure[] | null>(null)

async function load(): Promise<void> {
  try {
    const next = await getAdminActivity(limit.value)
    jobs.value = next.items
    more.value = next.more && limit.value < 200
    error.value = ''
  } catch (err) {
    error.value = (err as Error).message || 'Could not load the activity.'
  }
}

async function showMore(): Promise<void> {
  loadingMore.value = true
  limit.value = Math.min(200, limit.value + PAGE)
  await load()
  loadingMore.value = false
}

async function showFailures(job: AdminJob): Promise<void> {
  detail.value = job
  failures.value = null
  detailOpen.value = true
  try {
    failures.value = await getJobFailures(job.id)
  } catch (err) {
    detailOpen.value = false
    error.value = (err as Error).message
  }
}

function retry(job: AdminJob): void {
  void start(() => (job.retry === 'job' ? retryJob(job.id) : startCircularSync({ include_gaps: true })))
}

watch([finished, () => running.value?.id], () => void load())
onMounted(load)
</script>

<template>
  <div class="admin-tab-body">
    <Message v-if="error" severity="error" :closable="false">{{ error }}</Message>
    <div class="adm-card adm-scroll">
      <table class="adm-table adm-stack">
        <thead>
          <tr>
            <th scope="col">Job</th>
            <th scope="col" class="when">Started</th>
            <th scope="col" class="result">Result</th>
            <th scope="col" class="act"><span class="adm-hidden">Actions</span></th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="job in jobs ?? []" :key="job.id">
            <th scope="row"><strong>{{ job.title }}</strong><div class="adm-note">{{ job.by }}</div></th>
            <td>{{ capitalize(formatWhen(job.started_at)) }}</td>
            <td>
              <span :class="{ 'is-bad': job.status === 'failed' || job.failed, 'adm-note': job.status === 'cancelled' }">{{ job.result }}</span>
              <div v-if="job.error" class="adm-note why" :title="job.error">{{ job.error }}</div>
            </td>
            <td>
              <div class="adm-actions end">
                <Button v-if="job.failed && !job.error" label="See why" text @click="showFailures(job)" />
                <Button v-if="job.retry" :label="`Retry ${job.failed.toLocaleString()}`" severity="secondary" outlined :disabled="busy" @click="retry(job)" />
              </div>
            </td>
          </tr>
          <tr v-if="!jobs?.length"><td colspan="4" class="adm-note">{{ jobs ? 'Nothing has run yet.' : 'Loading' }}</td></tr>
        </tbody>
      </table>
    </div>
    <div v-if="more"><Button label="Show more" severity="secondary" outlined :loading="loadingMore" @click="showMore" /></div>

    <Dialog v-model:visible="detailOpen" modal :header="detail?.title" :style="{ width: 'min(42rem, 94vw)' }">
      <p v-if="!failures" class="adm-note">Loading</p>
      <p v-else-if="!failures.length" class="adm-note">This job recorded how many failed, but not which ones.</p>
      <ul v-else class="adm-failures">
        <li v-for="(item, index) in failures" :key="index">
          <RouterLink v-if="item.id" :to="`/circulars/${item.id}`">{{ item.label }}</RouterLink>
          <span v-else>{{ item.label || 'Unnamed circular' }}</span>
          <span v-if="item.feature" class="adm-note"> {{ humanize(item.feature) }}</span>
          <p class="adm-note">{{ item.error || 'No reason was recorded.' }}</p>
        </li>
      </ul>
    </Dialog>
  </div>
</template>

<style scoped>
.when {
  width: 11rem;
}

.result {
  width: 20rem;
}

.act {
  width: 13rem;
}

.why {
  display: -webkit-box;
  overflow: hidden;
  -webkit-box-orient: vertical;
  -webkit-line-clamp: 2;
  overflow-wrap: anywhere;
}

.end {
  justify-content: flex-end;
}
</style>
