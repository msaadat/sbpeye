import { TtlLruCache } from './apiCache'

const FIVE_MINUTES = 5 * 60 * 1000
const TEN_MINUTES = 10 * 60 * 1000

const circularDetailCache = new TtlLruCache<CircularDetail>(40, FIVE_MINUTES)
const circularSourceCache = new TtlLruCache<CircularSourceContent>(30, TEN_MINUTES)
const lawDetailCache = new TtlLruCache<LawDetail>(40, FIVE_MINUTES)
const lawTextCache = new TtlLruCache<string>(8, FIVE_MINUTES)
const departmentsCache = new TtlLruCache<DepartmentCount[]>(1, FIVE_MINUTES)
const tagsCache = new TtlLruCache<TagCount[]>(1, FIVE_MINUTES)
const lawTypesCache = new TtlLruCache<LawTypeCount[]>(1, FIVE_MINUTES)
const mostCitedLawsCache = new TtlLruCache<MostCitedLaw[]>(4, FIVE_MINUTES)
const ecoDataEntriesCache = new TtlLruCache<EcoDataEntry[]>(1, FIVE_MINUTES)

export function invalidateCircularCache(id: string): void {
  circularDetailCache.delete(id)
  circularSourceCache.delete(id)
}

export function invalidateLawCache(id: string): void {
  lawDetailCache.delete(id)
}

export function clearCorpusCaches(): void {
  circularDetailCache.clear()
  circularSourceCache.clear()
  lawDetailCache.clear()
  lawTextCache.clear()
  departmentsCache.clear()
  tagsCache.clear()
  lawTypesCache.clear()
  mostCitedLawsCache.clear()
}

/**
 * Warm the cache for a circular the user may open next.
 *
 * Hover warms the detail alone. The letter comes from sbp.org.pk when it is not on disk, and
 * a run of those holds every connection the browser allows this host, so the click that
 * follows queues behind them.
 */
export function prefetchCircular(id: string, options: { withSource?: boolean } = {}): void {
  if (!id) return
  if (!circularDetailCache.hasFresh(id)) {
    void getCircularDetail(id).catch(() => {})
  }
  if (options.withSource && !circularSourceCache.hasFresh(id)) {
    void getCircularSource(id).catch(() => {})
  }
}

export function prefetchLaw(id: string): void {
  if (!id || lawDetailCache.hasFresh(id)) return
  void getLawDetail(id).catch(() => {})
}

export interface IdentityMapping { old_id: string; new_id: string; reference: string; url: string; conflicts: string[] }
export interface IdentityMaintenance {
  status: string; maintenance: boolean; busy: boolean; can_cancel: boolean; can_apply: boolean;
  apply_started?: boolean; phase?: string; error?: string; manifest_hash?: string; backup_directory?: string;
  mappings: IdentityMapping[]; conflicts: Array<{ old_id: string; reasons: string[] }>; drift_count: number;
  operation?: 'remove_legacy' | 'migrate' | null; removed_count?: number;
  removal_hash?: string; removal_count: number; removal_attachment_count: number; can_remove: boolean;
  removal_conflicts: Array<{ old_id: string; reasons: string[] }>;
}
export interface IdentityRecord {
  circular: Record<string, unknown>; attachments: Array<{ id: string; filename: string; original_url: string; content_text?: string }>;
  dependencies: unknown[]; app_dependencies: unknown[]; cached_html: string | null; review: Record<string, unknown>;
}
export const getIdentityMaintenance = () => requestJson<IdentityMaintenance>('/circulars/mirror/identity')
export const getIdentityRecord = (id: string) => requestJson<IdentityRecord>(`/circulars/mirror/identity/records/${encodeURIComponent(id)}`)
export const identityAction = (action: string, body: unknown = {}) => requestJson<IdentityMaintenance>(`/circulars/mirror/identity/${action}`, {
  method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
})

export interface ApiErrorPayload {
  error?: string
  message?: string
  detail?: string
  [key: string]: unknown
}

export interface ApiError extends Error {
  status: number
  payload?: ApiErrorPayload
}

export interface SbpNewsItem {
  title: string
  url: string
}

export interface SbpNewsResponse {
  press_releases: SbpNewsItem[]
  whats_new: SbpNewsItem[]
  error?: string
}

export interface AppStatus {
  sync_status?: string
  live_status?: string
  sync?: CircularSyncStatus
  total_circulars?: number
  department_count?: number
  indexed_today?: number
  vector_db_state?: string
  last_sync_display?: string
  last_sync?: string
  last_sync_dt?: string | null
  last_sync_raw?: string | null
  remote_check_status?: RemoteCircularCheckStatus
  remote_checked_at?: string | null
  remote_new_count?: number | null
  remote_newest?: RemoteCircularNewest | null
  remote_error?: string | null
}

export type RemoteCircularCheckStatus = 'checking' | 'fresh' | 'new_available' | 'error'

export interface RemoteCircularNewest {
  id?: string
  title: string
  reference?: string | null
  department?: string | null
  date?: string | null
  url?: string | null
}

export interface CircularSyncStatus {
  job_id?: string | null
  status: string
  live_status?: string
  running: boolean
  started_at?: string | null
  completed_at?: string | null
  last_sync_display?: string | null
  last_sync?: string | null
  last_sync_dt?: string | null
  last_sync_raw?: string | null
  error?: string | null
  parameters?: Record<string, unknown>
  processed_count?: number | null
  skipped_count?: number | null
  error_count?: number | null
  generation?: {
    completed: number
    skipped: number
    errors: number
    error_details: string[]
  } | null
  remote_check_status?: RemoteCircularCheckStatus
  remote_checked_at?: string | null
  remote_new_count?: number | null
  remote_newest?: RemoteCircularNewest | null
  remote_error?: string | null
}

export type CircularSyncFeature = 'summary' | 'tags' | 'checklist' | 'relationships' | 'entities' | 'consolidation'

export interface CircularSyncRequest {
  departments?: string | string[] | null
  years?: string | string[] | null
  limit?: number
  skip_llm?: boolean
  verbose?: boolean
  force_fetch?: boolean
  force_download?: boolean
  include_attachments?: boolean
  workers?: number
  full_listing?: boolean
  /** Also fetch what the last full check found missing. */
  include_gaps?: boolean
  llm_features?: CircularSyncFeature[]
}

export type LlmStatusState =
  | 'online'
  | 'not_configured'
  | 'rate_limited'
  | 'auth_error'
  | 'not_found'
  | 'offline'
  | 'server_error'
  | 'error'

export interface LlmStatus {
  available: boolean
  state: LlmStatusState
  detail: string
  provider?: string | null
  model?: string | null
  error?: string
}

export interface PaginatedResponse<T> {
  items: T[]
  total: number
  page: number
  per_page: number
  total_pages: number
}

export interface CircularSummary {
  id: string
  title: string
  department?: string | null
  reference?: string | null
  date?: string | null
  url?: string | null
  summary?: string | null
  tags: string[]
  status: string
  snippet: string
  source_ref?: string | null
  source_page?: number | null
}

export interface CircularRelationshipTarget {
  id: string
  title?: string | null
  reference?: string | null
  url?: string | null
  status?: string | null
  date?: string | null
}

export interface CircularRelationship {
  type: string
  source_id?: string | null
  target_id?: string | null
  target_reference?: string | null
  confidence?: number | null
  source?: CircularRelationshipTarget | null
  target?: CircularRelationshipTarget | null
}

export interface CircularRelationshipsResponse {
  outgoing: CircularRelationship[]
  incoming: CircularRelationship[]
}

export interface ChecklistSourceUnit {
  unit_id: string
  ref: string
  doc_id: string
  doc_type: 'circular' | 'attachment'
  doc_label: string
  source_text: string
  heading_path: string[]
  page_start?: number | null
  page_end?: number | null
  start_offset: number
  end_offset: number
  oversized: boolean
  kind?: 'text' | 'table' | 'form'
  classification?: 'required' | 'optional' | 'na' | null
  parse_error?: boolean
  evaluation_error?: string | null
}

export interface ChecklistAnalysisBlock {
  block_id: string
  ref: string
  doc_id: string
  doc_type: 'circular' | 'attachment'
  doc_label: string
  block_type: 'regulation' | 'table' | 'form'
  source_unit_ids: string[]
  heading_path: string[]
  page_start?: number | null
  page_end?: number | null
}

export interface ChecklistItem {
  item_id: string
  requirement: string
  classification: 'required' | 'optional'
  actor: string
  action: string
  object: string
  conditions: string
  deadline: string
  evidence: string
  applicability: string
  ref: string
  source_refs: string[]
  source_unit_ids: string[]
  source_text: string
  doc_id: string
  doc_type: 'circular' | 'attachment'
  doc_label: string
  page_start?: number | null
  page_end?: number | null
}

export interface ChecklistCoverageGap {
  doc_id: string
  doc_type: 'circular' | 'attachment'
  doc_label: string
  reason: string
  error?: string | null
}

export interface ComplianceChecklist {
  schema_version: 2
  status: 'completed' | 'completed_with_gaps'
  generated_at: string
  coverage_gaps: ChecklistCoverageGap[]
  checklist_items: ChecklistItem[]
  source_units: ChecklistSourceUnit[]
  analysis_blocks: ChecklistAnalysisBlock[]
}

