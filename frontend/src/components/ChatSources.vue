<script setup lang="ts">
/** The documents an answer cites, each with the sentence in it that bears the answer out. */
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { circularStanding, standingColor, standingLabel } from '@/lib/circularStatus'
import { displayTitle } from '@/lib/displayTitle'
import { getAnswerSources, type AnswerSource } from '@/lib/api'

const props = defineProps<{ sessionId: string; messageId: string }>()
const emit = defineEmits<{ shown: [] }>()

const SHOWN = 6
const sources = ref<AnswerSource[]>([])
const showAll = ref(false)
// One more is shown rather than a button that would reveal it.
const folds = computed(() => sources.value.length > SHOWN + 1)
const visible = computed(() => (folds.value && !showAll.value ? sources.value.slice(0, SHOWN) : sources.value))

let controller: AbortController | null = null

watch(() => props.messageId, async (messageId) => {
  controller?.abort()
  const current = new AbortController()
  controller = current
  try {
    const found = await getAnswerSources(props.sessionId, messageId, current.signal)
    if (current !== controller) return
    sources.value = found
    if (found.length) emit('shown')
  } catch {
    // The answer's own links still open every document it cites.
  }
}, { immediate: true })
onBeforeUnmount(() => controller?.abort())

/** The same addresses the links in the answer use, so they open the same way. */
function href(source: AnswerSource): string {
  const id = encodeURIComponent(source.id)
  if (source.kind === 'circular') return `/circulars/${id}`
  if (source.kind === 'law') return `/laws/${id}${source.page ? `?page=${source.page}` : ''}`
  return `/documents/open?id=${id}${source.page ? `&page=${source.page}` : ''}`
}

/** In force is the default and goes unsaid, as in the lists of circulars. */
const standing = (source: AnswerSource) => (
  source.status && circularStanding(source.status) !== 'in-force' ? standingLabel(source.status) : '')
</script>

<template>
  <section v-if="sources.length" class="chat-sources" aria-label="Sources">
    <h3>Sources</h3>
    <div class="source-cards">
      <a v-for="source in visible" :key="`${source.kind}:${source.id}`" class="source-card" :href="href(source)" data-document-link="true">
        <strong>{{ source.kind === 'attachment' ? source.label : displayTitle(source.label) }}</strong>
        <span v-if="source.quote" class="source-quote">“{{ source.quote }}”</span>
        <span v-else-if="source.title && source.title !== source.label" class="source-title">{{ displayTitle(source.title) }}</span>
        <span v-if="standing(source) || source.page || source.machine_read || (source.kind === 'attachment' && source.quote)" class="source-facts">
          <span v-if="standing(source)" :style="{ color: standingColor(source.status) }">{{ standing(source) }}</span>
          <span v-if="source.kind === 'attachment' && source.quote && source.title">{{ source.title }}</span>
          <span v-if="source.page">Page {{ source.page }}</span>
          <span v-if="source.machine_read">Scan read by AI</span>
        </span>
      </a>
    </div>
    <button v-if="folds" type="button" class="source-more" :aria-expanded="showAll" @click="showAll = !showAll">
      {{ showAll ? 'Show fewer' : `Show all ${sources.length}` }}
    </button>
  </section>
</template>

<style scoped>
.chat-sources {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 0.7rem;
}

h3 {
  margin: 0;
  font-size: var(--sbp-fs-body);
  font-weight: 600;
}

.source-cards {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(13.5rem, 1fr));
  gap: 0.75rem;
}

.source-card {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 0.45rem;
  align-content: start;
  padding: 0.85rem;
  border: 1px solid var(--sbp-border);
  border-radius: 0.6rem;
  color: var(--sbp-text);
  line-height: 1.4;
  text-decoration: none;
  overflow-wrap: anywhere;
}

.source-card:hover {
  border-color: color-mix(in srgb, var(--sbp-green) 45%, var(--sbp-border));
  background: color-mix(in srgb, var(--sbp-green) 5%, var(--sbp-surface));
}

.source-card strong {
  font-size: var(--sbp-fs-sm);
  font-weight: 600;
}

.source-quote {
  color: var(--sbp-muted);
  font-family: var(--sbp-font-serif);
  font-size: var(--sbp-fs-sm);
  line-height: 1.5;
}

.source-title,
.source-facts {
  color: var(--sbp-muted);
  font-size: var(--sbp-fs-meta);
}

.source-facts {
  display: flex;
  flex-wrap: wrap;
  gap: 0.1rem 0.75rem;
}

.source-more {
  justify-self: start;
  padding: 0;
  border: 0;
  color: var(--sbp-green-text);
  background: none;
  font: inherit;
  font-size: var(--sbp-fs-sm);
  text-decoration: underline;
  text-underline-offset: 0.18em;
  cursor: pointer;
}

@media (max-width: 768px) and (min-height: 480px) {
  .source-more {
    min-height: 2.75rem;
  }
}
</style>
