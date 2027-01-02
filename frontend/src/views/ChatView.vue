<script setup lang="ts">
import { displayTitle } from '@/lib/displayTitle'
import { formatDate, formatTime } from '@/lib/formatDate'
import { lawName } from '@/lib/lawName'
import { computed, defineAsyncComponent, markRaw, nextTick, onActivated, onBeforeUnmount, onMounted, reactive, ref, shallowRef, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useConfirm } from 'primevue/useconfirm'
import { useToast } from 'primevue/usetoast'
import { useChatMarkdown } from '@/lib/useChatMarkdown'
import Button from 'primevue/button'
import InputText from 'primevue/inputtext'
import Menu from 'primevue/menu'
import ProgressSpinner from 'primevue/progressspinner'
import ChatComposer from '@/components/ChatComposer.vue'
import ChatMessageItem, { type LocalMessage, type TurnStep } from '@/components/ChatMessageItem.vue'
import ChatScope from '@/components/ChatScope.vue'
import {
  buildDocumentContentUrl,
  deleteChatSession,
  downloadChatSessionMarkdown,
  getChatSession,
  getChatSessions,
  getCircularDetail,
  getLawDetail,
  pageFromQuery,
  renameChatSession,
  resolveDocument,
  searchChatSessions,
  followChatAnswer,
  stopChatAnswer,
  streamChatMessage,
  truncateChatSession,
  type AnswerHandlers,
  type ApiError,
  type ChatSession,
  type ChatSessionDetail,
  type CircularSummary,
  type LawSummary,
  type ResolvedDocument,
} from '@/lib/api'
import { isHeadingTo } from '@/lib/navigation'
import { useKeepScroll } from '@/lib/useKeepScroll'
import { useLlmStatus } from '@/lib/useLlmStatus'

const PdfPreviewDialog = defineAsyncComponent(() => import('@/components/PdfPreviewDialog.vue'))

const route = useRoute()
const router = useRouter()
const confirm = useConfirm()
// Chat runs on the signed-in account's own provider credentials and refuses to fall
// back to anyone else's, so a session with none configured can only end in an error
// turn. Better to say so above the composer than to let someone type a question first.
const { needsProviderKey, load: loadLlmStatus } = useLlmStatus()
const toast = useToast()

const sessions = ref<ChatSession[]>([])
const messages = ref<LocalMessage[]>([])
const selectedCirculars = ref<CircularSummary[]>([])
const selectedLaws = ref<LawSummary[]>([])
const currentSessionId = ref<string | null>(null)
const sessionFilter = ref('')
/** What a search of every conversation found; null until it has answered. */
const foundSessions = ref<ChatSession[] | null>(null)
const SESSION_PAGE = 50
const sessionLimit = ref(SESSION_PAGE)
/** The conversation on screen, which may be older than the list reaches. */
const openedSession = ref<ChatSession | null>(null)
const sessionsLoading = ref(false)
const sessionLoading = ref(false)
const editingMessageId = ref<string | null>(null)
const renamingSessionId = ref<string | null>(null)
const renameDraft = ref('')
const errorMessage = ref('')
const stoppedNotice = ref(false)
const railOpen = ref(false)
const messagesEl = ref<HTMLElement | null>(null)
const composerRef = ref<InstanceType<typeof ChatComposer> | null>(null)
const pinnedToBottom = ref(true)
const attachmentDialogVisible = ref(false)
const selectedAttachment = ref<ResolvedDocument | null>(null)
const attachmentPage = ref<number | null>(null)
const { cacheCircularCitation, preloadCircularCitations, messageToPlainText, normalizeCitationTokens, renderMarkdown } = useChatMarkdown()

/** One answer being written, on the server: this page reads it, and leaving or reloading
    does not end it. It belongs to the conversation that asked, not to the one on
    screen: the reader can open another chat or start a new one while it runs, so nothing
    a stream delivers may go through `messages` or `currentSessionId`. */
interface Turn {
  /** Null for a new chat until the server names it. */
  sessionId: string | null
  /** The conversation as asked, for putting it back on screen. */
  messages: LocalMessage[]
  circulars: CircularSummary[]
  laws: LawSummary[]
  answer: LocalMessage
  steps: TurnStep[]
  activity: string
  startedAt: number
  running: boolean
  /** The server has started it, so there is something to stop or to follow again. */
  started: boolean
  /** Stop was pressed. */
  stopping: boolean
  /** What was written so far is being saved. */
  saving: Promise<void> | null
  /** Its conversation was deleted, so there is nothing to reconcile. */
  discarded: boolean
  controller: AbortController
  // A fast model emits tokens faster than the screen refreshes. Appending each one
  // straight into the message meant a render, and a markdown parse, per token. They are
  // buffered here and applied once per animation frame instead.
  buffer: string
  frame: number
}

const runningTurns = shallowRef<Turn[]>([])
// The turn of the conversation on screen: the one running there, or the one that just
// finished, whose steps stay under its answer until the saved message carries its own.
const shownTurn = shallowRef<Turn | null>(null)
const sending = computed(() => Boolean(shownTurn.value?.running))
const now = ref(Date.now())
let elapsedTimer: number | undefined
let sessionsTimer: number | undefined

let sessionSearchTimer: number | undefined
let sessionSearchController: AbortController | null = null
let sessionLoadEpoch = 0
let loadingSessionId: string | null = null
/** Every attached document, of either kind. */
const attachments = computed(() => [
  ...selectedCirculars.value.map((circular) => ({
    id: circular.id,
    to: `/circulars/${encodeURIComponent(circular.id)}`,
    label: circular.reference || displayTitle(circular.title),
    title: displayTitle(circular.title),
  })),
  ...selectedLaws.value.map((law) => ({
    id: law.id,
    to: `/laws/${encodeURIComponent(law.id)}`,
    label: lawName(law),
    title: law.parent_title ? `${displayTitle(law.parent_title)}, ${lawName(law)}` : lawName(law),
  })),
])
const hasContext = computed(() => attachments.value.length > 0)
const activeSession = computed(() =>
  sessions.value.find((session) => session.id === currentSessionId.value)
  || (openedSession.value?.id === currentSessionId.value ? openedSession.value : null))
const activeSessionIsWorkspace = computed(() => activeSession.value?.session_type === 'workspace')
const elapsedLabel = computed(() => {
  const total = Math.max(0, Math.floor((now.value - (shownTurn.value?.startedAt ?? now.value)) / 1000))
  if (total < 60) return `${total}s`
  return `${Math.floor(total / 60)}m ${String(total % 60).padStart(2, '0')}s`
})
const lastUserMessage = computed(() => [...messages.value].reverse().find((message) => message.role === 'user') || null)

function sessionTimestamp(session: ChatSession): Date {
  return new Date(session.updated_at || session.created_at || Date.now())
}

/** Same-day sessions are told apart by time; older ones by date. */
function sessionDate(session: ChatSession): string {
  const stamp = sessionTimestamp(session)
  const startOfToday = new Date()
  startOfToday.setHours(0, 0, 0, 0)
  if (stamp >= startOfToday) {
    return formatTime(stamp)
  }
  return formatDate(session.updated_at || session.created_at)
}

function isWorkspaceSession(session: ChatSession | null | undefined): boolean {
  return session?.session_type === 'workspace'
}