export type GenerationFeature = 'summary' | 'tags' | 'checklist' | 'relationships' | 'entities'
export type GenerationAction = GenerationFeature | 'consolidation' | 'all'

export interface ConsolidationChainMember {
  id: string
  reference?: string | null
  title?: string | null
  date?: string | null
  status?: string | null
  has_attachments: boolean
}

export interface ConsolidatedRequirementHistoryEntry {
  circular_id: string
  action: 'added' | 'modified' | 'removed'
  old_value?: string | null
  new_value?: string | null
}

export interface ConsolidatedRequirement {
  req_id: string
  section: string
  text: string
  value: string
  applies_to: string
  status: 'unchanged' | 'modified' | 'added' | 'removed'
  introduced_by: string
  last_changed_by?: string | null
  old_text?: string | null
  old_value?: string | null
  removed_by?: string | null
  confidence: 'high' | 'low'
  history: ConsolidatedRequirementHistoryEntry[]
}

export interface CircularConsolidation {
  as_of_circular_id: string
  member_ids: string[]
  requirements: ConsolidatedRequirement[]
  model?: string | null
  generated_at?: string | null
  stale: boolean
}

export interface ConsolidationResponse {
  available: boolean
  chain_id?: string
  chain: ConsolidationChainMember[]
  has_attachments?: boolean
  consolidation: CircularConsolidation | null
}

export interface CircularGenerationState {
  summary?: string | null
  tags?: string | null
  checklist?: string | null
  relationships?: string | null
  entities?: string | null
}

export type EntityType =
  | 'ratio'
  | 'monetary_threshold'
  | 'percentage_limit'
  | 'numeric_limit'
  | 'deadline'
  | 'effective_date'

export interface CircularEntity {
  id: number
  /** Which corpus stated the value. Absent on payloads from before laws were analysed. */
  subject_kind?: 'circular' | 'law'
  circular_id: string | null
  document_id?: string | null
  entity_type: EntityType
  metric: string | null
  comparator: 'min' | 'max' | 'exactly' | 'range' | null
  value_numeric: number | null
  value_high: number | null
  unit: string | null
  value_text: string | null
  subject: string | null
  effective_date: string | null
  context_snippet: string | null
  page_start: number | null
  confidence: number | null
  circular?: {
    id: string
    reference: string | null
    title: string
    department: string | null
    date: string | null
    status: string
  }
  /** Present instead of `circular` when the value was stated by a law or regulation. */
  document?: {
    id: string
    title: string
    display_title: string
    doc_type: string | null
    part_label: string | null
    parent_title: string | null
    /** Whether the edition this value was read from is still the one in force. */
    in_force: boolean
  }
}

export interface EntityQueryParams {
  metric?: string
  entity_type?: EntityType | ''
  unit?: string
  comparator?: string
  subject?: string
  department?: string
  min_value?: number
  max_value?: number
  current_only?: boolean
  source?: 'circulars' | 'laws' | 'all'
  /** Keep each document's values together, newest first, and count the types. */
  group?: boolean
  page?: number
  per_page?: number
}

export interface EntityQueryResponse {
  total: number
  page: number
  per_page: number
  results: CircularEntity[]
  /** With `group`: how many match by type, and `all`, whatever type is asked for. */
  types?: Partial<Record<EntityType | 'all', number>>
}

export interface AIGenerationJob {
  id: string
  circular_id: string
  feature: GenerationAction
  status: 'queued' | 'running' | 'succeeded' | 'failed'
  error?: string | null
  progress_total: number
  progress_completed: number
  result_status?: 'completed' | 'completed_with_gaps' | null
  created_at?: string | null
  started_at?: string | null
  completed_at?: string | null
}

export interface CircularDetail extends CircularSummary {
  attachments: CircularAttachment[]
  attachment_count: number
  compliance_checklist: ComplianceChecklist | null
  entities: CircularEntity[]
  relationships: CircularRelationshipsResponse
  /** The laws & regulations this circular cites — see `CircularRegulationLink`. */
  regulations: CircularRegulationLink[]
  generation: CircularGenerationState
}

export interface CircularAttachment {
  id: string
  filename: string
  original_url: string
  file_type?: string | null
  extraction_status?: string | null
  is_scanned: boolean
  is_vectorized: boolean
  has_text: boolean
  /** Scanned pages whose text an AI model read. */
  machine_read_pages: number[]
  local_url: string
}

export interface ResolvedDocument {
  id: string
  circular_id: string
  filename: string
  file_type?: string | null
  original_url: string
  cached: boolean
  content_url: string
  extraction_status?: string | null
  error?: string | null
}

export interface CircularSourceContent {
  type: 'html' | 'pdf'
  url: string
  content?: string | null
  preview_url?: string | null
  original_url?: string | null
  error?: string
}

export interface TagCount {
  tag: string
  count: number
}

export interface DepartmentCount {
  department: string | null
  count: number
}

export interface YearCount {
  year: number
  count: number
}

export interface EcoDataEntry {
  id: string
  section: string
  subsection?: string | null
  description: string
  url?: string | null
  frequency?: string | null
  format_url?: string | null
  format_type?: string | null
  last_update?: string | null
  archive_url?: string | null
  archive_updated?: string | null
  is_quick_link: boolean
  can_summarize: boolean
}

export interface SettingsPayload {
  provider: string
  base_url: string
  api_key: string
  api_key_configured?: boolean
  api_key_env_var?: string
  clear_api_key?: boolean
  model: string
  chat_model: string
  max_context_tokens: number
  /** Reads scanned pages. Empty until one is chosen; it never falls back to `model`. */
  ocr_model: string
  ocr_reasoning: '' | 'off' | 'low' | 'medium' | 'high'
  ai_provider?: string
  ai_base_url?: string
  ai_api_key?: string
  ai_model?: string
  ai_chat_model?: string
  ai_max_context_tokens?: number
  embedding_provider: string
  embedding_model: string
  embedding_base_url: string
  embedding_api_key: string
  embedding_api_key_configured?: boolean
  embedding_api_key_env_var?: string
  clear_embedding_api_key?: boolean
  managed_env_file?: string
  llm_debug_allowed?: boolean
  /** The most this deployment may record, from `LLM_DEBUG_ALLOWED`. */
  llm_debug_ceiling?: LlmDebugLevel
  llm_debug_level?: LlmDebugLevel
  llm_debug_effective?: boolean
}

/** `calls` records timing, tokens, status and retries; `full` adds prompts and answers. */
export type LlmDebugLevel = 'off' | 'calls' | 'full'

export interface LlmDebugStatus {
  allowed: boolean
  enabled: boolean
  effective: boolean
  /** What is recorded now: the saved level, within what the deployment allows. */
  level?: LlmDebugLevel
  trace_count?: number
  payload_bytes?: number
}

export interface LlmTraceSummary {
  id: string
  schema_version: number
  operation: string
  origin: string
  status: 'running' | 'succeeded' | 'failed' | 'cancelled'
  provider?: string | null
  model?: string | null
  job_id?: string | null
  chat_session_id?: string | null
  target_kind?: string | null
  target_id?: string | null
  command_name?: string | null
  metadata: Record<string, unknown>
  attempt_count: number
  prompt_tokens?: number | null
  completion_tokens?: number | null
  total_tokens?: number | null
  payload_bytes: number
  error_type?: string | null
  error_message?: string | null
  started_at: string
  updated_at: string
  completed_at?: string | null
  duration_ms?: number | null
  level: LlmDebugLevel
  commit?: string | null
  process_id?: string | null
  user_id?: string | null
  user_message_id?: string | null
  message_id?: string | null
  http_request_count: number
}

export interface LlmTraceEvent {
  id: number
  trace_id: string
  sequence: number
  kind: string
  stage?: string | null
  attempt_id?: string | null
  attempt_number?: number | null
  payload: unknown
  payload_bytes: number
  created_at: string
  elapsed_ms?: number | null
}

export interface LlmTraceDetail {
  trace: LlmTraceSummary
  events: LlmTraceEvent[]
  last_sequence: number
  status: LlmTraceSummary['status']
}

export interface LlmTraceFilters {
  status?: string
  operation?: string
  origin?: string
  provider?: string
  model?: string
  correlation?: string
  page?: number
  per_page?: number
}

export interface LlmTraceListResponse extends PaginatedResponse<LlmTraceSummary> {
  latest_event_id: number
  facets: {
    statuses: string[]
    operations: string[]
    origins: string[]
    providers: string[]
    models: string[]
  }
}

export interface ProviderModelOption {
  id: string
  name: string
}

export interface ProviderModelsResponse {
  success: boolean
  provider: string
  models: ProviderModelOption[]
  state?: string
  error?: string
}

export interface ChatSession {
  id: string
  title?: string | null
  session_type?: 'chat' | 'workspace'
  workspace_id?: string | null
  is_default_workspace?: boolean
  pinned_count?: number
  circular_ids?: string[]
  created_at?: string | null
  updated_at?: string | null
  /** An answer is being written there, whichever page asked. */
  running?: boolean
  /** From a search: what was said there, when that is what matched. */
  snippet?: string | null
}

