<script setup lang="ts">
/**
 * One message in a conversation.
 *
 * A component rather than a block in ChatView's template, so a token, a timer tick or a
 * keystroke re-renders the message it belongs to instead of every message in the thread.
 */
import { computed, nextTick, ref, watch } from 'vue'
import Button from 'primevue/button'
import Textarea from 'primevue/textarea'
import AnswerFigures from '@/components/AnswerFigures.vue'
import ChatChart from '@/components/ChatChart.vue'
import ChatSources from '@/components/ChatSources.vue'
import { answerFigures, withoutFigures } from '@/lib/answerFigures'
import { answerSegments } from '@/lib/chatCharts'
import { displayTitle } from '@/lib/displayTitle'
import {
  getChatMessageStep,
  type AnswerWarning,
  type ChatMessage,
  type ChatStep,
} from '@/lib/api'

export interface LocalMessage extends ChatMessage {
  pending?: boolean
  /** Stable DOM key across stream-end reconciliation so finished bubbles never remount or re-animate. */
  renderKey?: string
}

export interface TurnStep {
  tools: string[]
  note: string
}

const props = defineProps<{
  message: LocalMessage
  sessionId: string | null
  sending: boolean
  editing: boolean
  /** A question with no answer after it, which offers a retry. */
  unanswered: boolean
  /** Tool rounds of the turn that just ran, until the saved message carries its own. */
  liveSteps?: TurnStep[]
  activity: string
  elapsed: string
  /** The view's renderers: they share one citation cache across the thread. */
  renderMarkdown: (content: string, cacheable?: boolean) => string
  normalizeCitations: (content: string) => string
}>()

const emit = defineEmits<{
  copy: []
  download: []
  edit: []
  'cancel-edit': []
  'save-edit': [draft: string]
  regenerate: []
  delete: []
  retry: []
  'citation-click': [event: MouseEvent]
  /** It grew after it was shown, for a reader who is at the end of the thread. */
  grown: []
}>()

