<script setup lang="ts">
import { computed, defineAsyncComponent, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import Button from 'primevue/button'
import ConfirmDialog from 'primevue/confirmdialog'
import Menu from 'primevue/menu'
import type { MenuItem } from 'primevue/menuitem'
import Message from 'primevue/message'
import Toast from 'primevue/toast'
import { useToast } from 'primevue/usetoast'
import { getAppStatus, logout, startCircularSync, type ApiError, type AppStatus, type CircularSyncStatus } from '@/lib/api'
import { adminOnlyHint, adminOnlyLabel } from '@/lib/adminOnly'
import { useCurrentUser } from '@/lib/useCurrentUser'
import { useLlmDebugState } from '@/lib/useLlmDebugState'
import { useLlmStatus } from '@/lib/useLlmStatus'

// Keep PrimeVue Drawer + ScrollPanel out of the initial entry bundle until the user
// actually opens the news.
const SbpNewsDrawer = defineAsyncComponent(() => import('@/components/SbpNewsDrawer.vue'))

const route = useRoute()
const router = useRouter()
const toast = useToast()
const { state: llmDebugState, refreshLlmDebugState } = useLlmDebugState()
const { email: userEmail, isAdmin, load: loadCurrentUser, clear: clearCurrentUser } = useCurrentUser()
// An explicit choice wins; with none, follow the OS — as the server-rendered login page
// does, so a dark-OS user isn't signed in from a dark page into a light app.
const storedTheme = localStorage.getItem('sbpeye-theme')
const darkMode = ref(
  storedTheme ? storedTheme === 'dark' : window.matchMedia('(prefers-color-scheme: dark)').matches,
)
const status = ref<AppStatus | null>(null)
const statusLoading = ref(false)
const statusError = ref('')
// Shared with the chat view, which shows its own reminder when this account has no
// provider key. One probe, one answer, no chance of the two disagreeing.
const {
  status: llmStatus,
  loading: llmLoading,
  error: llmError,
  load: loadLlmStatus,
} = useLlmStatus()
const syncStarting = ref(false)
let statusPollId: ReturnType<typeof setInterval> | null = null

// The phone tab bar holds four destinations plus More; everything else moves into
// the More sheet. Desktop renders the same list in one column and ignores this.
const PHONE_PRIMARY_ROUTES = new Set(['/circulars', '/laws', '/chat', '/values'])

const navItems = computed(() => [
  {
    label: 'Circulars',
    icon: 'pi pi-table',
    route: '/circulars',
    active: route.path.startsWith('/circulars'),
  },
  {
    label: 'Laws',
    icon: 'pi pi-book',
    route: '/laws',
    active: route.path.startsWith('/laws'),
  },
  {
    label: 'Chat',
    icon: 'pi pi-comments',
    route: '/chat',
    active: route.path.startsWith('/chat'),
  },
  {
    label: 'Values',
    icon: 'pi pi-percentage',
    route: '/values',
    active: route.path.startsWith('/values'),
  },
  {
    label: 'EcoData',
    icon: 'pi pi-chart-line',
    route: '/ecodata',
    active: route.path.startsWith('/ecodata'),
  },
  {
    label: 'Settings',
    icon: 'pi pi-cog',
    route: '/settings',
    active: route.path.startsWith('/settings'),
  },
  ...(isAdmin.value ? [{
    label: 'Admin',
    icon: 'pi pi-users',
    route: '/admin',
    active: route.path.startsWith('/admin'),
  }] : []),
  ...(llmDebugState.value.effective && isAdmin.value ? [{
    label: 'Debug',
    icon: 'pi pi-desktop',
    route: '/debug',
    active: route.path.startsWith('/debug'),
  }] : []),
].map((item) => ({ ...item, primary: PHONE_PRIMARY_ROUTES.has(item.route) })))

// Only ever rendered by the phone sheet — on desktop every item is already in the rail.
const overflowNavItems = computed(() => navItems.value.filter((item) => !item.primary))
const moreOpen = ref(false)
const moreActive = computed(() => overflowNavItems.value.some((item) => item.active))

// A destination was chosen, or the route changed under us: the sheet has done its job.
watch(() => route.path, () => {
  moreOpen.value = false
})

async function signOut(): Promise<void> {
  try {
    await logout()
  } catch {
    // Even if the call fails the cookie may already be gone; the redirect below is what
    // actually matters, and the login page is the right place to end up either way.
  }
  clearCurrentUser()
  window.location.assign('/login')
}

const statusLabel = computed(() => {
  if (statusLoading.value) {
    return 'Checking status'
  }

  if (statusError.value) {
    return 'Status unavailable'
  }

  if (!status.value) {
    return 'Status pending'
  }

  if (syncRunning.value) {
    return 'Circular sync running'
  }

  if ((remoteNewCount.value ?? 0) > 0) {
    return `${remoteNewCount.value?.toLocaleString()} new SBP circular${remoteNewCount.value === 1 ? '' : 's'} found`
  }

  const total = status.value.total_circulars ?? 0
  const departments = status.value.department_count ?? 0
  return `${total.toLocaleString()} circulars / ${departments.toLocaleString()} departments`
})

const statusDetail = computed(() => {
  if (syncRunning.value && status.value?.sync?.started_at) {
    return `Started ${new Date(status.value.sync.started_at).toLocaleString()}`
  }

  if (status.value?.sync?.status === 'failed' && status.value.sync.error) {
    return `Last sync failed: ${status.value.sync.error}`
  }

  if ((remoteNewCount.value ?? 0) > 0) {
    const newest = status.value?.remote_newest || syncStatus.value?.remote_newest
    const label = newest?.reference || newest?.title
    return label ? `Sync recommended. Newest: ${label}` : 'Sync recommended.'
  }

  if (remoteStatus.value === 'checking') {
    return 'Checking SBP for new circulars'
  }

  if (remoteStatus.value === 'error') {
    const error = status.value?.remote_error || syncStatus.value?.remote_error
    return error ? `Could not check SBP: ${error}` : 'Could not check SBP for new circulars'
  }

  if (remoteStatus.value === 'fresh') {
    const checkedAt = status.value?.remote_checked_at || syncStatus.value?.remote_checked_at
    return checkedAt ? `No new SBP circulars found. Checked ${new Date(checkedAt).toLocaleString()}` : 'No new SBP circulars found'
  }

  if (status.value?.last_sync_display) {
    return `Last sync ${status.value.last_sync_display}`
  }

  if (status.value?.vector_db_state) {
    return `Vector DB ${status.value.vector_db_state}`
  }

  return 'API status will appear here when available'
})

const syncStatus = computed<CircularSyncStatus | null>(() => status.value?.sync ?? null)
const syncRunning = computed(() => Boolean(syncStatus.value?.running))
const remoteStatus = computed(() => status.value?.remote_check_status || syncStatus.value?.remote_check_status || null)
const remoteNewCount = computed(() => status.value?.remote_new_count ?? syncStatus.value?.remote_new_count ?? null)
const shouldPollStatus = computed(() => syncRunning.value || remoteStatus.value === 'checking')
const syncStaleness = computed(() => {
  if (statusLoading.value) {
    return 'checking'
  }
  if (statusError.value || syncStatus.value?.status === 'failed') {
    return 'error'
  }
  if (syncRunning.value) {
    return 'running'
  }
  if (remoteStatus.value === 'error') {
    return 'error'
  }
  if (remoteStatus.value === 'checking') {
    return 'checking'
  }
  if ((remoteNewCount.value ?? 0) > 0 || remoteStatus.value === 'new_available') {
    return 'stale'
  }
  if (remoteStatus.value === 'fresh') {
    return 'fresh'
  }
  return 'checking'
})
const syncIcon = computed(() => {
  if (statusLoading.value || syncRunning.value) {
    return 'pi pi-spin pi-refresh'
  }
  if (syncStaleness.value === 'error') {
    return 'pi pi-exclamation-circle'
  }
  if (syncStaleness.value === 'stale') {
    return 'pi pi-exclamation-triangle'
  }
  return 'pi pi-refresh'
})
const syncButtonTitle = computed(() => {
  const base = `${statusLabel.value}\n${statusDetail.value}`
  // The badge keeps reporting freshness to everyone — that is worth knowing whoever you
  // are. Only starting a sync belongs to the admin, so only that is spelled out here.
  return isAdmin.value ? base : `${base}\n${adminOnlyHint('Starting a sync')}`
})

function updateStatusPolling() {
  if (shouldPollStatus.value && !statusPollId) {
    statusPollId = setInterval(() => {
      if (!document.hidden) {
        void loadStatus(true)
      }
    }, 5000)
    return
  }

  if (!shouldPollStatus.value && statusPollId) {
    clearInterval(statusPollId)
    statusPollId = null
  }
}

async function loadStatus(silent = false) {
  if (!silent) {
    statusLoading.value = true
  }
  statusError.value = ''

  try {
    status.value = await getAppStatus()
  } catch (error) {
    if (!silent) {
      status.value = null
      statusError.value = error instanceof Error ? error.message : 'Unable to load status'
    }
  } finally {
    if (!silent) {
      statusLoading.value = false
    }
    updateStatusPolling()
  }
}

function handleVisibilityChange() {
  if (!document.hidden && shouldPollStatus.value) {
    void loadStatus(true)
  }
}

async function startSync() {
  if (syncRunning.value || syncStarting.value) {
    return
  }

  syncStarting.value = true

  try {
    const sync = await startCircularSync({})
    status.value = {
      ...(status.value || {}),
      sync,
      sync_status: sync.status,
      live_status: sync.live_status,
    }
    updateStatusPolling()
    toast.add({
      severity: 'success',
      summary: 'Circular sync started',
      detail: 'The app remains available while sync runs in the background.',
      life: 3500,
    })
    void loadStatus(true)
  } catch (error) {
    const apiError = error as ApiError
    toast.add({
      severity: apiError.status === 409 ? 'warn' : 'error',
      summary: apiError.status === 409 ? 'Sync already running' : 'Sync could not start',
      detail: apiError.message,
      life: 4500,
    })
  } finally {
    syncStarting.value = false
  }
}

const LLM_STATE_LABELS: Record<string, string> = {
  online: 'LLM backend online',
  not_configured: 'No AI provider configured',
  rate_limited: 'LLM backend rate limited',
  auth_error: 'LLM backend authentication failed',
  not_found: 'LLM model not found',
  offline: 'LLM backend unreachable',
  server_error: 'LLM provider unavailable',
  error: 'LLM backend error',
}

const llmStatusIcon = computed(() => {
  if (llmLoading.value) {
    return 'pi-spin pi-spinner'
  }
  if (llmError.value || !llmStatus.value) {
    return 'pi-question-circle'
  }
  switch (llmStatus.value.state) {
    case 'online':
      return 'pi-bolt'
    case 'not_configured':
      return 'pi-key'
    case 'rate_limited':
      return 'pi-clock'
    default:
      return 'pi-exclamation-triangle'
  }
})

const llmStatusTone = computed(() => {
  if (llmLoading.value) {
    return 'is-checking'
  }
  if (llmError.value || !llmStatus.value) {
    return 'is-unknown'
  }
  if (llmStatus.value.state === 'online') {
    return 'is-online'
  }
  // Nothing is broken when a provider is simply unset, so it is not painted as a
  // failure; the badge points at Settings instead.
  if (llmStatus.value.state === 'rate_limited' || llmStatus.value.state === 'not_configured') {
    return 'is-warn'
  }
  return 'is-error'
})

const llmStatusLabel = computed(() => {
  if (llmLoading.value) {
    return 'Checking LLM backend'
  }
  if (llmError.value || !llmStatus.value) {
    return 'LLM backend status unavailable'
  }
  return LLM_STATE_LABELS[llmStatus.value.state] ?? 'LLM backend status'
})

const llmStatusDetail = computed(() => {
  if (llmLoading.value || llmError.value || !llmStatus.value) {
    return ''
  }
  const provider = llmStatus.value.provider ? `${llmStatus.value.provider}` : ''
  const model = llmStatus.value.model ? ` · ${llmStatus.value.model}` : ''
  const detail = llmStatus.value.detail ? `\n${llmStatus.value.detail}` : ''
  return `${provider}${model}${detail}`.trim()
})

function onLlmStatusClick() {
  // Re-probing an unset provider can only return the same answer, so the badge offers
  // the action that would change it instead.
  if (llmStatus.value?.state === 'not_configured') {
    void router.push('/settings')
    return
  }
  void loadLlmStatus(true)
}

// An unset or failing provider is the one thing in the account menu worth seeing without
// opening it.
const accountNeedsAttention = computed(() => ['is-warn', 'is-error'].includes(llmStatusTone.value))

const accountMenu = ref<InstanceType<typeof Menu> | null>(null)
const accountMenuOpen = ref(false)
const newsVisible = ref(false)
const newsOpened = ref(false)

const accountItems = computed<MenuItem[]>(() => [
  { label: llmStatusLabel.value, icon: `pi ${llmStatusIcon.value}`, command: onLlmStatusClick },
  {
    label: 'SBP news',
    icon: 'pi pi-megaphone',
    command: () => {
      newsOpened.value = true
      newsVisible.value = true
    },
  },
  {
    label: darkMode.value ? 'Use light theme' : 'Use dark theme',
    icon: darkMode.value ? 'pi pi-sun' : 'pi pi-moon',
    command: toggleTheme,
  },
  { label: 'About SBPEye', icon: 'pi pi-info-circle', url: '/about.html', target: '_blank' },
  ...(userEmail.value ? [
    { separator: true },
    { label: 'Sign out', icon: 'pi pi-sign-out', command: () => void signOut() },
  ] : []),
])

function syncThemeClass() {
  document.documentElement.classList.toggle('sbpeye-dark', darkMode.value)
}

// Only a click records a choice. Writing on mount would freeze whatever the OS said
// on the first visit into a preference nobody made.
function toggleTheme() {
  darkMode.value = !darkMode.value
  localStorage.setItem('sbpeye-theme', darkMode.value ? 'dark' : 'light')
  syncThemeClass()
}

onMounted(async () => {
  syncThemeClass()
  document.addEventListener('visibilitychange', handleVisibilityChange)
  void loadStatus()
  void loadLlmStatus()
  // Awaited: the nav needs to know whether to show Admin, and the debug probe below is
  // admin-only. Firing it for a tester is a guaranteed 403 and an unhandled rejection in
  // their console for a panel they cannot open anyway.
  await loadCurrentUser()
  if (isAdmin.value) {
    void refreshLlmDebugState()
  }
})

onBeforeUnmount(() => {
  document.removeEventListener('visibilitychange', handleVisibilityChange)
  if (statusPollId) {
    clearInterval(statusPollId)
  }
})
</script>

<template>
  <div class="app-shell">
    <Toast />
    <ConfirmDialog />

    <nav class="app-sidebar" aria-label="Main navigation">
      <RouterLink to="/circulars" class="sidebar-brand" title="SBPEye — Regulatory intelligence" aria-label="SBPEye home">
        <span class="brand-mark">SBP</span>
      </RouterLink>

      <div class="sidebar-nav">
        <RouterLink
          v-for="item in navItems"
          :key="item.route"
          :to="item.route"
          class="sidebar-nav-item"
          :class="{ 'is-active': item.active }"
          :data-primary="item.primary ? 'true' : 'false'"
          :title="item.label"
          :aria-label="item.label"
          :aria-current="item.active ? 'page' : undefined"
        >
          <span :class="item.icon" />
          <span class="sidebar-nav-label">{{ item.label }}</span>
        </RouterLink>
      </div>

      <button
        type="button"
        class="sidebar-more"
        :class="{ 'is-active': moreActive, 'is-open': moreOpen }"
        :aria-expanded="moreOpen"
        aria-haspopup="menu"
        aria-label="More destinations"
        @click="moreOpen = !moreOpen"
      >
        <span class="pi pi-ellipsis-h" />
        <span class="sidebar-nav-label">More</span>
      </button>

      <!-- Phone only: the destinations that do not fit the tab bar. Desktop already
           lists every one of them in the rail, so this is hidden there outright. -->
      <div v-if="moreOpen" class="sidebar-sheet" role="menu">
        <button
          type="button"
          class="sidebar-sheet-scrim"
          aria-label="Close menu"
          @click="moreOpen = false"
        />
        <div class="sidebar-sheet-panel">
          <RouterLink
            v-for="item in overflowNavItems"
            :key="`sheet-${item.route}`"
            :to="item.route"
            class="sidebar-sheet-item"
            :class="{ 'is-active': item.active }"
            role="menuitem"
            :aria-current="item.active ? 'page' : undefined"
          >
            <span :class="item.icon" />
            <span>{{ item.label }}</span>
          </RouterLink>
        </div>
      </div>

      <div class="sidebar-tools">
        <!-- The title sits on the wrapper: a disabled button swallows its own hover
             events, and the explanation is needed exactly when it is disabled. -->
        <span class="admin-gate" :title="syncButtonTitle">
          <Button
            text
            rounded
            class="sync-status-button"
            :class="`is-${syncStaleness}`"
            :icon="syncIcon"
            :aria-label="isAdmin
              ? (syncRunning ? 'Circular sync running' : 'Sync circulars')
              : adminOnlyLabel('Circular sync status')"
            :disabled="!isAdmin || syncRunning || syncStarting"
            @click="startSync"
          />
        </span>

        <Button
          text
          rounded
          icon="pi pi-user"
          class="account-button"
          :class="{ 'needs-attention': accountNeedsAttention }"
          :aria-label="accountNeedsAttention ? `Account and more. ${llmStatusLabel}` : 'Account and more'"
          :title="accountNeedsAttention ? llmStatusLabel : 'Account and more'"
          aria-haspopup="menu"
          :aria-expanded="accountMenuOpen"
          @click="accountMenu?.toggle($event)"
        />
        <Menu
          ref="accountMenu"
          :model="accountItems"
          popup
          class="account-menu"
          @show="accountMenuOpen = true"
          @hide="accountMenuOpen = false"
        >
          <template #start>
            <div v-if="userEmail || llmStatusDetail" class="account-menu-head">
              <strong v-if="userEmail">{{ userEmail }}</strong>
              <span v-if="llmStatusDetail">{{ llmStatusDetail }}</span>
            </div>
          </template>
        </Menu>
        <SbpNewsDrawer v-if="newsOpened" v-model:visible="newsVisible" />
      </div>
    </nav>

    <div class="app-body">
      <Message v-if="statusError" severity="warn" size="small" class="status-message">
        App status endpoint is not available yet.
      </Message>
      <main class="app-main">
        <RouterView v-slot="{ Component }">
          <KeepAlive :include="['CircularsView', 'LawsView', 'ChatView', 'EcoDataView', 'RegulatoryValuesView']">
            <component :is="Component" />
          </KeepAlive>
        </RouterView>
      </main>
    </div>
  </div>
</template>