export interface ChatMessage {
  id: string
  role: 'user' | 'assistant' | string
  content: string
  circular_ids?: string[]
  law_ids?: string[]
  /** The research steps behind this answer, named but not filled in. What each one
      found is fetched when a reader opens it — see `getChatMessageStep`. */
  steps?: { label: string }[]
  /** Warn-only checks run on the finished answer (R6): a citation whose text the
      research never read, or a withdrawn / amended circular cited without saying so.
      Absent when the answer passed, or for accounts the checks are not shown to. */
  verification?: AnswerWarning[]
  created_at?: string | null
}

export interface AnswerWarning {
  check: 'grounding' | 'supersession' | string
  severity: 'high' | 'medium' | 'low' | string
  /** The citation token the warning is about, renderable like any answer citation. */
  citation: string
  message: string
  /** What replaced or amended it, as citation tokens. */
  related?: string[]
}

/** One document a research step found. Every field but `title` may be absent: what a
    hit carries depends on the tool that produced it, and the server drops empties
    rather than sending nulls. */
export interface ChatStepHit {
  citation?: string
  title: string
  reference?: string
  date?: string
  department?: string
  status?: string
  snippet?: string
  note?: string
  /** Which arms of the search matched this document — reference, keyword, meaning. */
  match?: string[]
}

export interface ChatStep {
  tool: string
  label: string
  summary: string
  arguments?: Record<string, unknown>
  hits?: ChatStepHit[]
  /** The model's own narration of why it made this call, when it wrote one. */
  note?: string
  error?: string
  omitted?: number
  incomplete?: boolean
  elapsed_ms?: number
}

/** One document an answer cites (`answer_sources.py`). */
export interface AnswerSource {
  kind: 'circular' | 'attachment' | 'law'
  id: string
  label: string
  /** A circular's subject, or the circular an annexure belongs to. */
  title: string | null
  status: string | null
  /** The document's own words, or null where no sentence clearly matches. */
  quote: string | null
  page: number | null
  /** The quotation is from a scanned page a model read. */
  machine_read: boolean
}

export interface ChatSessionDetail {
  id: string
  title?: string | null
  session_type?: 'chat' | 'workspace'
  workspace_id?: string | null
  is_default_workspace?: boolean
  pinned_count?: number
  messages: ChatMessage[]
  circulars: CircularSummary[]
  /** Attached laws. A workspace has none: its selection is its pins. */
  laws?: LawSummary[]
  running?: boolean
  /** Seconds the answer has been running. */
  running_for?: number | null
}

export interface ChatResponse {
  response: string
  session_id: string
}

export interface PdfPreviewResponse {
  type?: 'text' | 'image'
  content?: string | null
  pages?: number
  error?: string
}

export interface SearchFilters {
  q?: string
  start_year?: string | number | null
  end_year?: string | number | null
  department?: string | null
  sort_by?: string
  tag?: string | null
  /** Comma-separated stored statuses; absent means all. */
  status?: string | null
  /** Leave superseded circulars out, unless `q` names one by its reference. */
  hide_superseded?: boolean
  page?: number
  per_page?: number
}

export interface ResearchWorkspace {
  id: string
  name: string
  is_default?: boolean
  search_state: SearchFilters
  last_circular_id?: string | null
  pinned_circular_ids: string[]
  pinned_circulars: CircularSummary[]
  pinned_count: number
  created_at?: string | null
  updated_at?: string | null
}

const API_BASE = '/api'

function toQueryString(params: Record<string, string | number | boolean | null | undefined>): string {
  const search = new URLSearchParams()

  for (const [key, value] of Object.entries(params)) {
    if (value === null || value === undefined || value === '') {
      continue
    }

    search.set(key, String(value))
  }

  const query = search.toString()
  return query ? `?${query}` : ''
}

/** The download name the server chose, so the title-and-date stem is decided in one
    place. Falls back to the caller's own name when the header is absent or unparseable. */
function filenameFromResponse(response: Response): string | null {
  const header = response.headers.get('content-disposition') || ''
  const match = /filename\*?=(?:UTF-8'')?"?([^";]+)"?/i.exec(header)
  return match ? decodeURIComponent(match[1]).trim() || null : null
}

async function readErrorPayload(response: Response): Promise<ApiErrorPayload | undefined> {
  const contentType = response.headers.get('content-type') || ''

  if (!contentType.includes('application/json')) {
    const text = await response.text().catch(() => '')
    return text ? { error: text } : undefined
  }

  try {
    return (await response.json()) as ApiErrorPayload
  } catch {
    return undefined
  }
}

export async function requestJson<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(`${API_BASE}${path}`, {
    ...init,
    headers: {
      Accept: 'application/json',
      ...(init?.headers || {}),
    },
  })

  if (!response.ok) {
    // A 401 means the session is gone — expired, signed out in another tab, or the
    // server's signing key was rotated. There is nothing a view can usefully do with
    // that, and letting it surface as an inline error leaves the page looking broken
    // while every subsequent request fails the same way. Send them to sign in instead,
    // remembering where they were.
    if (response.status === 401) {
      redirectToLogin()
    }
    const payload = await readErrorPayload(response)
    const error = new Error(payload?.error || payload?.message || `Request failed with ${response.status}`) as ApiError
    error.status = response.status
    error.payload = payload
    throw error
  }

  return (await response.json()) as T
}

let redirecting = false

function redirectToLogin(): void {
  // Guarded: a view that fires several requests at once would otherwise start a
  // redirect per failure, and the last one wins with a nonsense `next`.
  if (redirecting) return
  redirecting = true
  const next = encodeURIComponent(window.location.pathname + window.location.search)
  window.location.assign(`/login?next=${next}`)
}

export interface CurrentUser {
  id: string
  email: string
  is_admin: boolean
  last_login_at?: string | null
}

export async function getCurrentUser(): Promise<CurrentUser> {
  return requestJson<CurrentUser>('/auth/me')
}

export async function logout(): Promise<void> {
  await requestJson<{ ok: boolean }>('/auth/logout', { method: 'POST' })
}

/** The signed-in user's own provider credentials. `api_key` is never returned. */
export interface MyAiSettings {
  provider: string
  base_url: string
  model: string
  chat_model: string
  api_key_set: boolean
  configured: boolean
}

export async function getMyAiSettings(): Promise<MyAiSettings> {
  return requestJson<MyAiSettings>('/settings/ai')
}

export async function saveMyAiSettings(payload: {
  provider: string
  base_url?: string
  model?: string
  chat_model?: string
  /** Omit to keep the stored key; pass '' to clear it. */
  api_key?: string
}): Promise<{ ok: boolean; provider: string; api_key_set: boolean }> {
  return requestJson('/settings/ai', {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  })
}

/** Copy the calling admin's own provider settings into the deployment configuration. */
export async function adoptMyProviderForDeployment(): Promise<{ ok: boolean; provider: string }> {
  return requestJson('/settings/adopt-my-provider', { method: 'POST' })
}

export interface AdminUser {
  id: string
  email: string
  is_admin: boolean
  created_at?: string | null
  last_login_at?: string | null
}

export async function listUsers(): Promise<AdminUser[]> {
  const result = await requestJson<{ items: AdminUser[] }>('/admin/users')
  return result.items
}

export async function createUser(payload: {
  email: string
  password: string
  is_admin?: boolean
}): Promise<AdminUser> {
  return requestJson<AdminUser>('/admin/users', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  })
}

export async function deleteUser(id: string): Promise<void> {
  await requestJson<{ ok: boolean }>(`/admin/users/${encodeURIComponent(id)}`, {
    method: 'DELETE',
  })
}

/* ------------------------------------------------------------------ API tokens (MCP)
 *
 * Bearer tokens for the MCP server at /mcp (docs/MCP_SERVER_PLAN.md §4). The secret is
 * returned once, by `createApiToken`, and never again.
 */

export interface ApiToken {
  id: string
  name: string
  prefix: string
  user_id: string
  user_email: string | null
  scopes: string[]
  created_at: string | null
  last_used_at: string | null
  revoked_at: string | null
}

export async function listApiTokens(): Promise<ApiToken[]> {
  const result = await requestJson<{ items: ApiToken[] }>('/admin/tokens')
  return result.items
}

export async function createApiToken(payload: {
  name: string
  user_id?: string
}): Promise<ApiToken & { secret: string }> {
  return requestJson<ApiToken & { secret: string }>('/admin/tokens', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  })
}

export async function revokeApiToken(id: string): Promise<ApiToken> {
  return requestJson<ApiToken>(`/admin/tokens/${encodeURIComponent(id)}/revoke`, {
    method: 'POST',
  })
}

export interface McpToolCall {
  id: number
  token_id: string | null
  session_id: string | null
  tool: string
  arguments: Record<string, unknown>
  result_chars: number | null
  max_chars_used: number | null
  truncated: boolean
  latency_ms: number | null
  error: string | null
  created_at: string | null
}

export async function listMcpCalls(limit = 50): Promise<McpToolCall[]> {
  const result = await requestJson<{ items: McpToolCall[] }>(`/admin/mcp/calls?limit=${limit}`)
  return result.items
}

/* ------------------------------------------------------------------ admin console
 *
 * The admin console: Home, Content, Activity and Settings.
 *
 * Everything under `/admin/*` is a GET that changes nothing. What the console can start —
 * downloads, repairs, analysis, the laws check, the schedule — is posted to the corpus
 * routes in `main.py`, which hold the one-job-at-a-time lock.
 */

/** What a circular can need. The server uses one rule for the count and for the list. */
export type AdminProblem = 'attachments' | 'search' | 'body' | 'scans' | 'no_summary'

