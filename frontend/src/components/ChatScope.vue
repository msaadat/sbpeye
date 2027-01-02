<script setup lang="ts">
/** What a question is asked of: everything, or the documents attached to the conversation. */
import { computed, nextTick, onBeforeUnmount, onDeactivated, ref, watch } from 'vue'
import CircularResultContent from '@/components/CircularResultContent.vue'
import { displayTitle } from '@/lib/displayTitle'
import { lawName, lawTypeLabel } from '@/lib/lawName'
import { getCircularSearch, getLaws, type CircularSummary, type LawSummary } from '@/lib/api'

export interface AttachedDocument {
  id: string
  to: string
  label: string
  title: string
}

const props = defineProps<{
  attached: AttachedDocument[]
  /** A workspace's documents are its pins, which are changed in the workspace. */
  isWorkspace: boolean
}>()
const emit = defineEmits<{
  'add-circular': [circular: CircularSummary]
  'add-law': [law: LawSummary]
  remove: [id: string]
  clear: []
}>()

const root = ref<HTMLElement | null>(null)
const toggle = ref<HTMLButtonElement | null>(null)
const open = ref(false)
const query = ref('')
const circulars = ref<CircularSummary[]>([])
const laws = ref<LawSummary[]>([])
const searching = ref(false)
/** The words the results are for, so "nothing found" is only said once it is known. */
const answered = ref('')

const label = computed(() => {
  const count = props.attached.length
  if (props.isWorkspace) return `${count} pinned circular${count === 1 ? '' : 's'}`
  if (!count) return 'All circulars and laws'
  return count === 1 ? props.attached[0].label : `${count} documents attached`
})

const attachedIds = computed(() => new Set(props.attached.map((item) => item.id)))

/** Laws first, as there are few of them, unless a circular's number is being typed. */
const kinds = computed(() => (
  /\bcircular|\bno\b|\d\s+of\s+\d{2}/i.test(query.value) ? ['circulars', 'laws'] : ['laws', 'circulars']
))

let timer: number | undefined
let controller: AbortController | null = null

async function search() {
  controller?.abort()
  const text = query.value.trim()
  if (text.length < 2) {
    circulars.value = []
    laws.value = []
    answered.value = ''
    searching.value = false
    return
  }
  const current = new AbortController()
  controller = current
  searching.value = true
  // Each on its own: one failing is no reason to hide what the other found.
  const [foundCirculars, foundLaws] = await Promise.allSettled([
    getCircularSearch({ q: text, page: 1, per_page: 8 }, current.signal),
    getLaws({ q: text, per_page: 3 }, current.signal),
  ])
  if (current !== controller) return
  circulars.value = foundCirculars.status === 'fulfilled' ? foundCirculars.value.items : []
  // A listing row that is a circular is found as the circular.
  laws.value = foundLaws.status === 'fulfilled' ? foundLaws.value.items.filter((law) => !law.circular_id) : []
  answered.value = text
  searching.value = false
}

watch(query, () => {
  window.clearTimeout(timer)
  timer = window.setTimeout(() => void search(), 250)
})

function show() {
  open.value = true
  void nextTick(() => root.value?.querySelector<HTMLElement>('input, .scope-panel a')?.focus())
}

function close(returnFocus = false) {
  if (!open.value) return
  open.value = false
  query.value = ''
  if (returnFocus) toggle.value?.focus()
}

function closeFromOutside(event: PointerEvent) {
  if (!root.value?.contains(event.target as Node)) close()
}

watch(open, (isOpen) => {
  if (isOpen) document.addEventListener('pointerdown', closeFromOutside)
  else document.removeEventListener('pointerdown', closeFromOutside)
})
onDeactivated(() => close())
onBeforeUnmount(() => {
  window.clearTimeout(timer)
  controller?.abort()
  document.removeEventListener('pointerdown', closeFromOutside)
})

defineExpose({ close })
</script>

<template>
  <div ref="root" class="chat-scope" @keydown.escape.stop="close(true)">
    <button
      ref="toggle"
      type="button"
      class="scope-toggle"
      :aria-expanded="open"
      :title="attached.length ? 'Answers use these documents first' : 'Answers search everything. Attach documents for a narrower answer.'"
      @click="open ? close() : show()"
    >
      <i class="pi" :class="isWorkspace ? 'pi-bookmark' : 'pi-paperclip'" />
      <span>{{ label }}</span>
    </button>

    <div v-if="open" class="scope-panel" role="dialog" aria-label="Documents to search">
      <div v-if="!isWorkspace" class="sbp-search-field">
        <i class="pi pi-search" />
        <input v-model="query" type="search" placeholder="Attach a circular or law" aria-label="Attach a circular or law">
        <button v-if="query" type="button" class="sbp-search-clear" aria-label="Clear search" @click="query = ''"><i class="pi pi-times" /></button>
      </div>

      <div v-if="query.trim().length > 1" class="scope-list">
        <p v-if="searching && !answered" class="scope-note">Searching…</p>
        <p v-else-if="answered && !laws.length && !circulars.length" class="scope-note">Nothing found for “{{ answered }}”.</p>
        <template v-for="kind in kinds" v-else :key="kind">
          <template v-if="kind === 'laws' && laws.length">
            <p class="scope-note">Laws and regulations</p>
            <button
              v-for="law in laws"
              :key="law.id"
              type="button"
              class="scope-result"
              :disabled="attachedIds.has(law.id)"
              @click="emit('add-law', law)"
            >
              <span class="result-content">
                <strong>{{ lawName(law) }}</strong>
                <span class="result-facts"><span>{{ law.parent_title ? displayTitle(law.parent_title) : lawTypeLabel(law.doc_type) }}</span></span>
              </span>
              <i class="pi" :class="attachedIds.has(law.id) ? 'pi-check' : 'pi-plus'" />
            </button>
          </template>
          <template v-else-if="kind === 'circulars' && circulars.length">
            <p class="scope-note">Circulars</p>
            <button
              v-for="circular in circulars"
              :key="circular.id"
              type="button"
              class="scope-result"
              :disabled="attachedIds.has(circular.id)"
              @click="emit('add-circular', circular)"
            >
              <CircularResultContent :circular="circular" compact />
              <i class="pi" :class="attachedIds.has(circular.id) ? 'pi-check' : 'pi-plus'" />
            </button>
          </template>
        </template>
      </div>

      <template v-else>
        <p v-if="isWorkspace" class="scope-note">
          {{ attached.length ? 'Answers use the circulars pinned in this workspace first.' : 'Nothing is pinned in this workspace, so answers search everything.' }}
        </p>
        <p v-else-if="!attached.length" class="scope-note">
          Nothing is attached, so answers search every circular and law. Attach documents for a narrower answer.
        </p>
        <ul v-if="attached.length" class="scope-list">
          <li v-for="item in attached" :key="item.id">
            <RouterLink :to="item.to" :title="item.title">{{ item.label }}</RouterLink>
            <button v-if="!isWorkspace" type="button" :aria-label="`Remove ${item.title}`" title="Remove" @click="emit('remove', item.id)"><i class="pi pi-times" /></button>
          </li>
        </ul>
        <button v-if="attached.length && !isWorkspace" type="button" class="scope-clear" @click="emit('clear')">Search everything instead</button>
      </template>
    </div>
  </div>
