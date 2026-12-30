/**
 * The one job that can run at a time, shared by every admin screen.
 *
 * The shell polls and shows it; the screens read `busy` to disable what cannot start and
 * watch `finished` to reload what a job changed. State is per page load rather than kept in
 * the browser, so a job started in another tab, by the schedule or by a colleague shows too.
 */
import { computed, ref } from 'vue'
import { useToast } from 'primevue/usetoast'

import { cancelJob, getAdminActivity, getRunningJob, type AdminJob, type ApiError } from '@/lib/api'

const POLL_RUNNING_MS = 2500
const POLL_IDLE_MS = 20_000

const job = ref<AdminJob | null>(null)
const starting = ref(false)
const cancelRequested = ref(false)
const cancelling = computed(() => cancelRequested.value || Boolean(job.value?.cancelling))
/** The server is refusing everything but the old-ID tool until that is finished. */
const maintenance = ref(false)
/** Goes up by one whenever a job ends. */
const finished = ref(0)
/** The outcome of the job that ended last, for the shell to announce. */
const lastFinished = ref<AdminJob | null>(null)

let timer: ReturnType<typeof setTimeout> | undefined
let watching = false

async function refresh(): Promise<void> {
  clearTimeout(timer)
  if (!document.hidden) {
    const before = job.value
    try {
      const now = await getRunningJob()
      job.value = now
      maintenance.value = false
      if (before && before.id !== now?.id) {
        cancelRequested.value = false
        const { items } = await getAdminActivity(10)
        lastFinished.value = items.find((item) => item.id === before.id) ?? null
        finished.value += 1
      }
    } catch (error) {
      maintenance.value = (error as ApiError).status === 503
      // The screens report their own failures; a missed poll is simply tried again.
    }
  }
  clearTimeout(timer)
  if (watching) timer = setTimeout(() => void refresh(), job.value ? POLL_RUNNING_MS : POLL_IDLE_MS)
}

export function watchJobs(): () => void {
  watching = true
  const onVisible = () => { if (!document.hidden) void refresh() }
  document.addEventListener('visibilitychange', onVisible)
  void refresh()
  return () => {
    watching = false
    clearTimeout(timer)
    document.removeEventListener('visibilitychange', onVisible)
  }
}

export function useAdminJobs() {
  const toast = useToast()
  const busy = computed(() => starting.value || job.value !== null)

  /** Start a job and show it. Returns whether the server accepted it. */
  async function start(action: () => Promise<unknown>): Promise<boolean> {
    starting.value = true
    try {
      await action()
      await refresh()
      // A job can be over before the first look, and the screens still need to reload.
      if (!job.value) finished.value += 1
      return true
    } catch (error) {
      toast.add({ severity: 'error', summary: 'Could not start', detail: (error as Error).message, life: 8000 })
      return false
    } finally {
      starting.value = false
    }
  }

  async function cancel(): Promise<void> {
    if (!job.value) return
    cancelRequested.value = true
    try {
      await cancelJob(job.value.id)
      await refresh()
    } catch (error) {
      cancelRequested.value = false
      toast.add({ severity: 'error', summary: 'Could not cancel', detail: (error as Error).message, life: 8000 })
    }
  }

  return { job, busy, cancelling, maintenance, finished, lastFinished, start, cancel, refresh }
}
