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
import ChatChart from '@/components/ChatChart.vue'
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
}>()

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
const answer = computed(() => answerSegments(props.message.content).map((segment) => (
  segment.kind === 'text'
    ? { kind: 'text' as const, html: props.renderMarkdown(segment.text, !props.message.pending) }
    : segment
)))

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
  <article class="chat-message" :class="message.role === 'user' ? 'user-message' : 'assistant-message'">
    <div class="chat-message-meta">
      <strong>{{ message.role === 'user' ? 'You' : 'Assistant' }}</strong>
      <div class="message-actions">
        <Button
          v-if="!message.pending || message.content"
          icon="pi pi-copy"
          text
          rounded
          size="small"
          severity="secondary"
          aria-label="Copy message"
          title="Copy as plain text"
          @click="emit('copy')"
        />
        <Button
          v-if="message.role === 'assistant' && !message.pending && message.content"
          icon="pi pi-download"
          text
          rounded
          size="small"
          severity="secondary"
          aria-label="Download answer as markdown"
          title="Download as Markdown"
          @click="emit('download')"
        />
        <Button
          v-if="message.role === 'user' && !message.pending"
          icon="pi pi-pencil"
          text
          rounded
          size="small"
          severity="secondary"
          aria-label="Edit message"
          title="Edit and regenerate"
          :disabled="sending"
          @click="emit('edit')"
        />
        <Button
          v-if="message.role === 'assistant' && !message.pending"
          icon="pi pi-refresh"
          text
          rounded
          size="small"
          severity="secondary"
          aria-label="Regenerate response"
          title="Regenerate"
          :disabled="sending"
          @click="emit('regenerate')"
        />
        <Button
          v-if="!message.pending"
          icon="pi pi-trash"
          text
          rounded
          size="small"
          severity="danger"
          aria-label="Delete message and following history"
          title="Delete from here"
          :disabled="sending"
          @click="emit('delete')"
        />
      </div>
    </div>

    <!-- Tool rounds, shown above the answer they produced. Live while the
         turn runs; once it is saved the same rounds come back from the
         server, one openable step at a time. -->
    <details
      v-if="message.steps?.length"
      class="assistant-steps"
    >
      <summary>
        <i class="pi pi-wrench" />
        <span>{{ message.steps.length }} research {{ message.steps.length === 1 ? 'step' : 'steps' }}</span>
        <i class="pi pi-chevron-right steps-chevron" />
      </summary>
      <ol>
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
    </details>
    <details
      v-else-if="liveSteps?.length"
      class="assistant-steps"
    >
      <summary>
        <i class="pi pi-wrench" />
        <span>{{ liveSteps.length }} research {{ liveSteps.length === 1 ? 'step' : 'steps' }}</span>
        <i class="pi pi-chevron-right steps-chevron" />
      </summary>
      <ol>
        <li v-for="(step, stepIndex) in liveSteps" :key="stepIndex">
          <span class="step-tools">{{ step.tools.join(' · ') }}</span>
          <p v-if="step.note">{{ step.note }}</p>
        </li>
      </ol>
    </details>

    <div v-if="editing" ref="editor" class="message-editor">
      <Textarea v-model="editDraft" rows="3" auto-resize aria-label="Edit message text" />
      <div class="message-editor-actions">
        <Button label="Cancel" size="small" text severity="secondary" @click="emit('cancel-edit')" />
        <Button label="Save and regenerate" size="small" :disabled="!editDraft.trim()" @click="emit('save-edit', editDraft)" />
      </div>
    </div>
    <div
      v-else-if="message.role === 'assistant'"
      class="answer-body"
      :class="{ 'has-chart': answer.some((segment) => segment.kind === 'chart') }"
    >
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
    <p v-else>{{ message.content }}</p>

    <!-- Warn-only answer checks (R6). They never change the answer; they say
         where it may not be what it looks like. -->
    <details
      v-if="message.role === 'assistant' && message.verification?.length"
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

    <div v-if="message.pending" class="assistant-activity">
      <i class="pi pi-spin pi-spinner" />
      <span>{{ activity }}</span>
      <span class="activity-elapsed">{{ elapsed }}</span>
    </div>

    <Button
      v-if="unanswered && !sending"
      class="retry-message"
      icon="pi pi-refresh"
      label="Retry"
      size="small"
      text
      @click="emit('retry')"
    />
  </article>
</template>
