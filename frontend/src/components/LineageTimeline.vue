<script setup lang="ts">
/**
 * The circulars directly linked to this one, newest first, with this one marked among them.
 *
 * Direct links only: a chain three circulars deep is the relationship graph's job, or the
 * consolidated view's. A reference SBPEye does not hold has no date to sort by and nothing to
 * open, so those are listed after the timeline rather than placed on it by guesswork.
 */
import { computed, ref, watch } from 'vue'
import type { CircularDetail, CircularRelationship } from '@/lib/api'
import { displayTitle } from '@/lib/displayTitle'
import { formatMonth } from '@/lib/formatDate'
import { shortReference } from '@/lib/shortReference'

const props = defineProps<{ circular: CircularDetail }>()
const emit = defineEmits<{ select: [id: string] }>()

const VISIBLE = 6

const OUTGOING: Record<string, string> = {
  supersedes: 'Supersedes',
  amends: 'Amends',
  cancels: 'Cancels',
  clarifies: 'Clarifies',
  adds_to: 'Adds to',
}

const INCOMING: Record<string, string> = {
  supersedes: 'Superseded by',
  amends: 'Amended by',
  cancels: 'Cancelled by',
  clarifies: 'Clarified by',
  adds_to: 'Extended by',
}

// When two circulars are linked twice, the stronger statement is the one shown.
const STRENGTH = ['supersedes', 'cancels', 'amends', 'adds_to', 'clarifies']

interface Entry {
  key: string
  id: string | null
  type: string
  verb: string
  reference: string
  fullReference: string
  title: string
  date: string
  current: boolean
}

function strength(type: string): number {
  const index = STRENGTH.indexOf(type)
  return index === -1 ? STRENGTH.length : index
}

const entries = computed<Entry[]>(() => {
  const found = new Map<string, Entry>()
  const add = (relation: CircularRelationship, incoming: boolean) => {
    const other = incoming ? relation.source : relation.target
    const verbs = incoming ? INCOMING : OUTGOING
    const raw = other?.reference || (incoming ? relation.source_id : relation.target_reference || relation.target_id)
    const date = other?.date?.slice(0, 10) || ''
    const key = `${incoming ? 'in' : 'out'}:${other?.id || raw}`
    const held = found.get(key)
    if (held && strength(held.type) <= strength(relation.type)) return
    found.set(key, {
      key,
      id: other?.id ?? null,
      type: relation.type,
      verb: verbs[relation.type] ?? 'Related to',
      reference: shortReference(raw, date) || displayTitle(other?.title) || 'an unnamed circular',
      fullReference: raw || '',
      title: displayTitle(other?.title) || '',
      date,
      current: false,
    })
  }
  for (const relation of props.circular.relationships.outgoing) add(relation, false)
  for (const relation of props.circular.relationships.incoming) add(relation, true)
  return [...found.values()]
})

const timeline = computed<Entry[]>(() => {
  const current: Entry = {
    key: 'current',
    id: null,
    type: '',
    verb: 'This circular',
    reference: '',
    fullReference: '',
    title: '',
    date: props.circular.date?.slice(0, 10) || '',
    current: true,
  }
  return [...entries.value.filter((entry) => entry.id && entry.date), current]
    .sort((a, b) => b.date.localeCompare(a.date))
})

const unplaced = computed(() => entries.value.filter((entry) => !entry.id || !entry.date))

const expanded = ref(false)
watch(() => props.circular.id, () => { expanded.value = false })

// This circular is always on the timeline, even when folding would have hidden it.
const visible = computed(() => expanded.value
  ? timeline.value
  : timeline.value.filter((entry, index) => index < VISIBLE || entry.current))
const visibleUnplaced = computed(() => expanded.value ? unplaced.value : unplaced.value.slice(0, 3))
const hiddenCount = computed(() =>
  timeline.value.length - visible.value.length + unplaced.value.length - visibleUnplaced.value.length)
// The hidden circulars are newer than this one when it was pulled up past the fold, so the
// button stands in the gap they left rather than below it, where it would promise older ones.
const gapBeforeCurrent = computed(() => !expanded.value
  && timeline.value.findIndex((entry) => entry.current) > VISIBLE)