export interface AdminSchedule {
  /** `HH:MM` in Pakistan time, or `off`. */
  time_of_day: string
  run_ai: boolean
  next_run: string | null
}

export interface AdminSummary {
  circulars: number
  laws: number
  problems: Record<AdminProblem, number>
  scanned_pages: number
  scanned_laws: number
  /** Whether a model has been chosen to read scanned pages. */
  ocr_ready: boolean
  search_state: 'outdated' | 'empty' | 'different_model'
  /** Why no circular job can start, when none can. */
  blocked: string | null
  ai_missing: Record<CircularSyncFeature, number>
  last_full_check: string | null
  failed_downloads: number
  schedule: AdminSchedule
  sbp: AdminNewOnSbp
}

export interface AdminNewOnSbp {
  state: 'checking' | 'error' | 'ok'
  checked_at: string | null
  error: string | null
  count: number
  /** The whole newest page was new, so there are more behind it than `count`. */
  more: boolean
}

export interface AdminCircularRow {
  id: string
  reference: string | null
  title: string
  department: string | null
  date: string | null
  url: string | null
  problems: Array<Exclude<AdminProblem, 'no_summary'>>
  files: Array<{ filename: string | null; state: string; error: string | null }>
  attachments: string
  scanned_pages: number
  ai: Record<CircularSyncFeature, string>
  ai_done: number
  ai_total: number
}

export interface AdminCircularPage {
  items: AdminCircularRow[]
  total: number
  page: number
  per_page: number
  counts: Record<AdminProblem | 'all', number>
  departments: string[]
}

export interface AdminJob {
  id: string
  title: string
  by: string
  status: string
  result: string
  started_at: string | null
  completed_at: string | null
  error: string | null
  failed: number
  progress: { done: number; total: number } | null
  can_cancel: boolean
  /** Asked to stop and finishing its current item. Only on the running job. */
  cancelling?: boolean
  /** How to run the failures again: the same job, or another download. */
  retry: 'job' | 'download' | null
}

export interface AdminJobFailure {
  id: string | null
  label: string | null
  feature: string | null
  error: string | null
}

export interface AdminFailedDownload {
  id: string
  reference: string | null
  title: string | null
  url: string | null
  attempts: number
  error: string | null
}

export interface MaintenanceRequest {
  action: 'attachments' | 'ai' | 'index' | 'body' | 'repair' | 'ocr'
  ids?: string[]
  /** Instead of ids: the newest circulars that need it, 0 for all of them. */
  newest?: number
  features?: CircularSyncFeature[]
}

function postJson<T>(path: string, body: unknown = {}): Promise<T> {
  return requestJson<T>(path, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  })
}

export const getAdminSummary = () => requestJson<AdminSummary>('/admin/summary')
export const getAdminCirculars = (query: {
  show?: string; q?: string; department?: string; page?: number; per_page?: number
}) => requestJson<AdminCircularPage>(`/admin/circulars${toQueryString(query)}`)
export const getAdminActivity = (limit = 25) =>
  requestJson<{ items: AdminJob[]; more: boolean }>(`/admin/activity${toQueryString({ limit })}`)
export const getRunningJob = async () => (await requestJson<{ job: AdminJob | null }>('/admin/activity/running')).job
export const getJobFailures = async (id: string) =>
  (await requestJson<{ items: AdminJobFailure[] }>(`/admin/activity/${encodeURIComponent(id)}/failures`)).items
export const getFailedDownloads = async () =>
  (await requestJson<{ items: AdminFailedDownload[] }>('/admin/failed-downloads')).items
export const getAdminSchedule = () => requestJson<AdminSchedule>('/admin/schedule')
export const saveAdminSchedule = (time_of_day: string, run_ai: boolean) =>
  postJson<AdminSchedule>('/circulars/sync/schedule', { time_of_day, run_ai })
export const checkForNewCirculars = () => postJson<AdminNewOnSbp>('/circulars/sync/check')
export const startFullCheck = () => postJson<unknown>('/circulars/mirror/audit')
export const startMaintenance = (request: MaintenanceRequest) => postJson<unknown>('/circulars/maintenance/jobs', request)
export const retryJob = (id: string) => postJson<unknown>(`/circulars/maintenance/jobs/${encodeURIComponent(id)}/retry`)
export const cancelJob = (id: string) => postJson<unknown>(`/circulars/jobs/${encodeURIComponent(id)}/cancel`)
export const startLawsSync = () => postJson<unknown>('/laws/sync')
export const startLawsOcr = () => postJson<unknown>('/laws/ocr')

export interface AdminIndexStatus {
  generated_at: string
  embedding: { provider: string; model: string; fingerprint: string; chunker_version: string }
  ledger: {
    rows: number
    by_status: Record<string, number>
    by_source_kind: Record<string, number>
    expected_chunks: number
    indexed_chunks: number
    searchable: number
    last_indexed_at?: string | null
    with_error: number
  }
  vector_store: { state: string; chunks: number | null; path: string }
  /** `null` means the FTS table has not been created yet, which is not an error. */
  fts: { circulars: number | null; laws: number | null }
  drift: {
    recorded_fingerprints: string[]
    recorded_chunker_versions: string[]
    /** `null` when nothing is recorded — unknown, not "matching". */
    fingerprint_matches: boolean | null
    chunker_matches: boolean | null
  }
}

export interface AdminIndexAudit {
  generated_at: string
  duration_ms: number
  is_complete: boolean
  searchable_sources: number
  status_counts: Record<string, number>
  unsearchable: Record<string, number>
  excluded_by_design: Record<string, number>
  expected_chunks: number
  indexed_chunks: number
  orphan_chunks: number
  stale_sources: number
  embedding_fingerprint: string
  chunker_version: string
}

export interface AdminFileTree {
  name: string
  path: string
  exists: boolean
  /** False for the laws archive and the circular files — nothing may prune those. */
  deletable: boolean
  files: number | null
  bytes: number | null
}

export interface AdminEnvironment {
  generated_at: string
  data_root: string
  databases: Array<{ name: string; path: string; bytes: number | null }>
  file_trees: AdminFileTree[]
  capabilities: {
    llm_debug_allowed: boolean
    vector_store: string
    vector_store_chunks: number | null
    ecodata_refresh_seconds?: string | null
    /** Daily circular sync, `HH:MM` Pakistan time. Null when switched off. */
    circular_sync_time?: string | null
  }
  embedding: { provider: string; model: string; fingerprint: string; chunker_version: string }
}

export async function getAdminIndexStatus(): Promise<AdminIndexStatus> {
  return requestJson<AdminIndexStatus>('/admin/index')
}

/** Walks the whole vector store; slow by nature, and writes nothing. */
export async function runAdminIndexAudit(): Promise<AdminIndexAudit> {
  return requestJson<AdminIndexAudit>('/admin/index/audit')
}

export interface AdminVersion {
  version: string | null
  /** Full SHA, or null when the server cannot tell. */
  commit: string | null
  started_at: string
}

export async function getAdminVersion(): Promise<AdminVersion> {
  return requestJson<AdminVersion>('/admin/version')
}

export async function getAdminEnvironment(): Promise<AdminEnvironment> {
  return requestJson<AdminEnvironment>('/admin/environment')
}

export async function getAppStatus(): Promise<AppStatus> {
  return requestJson<AppStatus>('/app/status')
}

export async function startCircularSync(payload: CircularSyncRequest): Promise<CircularSyncStatus> {
  const result = await requestJson<CircularSyncStatus>('/circulars/sync', {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
    },
    body: JSON.stringify(payload),
  })
  clearCorpusCaches()
  return result
}

/** Result of one EcoData re-scrape. 409 while another is already running. */
export interface EcoDataRefreshResult {
  ok: boolean
  entries: number
}

export async function refreshEcoDataIndex(): Promise<EcoDataRefreshResult> {
  return requestJson<EcoDataRefreshResult>('/ecodata/refresh', { method: 'POST' })
}

/** One `{target, arm}` cell of a reachability probe. */
export interface SbpReachabilityCell {
  target: string
  arm: string
  attempts: number
  ok: number
  forbidden: number
  challenged: number
  short: number
  errors: number
  median_ms: number | null
  ok_rate: number
  rays: string[]
}

export interface SbpReachability {
  started_at: string
  finished_at: string
  duration_s: number
  egress: { ok: boolean; ip?: string | null; elapsed_ms?: number | null; error?: string | null }
  attempts_per_cell: number
  verdict: string
  summary: SbpReachabilityCell[]
  skipped_arms: string[]
}

/**
 * Measure, from the server, how often SBP answers.
 *
 * Serial and slow by design — roughly two seconds per attempt — so callers pick the
 * attempt count and wait. Read-only despite the cost: it writes nothing anywhere.
 */
export async function runSbpReachability(attempts = 3): Promise<SbpReachability> {
  return requestJson<SbpReachability>(`/admin/sbp-reachability${toQueryString({ attempts })}`)
}

export async function getLlmStatus(): Promise<LlmStatus> {
  return requestJson<LlmStatus>('/llm/status')
}

export async function getSbpNews(): Promise<SbpNewsResponse> {
  return requestJson<SbpNewsResponse>('/sbp_news')
}