function chatGroupLabel(session: ChatSession): string {
  const stamp = sessionTimestamp(session).getTime()
  const startOfToday = new Date()
  startOfToday.setHours(0, 0, 0, 0)
  const day = 24 * 60 * 60 * 1000
  if (stamp >= startOfToday.getTime()) return 'Today'
  if (stamp >= startOfToday.getTime() - day) return 'Yesterday'
  if (stamp >= startOfToday.getTime() - 7 * day) return 'Previous 7 days'
  return 'Older'
}

interface SessionGroup { label: string; sessions: ChatSession[] }

/** The conversations by how recent they are, then the workspaces, which have a place of their
    own below the list so that a long one cannot push them out of reach. */
const sessionLists = computed(() => {
  const needle = sessionFilter.value.trim().toLowerCase()
  const matching = needle
    ? foundSessions.value
      ?? sessions.value.filter((session) => (session.title || 'New chat').toLowerCase().includes(needle))
    : sessions.value
  const chats = matching.filter((session) => !isWorkspaceSession(session))
  const opened = activeSession.value
  // One older than the list reaches is still on screen, and its menu is in its row.
  if (opened && !needle && !isWorkspaceSession(opened) && !chats.some((session) => session.id === opened.id)) {
    chats.push(opened)
    chats.sort((a, b) => sessionTimestamp(b).getTime() - sessionTimestamp(a).getTime())
  }

  const groups: SessionGroup[] = []
  for (const session of chats) {
    const label = chatGroupLabel(session)
    const last = groups[groups.length - 1]
    if (last?.label === label) last.sessions.push(session)
    else groups.push({ label, sessions: [session] })
  }
  const workspaces = matching.filter(isWorkspaceSession)
  return [
    { key: 'chats', groups },
    { key: 'workspaces', groups: workspaces.length ? [{ label: 'Workspaces', sessions: workspaces }] : [] },
  ]
})

const nothingFound = computed(() => Boolean(sessionFilter.value.trim())
  && sessionLists.value.every((list) => !list.groups.length))

/** A full page of conversations means there may be older ones. */
const hasOlderSessions = computed(() => !sessionFilter.value.trim()
  && sessions.value.filter((session) => !isWorkspaceSession(session)).length >= sessionLimit.value)

async function showOlderSessions() {
  sessionLimit.value += SESSION_PAGE
  await loadSessions()
}

async function searchSessions() {
  sessionSearchController?.abort()
  const query = sessionFilter.value.trim()
  if (!query) {
    foundSessions.value = null
    return
  }
  const controller = new AbortController()
  sessionSearchController = controller
  try {
    const found = await searchChatSessions(query, controller.signal)
    if (controller === sessionSearchController) foundSessions.value = found
  } catch {
    // The list's own titles still match, which is what is shown without an answer.
    if (controller === sessionSearchController) foundSessions.value = null
  }
}

async function handleCitationClick(event: MouseEvent) {
  const target = event.target instanceof Element ? event.target.closest<HTMLAnchorElement>('a[data-document-link="true"]') : null
  if (!target) return
  event.preventDefault()
  const href = target.getAttribute('href') || '/'
  if (!href.startsWith('/documents/open')) {
    void router.push(href)
    return
  }

  const query = new URL(href, window.location.origin).searchParams
  const id = query.get('id')
  if (!id) return
  try {
    const resolved = await resolveDocument({ id })
    if (resolved.file_type?.toLowerCase() === 'pdf') {
      selectedAttachment.value = resolved
      attachmentPage.value = pageFromQuery(query.get('page'))
      attachmentDialogVisible.value = true
    } else {
      window.open(buildDocumentContentUrl(resolved.id), '_blank', 'noopener,noreferrer')
    }
  } catch (error) {
    toast.add({
      severity: 'error',
      summary: 'Attachment unavailable',
      detail: error instanceof Error ? error.message : 'Unable to open the cached attachment.',
      life: 6000,
    })
  }
}

function isSelected(id: string): boolean {
  return attachments.value.some((item) => item.id === id)
}

function addContext(circular: CircularSummary) {
  if (activeSessionIsWorkspace.value) {
    return
  }
  if (isSelected(circular.id)) {
    return
  }

  selectedCirculars.value = [...selectedCirculars.value, circular]
}

function addLaw(law: LawSummary) {
  if (activeSessionIsWorkspace.value || isSelected(law.id)) return
  selectedLaws.value = [...selectedLaws.value, law]
}

function clearContext() {
  selectedCirculars.value = []
  selectedLaws.value = []
}

function removeContext(id: string) {
  if (activeSessionIsWorkspace.value) {
    return
  }
  selectedCirculars.value = selectedCirculars.value.filter((item) => item.id !== id)
  selectedLaws.value = selectedLaws.value.filter((item) => item.id !== id)
}

function updatePinnedState() {
  const el = messagesEl.value
  if (!el) return
  // 96px of slack: a reader who is essentially at the bottom still wants to be
  // carried along by new tokens.
  pinnedToBottom.value = el.scrollHeight - el.scrollTop - el.clientHeight < 96
}

async function scrollToBottom(force = false, smooth = false) {
  if (!force && !pinnedToBottom.value) {
    return
  }
  await nextTick()
  await new Promise<void>((resolve) => {
    window.requestAnimationFrame(() => resolve())
  })
  if (messagesEl.value) {
    // With no messages this pane holds the empty state, which reads from the top:
    // pinned to the bottom on a phone, its heading scrolled out of view.
    const top = messages.value.length ? messagesEl.value.scrollHeight : 0
    if (smooth) {
      messagesEl.value.scrollTo({ top, behavior: 'smooth' })
    } else {
      messagesEl.value.scrollTop = top
    }
    pinnedToBottom.value = true
  }
}

/** Keep a reader who is already at the bottom there, without the two-frame wait. */
function keepPinnedToBottom() {
  if (!pinnedToBottom.value) return
  void nextTick(() => {
    const el = messagesEl.value
    if (el && pinnedToBottom.value) el.scrollTop = el.scrollHeight
  })
}

function flushStreamTokens(turn: Turn) {
  turn.frame = 0
  if (!turn.buffer) return
  // Mutated in place rather than rebuilt: replacing the array allocated a fresh object
  // for every message in the thread on every token, and the bubbles that did not change
  // have no business being touched.
  turn.answer.content += turn.buffer
  turn.buffer = ''
  if (shownTurn.value === turn) keepPinnedToBottom()
}

function queueStreamTokens(turn: Turn, content: string) {
  turn.buffer += content
  if (!turn.frame) turn.frame = window.requestAnimationFrame(() => flushStreamTokens(turn))
}

/** Take a turn off the running list, applying whatever is buffered so it does not end
    mid-frame. */
function endTurn(turn: Turn) {
  if (turn.frame) window.cancelAnimationFrame(turn.frame)
  flushStreamTokens(turn)
  turn.running = false
  runningTurns.value = runningTurns.value.filter((item) => item !== turn)
}

function runningTurnFor(sessionId: string): Turn | undefined {
  return runningTurns.value.find((turn) => turn.sessionId === sessionId)
}

/** An answer is being written there, by this page or another. */
function isAnswering(session: ChatSession): boolean {
  return Boolean(runningTurnFor(session.id) || session.running)
}

/** Take the shown turn off screen. If it is still running, it keeps what it needs to be
    shown again. */
function leaveTurn() {
  if (shownTurn.value?.running) {
    shownTurn.value.circulars = selectedCirculars.value
    shownTurn.value.laws = selectedLaws.value
  }
  shownTurn.value = null
}

/** Drop a conversation load in flight, so it cannot land on what is shown next. */
function cancelSessionLoad() {
  sessionLoadEpoch += 1
  loadingSessionId = null
  sessionLoading.value = false
}

