<script setup lang="ts">
/**
 * Laws and regulations: what we hold of each, and adding text SBP does not host.
 *
 * SBP lists some Acts it publishes elsewhere (the Banking Companies Ordinance lives on
 * pakistancode.gov.pk). Those rows carry their backlinks and no text, so they come first:
 * uploading a copy against one is the usual reason to be here (docs/LAWS_UPLOADS_PLAN.md).
 */
import { computed, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useToast } from 'primevue/usetoast'
import { useConfirm } from 'primevue/useconfirm'
import Button from 'primevue/button'
import Dialog from 'primevue/dialog'
import InputText from 'primevue/inputtext'
import Message from 'primevue/message'

import {
  getLawDetail,
  getLaws,
  pinLawVersion,
  restoreLaw,
  startLawsSync,
  unpinLawVersion,
  withdrawLaw,
  type LawDetail,
  type LawSummary,
  type LawVersion,
} from '@/lib/api'
import AdminLawUploadDialog from './AdminLawUploadDialog.vue'
import { formatDate, humanize, plural } from './adminFormat'
import { useAdminJobs } from './useAdminJobs'

const emit = defineEmits<{ total: [count: number] }>()
const route = useRoute()
const router = useRouter()
const toast = useToast()
const confirm = useConfirm()
const { busy, finished, start } = useAdminJobs()

const rows = ref<LawSummary[]>([])
const loaded = ref(false)
const error = ref('')
const search = ref('')
const uploadOpen = ref(false)
const uploadFor = ref<LawSummary | null>(null)
const editionsOpen = ref(false)
const editions = ref<LawDetail | null>(null)
const acting = ref(false)

async function load(): Promise<void> {
  try {
    const found: LawSummary[] = []
    for (let page = 1; ; page += 1) {
      const next = await getLaws({ top_level: true, include_delisted: true, page, per_page: 100 })
      found.push(...next.items)
      if (!next.items.length || found.length >= next.total) break
    }
    rows.value = found
    error.value = ''
    emit('total', found.filter((row) => !row.delisted_at).length)
  } catch (err) {
    error.value = (err as Error).message || 'Could not load the laws.'
  } finally {
    loaded.value = true
  }
}

function stateOf(row: LawSummary): { text: string; warn?: boolean; needsText?: boolean } {
  if (row.delisted_at) return { text: row.origin === 'upload' ? 'Withdrawn' : 'No longer listed by SBP' }
  if (row.circular_id) return { text: 'Held as a circular' }
  const version = row.current_version
  if (!version) {
    return row.is_external
      ? { text: 'No text held. SBP links to another site.', warn: true, needsText: true }
      : { text: 'No text held', warn: true, needsText: true }
  }
  if (version.file_type === 'manifest') return { text: 'Searchable by its parts' }
  if (version.extraction_status === 'scanned') return { text: 'Not searchable: scanned pages not read', warn: true, needsText: true }
  if (version.extraction_status !== 'extracted') return { text: 'Not searchable: no text could be read', warn: true, needsText: true }
  return { text: version.pinned ? 'Searchable, using your uploaded copy' : 'Searchable' }
}

const shown = computed(() => {
  const words = search.value.toLowerCase().split(/\s+/).filter(Boolean)
  return rows.value
    .filter((row) => words.every((word) => row.title.toLowerCase().includes(word)))
    .map((row) => ({ row, state: stateOf(row) }))
    .sort((a, b) => Number(Boolean(b.state.needsText)) - Number(Boolean(a.state.needsText))
      || a.row.display_title.localeCompare(b.row.display_title))
})

function upload(row: LawSummary | null): void {
  uploadFor.value = row
  uploadOpen.value = true
}

async function showEditions(row: LawSummary): Promise<void> {
  editions.value = null
  editionsOpen.value = true
  try {
    editions.value = await getLawDetail(row.id)
  } catch (err) {
    editionsOpen.value = false
    toast.add({ severity: 'error', summary: 'Could not load the editions', detail: (err as Error).message, life: 6000 })
  }
}

/** Only a document an administrator added to can be withdrawn; SBP's own follow its list. */
const canWithdraw = computed(() => Boolean(editions.value
  && (editions.value.origin === 'upload' || editions.value.versions.some((version) => version.source === 'upload'))))

async function act(action: () => Promise<LawDetail>, done: string): Promise<void> {
  acting.value = true
  try {
    const id = editions.value?.id
    await action()
    toast.add({ severity: 'success', summary: done, life: 4000 })
    await load()
    if (id) editions.value = await getLawDetail(id)
  } catch (err) {
    toast.add({ severity: 'error', summary: 'That did not work', detail: (err as Error).message, life: 6000 })
  } finally {
    acting.value = false
  }
}

function togglePin(version: LawVersion): void {
  const id = editions.value!.id
  void act(() => (version.pinned ? unpinLawVersion(id, version.id) : pinLawVersion(id, version.id)),
    version.pinned ? 'Back to SBP’s copy' : 'Using your uploaded copy')
}

