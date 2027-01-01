<script setup lang="ts">
import { displayTitle } from '@/lib/displayTitle'
import { formatDate, formatTime } from '@/lib/formatDate'
import { lawName, lawTypeLabel } from '@/lib/lawName'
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
import CircularResultContent from '@/components/CircularResultContent.vue'
import {
  buildDocumentContentUrl,
  deleteChatSession,
  downloadChatSessionMarkdown,
  getChatSession,
  getChatSessions,
  getCircularDetail,
  getCircularSearch,
  getLawDetail,
  getLaws,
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
const searchResults = ref<CircularSummary[]>([])
const lawResults = ref<LawSummary[]>([])
const currentSessionId = ref<string | null>(null)
const contextQuery = ref('')
const sessionFilter = ref('')
/** What a search of every conversation found; null until it has answered. */
const foundSessions = ref<ChatSession[] | null>(null)
const SESSION_PAGE = 50
const sessionLimit = ref(SESSION_PAGE)
/** The conversation on screen, which may be older than the list reaches. */
const openedSession = ref<ChatSession | null>(null)
const sessionsLoading = ref(false)
const sessionLoading = ref(false)
const searchLoading = ref(false)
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

let searchTimer: number | undefined
let contextSearchController: AbortController | null = null
let sessionSearchTimer: number | undefined
let sessionSearchController: AbortController | null = null
let sessionLoadEpoch = 0
let loadingSessionId: string | null = null
/** Laws first, as there are few of them, unless a circular's number is being typed. */
const resultKinds = computed(() => (
  /\bcircular|\bno\b|\d\s+of\s+\d{2}/i.test(contextQuery.value) ? ['circulars', 'laws'] : ['laws', 'circulars']
))

/** What the chips show: every attached document, of either kind. */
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
const contextModeLabel = computed(() => {
  if (activeSessionIsWorkspace.value) return `${selectedCirculars.value.length} workspace pins`
  return hasContext.value ? `${attachments.value.length} attached` : 'Whole corpus'
})
const contextModeHint = computed(() =>
  hasContext.value
    ? 'Answers are restricted to the attached documents first, then the wider index.'
    : 'Answers search every circular and the laws & regulations. Attach documents to narrow the scope.',
)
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

function sessionIconClass(session: ChatSession): string {
  if (!isWorkspaceSession(session)) return 'pi-comments'
  return session.is_default_workspace ? 'pi-home' : 'pi-folder'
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

/** Workspaces first, then chats bucketed by recency — the rail was one flat list
    where a workspace and a week-old thread looked identical. */
const sessionGroups = computed(() => {
  const needle = sessionFilter.value.trim().toLowerCase()
  const visible = needle
    ? foundSessions.value
      ?? sessions.value.filter((session) => (session.title || 'New chat').toLowerCase().includes(needle))
    : sessions.value

  const groups: { label: string; sessions: ChatSession[] }[] = []
  const push = (label: string, session: ChatSession) => {
    const existing = groups.find((group) => group.label === label)
    if (existing) existing.sessions.push(session)
    else groups.push({ label, sessions: [session] })
  }

  for (const session of visible) {
    push(isWorkspaceSession(session) ? 'Workspaces' : chatGroupLabel(session), session)
  }
  return groups
})

const visibleSessionCount = computed(() =>
  sessionGroups.value.reduce((total, group) => total + group.sessions.length, 0),
)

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

function clearContextSearch() {
  contextQuery.value = ''
  searchResults.value = []
  lawResults.value = []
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
  clearContextSearch()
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
    openedSession.value = data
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
    clearContextSearch()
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

async function searchDocuments() {
  contextSearchController?.abort()
  const query = contextQuery.value.trim()
  if (activeSessionIsWorkspace.value || query.length < 2) {
    searchResults.value = []
    lawResults.value = []
    searchLoading.value = false
    return
  }

  const controller = new AbortController()
  contextSearchController = controller
  searchLoading.value = true

  // Each on its own: one failing is no reason to hide what the other found.
  const [circulars, laws] = await Promise.allSettled([
    getCircularSearch({ q: query, page: 1, per_page: 8 }, controller.signal),
    getLaws({ q: query, per_page: 3 }, controller.signal),
  ])
  if (controller !== contextSearchController) return
  searchResults.value = circulars.status === 'fulfilled' ? circulars.value.items : []
  // A listing row that is a circular is found as the circular.
  lawResults.value = laws.status === 'fulfilled' ? laws.value.items.filter((law) => !law.circular_id) : []
  searchLoading.value = false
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

watch(contextQuery, () => {
  if (searchTimer) {
    window.clearTimeout(searchTimer)
  }
  searchTimer = window.setTimeout(() => {
    void searchDocuments()
  }, 250)
})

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

useKeepScroll(['.chat-rail', '.chat-messages'])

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
  window.clearTimeout(searchTimer)
  window.clearTimeout(sessionsTimer)
  window.clearTimeout(sessionSearchTimer)
  contextSearchController?.abort()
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
    <aside class="chat-rail sbp-rail">
      <header class="sbp-rail-head">
        <span class="sbp-rail-title">Conversations</span>
        <span class="sbp-rail-count">{{ visibleSessionCount || '—' }}</span>
      </header>

      <Button
        label="New chat"
        icon="pi pi-plus"
        size="small"
        fluid
        outlined
        @click="newSession"
      />

      <div v-if="sessions.length > 6 || sessionFilter" class="sbp-search-field rail-search-field">
        <i class="pi pi-search" />
        <input
          v-model="sessionFilter"
          type="search"
          placeholder="Search conversations"
          aria-label="Search conversations"
        >
        <button
          v-if="sessionFilter"
          type="button"
          class="sbp-search-clear"
          aria-label="Clear conversation search"
          @click="sessionFilter = ''"
        ><i class="pi pi-times" /></button>
      </div>

      <p v-if="sessionsLoading && !sessions.length" class="sbp-note">Loading sessions…</p>
      <p v-else-if="!sessions.length" class="sbp-note">No saved chat sessions.</p>
      <p v-else-if="!visibleSessionCount" class="sbp-note">No conversations match “{{ sessionFilter }}”.</p>

      <div v-else class="session-list">
        <template v-for="group in sessionGroups" :key="group.label">
          <p class="session-group-label">{{ group.label }}</p>
          <div
            v-for="session in group.sessions"
            :key="session.id"
            class="session-item"
            :class="{ 'is-selected': session.id === currentSessionId, workspace: isWorkspaceSession(session) }"
          >
            <form
              v-if="renamingSessionId === session.id"
              class="session-rename"
              @submit.prevent="saveSessionTitle(session.id)"
            >
              <InputText
                v-model="renameDraft"
                size="small"
                autofocus
                maxlength="120"
                aria-label="Session title"
                @keydown.escape="renamingSessionId = null"
              />
              <Button icon="pi pi-check" type="submit" size="small" text rounded aria-label="Save session title" />
              <Button icon="pi pi-times" type="button" size="small" text rounded severity="secondary" aria-label="Cancel rename" @click="renamingSessionId = null" />
            </form>
            <template v-else>
              <button
                type="button"
                class="sbp-row session-open"
                :aria-current="session.id === currentSessionId ? 'true' : undefined"
                @click="openSession(session)"
              >
                <span class="sbp-row-title session-name">
                  <i class="pi" :class="isAnswering(session) ? 'pi-spin pi-spinner' : sessionIconClass(session)" />
                  <span>{{ session.title || 'New chat' }}</span>
                </span>
                <span class="sbp-row-sub">
                  <template v-if="isAnswering(session)">Thinking…</template>
                  <template v-else-if="isWorkspaceSession(session)">
                    {{ (session.pinned_count || 0).toLocaleString() }} pinned
                  </template>
                  <template v-else>
                    {{ sessionDate(session) }}
                  </template>
                </span>
                <span v-if="session.snippet" class="sbp-row-sub session-snippet">{{ session.snippet }}</span>
              </button>
              <div class="session-item-actions">
                <Button
                  icon="pi pi-ellipsis-h"
                  text
                  rounded
                  size="small"
                  severity="secondary"
                  :aria-label="`Actions for ${session.title || 'this conversation'}`"
                  aria-haspopup="true"
                  aria-controls="session-actions-menu"
                  @click="openSessionMenu($event, session)"
                />
              </div>
            </template>
          </div>
        </template>
        <button
          v-if="hasOlderSessions"
          type="button"
          class="session-older"
          :disabled="sessionsLoading"
          @click="showOlderSessions"
        >{{ sessionsLoading ? 'Loading…' : 'Show older conversations' }}</button>
      </div>

      <Menu id="session-actions-menu" ref="sessionMenu" :model="sessionMenuItems" popup />
    </aside>

    <section class="chat-pane">
      <!-- Context strip: the same role the search-controls bar plays on Circulars. -->
      <header class="chat-context-bar">
        <div class="context-header">
          <Button
            class="rail-toggle"
            :icon="railOpen ? 'pi pi-times' : 'pi pi-bars'"
            text
            rounded
            size="small"
            severity="secondary"
            :aria-label="railOpen ? 'Hide conversations' : 'Show conversations'"
            :aria-expanded="railOpen"
            @click="railOpen = !railOpen"
          />
          <span class="sbp-badge" :class="{ 'is-accent': hasContext }" :title="contextModeHint">
            {{ contextModeLabel }}
          </span>

          <div v-if="activeSessionIsWorkspace" class="workspace-context-note">
            <i class="pi pi-thumbtack" />
            <span>Pins follow the workspace</span>
          </div>

          <div v-else class="sbp-search-field context-search-field">
            <i class="pi pi-search" />
            <input
              v-model="contextQuery"
              type="search"
              placeholder="Attach circulars or laws for a narrower answer"
              aria-label="Search circulars and laws to attach as context"
            >
            <button
              v-if="contextQuery"
              type="button"
              class="sbp-search-clear"
              aria-label="Clear context search"
              @click="clearContextSearch"
            ><i class="pi pi-times" /></button>
          </div>

          <!-- Session-level twin of the per-message download; also reachable here when
               the conversations rail is collapsed. -->
          <Button
            v-if="activeSession && messages.length"
            class="context-export"
            icon="pi pi-download"
            text
            rounded
            size="small"
            severity="secondary"
            aria-label="Export conversation as markdown"
            title="Export conversation as Markdown"
            @click="downloadSession(activeSession)"
          />
        </div>

        <div v-if="hasContext" class="context-chip-list">
          <RouterLink
            v-for="attached in attachments"
            :key="attached.id"
            class="context-chip"
            :to="attached.to"
            :title="attached.title"
          >
            <span>{{ attached.label }}</span>
            <button
              v-if="!activeSessionIsWorkspace"
              type="button"
              :aria-label="`Remove ${attached.title}`"
              @click.prevent.stop="removeContext(attached.id)"
            >
              <i class="pi pi-times" />
            </button>
          </RouterLink>
          <button
            v-if="!activeSessionIsWorkspace && attachments.length > 1"
            type="button"
            class="context-clear-all"
            @click="clearContext"
          >Clear all</button>
        </div>

        <div v-if="searchLoading" class="context-search-state">
          <i class="pi pi-spin pi-spinner" />
          <span>Searching circulars and laws</span>
        </div>

        <div
          v-else-if="!activeSessionIsWorkspace && (searchResults.length || lawResults.length)"
          class="context-results"
        >
          <template v-for="kind in resultKinds" :key="kind">
            <template v-if="kind === 'laws' && lawResults.length">
              <p class="context-results-label">Laws &amp; regulations</p>
              <button
                v-for="law in lawResults"
                :key="law.id"
                type="button"
                class="circular-result-item"
                :class="{ 'is-attached': isSelected(law.id) }"
                :disabled="isSelected(law.id)"
                @click="addLaw(law)"
              >
                <span class="result-select result-action-icon">
                  <i class="pi" :class="isSelected(law.id) ? 'pi-check' : 'pi-plus'" />
                </span>
                <span class="result-content">
                  <strong>{{ lawName(law) }}</strong>
                  <span class="result-topline">
                    <span class="result-reference">
                      {{ law.parent_title ? displayTitle(law.parent_title) : lawTypeLabel(law.doc_type) }}
                    </span>
                  </span>
                </span>
              </button>
            </template>
            <template v-else-if="kind === 'circulars' && searchResults.length">
              <p class="context-results-label">Circulars</p>
              <button
                v-for="result in searchResults"
                :key="result.id"
                type="button"
                class="circular-result-item"
                :class="{ 'is-attached': isSelected(result.id) }"
                :disabled="isSelected(result.id)"
                @click="addContext(result)"
              >
                <span class="result-select result-action-icon">
                  <i class="pi" :class="isSelected(result.id) ? 'pi-check' : 'pi-plus'" />
                </span>
                <CircularResultContent :circular="result" />
              </button>
            </template>
          </template>
        </div>
      </header>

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

        <div v-else-if="!messages.length" class="chat-empty-state">
          <span class="chat-empty-icon"><i class="pi pi-comments" /></span>
          <h2>Ask SBPEye about SBP circulars and laws</h2>
          <p>
            {{ hasContext
              ? 'Your attached documents are searched first. Ask a question, or try one of these:'
              : 'Answers search every circular and the laws & regulations. Attach documents above to narrow the scope, or try one of these:' }}
          </p>
          <div class="chat-empty-prompts">
            <button
              v-for="prompt in examplePrompts"
              :key="prompt"
              type="button"
              class="chat-empty-prompt"
              :disabled="sending"
              @click="useExamplePrompt(prompt)"
            >
              <i class="pi pi-arrow-right" />
              <span>{{ prompt }}</span>
            </button>
          </div>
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
          />

          <!-- Failures belong next to the turn that failed, not pinned above the
               whole thread where they outlive the problem. -->
          <div v-if="errorMessage" class="turn-error" role="alert">
            <i class="pi pi-exclamation-triangle" />
            <div class="turn-error-body">
              <p>{{ errorMessage }}</p>
              <Button
                v-if="lastUserMessage && !sending"
                label="Retry"
                icon="pi pi-refresh"
                size="small"
                text
                @click="retryLastTurn"
              />
            </div>
            <Button
              icon="pi pi-times"
              text
              rounded
              size="small"
              severity="secondary"
              aria-label="Dismiss error"
              @click="errorMessage = ''"
            />
          </div>

          <p v-else-if="stoppedNotice && !sending" class="turn-stopped">
            Generation stopped. Anything already written was kept.
          </p>
        </template>
      </div>

      <Transition name="jump-fade">
        <button
          v-if="!pinnedToBottom && messages.length"
          type="button"
          class="jump-latest"
          @click="scrollToBottom(true, true)"
        >
          <i class="pi pi-arrow-down" />
          <span>Jump to latest</span>
        </button>
      </Transition>

      <div v-if="needsProviderKey" class="chat-key-notice" role="status">
        <i class="pi pi-key" aria-hidden="true" />
        <div class="chat-key-notice-text">
          <strong>Add your AI provider key to start chatting</strong>
          <p>Every account on this deployment answers with its own credentials, so chat stays quiet until yours are saved.</p>
        </div>
        <Button
          label="Open settings"
          icon="pi pi-cog"
          size="small"
          outlined
          @click="router.push('/settings')"
        />
      </div>

      <ChatComposer
        ref="composerRef"
        :sending="sending"
        :loading="sessionLoading"
        :placeholder="hasContext ? 'Ask about the attached documents' : 'Ask about SBP circulars and regulations'"
        @send="generateMessage($event)"
        @stop="stopGeneration"
      />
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