export interface CircularFacets {
  years: { year: number; count: number }[]
  departments: { department: string; count: number }[]
  statuses: Record<string, number>
  /** How many `hide_superseded` left out. */
  superseded_hidden: number
}

/** How many of a search's results fall in each year, department and status. */
export function getCircularFacets(filters: SearchFilters, signal?: AbortSignal): Promise<CircularFacets> {
  const { q = '', start_year, end_year, department, tag, status, hide_superseded } = filters
  return requestJson<CircularFacets>(
    `/circulars/facets${toQueryString({ q, start_year, end_year, department, tag, status, hide_superseded })}`,
    { signal },
  )
}

export async function getCircularSearch(
  filters: SearchFilters = {},
  signal?: AbortSignal,
): Promise<PaginatedResponse<CircularSummary>> {
  const {
    q = '',
    start_year,
    end_year,
    department,
    sort_by = 'relevance',
    tag,
    status,
    hide_superseded,
    page = 1,
    per_page = 20,
  } = filters

  return requestJson<PaginatedResponse<CircularSummary>>(
    `/circulars/search${toQueryString({ q, start_year, end_year, department, sort_by, tag, status, hide_superseded, page, per_page })}`,
    { signal },
  )
}

export async function getCircularDetail(
  id: string,
  options?: AbortSignal | { signal?: AbortSignal; force?: boolean },
): Promise<CircularDetail> {
  const opts = options instanceof AbortSignal ? { signal: options } : (options ?? {})
  return circularDetailCache.getOrFetch(
    id,
    () => requestJson<CircularDetail>(`/circulars/${encodeURIComponent(id)}`),
    opts,
  )
}

export async function queryCircularEntities(
  params: EntityQueryParams = {},
  signal?: AbortSignal,
): Promise<EntityQueryResponse> {
  return requestJson<EntityQueryResponse>(
    `/circulars/entities/query${toQueryString({ ...params })}`,
    { signal },
  )
}

export async function startCircularGeneration(id: string, feature: GenerationAction): Promise<AIGenerationJob> {
  return requestJson<AIGenerationJob>(`/circulars/${encodeURIComponent(id)}/generate`, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
    },
    body: JSON.stringify({ feature }),
  })
}

export async function getAIGenerationJob(jobId: string): Promise<AIGenerationJob> {
  return requestJson<AIGenerationJob>(`/ai/jobs/${encodeURIComponent(jobId)}`)
}

export async function getCircularConsolidation(id: string): Promise<ConsolidationResponse> {
  return requestJson<ConsolidationResponse>(`/circulars/${encodeURIComponent(id)}/consolidation`)
}

export async function getCircularSource(
  id: string,
  options?: AbortSignal | { signal?: AbortSignal; force?: boolean },
): Promise<CircularSourceContent> {
  const opts = options instanceof AbortSignal ? { signal: options } : (options ?? {})
  return circularSourceCache.getOrFetch(
    id,
    () => requestJson<CircularSourceContent>(`/circulars/${encodeURIComponent(id)}/source`),
    opts,
  )
}

export async function getCircularByUrl(url: string): Promise<CircularSummary> {
  return requestJson<CircularSummary>(`/circulars/by_url${toQueryString({ url })}`)
}

export async function openCircularByUrl(url: string): Promise<CircularSummary> {
  return requestJson<CircularSummary>(`/circulars/open${toQueryString({ url })}`, { method: 'POST' })
}

export async function refreshCircular(id: string): Promise<CircularSummary> {
  const result = await requestJson<CircularSummary>(`/circulars/${encodeURIComponent(id)}/refresh`, { method: 'POST' })
  invalidateCircularCache(id)
  return result
}

export async function resolveDocument(
  params: { id?: string; url?: string; circular_id?: string },
  refresh = false,
): Promise<ResolvedDocument> {
  return requestJson<ResolvedDocument>(`/documents/resolve${toQueryString({ ...params, refresh })}`, { method: 'POST' })
}

export function buildDocumentContentUrl(id: string): string {
  return `${API_BASE}/documents/${encodeURIComponent(id)}/content`
}

export async function getCircularTags(force = false): Promise<TagCount[]> {
  return tagsCache.getOrFetch('tags', () => requestJson<TagCount[]>('/circulars/tags'), { force })
}

export async function getCircularDepartments(force = false): Promise<DepartmentCount[]> {
  return departmentsCache.getOrFetch(
    'departments',
    () => requestJson<DepartmentCount[]>('/circulars/departments'),
    { force },
  )
}

export async function getCircularYears(department: string): Promise<YearCount[]> {
  return requestJson<YearCount[]>(`/circulars/years${toQueryString({ department })}`)
}

export async function getCircularBrowse(department: string, year: number): Promise<CircularSummary[]> {
  return requestJson<CircularSummary[]>(`/circulars/browse${toQueryString({ department, year })}`)
}

export async function getCircularBrowseRecent(limit = 100): Promise<CircularSummary[]> {
  return requestJson<CircularSummary[]>(`/circulars/browse_recent${toQueryString({ limit })}`)
}

export async function getResearchWorkspaces(): Promise<ResearchWorkspace[]> {
  return requestJson<ResearchWorkspace[]>('/workspaces')
}

export async function createResearchWorkspace(payload: {
  name: string
  search_state?: SearchFilters
  last_circular_id?: string | null
}): Promise<ResearchWorkspace> {
  return requestJson<ResearchWorkspace>('/workspaces', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  })
}

export async function getResearchWorkspace(id: string): Promise<ResearchWorkspace> {
  return requestJson<ResearchWorkspace>(`/workspaces/${encodeURIComponent(id)}`)
}

export async function updateResearchWorkspace(
  id: string,
  payload: {
    name?: string
    search_state?: SearchFilters
    last_circular_id?: string | null
  },
): Promise<ResearchWorkspace> {
  return requestJson<ResearchWorkspace>(`/workspaces/${encodeURIComponent(id)}`, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  })
}

export async function deleteResearchWorkspace(id: string): Promise<{ success: boolean }> {
  return requestJson<{ success: boolean }>(`/workspaces/${encodeURIComponent(id)}`, {
    method: 'DELETE',
  })
}

export async function pinWorkspaceCircular(
  workspaceId: string,
  circularId: string,
): Promise<ResearchWorkspace> {
  return requestJson<ResearchWorkspace>(`/workspaces/${encodeURIComponent(workspaceId)}/circulars`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ circular_id: circularId }),
  })
}

export async function unpinWorkspaceCircular(
  workspaceId: string,
  circularId: string,
): Promise<ResearchWorkspace> {
  return requestJson<ResearchWorkspace>(
    `/workspaces/${encodeURIComponent(workspaceId)}/circulars/${encodeURIComponent(circularId)}`,
    { method: 'DELETE' },
  )
}

/** One rate or series SBP publishes, with its latest value. */
export interface EcoIndicator {
  id: string
  name: string
  category: string
  unit: string | null
  value: number | null
  /** What SBP printed instead of a number, such as "Bids Rejected". */
  value_text: string | null
  as_of: string | null
  checked_at: string | null
  source: string
  source_url: string
  stale_note?: string
}

export interface EcoHistory {
  id: string
  name: string
  unit: string | null
  source: string
  /** Stored only on the days it changes, and in force between them, until `known_until`. */
  holds: boolean
  known_until: string | null
  /** `[YYYY-MM-DD, value]`, oldest first. */
  points: Array<[string, number]>
}

export interface EcoScatterAxis {
  id: string
  name: string
  unit: string
  /** What the values are, with any change or lag: "KIBOR 6-month offer, monthly change". */
  label: string
}

export interface EcoScatterRegression {
  slope: number
  intercept: number
  r_squared: number
  r: number | null
  p_value: number | null
  durbin_watson: number | null
  n: number
  line: Array<[number, number]>
}

export interface EcoScatter {
  x: EcoScatterAxis
  y: EcoScatterAxis
  title: string
  source: string
  freq: string
  agg: string
  transform: string
  lag: number
  start: string
  end: string
  count: number
  /** `[YYYY-MM-DD, xValue, yValue]`, oldest first. */
  points: Array<[string, number, number]>
  regression: EcoScatterRegression | null
  notes: string[]
}

export interface EcoDerived {
  kind: string
  indicators: string[]
  title: string
  unit: string
  source: string
  freq: string
  agg: string
  window: number | null
  start: string
  end: string
  /** A null is a day the measure does not exist for, such as a correlation with a flat series. */
  lines: Array<{ label: string; unit: string; points: Array<[string, number | null]> }>
  notes: string[]
}

export const getEcoIndicators = () => requestJson<EcoIndicator[]>('/ecodata/indicators')
export const getEcoHistory = (id: string) => requestJson<EcoHistory>(`/ecodata/history${toQueryString({ id })}`)
export const getEcoScatter = (params: {
  x: string
  y: string
  start?: string
  end?: string
  freq?: string
  agg?: string
  transform?: string
  lag?: number
  fit?: string
  through?: string
}) => requestJson<EcoScatter>(`/ecodata/scatter${toQueryString(params)}`)

export const getEcoDerived = (params: {
  kind: string
  indicators: string[]
  start?: string
  end?: string
  freq?: string
  agg?: string
  window?: number | null
  through?: string
}) => {
  const search = new URLSearchParams()
  search.set('kind', params.kind)
  for (const id of params.indicators) search.append('indicators', id)
  if (params.start) search.set('start', params.start)
  if (params.end) search.set('end', params.end)
  if (params.freq) search.set('freq', params.freq)
  if (params.agg) search.set('agg', params.agg)
  if (params.through) search.set('through', params.through)
  if (params.window != null) search.set('window', String(params.window))
  return requestJson<EcoDerived>(`/ecodata/derived?${search.toString()}`)
}