function askWithdraw(): void {
  const law = editions.value!
  confirm.require({
    header: 'Withdraw this law?',
    message: `“${law.display_title}” disappears from the list, search and chat. Nothing is deleted, and you can restore it here.`,
    acceptLabel: 'Withdraw',
    rejectLabel: 'Not now',
    acceptClass: 'p-button-danger',
    rejectClass: 'p-button-secondary p-button-outlined',
    accept: () => void act(() => withdrawLaw(law.id), 'Withdrawn'),
  })
}

function describe(version: LawVersion): string {
  const source = version.source === 'upload' ? 'Uploaded' : version.source === 'live' ? 'From SBP' : humanize(version.source || 'unknown')
  return [source, version.version_label, version.pending && 'not yet in force'].filter(Boolean).join(', ')
}

watch(finished, () => void load())
onMounted(async () => {
  await load()
  // The reader's "Add its text" button links here with the document.
  const id = route.query.document_id
  if (typeof id !== 'string' || !id) return
  const row = rows.value.find((item) => item.id === id)
  if (row) upload(row)
  void router.replace({ query: {} })
})
</script>

<template>
  <div class="laws-head">
    <label class="adm-field find">Find a law
      <InputText v-model="search" type="search" placeholder="Title" autocomplete="off" />
    </label>
    <div class="adm-actions">
      <Button label="Check SBP for updates" severity="secondary" outlined :disabled="busy" @click="start(startLawsSync)" />
      <Button label="Upload a law" @click="upload(null)" />
    </div>
  </div>

  <Message v-if="error" severity="error" :closable="false">{{ error }}</Message>
  <div class="adm-card adm-scroll">
    <table class="adm-table adm-stack">
      <thead>
        <tr>
          <th scope="col">Law or regulation</th>
          <th scope="col" class="type">Type</th>
          <th scope="col" class="state">Status</th>
          <th scope="col" class="act"><span class="adm-hidden">Actions</span></th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="{ row, state } in shown" :key="row.id">
          <th scope="row"><RouterLink :to="`/laws/${row.id}`">{{ row.display_title }}</RouterLink></th>
          <td>{{ humanize(row.doc_type || '') || '—' }}</td>
          <td :class="{ 'is-warn': state.warn }">{{ state.text }}</td>
          <td>
            <div class="adm-actions end">
              <Button v-if="row.version_count" label="Editions" text @click="showEditions(row)" />
              <Button v-if="state.needsText" label="Add text" severity="secondary" outlined @click="upload(row)" />
              <Button v-if="row.delisted_at && row.origin === 'upload' && !row.version_count" label="Restore" text @click="showEditions(row)" />
            </div>
          </td>
        </tr>
        <tr v-if="!shown.length"><td colspan="4" class="adm-note">{{ loaded ? 'No laws match.' : 'Loading' }}</td></tr>
      </tbody>
    </table>
  </div>

  <AdminLawUploadDialog v-model:visible="uploadOpen" :target="uploadFor" @uploaded="load" />

  <Dialog v-model:visible="editionsOpen" modal :header="editions?.display_title || 'Editions'" :style="{ width: 'min(42rem, 94vw)' }">
    <p v-if="!editions" class="adm-note">Loading</p>
    <template v-else>
      <p class="adm-note">{{ plural(editions.versions.length, 'edition') }} held. SBP keeps no history, so older ones exist only here.</p>
      <ul class="editions">
        <li v-for="version in editions.versions" :key="version.id">
          <div class="edition">
            <strong>{{ describe(version) }}</strong>
            <span v-if="version.is_current" class="in-force">In force</span>
            <p class="adm-note">Added {{ formatDate(version.first_seen_at) }}<template v-if="version.original_filename">, {{ version.original_filename }}</template></p>
          </div>
          <Button
            v-if="version.source === 'upload'"
            :label="version.pinned ? 'Use SBP’s copy' : 'Use this copy'"
            severity="secondary"
            outlined
            :disabled="acting"
            @click="togglePin(version)"
          />
        </li>
      </ul>
    </template>
    <template v-if="editions && canWithdraw" #footer>
      <Button v-if="editions.delisted_at" label="Restore" :loading="acting" @click="act(() => restoreLaw(editions!.id), 'Restored')" />
      <Button v-else label="Withdraw" severity="danger" outlined :loading="acting" @click="askWithdraw" />
    </template>
  </Dialog>
</template>

<style scoped>
.laws-head {
  display: flex;
  flex-wrap: wrap;
  align-items: flex-end;
  justify-content: space-between;
  gap: 0.75rem;
}

.find {
  flex: 0 1 22rem;
}

.type {
  width: 9rem;
}

.state {
  width: 18rem;
}

.act {
  width: 14rem;
}

.end {
  justify-content: flex-end;
}

.editions {
  margin: 1rem 0 0;
  padding: 0;
  list-style: none;
}

.editions li {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 0.5rem 1rem;
  padding: 0.75rem 0;
  border-top: 1px solid var(--sbp-border);
}

.edition strong {
  font-weight: 500;
}

.in-force {
  margin-left: 0.6rem;
  color: var(--sbp-green-text);
  font-size: var(--sbp-fs-meta);
}
</style>
