<script setup lang="ts">
/** SBP's releases under one heading: what each is, how often it comes out, and the ways to open it. */
import type { EcoDataEntry } from '@/lib/api'

defineProps<{ entries: EcoDataEntry[] }>()
const emit = defineEmits<{
  preview: [entry: EcoDataEntry]
  summary: [entry: EcoDataEntry]
}>()

function isPdfUrl(url?: string | null): boolean {
  return Boolean(url?.toLowerCase().split('?', 1)[0].endsWith('.pdf'))
}

const onEasyData = (entry: EcoDataEntry) => Boolean(entry.last_update?.toLowerCase().includes('easydata'))
</script>

<template>
  <table class="releases">
    <thead>
      <tr>
        <th scope="col">Release</th>
        <th scope="col">Published</th>
        <th scope="col">Last updated</th>
        <th scope="col">Open</th>
      </tr>
    </thead>
    <tbody>
      <tr v-for="entry in entries" :key="entry.id">
        <td class="name">
          <a v-if="entry.url" :href="entry.url" target="_blank" rel="noopener noreferrer">{{ entry.description }}</a>
          <template v-else>{{ entry.description }}</template>
        </td>
        <td>{{ entry.frequency }}</td>
        <td>{{ onEasyData(entry) ? '' : entry.last_update }}</td>
        <td class="ways">
          <div>
            <a v-if="onEasyData(entry)" href="https://easydata.sbp.org.pk" target="_blank" rel="noopener noreferrer">EasyData</a>
            <a v-if="entry.format_url && entry.format_type" :href="entry.format_url" target="_blank" rel="noopener noreferrer" :aria-label="`${entry.format_type === 'pdf' ? 'PDF' : 'Excel'} of ${entry.description}`">{{ entry.format_type === 'pdf' ? 'PDF' : 'Excel' }}</a>
            <a v-if="entry.archive_url" :href="entry.archive_url" target="_blank" rel="noopener noreferrer" :aria-label="`Archive of ${entry.description}`">Archive</a>
            <button v-if="entry.can_summarize" type="button" :aria-label="`AI summary of ${entry.description}`" @click="emit('summary', entry)">AI summary</button>
            <button v-else-if="isPdfUrl(entry.url)" type="button" :aria-label="`Preview ${entry.description}`" @click="emit('preview', entry)">Preview</button>
          </div>
        </td>
      </tr>
    </tbody>
  </table>
</template>

<style scoped>
.releases {
  width: 100%;
  border-collapse: collapse;
  font-size: var(--sbp-fs-sm);
  line-height: 1.4;
}

th,
td {
  padding: 0.5rem 1rem 0.5rem 0;
  text-align: left;
  vertical-align: top;
}

th {
  color: var(--sbp-muted);
  font-size: var(--sbp-fs-meta);
  font-weight: 400;
}

tbody tr {
  border-top: 1px solid var(--sbp-border);
  content-visibility: auto;
  contain-intrinsic-size: auto 38px;
}

td:not(.name) {
  color: var(--sbp-muted);
  white-space: nowrap;
}

:is(th, td):nth-child(2) { width: 8rem; }
:is(th, td):nth-child(3) { width: 11rem; }
:is(th, td):nth-child(4) { width: 15rem; padding-right: 0; }

.name {
  overflow-wrap: anywhere;
}

.name a {
  color: inherit;
  text-decoration: none;
}

.name a:hover,
.ways :is(a, button) {
  text-decoration: underline;
  text-underline-offset: 0.18em;
}

.ways div {
  display: flex;
  flex-wrap: wrap;
  gap: 0.25rem 1rem;
}

.ways :is(a, button) {
  padding: 0;
  border: 0;
  color: var(--sbp-green-text);
  background: none;
  font: inherit;
  cursor: pointer;
}

:is(a, button):focus-visible {
  outline: 2px solid var(--sbp-green-text);
  outline-offset: 2px;
  border-radius: 0.2rem;
}

/* Four columns do not fit, so each row is a stack: its name, when, and the ways to open it. */
@media (max-width: 768px) {
  .releases,
  tbody {
    display: block;
  }

  thead {
    display: none;
  }

  tbody tr {
    display: flex;
    flex-wrap: wrap;
    gap: 0 0.75rem;
    padding: 0.5rem 0;
    /* The 38px guess is a table row's, and the page would jump as these came into view. */
    content-visibility: visible;
  }

  td,
  td:nth-child(n) {
    width: auto;
    padding: 0;
  }

  td:empty {
    display: none;
  }

  .name,
  td.ways {
    flex: 1 0 100%;
  }

  .name a,
  .ways :is(a, button) {
    display: inline-flex;
    align-items: center;
    min-width: 2.75rem;
    min-height: 2.75rem;
  }
}
</style>