/** Put a conversation that is still being answered back on screen. Its saved messages do
    not include the answer in progress, so that comes from the turn itself. */
async function showTurn(turn: Turn) {
  cancelSessionLoad()
  leaveTurn()
  shownTurn.value = turn
  currentSessionId.value = turn.sessionId
  messages.value = turn.messages
  selectedCirculars.value = turn.circulars
  selectedLaws.value = turn.laws
  errorMessage.value = ''
  stoppedNotice.value = false
  editingMessageId.value = null
  renamingSessionId.value = null
  await scrollToBottom(true)
}

function focusComposer() {
  void nextTick(() => {
    composerRef.value?.focus()
  })
}

async function loadSessions() {
  sessionsLoading.value = true

  try {
    sessions.value = await getChatSessions(sessionLimit.value)
  } catch (error) {
    toast.add({
      severity: 'error',
      summary: 'Sessions unavailable',
      detail: error instanceof Error ? error.message : 'Unable to load chat sessions.',
      life: 6000,
    })
  } finally {
    sessionsLoading.value = false
  }
}

// `silent` is the reconciliation at the end of a turn: it swaps the client-side ids of the
// conversation already on screen for the saved ones.
async function loadSession(sessionId: string, options: { silent?: boolean } = {}) {
  const silent = Boolean(options.silent)
  const running = silent ? undefined : runningTurnFor(sessionId)
  if (running) {
    if (running !== shownTurn.value) await showTurn(running)
    return
  }
  const epoch = ++sessionLoadEpoch
  if (!silent) {
    loadingSessionId = sessionId
    sessionLoading.value = true
  }
  errorMessage.value = ''
  let loaded = false
  let answering: ChatSessionDetail | null = null

  try {
    const data = await getChatSession(sessionId)
    if (epoch !== sessionLoadEpoch) return
    if (!silent) {
      leaveTurn()
      stoppedNotice.value = false
      editingMessageId.value = null
    }
    currentSessionId.value = data.id
    openedSession.value = {
      ...data,
      updated_at: data.messages[data.messages.length - 1]?.created_at,
    }
    if (silent && messages.value.length) {
      // Preserve existing DOM keys so reconciliation patches the finished bubble in place
      // instead of unmounting the thread and replaying the entry animation on every row.
      const previous = messages.value
      messages.value = data.messages.map((message, index) => {
        const prior = previous[index]
        const renderKey = prior && prior.role === message.role
          ? (prior.renderKey || prior.id)
          : message.id
        return { ...message, renderKey }
      })
    } else {
      messages.value = data.messages
    }
    selectedCirculars.value = data.circulars || []
    selectedLaws.value = data.laws || []
      renamingSessionId.value = null
    preloadCircularCitations(messages.value)
    if (data.running && !silent) answering = data
    loaded = true
  } catch (error) {
    if (epoch !== sessionLoadEpoch) return
    errorMessage.value = error instanceof Error ? error.message : 'Unable to load chat session.'
  } finally {
    if (!silent && epoch === sessionLoadEpoch) {
      loadingSessionId = null
      sessionLoading.value = false
    }
  }

  if (loaded && answering) {
    void followTurn(answering)
  } else if (loaded) {
    if (silent) {
      keepPinnedToBottom()
    } else {
      await scrollToBottom(true)
    }
  }
}

function openSession(session: ChatSession) {
  railOpen.value = false
  void router.push(`/chat/${encodeURIComponent(session.id)}`)
}

function newSession() {
  cancelSessionLoad()
  leaveTurn()
  currentSessionId.value = null
  messages.value = []
  clearContext()
  composerRef.value?.clear()
  errorMessage.value = ''
  stoppedNotice.value = false
  editingMessageId.value = null
  renamingSessionId.value = null
  railOpen.value = false
  if (route.params.sessionId) {
    void router.push('/chat')
  }
  focusComposer()
}

/** One popup shared by every row rather than a Menu per session: the rail routinely
    holds fifty conversations, and only one menu is ever open. */
const sessionMenu = ref<InstanceType<typeof Menu> | null>(null)
const sessionMenuTarget = ref<ChatSession | null>(null)

const sessionMenuItems = computed(() => {
  const session = sessionMenuTarget.value
  if (!session) return []
  return [
    // A workspace takes its name from the workspace, so renaming is not offered here.
    ...(isWorkspaceSession(session)
      ? []
      : [{ label: 'Rename', icon: 'pi pi-pencil', command: () => startRenaming(session) }]),
    {
      label: 'Export as Markdown',
      icon: 'pi pi-download',
      command: () => void downloadSession(session),
    },
    {
      label: session.is_default_workspace ? 'Clear' : 'Delete',
      icon: 'pi pi-trash',
      class: 'session-menu-danger',
      command: () => confirmDeleteSession(session),
    },
  ]
})

function openSessionMenu(event: Event, session: ChatSession) {
  sessionMenuTarget.value = session
  sessionMenu.value?.toggle(event)
}

function startRenaming(session: ChatSession) {
  if (isWorkspaceSession(session)) return
  renamingSessionId.value = session.id
  renameDraft.value = session.title || 'New chat'
}

async function saveSessionTitle(sessionId: string) {
  const title = renameDraft.value.trim()
  if (!title) return

  try {
    await renameChatSession(sessionId, title)
    renamingSessionId.value = null
    await loadSessions()
  } catch (error) {
    toast.add({
      severity: 'error',
      summary: 'Rename failed',
      detail: error instanceof Error ? error.message : 'Unable to rename this session.',
      life: 6000,
    })
  }
}

function confirmDeleteSession(session: ChatSession) {
  const workspaceSession = isWorkspaceSession(session)
  const defaultWorkspace = workspaceSession && session.is_default_workspace
  confirm.require({
    message: defaultWorkspace
      ? 'Clear the Default workspace chat and remove its attached circulars?'
      : workspaceSession
        ? `Delete "${session.title || 'Workspace'}" and its chat history?`
        : 'Delete this chat session?',
    header: defaultWorkspace ? 'Clear Default session' : workspaceSession ? 'Delete workspace' : 'Delete session',
    icon: 'pi pi-trash',
    rejectProps: {
      label: 'Cancel',
      severity: 'secondary',
      outlined: true,
    },
    acceptProps: {
      label: 'Delete',
      severity: 'danger',
    },
    accept: () => {
      void removeSession(session)
    },
  })
}

async function removeSession(session: ChatSession) {
  const sessionId = session.id
  const running = runningTurnFor(sessionId)
  if (running) {
    running.discarded = true
    running.controller.abort()
    endTurn(running)
  }
  try {
    await deleteChatSession(sessionId)
    await loadSessions()
    if (currentSessionId.value === sessionId && session.is_default_workspace) {
      await loadSession(sessionId)
    } else if (currentSessionId.value === sessionId) {
      newSession()
    }
    toast.add({
      severity: 'success',
      summary: session.is_default_workspace ? 'Default session cleared' : 'Session deleted',
      life: 2500,
    })
  } catch (error) {
    toast.add({
      severity: 'error',
      summary: 'Delete failed',
      detail: error instanceof Error ? error.message : 'Unable to delete this session.',
      life: 6000,
    })
  }
}

async function copyMessage(message: LocalMessage) {
  try {
    await navigator.clipboard.writeText(messageToPlainText(message.content))
    toast.add({ severity: 'success', summary: 'Copied', life: 1800 })
  } catch {
    toast.add({ severity: 'error', summary: 'Copy failed', life: 4000 })
  }
}