const foldable = computed(() => timeline.value.length > VISIBLE + 1 || unplaced.value.length > 3)
</script>

<template>
  <div class="lineage">
    <ol v-if="timeline.length > 1" class="lineage-list">
      <template v-for="entry in visible" :key="entry.key">
      <li v-if="entry.current && gapBeforeCurrent" class="lineage-entry is-gap">
        <button type="button" class="lineage-more" aria-expanded="false" @click="expanded = true">Show {{ hiddenCount }} more</button>
      </li>
      <li
        class="lineage-entry"
        :class="{ 'is-current': entry.current }"
        :aria-current="entry.current ? 'true' : undefined"
      >
        <span class="lineage-verb">
          {{ entry.verb }}
          <button
            v-if="entry.id"
            type="button"
            class="lineage-link"
            :title="entry.fullReference"
            @click="emit('select', entry.id)"
          >{{ entry.reference }}</button>
        </span>
        <span class="lineage-note">
          {{ [formatMonth(entry.date), entry.title].filter(Boolean).join(' · ') }}
        </span>
      </li>
      </template>
    </ol>

    <ul v-if="visibleUnplaced.length" class="lineage-unplaced">
      <li v-for="entry in visibleUnplaced" :key="entry.key">
        {{ entry.verb }}
        <button v-if="entry.id" type="button" class="lineage-link" @click="emit('select', entry.id)">{{ entry.reference }}</button>
        <template v-else>{{ entry.reference }} <span class="lineage-note">(not in SBPEye)</span></template>
      </li>
    </ul>

    <button v-if="foldable && !gapBeforeCurrent" type="button" class="lineage-more" :aria-expanded="expanded" @click="expanded = !expanded">
      {{ expanded ? 'Show fewer' : `Show ${hiddenCount} more` }}
    </button>
  </div>
</template>

<style scoped>
.lineage {
  display: grid;
  gap: 0.75rem;
  justify-items: start;
  font-size: var(--sbp-fs-sm);
  line-height: 1.4;
}

.lineage-list,
.lineage-unplaced {
  display: grid;
  gap: 0.8rem;
  width: 100%;
  margin: 0;
  padding: 0;
  list-style: none;
}

.lineage-unplaced {
  gap: 0.35rem;
}

.lineage-entry {
  position: relative;
  display: grid;
  gap: 0.1rem;
  padding-left: 1.6rem;
}

.lineage-entry::before {
  content: '';
  position: absolute;
  top: 0.3rem;
  left: 0;
  width: 0.75rem;
  height: 0.75rem;
  border: 2px solid var(--sbp-green-text);
  border-radius: 50%;
  background: var(--sbp-bg);
}

.lineage-entry:not(:last-child)::after {
  content: '';
  position: absolute;
  top: 1.15rem;
  bottom: -1rem;
  left: calc(0.375rem - 1px);
  width: 2px;
  background: var(--sbp-border);
}

.lineage-entry.is-gap::before {
  display: none;
}

.lineage-entry.is-gap:not(:last-child)::after {
  top: -0.2rem;
}

.lineage-entry.is-current::before {
  background: var(--sbp-green-text);
  box-shadow: 0 0 0 4px color-mix(in srgb, var(--sbp-green-text) 18%, transparent);
}

.lineage-entry.is-current .lineage-verb {
  font-weight: 600;
}

.lineage-note {
  display: -webkit-box;
  overflow: hidden;
  -webkit-box-orient: vertical;
  -webkit-line-clamp: 2;
  color: var(--sbp-muted);
  font-size: var(--sbp-fs-meta);
}

.lineage-unplaced .lineage-note {
  display: inline;
}

.lineage-link,
.lineage-more {
  padding: 0;
  border: 0;
  color: var(--sbp-green-text);
  background: none;
  font: inherit;
  text-align: left;
  text-decoration: underline;
  text-decoration-color: color-mix(in srgb, currentColor 45%, transparent);
  text-underline-offset: 0.18em;
  cursor: pointer;
}

.lineage-link:hover,
.lineage-more:hover {
  text-decoration-color: currentColor;
}
</style>