export interface EasyDataStatus {
  email: string
  has_password: boolean
  has_key: boolean
  key_expires: string | null
  key_days_left: number | null
  /** EasyData refused the saved login; it is not tried again until saved again. */
  login_refused: boolean
  message: string
  synced_at: string | null
  syncing: boolean
  series: Array<{ key: string; name: string; synced_at: string | null; error: string | null }>
}

export const getEasyData = () => requestJson<EasyDataStatus>('/easydata')
export const saveEasyDataLogin = (email: string, password: string) =>
  postJson<EasyDataStatus>('/easydata/login', { email, password })
export const forgetEasyDataLogin = () => requestJson<EasyDataStatus>('/easydata/login', { method: 'DELETE' })
export const saveEasyDataKey = (key: string) => postJson<EasyDataStatus>('/easydata/key', { key })
export const renewEasyDataKey = () => postJson<EasyDataStatus>('/easydata/renew')
export const saveEasyDataSeries = (keys: string[]) => postJson<EasyDataStatus>('/easydata/series', { keys })
export const syncEasyData = () => postJson<EasyDataStatus>('/easydata/sync')

export async function getEcoData(series = 'KIBOR_6M'): Promise<Array<{ date: string; value: number }>> {
  return requestJson<Array<{ date: string; value: number }>>(`/ecodata${toQueryString({ series })}`)
}

export async function getEcoDataEntries(force = false): Promise<EcoDataEntry[]> {
  return ecoDataEntriesCache.getOrFetch(
    'entries',
    () => requestJson<EcoDataEntry[]>('/ecodata/entries'),
    { force },
  )
}

export interface EcoDataPdfSummaryResponse {
  summary?: string
  url: string
  error?: string
}

export async function getEcoDataPdfSummary(url: string): Promise<EcoDataPdfSummaryResponse> {
  return requestJson<EcoDataPdfSummaryResponse>(`/ecodata/pdf_summary${toQueryString({ url })}`)
}

export async function getPdfPreview(url: string): Promise<PdfPreviewResponse> {
  return requestJson<PdfPreviewResponse>(`/pdf_preview${toQueryString({ url })}`)
}

export function buildPdfProxyUrl(url: string): string {
  return `${API_BASE}/pdf_proxy${toQueryString({ url })}`
}

export async function getSettings(): Promise<SettingsPayload> {
  return requestJson<SettingsPayload>('/settings')
}

export async function getLlmDebugStatus(): Promise<LlmDebugStatus> {
  return requestJson<LlmDebugStatus>('/debug/status')
}

export async function getLlmTraces(filters: LlmTraceFilters = {}, signal?: AbortSignal): Promise<LlmTraceListResponse> {
  return requestJson<LlmTraceListResponse>(`/debug/traces${toQueryString({ ...filters })}`, { signal })
}

export async function getLlmTrace(id: string, afterSequence = 0, signal?: AbortSignal): Promise<LlmTraceDetail> {
  return requestJson<LlmTraceDetail>(`/debug/traces/${encodeURIComponent(id)}${toQueryString({ after_sequence: afterSequence })}`, { signal })
}

export async function deleteLlmTrace(id: string): Promise<{ deleted: number }> {
  return requestJson<{ deleted: number }>(`/debug/traces/${encodeURIComponent(id)}`, { method: 'DELETE' })
}

export async function deleteAllLlmTraces(): Promise<{ deleted: number; skipped_running: number }> {
  return requestJson<{ deleted: number; skipped_running: number }>('/debug/traces', { method: 'DELETE' })
}

export async function saveSettings(payload: SettingsPayload): Promise<{ message: string; settings: SettingsPayload; context_window_detected: boolean }> {
  return requestJson<{ message: string; settings: SettingsPayload; context_window_detected: boolean }>('/settings', {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
    },
    body: JSON.stringify(payload),
  })
}

export async function getProviderModels(payload: Partial<SettingsPayload>): Promise<ProviderModelsResponse> {
  return requestJson<ProviderModelsResponse>('/settings/models', {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
    },
    body: JSON.stringify(payload),
  })
}

export async function testSettingsConnection(): Promise<Record<string, unknown>> {
  return requestJson<Record<string, unknown>>('/settings/test', {
    method: 'POST',
  })
}

export async function testEmbeddingConnection(): Promise<Record<string, unknown>> {
  return requestJson<Record<string, unknown>>('/settings/embeddings/test', {
    method: 'POST',
  })
}

/** Every workspace, then the newest `limit` conversations. */
export async function getChatSessions(limit: number): Promise<ChatSession[]> {
  return requestJson<ChatSession[]>(`/chat/sessions${toQueryString({ limit })}`)
}

/** Conversations that say every word of `q`, of any age: at most the newest 50, and workspaces. */
export async function searchChatSessions(q: string, signal?: AbortSignal): Promise<ChatSession[]> {
  return requestJson<ChatSession[]>(`/chat/sessions/search${toQueryString({ q })}`, { signal })
}

export async function getChatSession(sessionId: string): Promise<ChatSessionDetail> {
  return requestJson<ChatSessionDetail>(`/chat/sessions/${encodeURIComponent(sessionId)}`)
}

export async function deleteChatSession(sessionId: string): Promise<{ success: boolean }> {
  return requestJson<{ success: boolean }>(`/chat/sessions/${encodeURIComponent(sessionId)}`, {
    method: 'DELETE',
  })
}

export async function renameChatSession(
  sessionId: string,
  title: string,
): Promise<ChatSession> {
  return requestJson<ChatSession>(`/chat/sessions/${encodeURIComponent(sessionId)}`, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ title }),
  })
}

export async function truncateChatSession(
  sessionId: string,
  messageId: string,
): Promise<{ success: boolean }> {
  return requestJson<{ success: boolean }>(
    `/chat/sessions/${encodeURIComponent(sessionId)}/messages/${encodeURIComponent(messageId)}`,
    { method: 'DELETE' },
  )
}

/** One research step behind an answer, fetched when the reader opens it.

    Steps are not sent with the conversation: a turn that searched the corpus three
    times carries more evidence than the answer it produced, and almost none of it is
    ever looked at. The record is a parse of what the tool returned at the time, so
    this is a database read — nothing is regenerated. */
export async function getChatMessageStep(
  sessionId: string,
  messageId: string,
  stepIndex: number,
): Promise<{ index: number; step_count: number; step: ChatStep }> {
  return requestJson<{ index: number; step_count: number; step: ChatStep }>(
    `/chat/sessions/${encodeURIComponent(sessionId)}`
    + `/messages/${encodeURIComponent(messageId)}/steps/${stepIndex}`,
  )
}

export async function getAnswerSources(
  sessionId: string,
  messageId: string,
  signal?: AbortSignal,
): Promise<AnswerSource[]> {
  return requestJson<AnswerSource[]>(
    `/chat/sessions/${encodeURIComponent(sessionId)}/messages/${encodeURIComponent(messageId)}/sources`,
    { signal },
  )
}

/** The whole conversation as markdown. The server renders it because it is the only
    side that can turn a citation id into a link to the document on sbp.org.pk. */
export async function downloadChatSessionMarkdown(sessionId: string): Promise<void> {
  const response = await fetch(`${API_BASE}/chat/sessions/${encodeURIComponent(sessionId)}/export.md`)

  if (!response.ok) {
    const payload = await readErrorPayload(response)
    throw Object.assign(new Error(payload?.error || `Chat export failed with ${response.status}`), {
      status: response.status,
      payload,
    }) as ApiError
  }

  const blob = await response.blob()
  const downloadUrl = URL.createObjectURL(blob)
  const anchor = document.createElement('a')
  anchor.href = downloadUrl
  anchor.download = filenameFromResponse(response) || 'sbpeye-chat.md'
  document.body.appendChild(anchor)
  anchor.click()
  anchor.remove()
  URL.revokeObjectURL(downloadUrl)
}

export async function sendChatMessage(payload: {
  message: string
  session_id?: string | null
  circular_ids?: string[]
}): Promise<ChatResponse> {
  return requestJson<ChatResponse>('/chat', {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
    },
    body: JSON.stringify(payload),
  })
}

export interface AnswerHandlers {
  /** Always first, and again from the start when an answer is followed a second time. */
  onSession?: (sessionId: string) => void
  onToken: (content: string) => void
  onStatus?: (status: { phase: string; tools?: string[]; note?: string }) => void
  onError?: (message: string, meta?: { partial?: boolean }) => void
  onDone?: (sessionId?: string, messageId?: string | null) => void
}

/** Ask, and read the answer as it is written. Resolves to whether it was read to its end:
    the server keeps writing when a connection is lost, so false means follow it again. */
export async function streamChatMessage(
  payload: {
    message: string
    session_id?: string | null
    circular_ids?: string[]
    law_ids?: string[]
    replace_message_id?: string
  },
  handlers: AnswerHandlers,
  signal?: AbortSignal,
): Promise<boolean> {
  return readAnswer(await fetch(`${API_BASE}/chat/stream`, {
    method: 'POST',
    headers: {
      Accept: 'text/event-stream',
      'Content-Type': 'application/json',
    },
    body: JSON.stringify(payload),
    signal,
  }), handlers)
}