/** Long enumerations (a 50-item "which circulars require X" answer) are the
    reason this exists — they are unusable as scrollback but fine as a file. */
function downloadMessage(message: LocalMessage) {
  const heading = activeSession.value?.title || 'SBPEye answer'
  const body = `# ${heading}\n\n${messageToPlainText(message.content)}\n`
  const blob = new Blob([body], { type: 'text/markdown;charset=utf-8' })
  const url = URL.createObjectURL(blob)
  const anchor = document.createElement('a')
  anchor.href = url
  anchor.download = `sbpeye-answer-${new Date().toISOString().slice(0, 10)}.md`
  anchor.click()
  URL.revokeObjectURL(url)
}

/** The per-message download flattens citations to plain labels because the reader still
    has the app around them. A whole transcript is read elsewhere, so the server renders
    this one with every citation linked to its document on sbp.org.pk. */
async function downloadSession(session: ChatSession) {
  try {
    await downloadChatSessionMarkdown(session.id)
  } catch (error) {
    toast.add({
      severity: 'error',
      summary: 'Export failed',
      detail: error instanceof Error ? error.message : 'Unable to export this conversation.',
      life: 6000,
    })
  }
}

function confirmDeleteMessage(message: LocalMessage) {
  if (!currentSessionId.value) return
  confirm.require({
    message: 'Delete this message and all responses after it?',
    header: 'Delete conversation history',
    icon: 'pi pi-trash',
    rejectProps: { label: 'Cancel', severity: 'secondary', outlined: true },
    acceptProps: { label: 'Delete', severity: 'danger' },
    accept: () => void deleteMessage(message),
  })
}

async function deleteMessage(message: LocalMessage) {
  if (!currentSessionId.value) return
  try {
    await truncateChatSession(currentSessionId.value, message.id)
    await loadSession(currentSessionId.value)
    await loadSessions()
  } catch (error) {
    toast.add({
      severity: 'error',
      summary: 'Delete failed',
      detail: error instanceof Error ? error.message : 'Unable to delete this message.',
      life: 6000,
    })
  }
}

/** Attach what a link asked for: `/chat?circular_ids=…` or `/chat?law_ids=…`. */
async function loadContextFromQuery() {
  const idsIn = (raw: typeof route.query[string]) => (Array.isArray(raw) ? raw.join(',') : raw || '')
    .split(',')
    .map((item) => item.trim())
    .filter((id) => id && !isSelected(id))
  const circularIds = idsIn(route.query.circular_ids)
  const lawIds = idsIn(route.query.law_ids)
  if (!route.query.circular_ids && !route.query.law_ids) return

  const settled = await Promise.allSettled([
    ...circularIds.map(async (id) => addContext(await getCircularDetail(id))),
    ...lawIds.map(async (id) => {
      const law = await getLawDetail(id)
      if (law.circular_id) addContext(await getCircularDetail(law.circular_id))
      else addLaw(law)
    }),
  ])
  settled.forEach((result, index) => {
    if (result.status === 'fulfilled') return
    toast.add({
      severity: 'warn',
      summary: 'Context skipped',
      detail: result.reason instanceof Error
        ? result.reason.message
        : `Unable to load document ${[...circularIds, ...lawIds][index]}.`,
      life: 5000,
    })
  })

  if (isHeadingTo('/chat')) await router.replace({ path: '/chat' })
}

async function loadWorkspaceSessionFromQuery(): Promise<boolean> {
  const raw = route.query.workspace
  const workspaceId = Array.isArray(raw) ? raw[0] : raw
  if (!workspaceId) {
    return false
  }

  const workspaceSession = sessions.value.find((session) => session.workspace_id === workspaceId)
  if (!workspaceSession) {
    toast.add({
      severity: 'warn',
      summary: 'Workspace unavailable',
      detail: 'Unable to load that workspace chat.',
      life: 5000,
    })
    await router.replace({ path: '/chat' })
    return true
  }

  await router.replace(`/chat/${encodeURIComponent(workspaceSession.id)}`)
  await loadSession(workspaceSession.id)
  return true
}

watch(runningTurns, (turns) => {
  window.clearInterval(elapsedTimer)
  if (!turns.length) return
  now.value = Date.now()
  elapsedTimer = window.setInterval(() => {
    now.value = Date.now()
  }, 1000)
})

// An answer another page asked for, or one this page has not opened since a reload: nothing
// tells this page when it ends, so the list is read again until it has.
watch([sessions, runningTurns], () => {
  window.clearTimeout(sessionsTimer)
  if (!sessions.value.some((session) => session.running && !runningTurnFor(session.id))) return
  sessionsTimer = window.setTimeout(async () => {
    try {
      sessions.value = await getChatSessions(sessionLimit.value)
    } catch {
      sessions.value = [...sessions.value]
    }
  }, 4000)
})

async function generateMessage(
  textValue: string,
  replaceMessage?: LocalMessage,
) {
  const text = textValue.trim()
  if (!text || sending.value || sessionLoading.value) {
    return
  }

  // A reconciliation still in flight from the last turn would replace what follows.
  cancelSessionLoad()
  errorMessage.value = ''
  stoppedNotice.value = false
  editingMessageId.value = null
  // A question asked again keeps what it was first asked about.
  const asBefore = !activeSessionIsWorkspace.value
    && (replaceMessage?.circular_ids?.length || replaceMessage?.law_ids?.length)
    ? replaceMessage
    : null
  const circularIds = asBefore ? asBefore.circular_ids ?? [] : selectedCirculars.value.map((item) => item.id)
  const lawIds = asBefore ? asBefore.law_ids ?? [] : selectedLaws.value.map((item) => item.id)

  const asked: LocalMessage[] = replaceMessage
    ? [
      ...messages.value.slice(0, messages.value.findIndex((message) => message.id === replaceMessage.id)),
      { ...replaceMessage, content: text, pending: false },
    ]
    : [
      ...messages.value,
      {
        id: `local-${Date.now()}`,
        role: 'user',
        content: text,
        circular_ids: circularIds,
        law_ids: lawIds,
        pending: false,
      },
    ]
  await runTurn(newTurn(currentSessionId.value, asked), (handlers, signal, turn) => streamChatMessage(
    {
      message: text,
      session_id: turn.sessionId,
      circular_ids: circularIds,
      law_ids: lawIds,
      replace_message_id: replaceMessage?.id,
    },
    handlers,
    signal,
  ))
}

/** Join an answer that was already being written when this page opened its conversation. */
async function followTurn(data: ChatSessionDetail) {
  const turn = newTurn(data.id, data.messages)
  turn.startedAt -= (data.running_for ?? 0) * 1000
  turn.started = true
  await runTurn(turn, (handlers, signal) => followChatAnswer(data.id, handlers, signal))
}

function newTurn(sessionId: string | null, asked: LocalMessage[]): Turn {
  const turn: Turn = reactive({
    sessionId,
    messages: [],
    circulars: selectedCirculars.value,
    laws: selectedLaws.value,
    answer: { id: `assistant-${Date.now()}`, role: 'assistant', content: '', pending: true },
    steps: [],
    activity: 'Thinking',
    startedAt: Date.now(),
    running: true,
    started: false,
    stopping: false,
    saving: null,
    discarded: false,
    controller: markRaw(new AbortController()),
    buffer: '',
    frame: 0,
  })
  turn.messages = [...asked, turn.answer]
  return turn
}

