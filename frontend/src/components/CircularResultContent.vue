<script setup lang="ts">
import { computed } from 'vue'
import Tag from 'primevue/tag'
import type { CircularSummary } from '@/lib/api'
import { circularStanding, standingLabel } from '@/lib/circularStatus'
import { displayTitle } from '@/lib/displayTitle'
import { formatDate } from '@/lib/formatDate'
import { shortReference } from '@/lib/shortReference'

const props = withDefaults(defineProps<{
  circular: CircularSummary
  /** Title and one line of facts: the list beside an open circular. */
  compact?: boolean
  maxTags?: number
}>(), {
  compact: false,
  maxTags: 3,
})

const standing = computed(() => circularStanding(props.circular.status))
// "In force" is not said in a list: it is the default, and repeating it on every row hides
// the rows that differ. The open circular always shows its standing.
const status = computed(() => props.circular.status && standing.value !== 'in-force'
  ? standingLabel(props.circular.status)
  : '')
const isPast = computed(() => standing.value === 'superseded' || standing.value === 'cancelled')
const reference = computed(() => (props.compact
  ? shortReference(props.circular.reference, props.circular.date)
  : props.circular.reference) || 'No reference')
</script>

<template>
  <span class="result-content" :class="{ 'is-past': isPast }">
    <strong>{{ displayTitle(circular.title) }}</strong>
    <span v-if="!compact && circular.snippet" class="result-snippet" v-html="circular.snippet" />
    <span v-else-if="!compact && circular.summary" class="result-snippet">{{ circular.summary.replace(/\*\*/g, '') }}</span>
    <span class="result-facts" :title="compact ? circular.reference || undefined : undefined">
      <span>{{ reference }}</span>
      <span>{{ formatDate(circular.date, 'Not dated') }}</span>
      <span v-if="status">{{ status }}</span>
    </span>
    <span v-if="circular.source_page" class="result-reference-location">
      {{ circular.source_ref || `Page ${circular.source_page}` }}
    </span>
    <span v-if="!compact && maxTags && circular.tags?.length" class="result-tags">
      <Tag
        v-for="item in circular.tags.slice(0, maxTags)"
        :key="item"
        :value="item"
        severity="secondary"
      />
    </span>
  </span>
</template>