const showSteps = ref(false)
const hasSteps = computed(() => Boolean(props.message.steps?.length || props.liveSteps?.length))
/** A saved answer that cites something; one still being written has no address yet. */
const citesSources = computed(() => Boolean(props.sessionId) && !props.message.pending
  && !props.message.id.startsWith('assistant-') && /\[\[(circular|attachment|law):/.test(props.message.content))

const editDraft = ref('')
const editor = ref<HTMLDivElement | null>(null)
watch(() => props.editing, async (editing) => {
  if (!editing) return
  editDraft.value = props.message.content
  await nextTick()
  // Not `autofocus`: browsers ignore it once anything has had focus, and what was typed
  // went into the composer.
  const field = editor.value?.querySelector('textarea')
  field?.focus()
  field?.setSelectionRange(field.value.length, field.value.length)
}, { immediate: true })

// Computed, so the once-a-second elapsed timer does not re-parse a streaming answer.
const answer = computed(() => answerSegments(withoutFigures(props.message.content, props.message.pending)).map((segment) => (
  segment.kind === 'text'
    ? { kind: 'text' as const, html: props.renderMarkdown(segment.text, !props.message.pending) }
    : segment
)))

// Not while it is being written: nothing has checked them yet.
const figures = computed(() => (props.message.pending ? [] : answerFigures(props.message.content)))

// What each opened step found, keyed `${messageId}:${index}`. A finished turn's
// evidence is several times the size of the answer it produced and is rarely read,
// so it does not travel with the conversation: a step is fetched when someone opens
// it, and kept afterwards because a stored step never changes.
const stepDetails = ref<Record<string, ChatStep>>({})
const stepPending = ref<Record<string, boolean>>({})
const stepErrors = ref<Record<string, string>>({})

/** One answer check as renderable markdown: the citation, what is wrong, and what
    replaced or amended it — rendered like the answer so its citations open the same way. */
function warningMarkdown(warning: AnswerWarning): string {
  const related = warning.related?.length ? ` See ${warning.related.join(', ')}.` : ''
  return `${warning.citation} — ${warning.message}${related}`
}

/** A withdrawn circular cited as current is worth opening unasked; the rest are not. */
const hasHighWarning = computed(() =>
  Boolean(props.message.verification?.some((warning) => warning.severity === 'high')),
)

function stepKey(index: number): string {
  return `${props.message.id}:${index}`
}

/** What an opened step found, or nothing while it is still closed. */
function stepDetail(index: number): ChatStep | undefined {
  return stepDetails.value[stepKey(index)]
}

function stepArguments(step: ChatStep): string {
  return Object.entries(step.arguments || {})
    .map(([key, value]) => `${key}: ${String(value)}`)
    .join(' · ')
}

/** Fetch one stored step the first time it is opened, and never again: a step is a
    record of something that already happened, so it cannot change under the reader. */
async function openStep(index: number, event: Event) {
  if (!(event.target as HTMLDetailsElement).open) return
  const { sessionId } = props
  const key = stepKey(index)
  if (!sessionId || stepDetails.value[key] || stepPending.value[key]) return

  stepPending.value[key] = true
  delete stepErrors.value[key]
  try {
    const payload = await getChatMessageStep(sessionId, props.message.id, index)
    stepDetails.value[key] = payload.step
  } catch (error) {
    stepErrors.value[key] = error instanceof Error
      ? error.message
      : 'Unable to load this research step.'
  } finally {
    delete stepPending.value[key]
  }
}
</script>

<template>
  <article v-if="message.role === 'user'" class="chat-message user-message" aria-label="Your question">
    <div v-if="editing" ref="editor" class="message-editor">
      <Textarea v-model="editDraft" rows="3" auto-resize aria-label="Edit message text" />
      <div class="message-editor-actions">
        <Button label="Cancel" size="small" text severity="secondary" @click="emit('cancel-edit')" />
        <Button label="Save and regenerate" size="small" :disabled="!editDraft.trim()" @click="emit('save-edit', editDraft)" />
      </div>
    </div>
    <template v-else>
      <p class="user-bubble">{{ message.content }}</p>
      <div v-if="!message.pending" class="message-actions">
        <Button icon="pi pi-copy" text size="small" severity="secondary" aria-label="Copy message" title="Copy" @click="emit('copy')" />
        <Button icon="pi pi-pencil" text size="small" severity="secondary" aria-label="Edit message" title="Edit and ask again" :disabled="sending" @click="emit('edit')" />
        <Button icon="pi pi-trash" text size="small" severity="secondary" aria-label="Delete message and following history" title="Delete from here" :disabled="sending" @click="emit('delete')" />
        <Button v-if="unanswered && !sending" icon="pi pi-refresh" label="Retry" size="small" text class="retry-message" @click="emit('retry')" />
      </div>
    </template>
  </article>

  <article v-else class="chat-message assistant-message" aria-label="Answer">
    <AnswerFigures v-if="figures.length" class="answer-band" :figures="figures" />
    <div v-if="message.content" class="answer-body">
      <template v-for="(segment, segmentIndex) in answer" :key="segmentIndex">
        <div
          v-if="segment.kind === 'text'"
          class="markdown-body"
          v-html="segment.html"
          @click="emit('citation-click', $event)"
        />
        <ChatChart v-else :chart="segment.chart" :pending="message.pending" />
      </template>
    </div>

    <!-- Warn-only answer checks (R6). They never change the answer; they say
         where it may not be what it looks like. -->
    <details
      v-if="message.verification?.length"
      class="answer-checks"
      :open="hasHighWarning"
    >
      <summary>
        <i class="pi pi-exclamation-triangle" />
        <span>
          {{ message.verification.length }} citation
          {{ message.verification.length === 1 ? 'check' : 'checks' }} flagged
        </span>
        <i class="pi pi-chevron-right steps-chevron" />
      </summary>
      <ul @click="emit('citation-click', $event)">
        <li
          v-for="(warning, warningIndex) in message.verification"
          :key="warningIndex"
          :class="`answer-check answer-check-${warning.severity}`"
        >
          <span class="answer-check-kind">
            {{ warning.check === 'supersession' ? 'Superseded or amended' : 'Not read' }}
          </span>
          <div class="answer-check-body" v-html="renderMarkdown(warningMarkdown(warning))" />
        </li>
      </ul>
    </details>

    <ChatSources
      v-if="citesSources"
      :session-id="sessionId!"
      :message-id="message.id"
      @click="emit('citation-click', $event)"
      @shown="emit('grown')"
    />

    <div class="answer-foot">
      <div v-if="message.pending" class="assistant-activity">
        <i class="pi pi-spin pi-spinner" />
        <span>{{ activity }}</span>
        <span class="activity-elapsed">{{ elapsed }}</span>
      </div>
      <Button v-if="message.content" icon="pi pi-copy" label="Copy" text size="small" severity="secondary" title="Copy as plain text" @click="emit('copy')" />
      <template v-if="!message.pending">
        <Button v-if="message.content" icon="pi pi-download" label="Download" text size="small" severity="secondary" title="Download as Markdown" @click="emit('download')" />
        <Button icon="pi pi-refresh" label="Regenerate" text size="small" severity="secondary" title="Answer the question again" :disabled="sending" @click="emit('regenerate')" />
        <Button icon="pi pi-trash" text size="small" severity="secondary" aria-label="Delete message and following history" title="Delete from here" :disabled="sending" @click="emit('delete')" />
      </template>
      <Button v-if="hasSteps" class="steps-toggle" label="How it searched" text size="small" severity="secondary" :aria-expanded="showSteps" @click="showSteps = !showSteps" />
    </div>

    <!-- The searches behind the answer. Live while it is written; once it is saved the same
         ones come back from the server, each opened on its own. -->
    <div v-if="hasSteps && showSteps" class="assistant-steps">
      <ol v-if="message.steps?.length">
        <li v-for="(header, stepIndex) in message.steps" :key="stepIndex">
          <details
            class="research-step"
            @toggle="openStep(stepIndex, $event)"
          >
            <summary>
              <span class="step-tools">{{ header.label }}</span>
              <i class="pi pi-chevron-right steps-chevron" />
            </summary>
            <div class="step-detail" @click="emit('citation-click', $event)">
              <p v-if="stepPending[stepKey(stepIndex)]" class="step-status">
                <i class="pi pi-spin pi-spinner" />
                <span>Loading</span>
              </p>
              <p
                v-else-if="stepErrors[stepKey(stepIndex)]"
                class="step-status step-status-error"
              >
                {{ stepErrors[stepKey(stepIndex)] }}
              </p>
              <template v-else-if="stepDetail(stepIndex)">
                <p v-if="stepDetail(stepIndex)!.note" class="step-note">
                  {{ stepDetail(stepIndex)!.note }}
                </p>
                <p class="step-meta">
                  <span
                    v-if="stepArguments(stepDetail(stepIndex)!)"
                    class="step-arguments"
                  >{{ stepArguments(stepDetail(stepIndex)!) }}</span>
                  <span class="step-summary">{{ stepDetail(stepIndex)!.summary }}</span>
                </p>
                <p
                  v-if="stepDetail(stepIndex)!.error"
                  class="step-status step-status-error"
                >
                  {{ stepDetail(stepIndex)!.error }}
                </p>
                <ul v-if="stepDetail(stepIndex)!.hits?.length" class="step-hits">
                  <li
                    v-for="(hit, hitIndex) in stepDetail(stepIndex)!.hits"
                    :key="hitIndex"
                  >
                    <span
                      v-if="hit.citation"
                      class="step-hit-citation"
                      v-html="normalizeCitations(hit.citation)"
                    />
                    <span v-else class="step-hit-title">{{ displayTitle(hit.title) }}</span>
                    <span class="step-hit-meta">
                      <span v-if="hit.reference">{{ hit.reference }}</span>
                      <span v-if="hit.date">{{ hit.date }}</span>
                      <span v-if="hit.department">{{ hit.department }}</span>
                      <span v-if="hit.status" class="step-hit-status">{{ hit.status }}</span>
                      <span v-if="hit.match?.length">{{ hit.match.join(' + ') }}</span>
                    </span>
                    <p v-if="hit.snippet" class="step-hit-snippet">{{ hit.snippet }}</p>
                    <p v-if="hit.note" class="step-hit-note">{{ hit.note }}</p>
                  </li>
                </ul>
              </template>
            </div>
          </details>
        </li>
      </ol>
      <ol v-else>
        <li v-for="(step, stepIndex) in liveSteps" :key="stepIndex">
          <span class="step-tools">{{ step.tools.join(', ') }}</span>
          <p v-if="step.note">{{ step.note }}</p>
        </li>
      </ol>
    </div>
  </article>
</template>

<style scoped>
.chat-message {
  min-width: 0;
  animation: sbp-rise-in 0.22s var(--sbp-ease) both;
}

.user-message {
  display: flex;
  flex-direction: row-reverse;
  align-items: center;
  gap: 0.25rem;
}

.user-bubble {
  max-width: 85%;
  margin: 0;
  padding: 0.7rem 1.1rem;
  border-radius: 0.9rem 0.9rem 0.25rem 0.9rem;
  color: #fff;
  background: var(--sbp-deep);
  line-height: 1.5;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

.assistant-message {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 1.1rem;
  padding: 1.25rem 1.5rem 0.75rem;
  border-radius: 0.75rem;
  background: var(--sbp-surface);
  box-shadow: var(--sbp-shadow-paper);
}

/* The top of the card, edge to edge. */
.answer-band {
  margin: -1.25rem -1.5rem 0;
  padding: 1.25rem 1.5rem;
  border-radius: 0.75rem 0.75rem 0 0;
}

.answer-body {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 0.9rem;
  line-height: 1.6;
}

.message-actions {
  display: flex;
  flex: 0 0 auto;
  align-items: center;
}

.message-actions .p-button-icon-only {
  width: 2rem;
  height: 2rem;
}

/* Kept out of sight until they are wanted, and never where there is no pointer to ask. */
@media (hover: hover) {
  .message-actions .p-button-icon-only {
    opacity: 0;
    transition: opacity 120ms ease;
  }

  .user-message:is(:hover, :focus-within) .p-button-icon-only {
    opacity: 1;
  }
}

.message-editor {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 0.5rem;
  width: 100%;
  padding: 0.75rem;
  border-radius: 0.75rem;
  background: var(--sbp-surface);
  box-shadow: var(--sbp-shadow-paper);
}

.message-editor .p-textarea {
  width: 100%;
}

.message-editor-actions {
  display: flex;
  justify-content: flex-end;
  gap: 0.25rem;
}

.answer-foot {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.15rem;
  margin-inline: -0.65rem;
}

.steps-toggle {
  margin-left: auto;
}

.assistant-activity {
  display: flex;
  flex: 1 1 12rem;
  align-items: center;
  gap: 0.5rem;
  min-height: 2rem;
  padding-inline: 0.65rem;
  color: var(--sbp-muted);
  font-size: var(--sbp-fs-sm);
}

.activity-elapsed {
  font-variant-numeric: tabular-nums;
}

/* Warn-only answer checks (R6), under the answer they are about. */
.answer-checks {
  border-radius: var(--sbp-radius);
  background: color-mix(in srgb, var(--sbp-warning) 6%, transparent);
  font-size: var(--sbp-fs-meta);
}

.answer-checks > summary {
  display: flex;
  align-items: center;
  gap: 0.4rem;
  padding: 0.35rem 0.5rem;
  /* The warning colour alone measures 4.1:1 on this tint. */
  color: color-mix(in srgb, var(--sbp-warning) 80%, var(--sbp-text));
  cursor: pointer;
  list-style: none;
}

.answer-checks > summary::-webkit-details-marker {
  display: none;
}

.answer-checks > summary .steps-chevron {
  margin-left: auto;
  font-size: 0.75em;
  transition: transform 0.15s ease;
}

.answer-checks[open] > summary .steps-chevron {
  transform: rotate(90deg);
}

.answer-checks ul {
  margin: 0;
  padding: 0 0.6rem 0.5rem;
  list-style: none;
  display: grid;
  gap: 0.45rem;
}

.answer-check {
  display: grid;
  gap: 0.15rem;
  min-width: 0;
}

.answer-check-kind {
  font-weight: 600;
  color: var(--sbp-muted);
}

.answer-check-high .answer-check-kind {
  color: var(--sbp-danger);
}

.answer-check-body {
  overflow-wrap: anywhere;
}

.answer-check-body :deep(p) {
  margin: 0;
}

.assistant-steps {
  padding-block: 0.75rem 0.5rem;
  border-top: 1px solid var(--sbp-border);
  color: var(--sbp-muted);
  font-size: var(--sbp-fs-meta);
}

.assistant-steps ol {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 0.35rem;
  margin: 0;
  padding: 0;
  list-style: none;
}

.assistant-steps p {
  margin: 0.1rem 0 0;
  line-height: 1.45;
}

.steps-chevron {
  font-size: 0.75em;
  transition: transform 0.15s ease;
}

/* A saved step opens onto what the tool actually returned. The row stays the same
   height closed, so a turn's step list reads as a list whether or not anything in
   it has been opened. */
.research-step > summary {
  display: flex;
  align-items: center;
  gap: 0.4rem;
  cursor: pointer;
  list-style: none;
}

.research-step > summary::-webkit-details-marker {
  display: none;
}

.research-step[open] > summary .steps-chevron {
  transform: rotate(90deg);
}

.step-detail {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 0.35rem;
  margin: 0.3rem 0 0.5rem;
  padding: 0.45rem 0.55rem;
  border-left: 2px solid var(--sbp-border);
  background: var(--sbp-surface);
  border-radius: var(--sbp-radius-sm);
}

.step-status {
  display: flex;
  align-items: center;
  gap: 0.35rem;
  margin: 0;
}

.step-status-error {
  color: var(--sbp-danger);
}

.step-note {
  margin: 0;
  color: var(--sbp-text);
  line-height: 1.45;
}

.step-meta {
  display: flex;
  flex-wrap: wrap;
  gap: 0.25rem 0.5rem;
  margin: 0;
}

.step-arguments {
  overflow-wrap: anywhere;
}

.step-hits {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 0.4rem;
  margin: 0;
  padding: 0;
  list-style: none;
}

.step-hits > li {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 0.15rem;
  padding-top: 0.35rem;
  border-top: 1px solid var(--sbp-border);
}

.step-hits > li:first-child {
  padding-top: 0;
  border-top: none;
}

.step-hit-title {
  color: var(--sbp-text);
}

.step-hit-meta {
  display: flex;
  flex-wrap: wrap;
  gap: 0.2rem 0.45rem;
  font-size: var(--sbp-fs-eyebrow);
  text-transform: uppercase;
  letter-spacing: 0.04em;
}

.step-hit-status {
  color: var(--sbp-warning);
}

.step-hit-snippet {
  margin: 0;
  color: var(--sbp-text);
  line-height: 1.45;
}

.step-hit-note {
  margin: 0;
  font-style: italic;
}

@media (max-width: 768px) and (min-height: 480px) {
  .assistant-message {
    padding: 1rem 1rem 0.5rem;
  }

  .answer-band {
    margin: -1rem -1rem 0;
    padding: 1rem;
  }

  .user-message {
    flex-direction: column;
    align-items: flex-end;
    gap: 0;
  }

  .message-actions .p-button,
  .answer-foot .p-button {
    min-width: 2.75rem;
    min-height: 2.75rem;
  }

  /* The four actions fit one line of a phone. */
  .answer-foot {
    gap: 0;
    margin-inline: -0.5rem;
  }

  .answer-foot .p-button {
    padding-inline: 0.5rem;
  }

  .research-step > summary {
    min-height: 2.75rem;
  }
}

@media (prefers-reduced-motion: reduce) {
  .chat-message {
    animation: none;
  }
}
</style>