/** What a turn does with what it reads. */
function turnHandlers(turn: Turn, onError: (message: string) => void): AnswerHandlers {
  return {
    onSession: (sessionId) => {
      // An answer followed again is sent from its start.
      turn.steps = []
      turn.buffer = ''
      turn.answer.content = ''
      turn.sessionId = sessionId
      turn.started = true
      turn.activity = 'Thinking'
      if (shownTurn.value === turn) {
        currentSessionId.value = sessionId
        // The turn keeps running after the user leaves; it must not bring them back.
        if (!sessionLoading.value && isHeadingTo('/chat') && route.params.sessionId !== sessionId) {
          void router.replace(`/chat/${encodeURIComponent(sessionId)}`)
        }
      }
      // A new chat joins the list now, or there would be no way back to it.
      if (!sessions.value.some((session) => session.id === sessionId)) void loadSessions()
      if (turn.stopping) stopTurn(turn)
    },
    onStatus: (status) => {
      if (status.phase === 'tools' && status.tools?.length) {
        // The model narrates before each tool call. That narration is progress,
        // not answer text, so it becomes a step rather than being spliced into
        // the reply (which is how answers used to acquire "…and reportingLet me
        // fetch the specific circular" run-ons).
        turn.steps.push({ tools: status.tools, note: status.note || '' })
        turn.activity = status.tools.join(' · ')
        // The narration that has already been streamed is discarded with it.
        turn.buffer = ''
        turn.answer.content = ''
      } else if (status.phase === 'thinking') {
        turn.activity = turn.steps.length ? 'Reading results' : 'Thinking'
      }
      if (shownTurn.value === turn) keepPinnedToBottom()
    },
    onToken: (content) => {
      turn.activity = 'Writing answer'
      queueStreamTokens(turn, content)
    },
    onError,
  }
}

const wait = (ms: number) => new Promise((resolve) => window.setTimeout(resolve, ms))

/** Put a turn on screen and read it to its end. */
async function runTurn(
  turn: Turn,
  read: (handlers: AnswerHandlers, signal: AbortSignal, turn: Turn) => Promise<boolean | null>,
) {
  messages.value = turn.messages
  shownTurn.value = turn
  runningTurns.value = [...runningTurns.value, turn]
  void scrollToBottom(true)

  let turnError = ''
  let busy = false
  const handlers = turnHandlers(turn, (message) => {
    turnError = message
  })
  // Retries after a lost connection, counted from the last one that worked.
  let lost = 0
  let next = () => read(handlers, turn.controller.signal, turn)
  while (!turn.stopping || !turn.saving) {
    try {
      const ended = await next()
      // False is a connection that closed early; null is an answer no longer running.
      if (ended !== false) break
      lost = 1
    } catch (error) {
      if (turn.controller.signal.aborted) break
      const status = (error as ApiError).status
      if (status || !turn.started || lost >= 8) {
        busy = status === 409
        turnError = turn.started && !status
          ? 'The connection was lost. The answer is still being written, so reload the page to see it.'
          : error instanceof Error ? error.message : 'Unable to send message.'
        break
      }
      lost += 1
    }
    turn.activity = 'Reconnecting'
    await wait(Math.min(500 * 2 ** (lost - 1), 10_000))
    next = () => followChatAnswer(turn.sessionId!, handlers, turn.controller.signal)
  }

  endTurn(turn)
  if (turn.discarded) return
  await settleTurn(turn, turnError)
  // Refused because another page is already being answered here: show that answer.
  if (busy && turn.sessionId && shownTurn.value === turn) await loadSession(turn.sessionId)
}

/** Swap a finished turn for what the server saved, if its conversation is still on
    screen. If it is not, opening it loads the saved thread anyway. */
async function settleTurn(turn: Turn, turnError: string) {
  const stopped = Boolean(turn.saving)
  if (shownTurn.value === turn) stoppedNotice.value = stopped
  // However else a turn ends, its answer is saved before this page hears of it.
  await turn.saving

  // Asked again after each wait: the reader may have moved on meanwhile.
  if (shownTurn.value === turn && !sessionLoading.value && turn.sessionId) {
    await loadSession(turn.sessionId, { silent: true })
  }

  if (shownTurn.value === turn) {
    // Nothing is in flight any more, whatever happened. A successful reconcile
    // returns fresh server rows with no pending flag; a failed one leaves the
    // local placeholder behind, and it must not keep claiming to be working.
    messages.value = messages.value
      .filter((message) => !(message.pending && message.role === 'assistant' && !message.content.trim()))
      .map((message) => (message.pending ? { ...message, pending: false } : message))
    preloadCircularCitations(messages.value)
    // Set after loadSession, which clears the banner as part of a clean load.
    if (turnError) errorMessage.value = turnError
    else if (!stopped && !errorMessage.value && messages.value.slice(-1)[0]?.role === 'user') {
      errorMessage.value = 'This answer ended before it was finished.'
    }
    keepPinnedToBottom()
  } else if (turnError) {
    const title = sessions.value.find((session) => session.id === turn.sessionId)?.title
    toast.add({
      severity: 'error',
      summary: title ? `No answer in “${title}”` : 'No answer',
      detail: turnError,
      life: 8000,
    })
  }
  void loadSessions()
}

const examplePrompts = computed(() => (hasContext.value
  ? [
    'Summarise the key obligations in the attached documents.',
    'What deadlines or reporting dates do these impose?',
    'Have any of these been amended or superseded?',
  ]
  : [
    'What are the minimum capital adequacy requirements for banks?',
    'Which circulars has BPRD issued on Basel III implementation?',
    'What is Enhanced Due Diligence and when is it required?',
  ]))

function useExamplePrompt(text: string) {
  if (sending.value) return
  composerRef.value?.clear()
  void generateMessage(text)
}

function saveEditedMessage(message: LocalMessage, draft: string) {
  // Unchanged text is sent too: the button says it regenerates, and Cancel is beside it.
  const text = draft.trim()
  if (!text) return
  confirm.require({
    message: 'Sending this message again will replace all responses after it. Continue?',
    header: 'Edit conversation history',
    icon: 'pi pi-pencil',
    rejectProps: { label: 'Cancel', severity: 'secondary', outlined: true },
    acceptProps: { label: 'Edit and regenerate' },
    accept: () => void generateMessage(text, message),
  })
}

function regenerateMessage(assistantIndex: number) {
  const userMessage = [...messages.value.slice(0, assistantIndex)]
    .reverse()
    .find((message) => message.role === 'user')
  if (!userMessage) return
  if (assistantIndex < messages.value.length - 1) {
    confirm.require({
      message: 'Regenerating this response will replace all later messages. Continue?',
      header: 'Regenerate response',
      icon: 'pi pi-refresh',
      rejectProps: { label: 'Cancel', severity: 'secondary', outlined: true },
      acceptProps: { label: 'Regenerate' },
      accept: () => void generateMessage(userMessage.content, userMessage),
    })
    return
  }
  void generateMessage(userMessage.content, userMessage)
}

function retryMessage(message: LocalMessage) {
  void generateMessage(message.content, message)
}

function retryLastTurn() {
  const message = lastUserMessage.value
  if (!message) return
  errorMessage.value = ''
  void generateMessage(message.content, message)
}

function stopGeneration() {
  const turn = shownTurn.value
  if (!turn?.running || turn.stopping) return
  turn.stopping = true
  turn.activity = 'Stopping'
  // Before the server has started it there is nothing to stop; `onSession` comes back here.
  if (turn.started) stopTurn(turn)
}

