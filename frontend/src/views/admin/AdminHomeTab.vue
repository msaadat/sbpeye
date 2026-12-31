<script setup lang="ts">
/** What is new on SBP, what needs attention, and what ran last. */
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { useConfirm } from 'primevue/useconfirm'
import Button from 'primevue/button'
import Dialog from 'primevue/dialog'
import Message from 'primevue/message'
import ProgressSpinner from 'primevue/progressspinner'

import {
  checkForNewCirculars,
  getAdminActivity,
  getAdminSummary,
  getFailedDownloads,
  startCircularSync,
  startFullCheck,
  startLawsOcr,
  startMaintenance,
  type AdminFailedDownload,
  type AdminJob,
  type AdminSummary,
  type MaintenanceRequest,
} from '@/lib/api'
import AdminAiDialog from './AdminAiDialog.vue'
import { capitalize, formatCount, formatWhen, plural } from './adminFormat'
import { useAdminJobs } from './useAdminJobs'

const confirm = useConfirm()
const { busy, finished, start } = useAdminJobs()

const summary = ref<AdminSummary | null>(null)
const recent = ref<AdminJob[]>([])
const error = ref('')
const aiOpen = ref(false)
const failed = ref<AdminFailedDownload[] | null>(null)
const failedOpen = ref(false)
let recheck: ReturnType<typeof setTimeout> | undefined
let disposed = false

async function load(): Promise<void> {
  clearTimeout(recheck)
  try {
    const [nextSummary, activity] = await Promise.all([getAdminSummary(), getAdminActivity(3)])
    if (disposed) return
    summary.value = nextSummary
    recent.value = activity.items
    error.value = ''
    // The look at SBP happens in the background; ask again until it has an answer.
    if (nextSummary.sbp.state === 'checking') recheck = setTimeout(() => void load(), 3000)
  } catch (err) {
    error.value = (err as Error).message || 'Could not load the summary.'
  }
}

const sbp = computed(() => summary.value?.sbp)
const newLabel = computed(() => `${formatCount(sbp.value?.count)}${sbp.value?.more ? ' or more' : ''}`)

const sbpTitle = computed(() => {
  if (sbp.value?.count) return `${newLabel.value} new ${sbp.value.count === 1 && !sbp.value.more ? 'circular' : 'circulars'} on SBP`
  if (sbp.value?.state === 'checking') return 'Checking SBP for new circulars'
  if (sbp.value?.state === 'error') return 'SBP did not answer'
  return 'You have every circular we know of'
})

const sbpText = computed(() => {
  if (!summary.value || !sbp.value) return ''
  const parts: string[] = []
  if (sbp.value.state === 'error') parts.push('What you already hold is not affected.')
  if (sbp.value.checked_at) parts.push(`Last checked ${formatWhen(sbp.value.checked_at)}.`)
  const next = summary.value.schedule.next_run
  parts.push(next ? `New circulars download by themselves ${formatWhen(next)}.` : 'Automatic downloads are off.')
  return parts.join(' ')
})

const fullCheckText = computed(() => {
  const last = summary.value?.last_full_check
  return last ? `Last full check ${formatWhen(last)}.`
    : 'No full check has been run, so older circulars may be missing without us knowing.'
})

interface Todo {
  key: string
  title: string
  why: string
  verb?: string
  fix?: () => void
  view?: string
  /** Something has to be set up before there is anything to fix. */
  needsModel?: boolean
  show?: () => void
}

