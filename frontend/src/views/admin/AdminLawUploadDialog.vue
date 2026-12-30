<script setup lang="ts">
/**
 * Put a law's text into the collection.
 *
 * The title is looked up before anything is stored, so attaching to a row SBP already gave
 * us is a choice rather than a surprise.
 */
import { computed, ref, watch } from 'vue'
import { useToast } from 'primevue/usetoast'
import Button from 'primevue/button'
import Dialog from 'primevue/dialog'
import InputText from 'primevue/inputtext'
import Message from 'primevue/message'
import Select from 'primevue/select'
import Textarea from 'primevue/textarea'
import ToggleSwitch from 'primevue/toggleswitch'

import { resolveLawUpload, uploadLaw, type LawSummary, type LawUploadTarget } from '@/lib/api'

const props = defineProps<{ target: LawSummary | null }>()
const visible = defineModel<boolean>('visible', { required: true })
const emit = defineEmits<{ uploaded: [] }>()
const toast = useToast()

const DOC_TYPES = ['law', 'regulation', 'guideline', 'gazette', 'licensing']
  .map((value) => ({ value, label: value[0].toUpperCase() + value.slice(1) }))

const file = ref<File | null>(null)
const title = ref('')
const docType = ref('law')
const sourceUrl = ref('')
const sourceNote = ref('')
const versionLabel = ref('')
const effectiveFrom = ref('')
const pin = ref(false)
const submitting = ref(false)
const error = ref('')
const landing = ref<LawUploadTarget | null>(null)

const canSubmit = computed(() => Boolean(file.value && title.value.trim() && !submitting.value))

watch(visible, (open) => {
  if (!open) return
  file.value = null
  // `display_title`: SBP's "(being updated)" is a passing condition, not part of the name.
  title.value = props.target?.display_title ?? ''
  docType.value = props.target?.doc_type || 'law'
  sourceUrl.value = props.target?.source_url || ''
  sourceNote.value = versionLabel.value = effectiveFrom.value = error.value = ''
  pin.value = false
})

let timer: ReturnType<typeof setTimeout> | undefined
watch([title, visible], () => {
  clearTimeout(timer)
  landing.value = null
  const value = title.value.trim()
  if (!value || !visible.value) return
  timer = setTimeout(async () => {
    try {
      const found = await resolveLawUpload(value, props.target?.id ?? null)
      if (value === title.value.trim()) landing.value = found
    } catch (err) {
      error.value = (err as Error).message
    }
  }, 350)
})

function pickFile(event: Event): void {
  file.value = (event.target as HTMLInputElement).files?.[0] ?? null
  if (file.value && !title.value.trim()) {
    title.value = file.value.name.replace(/\.[^.]+$/, '').replace(/[_-]+/g, ' ').trim()
  }
}

async function submit(): Promise<void> {
  if (!file.value) return
  submitting.value = true
  error.value = ''
  try {
    const result = await uploadLaw(file.value, {
      title: title.value.trim(),
      doc_type: docType.value,
      document_id: props.target?.id ?? null,
      source_url: sourceUrl.value.trim() || null,
      source_note: sourceNote.value.trim() || null,
      version_label: versionLabel.value.trim() || null,
      effective_from: effectiveFrom.value || null,
      pin: pin.value,
    })
    if (result.duplicate) {
      toast.add({ severity: 'info', summary: 'Already held', detail: 'This exact file is already an edition of this law.', life: 6000 })
    } else if (!result.will_be_searchable) {
      toast.add({ severity: 'warn', summary: 'Stored, but not searchable', detail: 'No text could be read from this file. People can open it, but search and chat will not find it.', life: 10000 })
    } else {
      toast.add({
        severity: 'success',
        summary: result.created_document ? 'Law added' : 'Edition added',
        detail: result.is_current ? 'It is now the edition in force, and will be searchable in a moment.'
          : 'SBP’s own copy is still the one in use. Open Editions to use yours instead.',
        life: 8000,
      })
    }
    visible.value = false
    emit('uploaded')
  } catch (err) {
    error.value = (err as Error).message
  } finally {
    submitting.value = false
  }
}
</script>

<template>
  <Dialog v-model:visible="visible" modal :header="target ? 'Add text' : 'Upload a law'" :style="{ width: 'min(34rem, 94vw)' }">
    <form id="law-upload" class="form" @submit.prevent="submit">
      <label class="adm-field">File, PDF or plain text
        <input type="file" accept=".pdf,.txt" @change="pickFile" />
      </label>
      <label class="adm-field">Title
        <InputText v-model="title" required autocomplete="off" />
      </label>
      <p v-if="landing" class="adm-note landing">
        {{ landing.exists ? `This will be added to “${landing.title}”. ${landing.summary}` : 'This will be a new law. Nothing here has this name yet.' }}
      </p>
      <label class="adm-field">Type
        <Select v-model="docType" :options="DOC_TYPES" option-label="label" option-value="value" />
      </label>
      <details>
        <summary>More details, optional</summary>
        <div class="form more">
          <label class="adm-field">Where this text comes from
            <Textarea v-model="sourceNote" rows="2" auto-resize placeholder="Consolidated text from pakistancode.gov.pk, as of March 2024" />
          </label>
          <label class="adm-field">Web address of the source
            <InputText v-model="sourceUrl" type="url" autocomplete="off" />
          </label>
          <label class="adm-field">Edition
            <InputText v-model="versionLabel" autocomplete="off" placeholder="Updated till March 2024" />
          </label>
          <label class="adm-field">In force from
            <InputText v-model="effectiveFrom" type="date" />
          </label>
          <label class="pin"><ToggleSwitch v-model="pin" /> Use this instead of SBP’s own copy</label>
        </div>
      </details>
      <Message v-if="error" severity="error" :closable="false">{{ error }}</Message>
    </form>
    <template #footer>
      <Button label="Not now" severity="secondary" outlined @click="visible = false" />
      <Button type="submit" form="law-upload" label="Upload" :loading="submitting" :disabled="!canSubmit" />
    </template>
  </Dialog>
</template>

<style scoped>
.form {
  display: grid;
  gap: 1rem;
}

.more {
  padding-top: 1rem;
}

.landing {
  margin: -0.5rem 0 0;
}

summary {
  min-height: 2rem;
  cursor: pointer;
}

.pin {
  display: flex;
  align-items: center;
  gap: 0.75rem;
}
</style>