/** Leaving does not end an answer, so the server is told to. */
function stopTurn(turn: Turn) {
  if (turn.saving || !turn.sessionId) return
  turn.saving = stopChatAnswer(turn.sessionId).catch((error) => {
    toast.add({
      severity: 'error',
      summary: 'The answer may still be running',
      detail: error instanceof Error ? error.message : 'Unable to stop it.',
      life: 6000,
    })
  })
  turn.controller.abort()
}

function isUnansweredUser(index: number): boolean {
  return messages.value[index].role === 'user'
    && (!messages.value[index + 1] || messages.value[index + 1].role !== 'assistant')
}

/** Steps belong to the turn that just ran, so they render under the last answer
    of its conversation and nowhere else. Only until it is saved: a message that came
    back with `steps` renders those instead, which is the same list, named the same
    way, and outlives the page. */
function showsTurnSteps(index: number): boolean {
  return Boolean(shownTurn.value?.steps.length)
    && messages.value[index].role === 'assistant'
    && index === messages.value.length - 1
}

// The list is read again after a rename, a delete or a new answer, which can each change
// what a search should show.
watch([sessionFilter, sessions], ([, now], [, before]) => {
  window.clearTimeout(sessionSearchTimer)
  if (!sessionFilter.value.trim()) void searchSessions()
  else sessionSearchTimer = window.setTimeout(() => void searchSessions(), now === before ? 250 : 0)
})

watch(selectedCirculars, (circulars) => {
  circulars.forEach(cacheCircularCitation)
}, { immediate: true })

watch(() => route.params.sessionId, (raw) => {
  if (!route.path.startsWith('/chat')) return
  const sessionId = Array.isArray(raw) ? raw[0] : raw
  if (!sessionId) return
  const decoded = decodeURIComponent(sessionId)
  if (decoded === currentSessionId.value) {
    // Back to the one still on screen, before another had finished loading.
    if (loadingSessionId && loadingSessionId !== decoded) cancelSessionLoad()
    return
  }
  void loadSession(decoded)
})

useKeepScroll(['.session-list.is-chats', '.chat-messages'])

let initialMountDone = false

onMounted(async () => {
  // Not awaited: it probes the provider over the network, and nothing on this page has
  // to wait for the answer.
  void loadLlmStatus()
  await loadSessions()
  initialMountDone = true
  if (!isHeadingTo('/chat')) return
  const raw = route.params.sessionId
  const sessionId = Array.isArray(raw) ? raw[0] : raw
  if (sessionId) {
    await loadSession(decodeURIComponent(sessionId))
    focusComposer()
    return
  }
  if (await loadWorkspaceSessionFromQuery()) return
  await loadContextFromQuery()
  await scrollToBottom(true)
  focusComposer()
})

onActivated(async () => {
  if (!initialMountDone) return
  if (route.query.workspace) {
    await loadSessions()
    if (!isHeadingTo('/chat')) return
    if (await loadWorkspaceSessionFromQuery()) return
  }
  if (route.query.circular_ids || route.query.law_ids) {
    await loadContextFromQuery()
  } else if (currentSessionId.value && !route.params.sessionId) {
    // The sidebar links to /chat, but the open conversation is still the one on screen.
    void router.replace(`/chat/${encodeURIComponent(currentSessionId.value)}`)
  }
  // Someone who left at the latest message comes back to it, whatever arrived meanwhile.
  keepPinnedToBottom()
  focusComposer()
})

