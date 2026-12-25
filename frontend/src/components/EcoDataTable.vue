<script setup lang="ts">
import Button from 'primevue/button'
import Tag from 'primevue/tag'
import type { EcoDataEntry } from '@/lib/api'

defineProps<{ entries: EcoDataEntry[] }>()
const emit = defineEmits<{
  preview: [entry: EcoDataEntry]
  summary: [entry: EcoDataEntry]
}>()

function frequencySeverity(freq: string): 'success' | 'info' | 'warn' | 'danger' | 'secondary' {
  const f = freq.toLowerCase()
  if (f === 'daily') return 'success'
  if (f === 'weekly') return 'info'
  if (f === 'monthly') return 'secondary'
  if (f === 'quarterly' || f === 'half yearly') return 'warn'
  if (f === 'annual') return 'danger'
  return 'secondary'
}

function isPdfUrl(url?: string | null): boolean {
  return Boolean(url?.toLowerCase().split('?', 1)[0].endsWith('.pdf'))
}
</script>

<template>
  <div class="eco-table-wrap">
    <table class="eco-table">
      <thead>
        <tr>
          <th class="eco-col eco-col-description">Description</th>
          <th class="eco-col eco-col-frequency">Frequency</th>
          <th class="eco-col eco-col-format">Format</th>
          <th class="eco-col eco-col-update">Last Update</th>
          <th class="eco-col eco-col-archive">Archive</th>
          <th class="eco-col eco-col-actions">Actions</th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="data in entries" :key="data.id">
          <td class="eco-col eco-col-description">
            <a
              v-if="data.url"
              :href="data.url"
              target="_blank"
              rel="noopener noreferrer"
              class="record-title"
            >
              {{ data.description }}
            </a>
            <span v-else>{{ data.description }}</span>
          </td>

          <td class="eco-col eco-col-frequency">
            <Tag
              v-if="data.frequency"
              :value="data.frequency"
              :severity="frequencySeverity(data.frequency)"
            />
            <span v-else class="muted-text">-</span>
          </td>

          <td class="eco-col eco-col-format">
            <Button
              v-if="data.format_type === 'xlsx' || data.format_type === 'xls'"
              as="a"
              :href="data.format_url"
              target="_blank"
              rel="noopener noreferrer"
              icon="pi pi-file-excel"
              text
              rounded
              severity="success"
              title="Download Excel"
            />
            <Button
              v-else-if="data.format_type === 'pdf'"
              as="a"
              :href="data.format_url"
              target="_blank"
              rel="noopener noreferrer"
              icon="pi pi-file-pdf"
              text
              rounded
              severity="danger"
              title="Download PDF"
            />
            <span v-else class="muted-text">-</span>
          </td>

          <td class="eco-col eco-col-update">
            <a
              v-if="data.last_update?.toLowerCase().includes('easydata')"
              href="https://easydata.sbp.org.pk"
              target="_blank"
              rel="noopener noreferrer"
              class="easydata-link"
            >
              <i class="pi pi-database" /> EasyData
            </a>
            <span v-else-if="data.last_update">{{ data.last_update }}</span>
            <span v-else class="muted-text">-</span>
          </td>

          <td class="eco-col eco-col-archive">
            <a
              v-if="data.archive_url"
              :href="data.archive_url"
              target="_blank"
              rel="noopener noreferrer"
              class="archive-link"
            >
              <i class="pi pi-box" /> Archive
            </a>
            <span v-else class="muted-text">-</span>
          </td>

          <td class="eco-col eco-col-actions">
            <div class="row-actions">
              <Button
                v-if="data.can_summarize"
                icon="pi pi-sparkles"
                label="Summary"
                size="small"
                outlined
                severity="primary"
                @click="emit('summary', data)"
              />
              <Button
                v-else-if="isPdfUrl(data.url)"
                icon="pi pi-eye"
                label="Preview"
                size="small"
                outlined
                severity="secondary"
                @click="emit('preview', data)"
              />
              <span v-else class="muted-text">-</span>
            </div>
          </td>
        </tr>
      </tbody>
    </table>
  </div>
</template>

<style scoped>
.eco-table-wrap {
  overflow-x: auto;
  border: 1px solid var(--sbp-border);
  border-radius: var(--sbp-radius);
  background: var(--sbp-surface);
}

.eco-table {
  width: 100%;
  min-width: 50rem;
  border-collapse: collapse;
  font-size: var(--sbp-fs-sm);
  line-height: 1.25;
}