const todos = computed<Todo[]>(() => {
  const data = summary.value
  if (!data) return []
  const { problems } = data
  const list: Todo[] = []
  if (data.failed_downloads) {
    list.push({
      key: 'failed',
      title: `${plural(data.failed_downloads, 'circular')} could not be downloaded`,
      why: 'Download tries them again.',
      show: () => void showFailed(),
    })
  }
  if (problems.body) {
    list.push({
      key: 'body',
      title: `${plural(problems.body, 'circular has', 'circulars have')} no text`,
      why: 'Readers see only a title, and search can’t find the contents.',
      verb: 'Download text',
      fix: () => ask('body', `Download text for ${plural(problems.body, 'circular')}?`, 'This fetches their pages from SBP again.', 'Download text'),
      view: 'body',
    })
  }
  if (problems.attachments) {
    list.push({
      key: 'attachments',
      title: `${plural(problems.attachments, 'circular is', 'circulars are')} missing attachments`,
      why: 'Readers can’t open those files, and search can’t see them.',
      verb: 'Download files',
      fix: () => ask('attachments', `Download files for ${plural(problems.attachments, 'circular')}?`,
        'This fetches the missing attachments from SBP and makes them searchable.', 'Download files'),
      view: 'attachments',
    })
  }
  if (problems.search && data.search_state === 'different_model') {
    list.push({
      key: 'search',
      title: 'Search was built with a different embedding model',
      why: 'Results can be wrong. Put the earlier model back, or rebuild on the server with “sbpeye reindex”.',
    })
  } else if (problems.search) {
    const empty = data.search_state === 'empty'
    list.push({
      key: 'search',
      title: empty ? 'Search by meaning is empty'
        : `${plural(problems.search, 'circular has', 'circulars have')} outdated search entries`,
      why: empty ? 'Only keyword search works until it is rebuilt.' : 'They may not appear in search results.',
      verb: `Repair ${formatCount(problems.search)}`,
      fix: () => ask('index', `Repair search for ${plural(problems.search, 'circular')}?`,
        'This rebuilds their search entries from text we already hold. Search keeps working meanwhile.', 'Repair'),
      view: 'search',
    })
  }
  const scansWhy = `They are pictures, so search and chat can’t see what they say. An AI model can read them${
    data.ocr_ready ? '.' : ', once you choose one.'}`
  if (problems.scans) {
    list.push({
      key: 'scans',
      title: `${plural(problems.scans, 'circular has', 'circulars have')} scanned pages nobody has read`,
      why: scansWhy,
      needsModel: !data.ocr_ready,
      ...(data.ocr_ready && {
        verb: 'Read pages',
        fix: () => ask('ocr', `Read scanned pages of ${plural(problems.scans, 'circular')}?`,
          `About ${plural(data.scanned_pages, 'page')} will be sent to your AI provider as pictures, which it charges for. Pages already read are not sent again.`,
          'Read pages'),
      }),
      view: 'scans',
    })
  }
  if (data.scanned_laws) {
    list.push({
      key: 'law-scans',
      title: `${plural(data.scanned_laws, 'law has', 'laws have')} scanned pages nobody has read`,
      why: scansWhy,
      needsModel: !data.ocr_ready,
      ...(data.ocr_ready && { verb: 'Read pages', fix: askLawScans }),
    })
  }
  if (problems.no_summary) {
    list.push({
      key: 'summary',
      title: `${plural(problems.no_summary, 'circular has', 'circulars have')} no AI summary`,
      why: 'Optional. Readers can still open and search them.',
      verb: 'Run AI analysis',
      fix: () => { aiOpen.value = true },
      view: 'no_summary',
    })
  }
  return list
})

const fine = computed(() => {
  const data = summary.value
  if (!data) return []
  return [
    !data.problems.body && 'All circulars have text',
    !data.problems.attachments && 'All attachments held',
    !data.problems.search && 'Search is up to date',
    !data.problems.no_summary && 'All circulars have a summary',
    data.sbp.state === 'ok' && 'SBP is reachable',
  ].filter((text): text is string => Boolean(text))
})

const blocked = computed(() => Boolean(summary.value?.blocked))

function ask(action: MaintenanceRequest['action'], header: string, message: string, acceptLabel: string): void {
  confirm.require({
    header, message, acceptLabel, rejectLabel: 'Not now', rejectClass: 'p-button-secondary p-button-outlined',
    accept: () => void start(() => startMaintenance({ action, newest: 0 })),
  })
}

function askLawScans(): void {
  confirm.require({
    header: `Read scanned pages of ${plural(summary.value!.scanned_laws, 'law')}?`,
    message: 'The pages will be sent to your AI provider as pictures, which it charges for. Pages already read are not sent again.',
    acceptLabel: 'Read pages',
    rejectLabel: 'Not now',
    rejectClass: 'p-button-secondary p-button-outlined',
    accept: () => void start(startLawsOcr),
  })
}

function askFullCheck(): void {
  confirm.require({
    header: 'Compare everything with SBP?',
    message: 'This reads every page of SBP’s list, so it takes longer than a normal check. It downloads nothing. If circulars are missing, they are added to the Download button.',
    acceptLabel: 'Start full check',
    rejectLabel: 'Not now',
    rejectClass: 'p-button-secondary p-button-outlined',
    accept: () => void start(startFullCheck),
  })
}

const download = () => start(() => startCircularSync({ include_gaps: true }))

const checking = ref(false)
async function checkNow(): Promise<void> {
  checking.value = true
  try {
    await checkForNewCirculars()
    await load()
  } catch (err) {
    error.value = (err as Error).message
  } finally {
    checking.value = false
  }
}

async function showFailed(): Promise<void> {
  failedOpen.value = true
  failed.value = null
  try {
    failed.value = await getFailedDownloads()
  } catch (err) {
    failedOpen.value = false
    error.value = (err as Error).message
  }
}

watch(finished, () => void load())
onMounted(load)
onUnmounted(() => { disposed = true; clearTimeout(recheck) })
</script>