onBeforeUnmount(() => {
  window.clearInterval(elapsedTimer)
  window.clearTimeout(sessionsTimer)
  window.clearTimeout(sessionSearchTimer)
  sessionSearchController?.abort()
  runningTurns.value.forEach((turn) => {
    turn.discarded = true
    turn.controller.abort()
    window.cancelAnimationFrame(turn.frame)
  })
})
</script>
<template>
  <div class="chat-view sbp-pane-view" :class="{ 'rail-open': railOpen }">
    <aside class="chat-rail sbp-rail" aria-label="Conversations" @keydown.escape="railOpen = false">
      <div class="rail-head">
        <div class="sbp-search-field">
          <i class="pi pi-search" />
          <input v-model="sessionFilter" type="search" placeholder="Search chats" aria-label="Search conversations">
          <button v-if="sessionFilter" type="button" class="sbp-search-clear" aria-label="Clear conversation search" @click="sessionFilter = ''"><i class="pi pi-times" /></button>
        </div>
        <Button label="New" aria-label="New chat" title="Start a new chat" @click="newSession" />
      </div>

      <div
        v-for="list in sessionLists"
        v-show="list.key === 'chats' || list.groups.length"
        :key="list.key"
        class="session-list"
        :class="`is-${list.key}`"
      >
        <template v-if="list.key === 'chats'">
          <p v-if="sessionsLoading && !sessions.length" class="session-note">Loading conversations…</p>
          <p v-else-if="nothingFound" class="session-note">No conversations match “{{ sessionFilter }}”.</p>
          <p v-else-if="!list.groups.length && !sessionFilter" class="session-note">Your conversations are kept here.</p>
        </template>
        <template v-for="group in list.groups" :key="group.label">
          <h2>{{ group.label }}</h2>
          <div
            v-for="session in group.sessions"
            :key="session.id"
            class="session-item"
            :class="{ 'is-selected': session.id === currentSessionId }"
          >
            <form v-if="renamingSessionId === session.id" class="session-rename" @submit.prevent="saveSessionTitle(session.id)">
              <InputText
                v-model="renameDraft"
                size="small"
                autofocus
                maxlength="120"
                aria-label="Conversation title"
                @keydown.escape.stop="renamingSessionId = null"
              />
              <Button icon="pi pi-check" type="submit" size="small" text aria-label="Save title" />
              <Button icon="pi pi-times" type="button" size="small" text severity="secondary" aria-label="Cancel rename" @click="renamingSessionId = null" />
            </form>
            <template v-else>
              <button type="button" class="session-open" :aria-current="session.id === currentSessionId ? 'true' : undefined" @click="openSession(session)">
                <span class="session-name">{{ session.title || 'New chat' }}</span>
                <span class="session-sub">
                  <template v-if="isAnswering(session)"><i class="pi pi-spin pi-spinner" /> Answering</template>
                  <template v-else-if="isWorkspaceSession(session)">
                    {{ session.pinned_count ? `${session.pinned_count.toLocaleString()} pinned circular${session.pinned_count === 1 ? '' : 's'}` : 'No pinned circulars' }}
                  </template>
                  <template v-else>{{ sessionDate(session) }}</template>
                </span>
                <span v-if="session.snippet" class="session-sub session-snippet">{{ session.snippet }}</span>
              </button>
              <Button
                class="session-more"
                icon="pi pi-ellipsis-h"
                text
                size="small"
                severity="secondary"
                :aria-label="`Actions for ${session.title || 'this conversation'}`"
                aria-haspopup="true"
                aria-controls="session-actions-menu"
                @click="openSessionMenu($event, session)"
              />
            </template>
          </div>
        </template>
        <button
          v-if="list.key === 'chats' && hasOlderSessions"
          type="button"
          class="session-older"
          :disabled="sessionsLoading"
          @click="showOlderSessions"
        >{{ sessionsLoading ? 'Loading…' : 'Show older conversations' }}</button>
      </div>

      <Menu id="session-actions-menu" ref="sessionMenu" :model="sessionMenuItems" popup />
    </aside>
    <button v-if="railOpen" type="button" class="rail-backdrop" aria-label="Hide conversations" @click="railOpen = false" />

    <section class="chat-pane" aria-label="Chat">
      <!-- Where the conversations are out of sight, this says which one is open. -->
      <header class="chat-topbar">
        <Button icon="pi pi-bars" text severity="secondary" aria-label="Show conversations" :aria-expanded="railOpen" @click="railOpen = true" />
        <strong>{{ activeSession?.title || 'New chat' }}</strong>
        <Button
          v-if="activeSession && messages.length"
          icon="pi pi-download"
          text
          severity="secondary"
          aria-label="Export conversation as Markdown"
          title="Export conversation as Markdown"
          @click="downloadSession(activeSession)"
        />
        <Button icon="pi pi-plus" text severity="secondary" aria-label="New chat" title="New chat" @click="newSession" />
      </header>

      <div class="chat-thread">
        <div
          ref="messagesEl"
          class="chat-messages"
          role="log"
          aria-live="polite"
          aria-label="Conversation"
          @scroll.passive="updatePinnedState"
        >
          <div v-if="sessionLoading" class="preview-loading compact-loading">
            <ProgressSpinner aria-label="Loading conversation" />
            <span>Loading conversation</span>
          </div>

          <div v-else-if="!messages.length" class="chat-start">
            <h1>Ask about SBP circulars and laws</h1>
            <p>
              {{ hasContext
                ? `The ${activeSessionIsWorkspace ? 'circulars pinned in this workspace' : 'attached documents'} are searched first.`
                : 'Answers come from every circular, law and regulation here, and link to what they cite.' }}
            </p>
            <ul>
              <li v-for="prompt in examplePrompts" :key="prompt">
                <button type="button" :disabled="sending" @click="useExamplePrompt(prompt)">
                  <span>{{ prompt }}</span>
                  <i class="pi pi-arrow-right" />
                </button>
              </li>
            </ul>
          </div>

          <template v-else>
            <ChatMessageItem
              v-for="(message, index) in messages"
              :key="message.renderKey || message.id"
              :message="message"
              :session-id="currentSessionId"
              :sending="sending"
              :editing="editingMessageId === message.id"
              :unanswered="isUnansweredUser(index)"
              :live-steps="message.pending || showsTurnSteps(index) ? shownTurn?.steps : undefined"
              :activity="message.pending ? shownTurn?.activity || 'Working' : ''"
              :elapsed="message.pending ? elapsedLabel : ''"
              :render-markdown="renderMarkdown"
              :normalize-citations="normalizeCitationTokens"
              @copy="copyMessage(message)"
              @download="downloadMessage(message)"
              @edit="editingMessageId = message.id"
              @cancel-edit="editingMessageId = null"
              @save-edit="saveEditedMessage(message, $event)"
              @regenerate="regenerateMessage(index)"
              @delete="confirmDeleteMessage(message)"
              @retry="retryMessage(message)"
              @citation-click="handleCitationClick"
              @grown="keepPinnedToBottom"
            />

            <!-- Failures belong next to the turn that failed, not pinned above the
                 whole thread where they outlive the problem. -->
            <div v-if="errorMessage" class="turn-error" role="alert">
              <i class="pi pi-exclamation-triangle" />
              <p>{{ errorMessage }}</p>
              <Button v-if="lastUserMessage && !sending" label="Retry" size="small" text @click="retryLastTurn" />
              <Button icon="pi pi-times" text size="small" severity="secondary" aria-label="Dismiss error" @click="errorMessage = ''" />
            </div>

            <p v-else-if="stoppedNotice && !sending" class="turn-stopped">
              Stopped. Anything already written was kept.
            </p>
          </template>
        </div>

        <Transition name="jump-fade">
          <button v-if="!pinnedToBottom && messages.length" type="button" class="jump-latest" @click="scrollToBottom(true, true)">
            <i class="pi pi-arrow-down" />
            <span>Jump to latest</span>
          </button>
        </Transition>
      </div>

      <div v-if="needsProviderKey" class="chat-key-notice" role="status">
        <p><strong>Add your AI provider key to start chatting.</strong> Each account answers with its own key.</p>
        <Button label="Open settings" size="small" outlined @click="router.push('/settings')" />
      </div>

      <ChatComposer
        ref="composerRef"
        :sending="sending"
        :loading="sessionLoading"
        :placeholder="messages.length ? 'Ask a follow-up' : 'Ask a question'"
        @send="generateMessage($event)"
        @stop="stopGeneration"
      >
        <ChatScope
          :attached="attachments"
          :is-workspace="activeSessionIsWorkspace"
          @add-circular="addContext"
          @add-law="addLaw"
          @remove="removeContext"
          @clear="clearContext"
        />
      </ChatComposer>
    </section>
  </div>
  <PdfPreviewDialog
    v-if="selectedAttachment"
    v-model:visible="attachmentDialogVisible"
    :title="selectedAttachment.filename"
    :document-id="selectedAttachment.id"
    :page="attachmentPage"
  />
</template>

<style scoped>
.chat-view {
  --sbp-rail-width: 18.75rem;
  /* Anchors the narrow-screen drawer. */
  position: relative;
  background: var(--sbp-bg);
}

/* ---- Conversations ---- */
.chat-rail {
  gap: 0;
  padding: 0;
  overflow: hidden;
}

.rail-head {
  display: flex;
  flex: 0 0 auto;
  gap: 0.5rem;
  padding: 0.85rem 0.85rem 0.5rem;
}

.rail-head .sbp-search-field {
  flex: 1 1 auto;
  min-height: 2.5rem;
}

.rail-head .p-button {
  flex: 0 0 auto;
}

.session-list {
  flex: 1 1 auto;
  min-height: 0;
  padding: 0 0.85rem 0.85rem;
  overflow: auto;
  scrollbar-width: thin;
  scrollbar-color: color-mix(in srgb, var(--sbp-muted) 45%, transparent) transparent;
}

.session-list.is-workspaces {
  flex: 0 0 auto;
  max-height: 38%;
  border-top: 1px solid var(--sbp-border);
}

.session-list h2,
.session-note {
  margin: 0;
  padding: 0.75rem 0.8rem 0.2rem;
  color: var(--sbp-muted);
  font-size: var(--sbp-fs-meta);
  font-weight: 400;
  letter-spacing: 0;
}

.session-item {
  position: relative;
  border-radius: 0.6rem;
}

.session-item:hover {
  background: color-mix(in srgb, var(--sbp-green) 9%, var(--sbp-bg));
}

.session-item.is-selected {
  background: var(--sbp-surface);
  box-shadow: var(--sbp-shadow-paper);
}

.session-open {
  display: block;
  width: 100%;
  padding: 0.55rem 2.5rem 0.55rem 0.8rem;
  border: 0;
  border-radius: inherit;
  color: var(--sbp-text);
  background: none;
  font: inherit;
  line-height: 1.4;
  text-align: left;
  cursor: pointer;
}

.session-open:focus-visible {
  outline: 2px solid var(--sbp-green-text);
  outline-offset: -2px;
}

.session-name,
.session-snippet {
  display: -webkit-box;
  overflow: hidden;
  -webkit-box-orient: vertical;
  -webkit-line-clamp: 2;
  overflow-wrap: anywhere;
}

.session-name {
  font-size: var(--sbp-fs-sm);
}

.is-selected .session-name {
  font-weight: 600;
}

.session-sub {
  color: var(--sbp-muted);
  font-size: var(--sbp-fs-meta);
}

.session-sub i {
  font-size: 0.75rem;
}