</template>

<style scoped>
.chat-scope {
  min-width: 0;
}

.scope-toggle {
  display: inline-flex;
  align-items: center;
  gap: 0.5rem;
  max-width: 100%;
  min-height: 2.4rem;
  padding: 0 0.65rem;
  border: 0;
  border-radius: var(--sbp-radius);
  color: var(--sbp-muted);
  background: none;
  font: inherit;
  font-size: var(--sbp-fs-sm);
  cursor: pointer;
}

.scope-toggle:hover,
.scope-toggle[aria-expanded='true'] {
  color: var(--sbp-text);
  background: color-mix(in srgb, var(--sbp-green) 9%, var(--sbp-surface));
}

.scope-toggle span {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

/* Above the question box, which is at the bottom of the window. */
.scope-panel {
  position: absolute;
  bottom: calc(100% + 0.5rem);
  left: 0;
  z-index: 10;
  display: flex;
  flex-direction: column;
  gap: 0.4rem;
  width: min(26rem, 100%);
  max-height: min(28rem, 55vh);
  padding: 0.6rem;
  border: 1px solid var(--sbp-border);
  border-radius: 0.75rem;
  background: var(--sbp-surface);
  box-shadow: 0 18px 48px -12px rgb(0 0 0 / 0.35);
}

.scope-panel .sbp-search-field {
  flex: 0 0 auto;
  min-height: 2.5rem;
}

.scope-note {
  margin: 0;
  padding: 0.35rem 0.6rem;
  color: var(--sbp-muted);
  font-size: var(--sbp-fs-meta);
  line-height: 1.45;
}

.scope-list {
  min-height: 0;
  margin: 0;
  padding: 0;
  overflow: auto;
  overscroll-behavior: contain;
  list-style: none;
}

.scope-list li {
  display: flex;
  align-items: center;
  gap: 0.5rem;
  padding-left: 0.6rem;
  border-radius: var(--sbp-radius);
}

.scope-list li:hover {
  background: var(--sbp-subtle);
}

.scope-list a {
  flex: 1 1 auto;
  min-width: 0;
  padding-block: 0.45rem;
  color: var(--sbp-text);
  font-size: var(--sbp-fs-sm);
  line-height: 1.4;
  text-decoration: none;
  overflow-wrap: anywhere;
}

.scope-list a:hover {
  color: var(--sbp-green-text);
  text-decoration: underline;
}

.scope-list li button {
  display: grid;
  flex: 0 0 auto;
  place-items: center;
  width: 2.25rem;
  height: 2.25rem;
  border: 0;
  border-radius: var(--sbp-radius);
  color: var(--sbp-muted);
  background: none;
  cursor: pointer;
}

.scope-list li button:hover {
  color: var(--sbp-text);
}

.scope-result {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto;
  gap: 0.75rem;
  align-items: center;
  width: 100%;
  padding: 0.5rem 0.6rem;
  border: 0;
  border-radius: var(--sbp-radius);
  color: inherit;
  background: none;
  font: inherit;
  text-align: left;
  cursor: pointer;
}

.scope-result:hover:enabled {
  background: var(--sbp-subtle);
}

.scope-result:disabled {
  cursor: default;
}

.scope-result > i {
  color: var(--sbp-green-text);
  font-size: var(--sbp-fs-meta);
}

.scope-clear {
  flex: 0 0 auto;
  padding: 0.6rem;
  border: 0;
  border-top: 1px solid var(--sbp-border);
  color: var(--sbp-green-text);
  background: none;
  font: inherit;
  font-size: var(--sbp-fs-sm);
  text-align: left;
  cursor: pointer;
}

.scope-clear:hover {
  text-decoration: underline;
}

@media (max-width: 768px) and (min-height: 480px) {
  .scope-toggle,
  .scope-clear,
  .scope-list a {
    min-height: 2.75rem;
  }

  .scope-list a {
    display: flex;
    align-items: center;
  }

  .scope-list li button {
    width: 2.75rem;
    height: 2.75rem;
  }
}
</style>