.eco-table thead th {
  padding: 0.42rem 0.5rem;
  border-bottom: 1px solid var(--sbp-border);
  background: var(--sbp-subtle);
  color: var(--sbp-muted);
  font-size: var(--sbp-fs-eyebrow);
  font-weight: 700;
  letter-spacing: 0.06em;
  text-transform: uppercase;
  text-align: left;
  white-space: nowrap;
}

.eco-table tbody tr {
  content-visibility: auto;
  contain-intrinsic-size: auto 38px;
}

.eco-table tbody tr:nth-child(even) {
  background: color-mix(in srgb, var(--sbp-subtle) 45%, transparent);
}

.eco-table tbody tr:hover {
  background: color-mix(in srgb, var(--sbp-green) 5%, var(--sbp-surface));
}

.eco-table td {
  padding: 0.34rem 0.5rem;
  border-bottom: 1px solid var(--sbp-border);
  vertical-align: middle;
}

.eco-table tbody tr:last-child td {
  border-bottom: 0;
}

.eco-col-frequency {
  width: 10rem;
  text-align: center;
}

.eco-col-format {
  width: 6rem;
  text-align: center;
}

.eco-col-update {
  width: 10rem;
  text-align: center;
}

.eco-col-archive {
  width: 8rem;
  text-align: center;
}

.eco-col-actions {
  width: 10rem;
  text-align: center;
}

.eco-table thead th.eco-col-frequency,
.eco-table thead th.eco-col-format,
.eco-table thead th.eco-col-update,
.eco-table thead th.eco-col-archive,
.eco-table thead th.eco-col-actions {
  text-align: center;
}

.row-actions {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 0.35rem;
}

.easydata-link {
  display: inline-flex;
  align-items: center;
  gap: 0.25rem;
  color: var(--sbp-green-text);
  font-weight: 600;
}

.easydata-link:hover {
  text-decoration: underline;
}

.archive-link {
  display: inline-flex;
  align-items: center;
  gap: 0.25rem;
  color: var(--sbp-green-text);
  font-size: var(--sbp-fs-body);
}

.archive-link:hover {
  text-decoration: underline;
}

.muted-text {
  color: var(--sbp-muted);
}

/* Phone: six columns do not fit, so each row becomes a stacked card, labelled from the
   column classes since the header row is hidden. Kept in this file because it follows the
   markup above: in the global sheet it targeted PrimeVue's table classes and silently
   stopped matching when this became a native table. */
@media (max-width: 768px) {
  .eco-table {
    min-width: 0;
  }

  .eco-table thead {
    display: none;
  }

  .eco-table tbody,
  .eco-table {
    display: block;
  }

  .eco-table tbody tr {
    display: grid;
    grid-template-columns: minmax(0, 1fr);
    gap: 0.2rem;
    padding: 0.6rem 0.15rem;
    border-bottom: 1px solid var(--sbp-border);
    /* The 38px estimate is a table row's; a card is several times that, and the page
       would jump as cards came into view. */
    content-visibility: visible;
  }

  .eco-table tbody tr:last-child {
    border-bottom: 0;
  }

  .eco-table td.eco-col {
    display: flex;
    align-items: center;
    justify-content: flex-start;
    gap: 0.5rem;
    width: auto;
    padding: 0.1rem 0.4rem;
    border: 0;
    text-align: left;
  }

  .eco-table td.eco-col::before {
    flex: 0 0 5.25rem;
    color: var(--sbp-muted);
    font-size: var(--sbp-fs-eyebrow);
    font-weight: 700;
    letter-spacing: 0.04em;
    text-transform: uppercase;
  }

  .eco-table td.eco-col-frequency::before { content: 'Frequency'; }
  .eco-table td.eco-col-format::before { content: 'Format'; }
  .eco-table td.eco-col-update::before { content: 'Updated'; }
  .eco-table td.eco-col-archive::before { content: 'Archive'; }
  .eco-table td.eco-col-actions::before { content: 'Actions'; }

  /* The description is the card's title, so it gets the full width and no label. */
  .eco-table td.eco-col-description {
    display: block;
    padding-bottom: 0.25rem;
    font-weight: 600;
  }

  .eco-col-description .record-title {
    color: var(--sbp-green-text);
  }

  /* A field holding only a dash is noise once it has a label beside it. */
  .eco-table td.eco-col:has(> .muted-text:only-child),
  .eco-table td.eco-col:has(> .row-actions > .muted-text:only-child) {
    display: none;
  }
}
</style>