/** Read an answer already being written, from its start. Null when there is none. */
export async function followChatAnswer(
  sessionId: string, handlers: AnswerHandlers, signal?: AbortSignal,
): Promise<boolean | null> {
  const response = await fetch(`${API_BASE}/chat/sessions/${encodeURIComponent(sessionId)}/stream`, {
    headers: { Accept: 'text/event-stream' },
    signal,
  })
  return response.status === 204 ? null : readAnswer(response, handlers)
}

/** End the answer being written. Resolves once what it had written is saved. */
export async function stopChatAnswer(sessionId: string): Promise<void> {
  await requestJson(`/chat/sessions/${encodeURIComponent(sessionId)}/stop`, { method: 'POST' })
}

async function readAnswer(response: Response, handlers: AnswerHandlers): Promise<boolean> {
  let ended = false

  if (!response.ok) {
    const errorPayload = await readErrorPayload(response)
    throw Object.assign(new Error(errorPayload?.error || `Chat request failed with ${response.status}`), {
      status: response.status,
      payload: errorPayload,
    }) as ApiError
  }

  if (!response.body) {
    throw new Error('Streaming is unavailable in this browser.')
  }

  const reader = response.body.getReader()
  const decoder = new TextDecoder()
  let buffer = ''

  function handleEvent(rawEvent: string) {
    let event = 'message'
    const dataLines: string[] = []

    for (const line of rawEvent.split('\n')) {
      if (line.startsWith('event:')) {
        event = line.slice(6).trim()
      } else if (line.startsWith('data:')) {
        dataLines.push(line.slice(5).trimStart())
      }
    }

    if (!dataLines.length) {
      return
    }

    const data = JSON.parse(dataLines.join('\n')) as {
      content?: string
      session_id?: string
      message_id?: string | null
      error?: string
      phase?: string
      tools?: string[]
      note?: string
      partial?: boolean
    }

    if (event === 'meta' && data.session_id) {
      handlers.onSession?.(data.session_id)
      return
    }

    if (event === 'status' && data.phase) {
      handlers.onStatus?.({ phase: data.phase, tools: data.tools, note: data.note })
      return
    }

    if (event === 'token' && data.content) {
      handlers.onToken(data.content)
      return
    }

    if (event === 'done') {
      ended = true
      handlers.onDone?.(data.session_id, data.message_id)
      return
    }

    if (event === 'error') {
      ended = true
      handlers.onError?.(data.error || 'Chat stream failed.', { partial: data.partial })
    }
  }

  while (true) {
    const { value, done } = await reader.read()
    buffer += decoder.decode(value || new Uint8Array(), { stream: !done })

    let boundary = buffer.indexOf('\n\n')
    while (boundary >= 0) {
      const rawEvent = buffer.slice(0, boundary).trim()
      buffer = buffer.slice(boundary + 2)
      if (rawEvent) {
        handleEvent(rawEvent)
      }
      boundary = buffer.indexOf('\n\n')
    }

    if (done) {
      if (buffer.trim()) {
        handleEvent(buffer.trim())
      }
      return ended
    }
  }
}

export function buildCsvExportUrl(filters: SearchFilters = {}): string {
  const {
    q = '',
    start_year,
    end_year,
    department,
    sort_by = 'relevance',
    tag,
    status,
    hide_superseded,
  } = filters

  return `${API_BASE}/circulars/export_csv${toQueryString({ q, start_year, end_year, department, sort_by, tag, status, hide_superseded })}`
}

export function navigateToCsvExport(filters: SearchFilters = {}): void {
  window.location.assign(buildCsvExportUrl(filters))
}

export async function downloadCsvExport(filters: SearchFilters = {}): Promise<void> {
  const response = await fetch(buildCsvExportUrl(filters))

  if (!response.ok) {
    const payload = await readErrorPayload(response)
    throw Object.assign(new Error(payload?.error || `CSV export failed with ${response.status}`), {
      status: response.status,
      payload,
    }) as ApiError
  }

  const blob = await response.blob()
  const downloadUrl = URL.createObjectURL(blob)
  const anchor = document.createElement('a')
  anchor.href = downloadUrl
  anchor.download = 'sbpeye_search_results.csv'
  document.body.appendChild(anchor)
  anchor.click()
  anchor.remove()
  URL.revokeObjectURL(downloadUrl)
}

export async function downloadChecklistExcel(id: string, reference?: string | null): Promise<void> {
  const response = await fetch(`${API_BASE}/circulars/${encodeURIComponent(id)}/checklist.xlsx`)

  if (!response.ok) {
    const payload = await readErrorPayload(response)
    throw Object.assign(new Error(payload?.error || `Checklist export failed with ${response.status}`), {
      status: response.status,
      payload,
    }) as ApiError
  }

  const blob = await response.blob()
  const downloadUrl = URL.createObjectURL(blob)
  const anchor = document.createElement('a')
  anchor.href = downloadUrl
  const safeReference = (reference || id).replace(/[^A-Za-z0-9._-]+/g, '_').replace(/^[._]+|[._]+$/g, '')
  anchor.download = `${safeReference || 'circular'}_checklist.xlsx`
  document.body.appendChild(anchor)
  anchor.click()
  anchor.remove()
  URL.revokeObjectURL(downloadUrl)
}

interface ExportStatus {
  state: 'running' | 'ready' | 'failed'
  completed: number
  total: number
  missing: number
  error?: string
}

export async function downloadBatchZip(
  circularIds: string[],
  progress: (done: number, total: number) => void,
): Promise<number> {
  const form = new FormData()
  for (const id of circularIds) form.append('circular_ids', id)
  const job = await requestJson<{ job_id: string, total: number }>(
    '/circulars/batch_download?background=true', { method: 'POST', body: form },
  )
  const path = `/exports/${encodeURIComponent(job.job_id)}`
  progress(0, job.total)
  while (true) {
    const status = await requestJson<ExportStatus>(`${path}/status`, { cache: 'no-store' })
    progress(status.completed, status.total)
    if (status.state === 'failed') throw new Error(status.error || 'ZIP generation failed.')
    if (status.state === 'ready') {
      // Stream directly through the browser download manager, without a second Blob.
      const anchor = document.createElement('a')
      anchor.href = `${API_BASE}${path}/download`
      anchor.download = 'circulars_batch.zip'
      document.body.appendChild(anchor)
      anchor.click()
      anchor.remove()
      return status.missing
    }
    await new Promise(resolve => window.setTimeout(resolve, 1200))
  }
}

// --- Laws & regulations ---

export interface LawVersion {
  id: string
  content_hash?: string | null
  file_url?: string | null
  file_type?: string | null
  version_label?: string | null
  effective_from?: string | null
  pending: boolean
  is_current: boolean
  extraction_status?: string | null
  source?: string | null
  first_seen_at?: string | null
  last_seen_at?: string | null
  has_file: boolean
  /** Admin override of the currency tiers: this edition beats SBP's own copy. */
  pinned?: boolean
  uploaded_by?: string | null
  original_filename?: string | null
  /** Scanned pages whose text an AI model read. */
  machine_read_pages: number[]
}

export interface LawSummary {
  result_kind: 'law'
  id: string
  /** As SBP wrote it, version suffix and all. Prefer `display_title` for rendering. */
  title: string
  /** The title with its version suffix removed — the document's name, not its state. */
  display_title: string
  /** The stripped suffix, e.g. "Updated till July 16, 2026" or "being updated". */
  version_suffix?: string | null
  doc_type?: string | null
  part_label?: string | null
  part_order?: number | null
  parent_id?: string | null
  /** The container's name, when this document is a part. Never orphan a part. */
  parent_title?: string | null
  source_url?: string | null
  /**
   * SBP publishes this elsewhere. Stays true after an administrator uploads its text,
   * because SBP does still host it elsewhere — so this never means "we hold no copy".
   * Read `current_version` for that.
   */
  is_external: boolean
  /** `sbp_listing` | `upload` — who put this row here. */
  origin?: string | null
  /** An administrator's citation for the text we hold, shown in the provenance bar. */
  source_note?: string | null
  circular_id?: string | null
  listed_date?: string | null
  delisted_at?: string | null
  version_count: number
  current_version?: LawVersion | null
  summary?: string | null
  tags: string[]
  snippet: string
}

export interface LawChild {
  id: string
  title: string
  display_title: string
  part_label?: string | null
  part_order?: number | null
  has_content: boolean
  delisted_at?: string | null
}

export interface LawLinkedCircular {
  circular: CircularSummary
  link_type?: string | null
  detected_via?: string | null
  confidence?: number | null
}

/** The mirror of `LawLinkedCircular`: the same edge, read circular-first. */
export interface CircularRegulationLink {
  document: LawSummary
  link_type?: string | null
  detected_via?: string | null
  confidence?: number | null
}

/** The five analyses a law can carry. Consolidation is circular-only — laws have no chain. */
export type LawGenerationFeature =
  | 'summary'
  | 'tags'
  | 'checklist'
  | 'entities'
  | 'relationships'
export type LawGenerationAction = LawGenerationFeature | 'all'

