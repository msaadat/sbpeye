<script setup lang="ts">
/** A headed list of links to other documents, folded when it is long. */
import { computed, ref, watch } from 'vue'

export interface DocumentLink {
  id: string | null
  label: string
  note?: string | null
}

const props = withDefaults(defineProps<{ heading: string; items: DocumentLink[]; limit?: number }>(), { limit: 5 })
const emit = defineEmits<{ select: [id: string] }>()

const showAll = ref(false)
watch(() => props.items, () => { showAll.value = false })
// One more is shown rather than a button that would reveal it.
const folds = computed(() => props.items.length > props.limit + 1)
const visible = computed(() => (folds.value && !showAll.value ? props.items.slice(0, props.limit) : props.items))
</script>

<template>
  <section class="detail-section document-links">
    <h2>{{ heading }}</h2>
    <ul>
      <li v-for="(item, index) in visible" :key="item.id ?? index">
        <button v-if="item.id" type="button" class="document-link" @click="emit('select', item.id)">{{ item.label }}</button>
        <span v-else>{{ item.label }}</span>
        <span v-if="item.note" class="document-link-note">{{ item.note }}</span>
      </li>
    </ul>
    <button v-if="folds" type="button" class="document-links-more" :aria-expanded="showAll" @click="showAll = !showAll">
      {{ showAll ? 'Show fewer' : `Show all ${items.length}` }}
    </button>
  </section>
</template>

<style scoped>
ul {
  display: grid;
  gap: 0.6rem;
  margin: 0;
  padding: 0;
  list-style: none;
}

li {
  line-height: 1.4;
  overflow-wrap: anywhere;
}

.document-link,
.document-links-more {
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

.document-link:hover,
.document-links-more:hover {
  text-decoration-color: currentColor;
}

.document-links-more {
  justify-self: start;
}

.document-link-note {
  display: -webkit-box;
  overflow: hidden;
  -webkit-box-orient: vertical;
  -webkit-line-clamp: 2;
  color: var(--sbp-muted);
  font-size: var(--sbp-fs-meta);
}

@media (max-width: 768px) and (min-height: 480px) {
  .document-link,
  .document-links-more {
    min-height: 2.75rem;
  }
}
</style>