<template>
  <div class="admin-tab-body">
    <Message v-if="error" severity="error" :closable="false">{{ error }}</Message>
    <div v-if="!summary && !error" class="tab-loading"><ProgressSpinner style="width: 2rem; height: 2rem" /></div>

    <template v-if="summary">
      <Message v-if="blocked" severity="warn" :closable="false">
        Nothing can be downloaded or repaired yet: some circulars still use an old kind of ID.
        <RouterLink to="/admin/settings?open=old-ids">Remove old circular IDs</RouterLink>
      </Message>

      <section class="adm-card sbp">
        <div class="sbp-text">
          <h2>{{ sbpTitle }}</h2>
          <p class="adm-note">{{ sbpText }}</p>
          <p class="adm-note">{{ fullCheckText }}</p>
        </div>
        <div class="adm-actions">
          <Button v-if="sbp?.count" :label="`Download ${newLabel}`" :disabled="busy || blocked" @click="download" />
          <Button
            v-else
            :label="sbp?.state === 'error' ? 'Try again' : 'Check for new'"
            :loading="checking || sbp?.state === 'checking'"
            @click="checkNow"
          />
          <Button label="Full check" severity="secondary" outlined :disabled="busy || blocked" @click="askFullCheck" />
        </div>
      </section>

      <section>
        <h2>{{ todos.length ? `${plural(todos.length, 'thing')} to look at` : 'Nothing needs attention' }}</h2>
        <div class="adm-card">
          <div v-for="todo in todos" :key="todo.key" class="todo">
            <div class="todo-text">
              <strong>{{ todo.title }}</strong>
              <p class="adm-note">{{ todo.why }}</p>
            </div>
            <div class="adm-actions">
              <RouterLink v-if="todo.view" v-slot="{ navigate, href }" :to="{ path: '/admin/content', query: { show: todo.view } }" custom>
                <Button as="a" :href="href" label="View list" text @click="navigate" />
              </RouterLink>
              <Button v-if="todo.show" label="See why" text @click="todo.show" />
              <RouterLink v-if="todo.needsModel" v-slot="{ navigate }" to="/admin/settings?open=provider" custom>
                <Button label="Choose a model" severity="secondary" outlined @click="navigate" />
              </RouterLink>
              <Button v-if="todo.fix" :label="todo.verb" severity="secondary" outlined :disabled="busy || blocked" @click="todo.fix" />
            </div>
          </div>
          <ul v-if="fine.length" class="fine">
            <li v-for="text in fine" :key="text"><i class="pi pi-check" aria-hidden="true" />{{ text }}</li>
          </ul>
        </div>
      </section>

      <section>
        <div class="section-head">
          <h2>Recent activity</h2>
          <RouterLink to="/admin/activity">See all</RouterLink>
        </div>
        <p v-if="!recent.length" class="adm-note">Nothing has run yet.</p>
        <ul v-else class="recent">
          <li v-for="item in recent" :key="item.id">
            <span class="recent-title">{{ item.title }}</span>
            <span class="recent-result" :class="{ 'is-bad': item.status === 'failed' || item.failed }">{{ item.result }}</span>
            <span class="adm-note recent-when">{{ capitalize(formatWhen(item.started_at)) }}</span>
          </li>
        </ul>
      </section>

      <AdminAiDialog v-model:visible="aiOpen" :missing="summary.ai_missing" :ids="null" />
      <Dialog v-model:visible="failedOpen" modal header="Could not be downloaded" :style="{ width: 'min(40rem, 94vw)' }">
        <p v-if="!failed" class="adm-note">Loading</p>
        <ul v-else class="adm-failures">
          <li v-for="item in failed" :key="item.id">
            <a v-if="item.url" :href="item.url" target="_blank" rel="noreferrer">{{ item.reference || item.title }}</a>
            <span v-else>{{ item.reference || item.title }}</span>
            <p class="adm-note">{{ item.error || 'No reason was recorded.' }} Tried {{ plural(item.attempts, 'time') }}.</p>
          </li>
        </ul>
      </Dialog>
    </template>
  </div>
</template>

<style scoped>
.sbp {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 1rem 1.5rem;
  padding: 1.25rem;
}

.sbp h2 {
  margin: 0 0 0.25rem;
}

.sbp-text {
  flex: 1 1 20rem;
}

.todo {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.75rem 1.25rem;
  padding: 1rem 1.25rem;
  border-bottom: 1px solid var(--sbp-border);
}

.todo:last-child {
  border-bottom: 0;
}

.todo strong {
  font-weight: 500;
}

.todo-text {
  flex: 1 1 20rem;
}

.fine {
  display: flex;
  flex-wrap: wrap;
  gap: 0.5rem 1.75rem;
  margin: 0;
  padding: 1rem 1.25rem;
  list-style: none;
  color: var(--sbp-muted);
  font-size: var(--sbp-fs-sm);
}

.fine i {
  margin-right: 0.5rem;
  color: var(--sbp-green-text);
  font-size: 0.8em;
}

.section-head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
}

.recent {
  margin: 0;
  padding: 0;
  list-style: none;
  font-size: var(--sbp-fs-sm);
}

.recent li {
  display: flex;
  flex-wrap: wrap;
  gap: 0.25rem 1.25rem;
  padding: 0.65rem 0;
  border-bottom: 1px solid var(--sbp-border);
}

.recent-title {
  flex: 1 1 16rem;
}

.recent-result {
  flex: 1 1 14rem;
}

.recent-when {
  flex: 0 1 10rem;
}
</style>
