<script setup lang="ts">
/** The figures an answer is about, set large above it (`answer_figures.py` checked them). */
import type { AnswerFigure } from '@/lib/answerFigures'

defineProps<{ figures: AnswerFigure[] }>()
</script>

<template>
  <dl class="answer-figures" aria-label="Key figures">
    <div v-for="figure in figures" :key="`${figure.value}|${figure.label}`">
      <dt>{{ figure.label }}</dt>
      <dd :class="{ long: figure.value.length > 14 }">{{ figure.value }}</dd>
    </div>
  </dl>
</template>

<style scoped>
.answer-figures {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(min(10.5rem, 100%), 1fr));
  gap: 1rem 1.5rem;
  margin: 0;
  color: #fff;
  background: var(--sbp-deep);
}

/* The label is read first by a screen reader and seen second. */
.answer-figures > div {
  display: flex;
  flex-direction: column-reverse;
  justify-content: flex-end;
  gap: 0.2rem;
  min-width: 0;
  overflow-wrap: anywhere;
}

dd {
  margin: 0;
  font-family: var(--sbp-font-serif);
  font-size: 1.75rem;
  font-weight: 600;
  line-height: 1.2;
}

dd.long {
  font-size: 1.35rem;
  line-height: 1.3;
}

@media (max-width: 768px) {
  .answer-figures {
    grid-template-columns: repeat(auto-fit, minmax(8.5rem, 1fr));
    gap: 0.9rem 1rem;
  }
}

dt {
  color: var(--sbp-deep-text);
  font-size: var(--sbp-fs-meta);
  line-height: 1.4;
}
</style>
