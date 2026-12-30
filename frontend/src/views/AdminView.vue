<script setup lang="ts">
/**
 * The admin console shell: the gate, four sections, and the job running now.
 *
 * Home says what needs doing, Content holds the documents, Activity says what happened and
 * Settings is everything set once. Only one corpus job can run at a time, so it is shown
 * above all four rather than on the screen that started it.
 */
import { computed, onUnmounted, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { useToast } from 'primevue/usetoast'
import Button from 'primevue/button'
import Message from 'primevue/message'

import PageHeader from '@/components/PageHeader.vue'
import { getAdminVersion, type AdminVersion } from '@/lib/api'
import { useCurrentUser } from '@/lib/useCurrentUser'
import { formatDate } from './admin/adminFormat'
import { useAdminJobs, watchJobs } from './admin/useAdminJobs'
import './admin/adminTab.css'

const route = useRoute()
const toast = useToast()
const { user: currentUser, isAdmin, load: loadCurrentUser } = useCurrentUser()
const { job, cancelling, maintenance, finished, lastFinished, cancel, refresh } = useAdminJobs()

const sections = [
  { label: 'Home', to: '/admin/home' },
  { label: 'Content', to: '/admin/content' },
  { label: 'Activity', to: '/admin/activity' },
  { label: 'Settings', to: '/admin/settings' },
]

const version = ref<AdminVersion | null>(null)
let stopWatching: (() => void) | undefined

const share = computed(() => {
  const progress = job.value?.progress
  return progress?.total ? Math.min(100, Math.round((100 * progress.done) / progress.total)) : null
})

// Waits for the gate: the server refuses anyone else.
watch(isAdmin, async (admin) => {
  if (!admin || stopWatching) return
  stopWatching = watchJobs()
  version.value = await getAdminVersion().catch(() => null)
}, { immediate: true })

watch(() => route.path, () => { if (maintenance.value) void refresh() })

watch(finished, () => {
  const done = lastFinished.value
  if (!done) return
  const bad = done.status === 'failed' || done.failed > 0
  toast.add({
    severity: bad ? 'warn' : done.status === 'cancelled' ? 'info' : 'success',
    summary: done.title,
    detail: done.error ? `${done.result}. ${done.error}` : done.result,
    life: 7000,
  })
})

onUnmounted(() => stopWatching?.())
void loadCurrentUser()
</script>

<template>
  <div class="view-stack admin-view">
    <PageHeader title="Admin" />

    <Message v-if="!isAdmin" severity="warn" :closable="false">
      This page is for administrators. Signed in as {{ currentUser?.email }}.
    </Message>

    <template v-else>
      <nav class="admin-tabs" aria-label="Admin sections">
        <RouterLink
          v-for="section in sections"
          :key="section.to"
          :to="section.to"
          class="admin-tab"
          :class="{ 'is-active': route.path.startsWith(section.to) }"
          :aria-current="route.path.startsWith(section.to) ? 'page' : undefined"
        >{{ section.label }}</RouterLink>
      </nav>

      <section v-if="job" class="adm-card running" aria-label="Running now">
        <div class="running-body">
          <div class="running-line">
            <strong>{{ job.title }}</strong>
            <span v-if="job.progress?.total" class="adm-note">
              {{ job.progress.done.toLocaleString() }} of {{ job.progress.total.toLocaleString() }}
            </span>
          </div>
          <div
            class="running-track"
            role="progressbar"
            :aria-label="job.title"
            :aria-valuenow="share ?? undefined"
            aria-valuemin="0"
            aria-valuemax="100"
          >
            <div class="running-fill" :class="{ 'is-unknown': share === null }" :style="share === null ? undefined : { width: `${share}%` }" />
          </div>
          <p class="adm-note">
            {{ cancelling ? 'Stopping. What it is working on now will be finished first.'
              : 'You can leave this page. Other jobs can start when this one ends.' }}
          </p>
        </div>
        <Button
          v-if="job.can_cancel"
          label="Cancel"
          severity="secondary"
          outlined
          :loading="cancelling"
          @click="cancel"
        />
      </section>

      <Message v-if="maintenance && !route.path.startsWith('/admin/settings')" severity="warn" :closable="false">
        SBPEye is paused while old circular IDs are removed.
        <RouterLink to="/admin/settings?open=old-ids">Finish or stop that first</RouterLink>
      </Message>
      <RouterView v-else />

      <p v-if="version" class="admin-version">
        Version {{ version.version ?? 'unknown' }}<span v-if="version.commit" :title="version.commit"> ({{ version.commit.slice(0, 7) }})</span>,
        running since {{ formatDate(version.started_at) }}
      </p>
    </template>
  </div>
</template>

<style scoped>
.admin-view {
  gap: 1.5rem;
  max-width: 72rem;
}

.admin-tabs {
  display: flex;
  gap: 0.25rem;
  border-bottom: 1px solid var(--sbp-border);
  overflow-x: auto;
  scrollbar-width: none;
}

.admin-tab {
  display: inline-flex;
  align-items: center;
  min-height: 2.75rem;
  padding: 0 1rem;
  border-bottom: 2px solid transparent;
  color: var(--sbp-muted);
  font-size: var(--sbp-fs-sm);
  font-weight: 500;
  text-decoration: none;
  white-space: nowrap;
}

.admin-tab:hover {
  color: var(--sbp-text);
}

.admin-tab.is-active {
  color: var(--sbp-green-text);
  border-bottom-color: var(--sbp-green-text);
}

.running {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.75rem 1.25rem;
  padding: 1rem 1.25rem;
  border-color: var(--sbp-green-text);
}

.running-body {
  flex: 1 1 18rem;
}

.running-line {
  display: flex;
  justify-content: space-between;
  gap: 0.75rem;
  font-variant-numeric: tabular-nums;
}

.running-track {
  height: 0.375rem;
  margin: 0.6rem 0 0.5rem;
  border-radius: var(--sbp-radius-pill);
  background: var(--sbp-subtle);
  overflow: hidden;
}

.running-fill {
  height: 100%;
  background: var(--sbp-green-text);
  transition: width 0.4s ease;
}

.running-fill.is-unknown {
  width: 30%;
  animation: running-slide 1.6s ease-in-out infinite alternate;
}

@keyframes running-slide {
  to {
    transform: translateX(233%);
  }
}

@media (prefers-reduced-motion: reduce) {
  .running-fill,
  .running-fill.is-unknown {
    transition: none;
    animation: none;
  }
}

.admin-version {
  margin: 0.5rem 0 0;
  color: var(--sbp-muted);
  font-size: var(--sbp-fs-meta);
}
</style>
