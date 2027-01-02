<script setup lang="ts">
/** The values a short circular is about, set large (lib/keyFigures.ts decides which). */
import type { CircularEntity } from '@/lib/api'
import { formatLongDate } from '@/lib/formatDate'

defineProps<{ figures: CircularEntity[]; dates: CircularEntity[] }>()

const COMPARATORS: Record<string, string> = { min: 'at least', max: 'at most' }

function value(entity: CircularEntity): string {
  if (entity.value_text) return entity.value_text
  const number = entity.value_numeric != null ? entity.value_numeric.toLocaleString() : '—'
  return entity.unit === '%' ? `${number}%` : [number, entity.unit].filter(Boolean).join(' ')
}

function dateValue(entity: CircularEntity): string {
  return formatLongDate(entity.effective_date) || entity.value_text || '—'
}

function caption(entity: CircularEntity): string {
  const comparator = entity.comparator ? COMPARATORS[entity.comparator] : ''
  return [entity.metric, comparator].filter(Boolean).join(', ')
}
</script>

<template>
  <section class="key-figures" aria-label="Key figures">
    <div v-for="entity in figures" :key="entity.id" class="key-figure">
      <strong :class="{ long: value(entity).length > 20 }">{{ value(entity) }}</strong>
      <span>{{ caption(entity) }}</span>
      <span v-if="entity.subject" class="key-figure-subject">For {{ entity.subject }}</span>
    </div>
    <div v-for="entity in dates" :key="entity.id" class="key-figure is-date">
      <strong>{{ dateValue(entity) }}</strong>
      <span>{{ entity.metric || 'Effective date' }}</span>
    </div>
  </section>
</template>

<style scoped>
.key-figures {
  display: grid;
  gap: 0.75rem;
  padding: 1rem 1.1rem;
  border-radius: 0.75rem;
  color: #fff;
  background: var(--sbp-deep);
}

.key-figure {
  display: grid;
  gap: 0.15rem;
  overflow-wrap: anywhere;
}

.key-figure + .key-figure {
  padding-top: 0.75rem;
  border-top: 1px solid rgb(255 255 255 / 0.2);
}

.key-figure strong {
  font-family: var(--sbp-font-serif);
  font-size: 1.75rem;
  font-weight: 600;
  line-height: 1.15;
}

.key-figure strong.long,
.key-figure.is-date strong {
  font-family: inherit;
  font-size: var(--sbp-fs-title);
  line-height: 1.3;
}

.key-figure span {
  color: var(--sbp-deep-text);
  font-size: var(--sbp-fs-meta);
  line-height: 1.4;
}
</style>
