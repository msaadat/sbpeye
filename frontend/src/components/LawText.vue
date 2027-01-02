<script setup lang="ts">
/** A law read as text (lib/lawText.ts), with each page of the PDF marked where it begins. */
import { ref } from 'vue'
import type { LawPage } from '@/lib/lawText'

const props = defineProps<{ pages: LawPage[]; machineRead: number[]; fromPdf: boolean }>()
const emit = defineEmits<{ 'open-page': [page: number] }>()

const root = ref<HTMLElement | null>(null)

const noteText = (page: LawPage, number: string) => page.notes.find((note) => note.number === number)?.text

/** The page at the top of the view, so the PDF can open at the same place. */
function pageInView(): number | null {
  const scroller = root.value?.closest('.detail-main')
  if (!root.value || !scroller?.scrollTop) return null
  const edge = scroller.getBoundingClientRect().top + 40
  const index = [...root.value.querySelectorAll('.law-page')]
    .findIndex((page) => page.getBoundingClientRect().bottom > edge)
  return props.pages[index]?.number ?? null
}

function showPage(page: number) {
  const index = props.pages.findIndex((item) => item.number === page)
  const target = root.value?.querySelectorAll('.law-page')[index]
  // Until they have been laid out the heights of the pages above are guesses, so hold it there.
  let frames = 12
  const hold = () => {
    target?.scrollIntoView()
    if (frames--) requestAnimationFrame(hold)
  }
  hold()
}

defineExpose({ pageInView, showPage })
</script>

<template>
  <article ref="root" class="law-text">
    <p class="law-text-origin">
      Text taken from {{ fromPdf ? 'the PDF' : "SBP's page" }}. Tables and layout may be lost, so check
      {{ fromPdf ? 'the PDF' : 'the original' }} before you quote it.
    </p>
    <section v-for="page in pages" :key="page.number" class="law-page">
      <p v-if="fromPdf" class="law-page-mark">
        <span v-if="machineRead.includes(page.number)">Scanned page, read by AI</span>
        <button type="button" :title="`See page ${page.number} in the PDF`" @click="emit('open-page', page.number)">Page {{ page.number }}</button>
      </p>
      <component
        v-for="(block, blockIndex) in page.blocks"
        :key="blockIndex"
        :is="block.kind === 'chapter' ? 'h2' : block.kind === 'heading' ? 'h3' : 'p'"
        :class="[`block-${block.kind}`, block.depth && `depth-${block.depth}`]"
      ><template v-for="(run, at) in block.runs" :key="at"><sup v-if="run.note" :title="noteText(page, run.note)" :aria-label="`Footnote ${run.note}`">{{ run.note }}</sup><strong v-else-if="run.strong">{{ run.text }}</strong><template v-else>{{ run.text }}</template></template></component>
      <ol v-if="page.notes.length" class="law-notes" :aria-label="`Footnotes on page ${page.number}`">
        <li v-for="(note, index) in page.notes" :key="index"><span>{{ note.number }}</span>{{ note.text }}</li>
      </ol>
    </section>
  </article>
</template>

<style scoped>
.law-text {
  max-width: 46rem;
  margin-inline: auto;
  padding: 1.5rem clamp(1.25rem, 6cqw, 3rem) 2.5rem;
  border-radius: 0.75rem;
  background: var(--sbp-surface);
  box-shadow: var(--sbp-shadow-paper);
  font-family: var(--sbp-font-serif);
  font-size: 1.0625rem;
  line-height: 1.62;
  overflow-wrap: anywhere;
}

.law-text-origin,
.law-page-mark,
.law-notes {
  font-family: var(--sbp-font-sans, inherit);
  font-size: var(--sbp-fs-meta);
  color: var(--sbp-muted);
}

.law-text-origin {
  margin: 0 0 1rem;
}

/* A long Act is hundreds of paragraphs; only the pages near the view are laid out. */
.law-page {
  content-visibility: auto;
  contain-intrinsic-size: auto 50rem;
}

.law-page-mark {
  display: flex;
  align-items: center;
  gap: 0.75rem;
  margin: 1rem 0;
}

.law-page-mark::before {
  content: '';
  flex: 1;
  height: 1px;
  background: var(--sbp-border);
}

.law-page-mark button {
  padding: 0;
  border: 0;
  color: inherit;
  background: none;
  font: inherit;
  font-variant-numeric: tabular-nums;
  cursor: pointer;
}

.law-page-mark button:hover {
  color: var(--sbp-green-text);
  text-decoration: underline;
}

h2,
h3,
p {
  margin: 0 0 1rem;
}

.block-chapter,
.block-heading {
  color: inherit;
  font-family: inherit;
  font-size: inherit;
  font-weight: 600;
  line-height: 1.45;
  letter-spacing: 0;
  text-transform: none;
}

.block-chapter {
  text-align: center;
  text-wrap: balance;
}

.block-chapter + .block-chapter {
  margin-top: -0.75rem;
}

.block-heading {
  margin-top: 1.5rem;
  margin-bottom: 0.6rem;
}

.depth-1 {
  margin-left: 1.5rem;
}

.depth-2 {
  margin-left: 3rem;
}

sup {
  padding-inline: 0.1em;
  color: var(--sbp-green-text);
  font-family: var(--sbp-font-sans, inherit);
  font-size: 0.65em;
  line-height: 0;
  cursor: help;
}

.law-notes {
  display: grid;
  gap: 0.2rem;
  margin: 1.25rem 0 0;
  padding: 0;
  line-height: 1.5;
  list-style: none;
}

.law-notes li {
  display: grid;
  grid-template-columns: 1.75rem minmax(0, 1fr);
}

@media (max-width: 768px) and (min-height: 480px) {
  .law-text {
    padding: 1rem 1.15rem 2rem;
  }

  .depth-1 {
    margin-left: 1rem;
  }

  .depth-2 {
    margin-left: 2rem;
  }

  .law-page-mark {
    margin-block: 0.25rem;
  }

  .law-page-mark button {
    min-width: 2.75rem;
    min-height: 2.75rem;
  }
}
</style>