export interface LawRelationship {
  /** made_under | amends | repeals | references */
  type: string
  confidence?: number | null
  detected_via?: string | null
  target_reference?: string | null
  document: {
    id: string
    title: string
    display_title: string
    doc_type: string | null
    part_label: string | null
  } | null
}

export interface LawDetail extends LawSummary {
  normalized_title?: string | null
  page_slug?: string | null
  first_seen_at?: string | null
  last_seen_at?: string | null
  versions: LawVersion[]
  parent?: { id: string; title: string; display_title: string } | null
  children: LawChild[]
  circular?: CircularSummary | null
  linked_circulars: LawLinkedCircular[]
  /** When each analysis last ran on the edition in force; null means never. */
  generation?: Record<LawGenerationFeature, string | null>
  checklist_available?: boolean
  entities?: CircularEntity[]
  relationships?: { outgoing: LawRelationship[]; incoming: LawRelationship[] }
}

export interface LawTypeCount {
  doc_type: string
  count: number
}

/** One row of `/api/laws/most_cited`: a top-level document and the circulars citing it. */
export interface MostCitedLaw {
  document: LawSummary
  /** Distinct circulars citing the document or any of its parts. */
  circular_count: number
  latest_cited_at: string | null
  part_count: number
}

export interface LawListFilters {
  q?: string
  doc_type?: string
  parent_id?: string
  top_level?: boolean
  include_delisted?: boolean
  /** `captured` orders by when the edition now in force was first seen, newest first. */
  sort_by?: 'title' | 'captured'
  page?: number
  per_page?: number
}

export async function getLaws(
  filters: LawListFilters = {},
  signal?: AbortSignal,
): Promise<PaginatedResponse<LawSummary>> {
  const {
    q = '',
    doc_type,
    parent_id,
    top_level,
    include_delisted,
    sort_by,
    page = 1,
    per_page = 100,
  } = filters

  return requestJson<PaginatedResponse<LawSummary>>(
    `/laws${toQueryString({ q, doc_type, parent_id, top_level, include_delisted, sort_by, page, per_page })}`,
    { signal },
  )
}

export async function getLawTypes(force = false): Promise<LawTypeCount[]> {
  return lawTypesCache.getOrFetch('types', () => requestJson<LawTypeCount[]>('/laws/types'), { force })
}

/** Twelve by default: it fills a grid of one, two, three or four columns without a ragged row. */
export async function getMostCitedLaws(limit = 12, force = false): Promise<MostCitedLaw[]> {
  return mostCitedLawsCache.getOrFetch(
    String(limit),
    async () => {
      const response = await requestJson<{ items: MostCitedLaw[] }>(`/laws/most_cited?limit=${limit}`)
      return response.items
    },
    { force },
  )
}

export async function getLawDetail(
  id: string,
  options?: AbortSignal | { signal?: AbortSignal; force?: boolean },
): Promise<LawDetail> {
  const opts = options instanceof AbortSignal ? { signal: options } : (options ?? {})
  return lawDetailCache.getOrFetch(
    id,
    () => requestJson<LawDetail>(`/laws/${encodeURIComponent(id)}`),
    opts,
  )
}

/** The text taken from one edition's file; '' where it has none. */
export async function getLawText(id: string, versionId: string, signal?: AbortSignal): Promise<string> {
  return lawTextCache.getOrFetch(
    versionId,
    async () => {
      const version = await requestJson<{ content_text?: string | null }>(
        `/laws/${encodeURIComponent(id)}/versions/${encodeURIComponent(versionId)}`)
      return version.content_text ?? ''
    },
    { signal },
  )
}

export async function startLawGeneration(
  id: string,
  feature: LawGenerationAction,
): Promise<AIGenerationJob> {
  return requestJson<AIGenerationJob>(`/laws/${encodeURIComponent(id)}/generate`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ feature }),
  })
}

export async function downloadLawChecklistExcel(id: string, title?: string | null): Promise<void> {
  const response = await fetch(`${API_BASE}/laws/${encodeURIComponent(id)}/checklist.xlsx`)

  if (!response.ok) {
    const payload = await readErrorPayload(response)
    throw Object.assign(
      new Error(payload?.error || `Checklist export failed with ${response.status}`),
      { status: response.status, payload },
    ) as ApiError
  }

  const blob = await response.blob()
  const downloadUrl = URL.createObjectURL(blob)
  const anchor = document.createElement('a')
  anchor.href = downloadUrl
  const stem = (title || id).replace(/[^A-Za-z0-9._-]+/g, '_').replace(/^[._]+|[._]+$/g, '')
  anchor.download = `${stem || 'document'}_checklist.xlsx`
  document.body.appendChild(anchor)
  anchor.click()
  anchor.remove()
  URL.revokeObjectURL(downloadUrl)
}

// --- Uploaded documents (docs/LAWS_UPLOADS_PLAN.md) ---

export interface LawUploadTarget {
  document_id: string
  title: string
  exists: boolean
  /** One line for the form's preview: "New document." or what it would attach to. */
  summary: string
  doc_type?: string | null
  origin?: string | null
  is_external: boolean
  is_delisted: boolean
  held_versions: number
  holds_text: boolean
  is_circular_backed: boolean
}

export interface LawUploadResult {
  document: LawSummary
  version: LawVersion
  created_document: boolean
  created_version: boolean
  extraction_status?: string | null
  /** False for a scanned PDF with no text layer — said now, not discovered later. */
  will_be_searchable: boolean
  is_current: boolean
  duplicate: boolean
  indexing: 'queued' | 'skipped'
  job_id?: string
}

/** A document in the Library tab, with its whole version timeline. */
export interface LawUploadRow extends LawSummary {
  versions: LawVersion[]
}

export interface LawUploadFields {
  title: string
  doc_type: string
  document_id?: string | null
  source_url?: string | null
  source_note?: string | null
  version_label?: string | null
  effective_from?: string | null
  pin?: boolean
}

export async function resolveLawUpload(
  title: string,
  documentId?: string | null,
): Promise<LawUploadTarget> {
  return requestJson<LawUploadTarget>('/laws/upload/resolve', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ title, document_id: documentId || null }),
  })
}

export async function uploadLaw(
  file: File,
  fields: LawUploadFields,
): Promise<LawUploadResult> {
  const body = new FormData()
  body.append('file', file)
  body.append('title', fields.title)
  body.append('doc_type', fields.doc_type)
  // Only non-empty values are sent: the server reads an empty string as a value, and an
  // empty `effective_from` would be an unparseable date rather than an absent one.
  for (const key of [
    'document_id',
    'source_url',
    'source_note',
    'version_label',
    'effective_from',
  ] as const) {
    const value = fields[key]
    if (value) body.append(key, value)
  }
  if (fields.pin) body.append('pin', 'true')
  // No Content-Type header: the browser sets it with the multipart boundary.
  const result = await requestJson<LawUploadResult>('/laws/upload', { method: 'POST', body })
  lawDetailCache.clear()
  lawTypesCache.clear()
  mostCitedLawsCache.clear()
  return result
}

export async function withdrawLaw(id: string): Promise<LawDetail> {
  const result = await requestJson<LawDetail>(`/laws/${encodeURIComponent(id)}/withdraw`, {
    method: 'POST',
  })
  lawDetailCache.set(id, result)
  return result
}

export async function restoreLaw(id: string): Promise<LawDetail> {
  const result = await requestJson<LawDetail>(`/laws/${encodeURIComponent(id)}/restore`, {
    method: 'POST',
  })
  lawDetailCache.set(id, result)
  return result
}

export async function pinLawVersion(id: string, versionId: string): Promise<LawDetail> {
  const result = await requestJson<LawDetail>(
    `/laws/${encodeURIComponent(id)}/versions/${encodeURIComponent(versionId)}/pin`,
    { method: 'POST' },
  )
  lawDetailCache.set(id, result)
  return result
}

export async function unpinLawVersion(id: string, versionId: string): Promise<LawDetail> {
  const result = await requestJson<LawDetail>(
    `/laws/${encodeURIComponent(id)}/versions/${encodeURIComponent(versionId)}/unpin`,
    { method: 'POST' },
  )
  lawDetailCache.set(id, result)
  return result
}

/** The archived file, served from our disk — never re-fetched from sbp.org.pk. */
export function buildLawFileUrl(id: string, versionId?: string | null): string {
  return `${API_BASE}/laws/${encodeURIComponent(id)}/file${toQueryString({ version_id: versionId })}`
}

/**
 * The same URL, framed for the browser's built-in PDF viewer: no thumbnail sidebar,
 * fitted to the frame's width. Chrome opens multi-page PDFs with the sidebar showing,
 * which in a dialog or reading pane takes a fifth of the width and leaves the page at
 * ~48%. Open parameters ride in the fragment, so the server never sees them and a
 * non-PDF response simply ignores them. Only for `src` on a frame — links that open or
 * download the file keep the plain URL.
 *
 * `page` is where to open it. Chrome and Firefox go there; Safari ignores it.
 */
export function pdfFrameUrl(url: string, page?: number | null): string {
  return url ? `${url}#${page ? `page=${page}&` : ''}navpanes=0&view=FitH` : ''
}

/** The page a link asks for (`?page=15`), or null. */
export function pageFromQuery(value: unknown): number | null {
  const page = Number(Array.isArray(value) ? value[0] : value)
  return Number.isInteger(page) && page > 0 ? page : null
}