.session-more {
  position: absolute;
  top: 0.4rem;
  right: 0.3rem;
}

@media (hover: hover) {
  .session-item:not(:hover, :focus-within, .is-selected) .session-more {
    opacity: 0;
  }
}

.session-rename {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto auto;
  gap: 0.2rem;
  align-items: center;
  padding: 0.4rem;
}

.session-rename .p-inputtext {
  min-width: 0;
}

.session-older {
  width: 100%;
  min-height: 2.5rem;
  margin-top: 0.4rem;
  border: 0;
  border-radius: 0.6rem;
  color: var(--sbp-green-text);
  background: none;
  font: inherit;
  font-size: var(--sbp-fs-sm);
  cursor: pointer;
}

.session-older:hover:enabled {
  background: color-mix(in srgb, var(--sbp-green) 9%, var(--sbp-bg));
}

.rail-backdrop,
.chat-topbar {
  display: none;
}

/* ---- Conversation ---- */
.chat-pane {
  display: flex;
  flex-direction: column;
  min-width: 0;
  min-height: 0;
  overflow: hidden;
  background: var(--sbp-bg);
}

.chat-thread {
  position: relative;
  display: flex;
  flex: 1 1 auto;
  min-height: 0;
}

.chat-messages {
  display: grid;
  flex: 1 1 auto;
  grid-template-columns: minmax(0, 51rem);
  align-content: start;
  justify-content: center;
  gap: 1rem;
  min-width: 0;
  min-height: 0;
  padding: 1.5rem;
  overflow: auto;
  overscroll-behavior: contain;
  /* Both edges, so the thread lines up with the question box under it. */
  scrollbar-gutter: stable both-edges;
  scrollbar-width: thin;
  scrollbar-color: color-mix(in srgb, var(--sbp-muted) 45%, transparent) transparent;
  /* The composer grows with its text, and without this each keystroke re-measured the
     whole thread. Flex sizes this box, so it needs nothing from its contents. */
  contain: strict;
}

.chat-start {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 0.6rem;
  width: 100%;
  max-width: 40rem;
  margin: min(12vh, 7rem) auto 0;
}

.chat-start h1 {
  margin: 0;
  font-family: var(--sbp-font-serif);
  font-size: 1.75rem;
  font-weight: 600;
  line-height: 1.2;
}

.chat-start p {
  margin: 0;
  color: var(--sbp-muted);
  line-height: 1.5;
}

.chat-start ul {
  margin: 0.75rem 0 0;
  padding: 0;
  border-radius: 0.75rem;
  background: var(--sbp-surface);
  box-shadow: var(--sbp-shadow-paper);
  overflow: hidden;
  list-style: none;
}

.chat-start li + li {
  border-top: 1px solid var(--sbp-border);
}

.chat-start li button {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 1rem;
  width: 100%;
  min-height: 3rem;
  padding: 0.75rem 1.1rem;
  border: 0;
  color: inherit;
  background: none;
  font: inherit;
  text-align: left;
  cursor: pointer;
}

.chat-start li button:hover:enabled {
  background: var(--sbp-subtle);
}

.chat-start li button:focus-visible {
  outline: 2px solid var(--sbp-green-text);
  outline-offset: -2px;
}

.chat-start li i {
  color: var(--sbp-green-text);
  font-size: var(--sbp-fs-sm);
}

/* Autoscroll yields to a reader who has scrolled up; this is how they get back. */
.jump-latest {
  position: absolute;
  bottom: 0.75rem;
  left: 50%;
  z-index: 3;
  display: inline-flex;
  align-items: center;
  gap: 0.4rem;
  min-height: 2.25rem;
  padding: 0 0.9rem;
  border: 1px solid var(--sbp-border);
  border-radius: var(--sbp-radius-pill);
  color: var(--sbp-text);
  background: var(--sbp-surface);
  box-shadow: var(--sbp-shadow-paper);
  font: inherit;
  font-size: var(--sbp-fs-sm);
  transform: translateX(-50%);
  cursor: pointer;
}

.jump-fade-enter-active,
.jump-fade-leave-active {
  transition: opacity 0.15s ease;
}

.jump-fade-enter-from,
.jump-fade-leave-to {
  opacity: 0;
}

.turn-error,
.chat-key-notice {
  display: flex;
  align-items: center;
  gap: 0.6rem;
  border-radius: 0.75rem;
}

.turn-error {
  padding: 0.6rem 0.6rem 0.6rem 1rem;
  background: color-mix(in srgb, var(--sbp-danger) 9%, var(--sbp-surface));
}

.turn-error > i {
  color: var(--sbp-danger);
}

.turn-error p,
.chat-key-notice p {
  flex: 1 1 auto;
  margin: 0;
  line-height: 1.45;
}

.turn-error .p-button,
.chat-key-notice .p-button {
  flex: 0 0 auto;
}

.turn-stopped {
  margin: 0;
  color: var(--sbp-muted);
  font-size: var(--sbp-fs-sm);
}

/* Above the question box rather than in the empty state: an account can lose its key in the
   middle of a conversation. */
.chat-key-notice {
  width: min(51rem, 100% - 3rem);
  margin: 0 auto 0.75rem;
  padding: 0.65rem 0.75rem 0.65rem 1.1rem;
  background: color-mix(in srgb, var(--sbp-warning) 12%, var(--sbp-surface));
  font-size: var(--sbp-fs-sm);
}

/* ---- Narrow: the conversations become a drawer ----
   Stacked above the conversation, as the other lists are, they would leave it a third of
   the screen. */
@media (max-width: 960px) {
  .chat-view.sbp-pane-view {
    grid-template-columns: minmax(0, 1fr);
    grid-template-rows: minmax(0, 1fr);
  }

  .chat-rail {
    position: absolute;
    inset: 0 auto 0 0;
    z-index: 20;
    width: min(20rem, 86vw);
    border-right: 1px solid var(--sbp-border);
    border-bottom: 0;
    visibility: hidden;
    transform: translateX(-102%);
    transition: transform 0.2s ease, visibility 0s linear 0.2s;
  }

  .rail-open .chat-rail {
    visibility: visible;
    transform: none;
    transition: transform 0.2s ease, visibility 0s;
  }

  .rail-backdrop {
    position: absolute;
    inset: 0;
    z-index: 19;
    display: block;
    border: 0;
    background: rgb(20 33 27 / 0.42);
  }

  .chat-topbar {
    display: flex;
    flex: 0 0 auto;
    align-items: center;
    gap: 0.25rem;
    padding: 0.35rem 0.6rem;
    border-bottom: 1px solid var(--sbp-border);
    background: var(--sbp-surface);
  }

  .chat-topbar strong {
    flex: 1 1 auto;
    overflow: hidden;
    font-weight: 600;
    text-overflow: ellipsis;
    white-space: nowrap;
  }
}

@media (max-width: 768px) and (min-height: 480px) {
  .chat-messages {
    padding: 1rem 0.75rem;
  }

  .chat-start {
    margin-top: 1rem;
    padding-inline: 0.25rem;
  }

  .chat-key-notice {
    width: calc(100% - 1.5rem);
  }

  .jump-latest,
  .session-older,
  .chat-topbar .p-button,
  .rail-head .p-button,
  .session-more,
  .turn-error .p-button,
  .chat-key-notice .p-button {
    min-width: 2.75rem;
    min-height: 2.75rem;
  }
}

@media (prefers-reduced-motion: reduce) {
  .chat-rail {
    transition: none;
  }
}
</style>
