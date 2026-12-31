<script setup lang="ts">
/**
 * The message box, holding its own draft.
 *
 * Kept out of ChatView so that a keystroke re-renders this and nothing else: with the draft
 * in the view, every character re-rendered the whole conversation.
 */
import { ref } from 'vue'
import Button from 'primevue/button'
import Textarea from 'primevue/textarea'

const props = defineProps<{
  sending: boolean
  /** Another conversation is loading: a message sent now would go to the one it replaces. */
  loading: boolean
  placeholder: string
}>()
const emit = defineEmits<{ send: [text: string]; stop: [] }>()

const draft = ref('')
const shellEl = ref<HTMLElement | null>(null)

function send() {
  if (props.sending || props.loading || !draft.value.trim()) return
  const text = draft.value
  draft.value = ''
  emit('send', text)
}

defineExpose({
  clear() { draft.value = '' },
  focus() { shellEl.value?.querySelector('textarea')?.focus() },
})
</script>

<template>
  <form class="composer" @submit.prevent="send">
    <div ref="shellEl" class="composer-shell">
      <Textarea
        v-model="draft"
        rows="2"
        auto-resize
        :placeholder="placeholder"
        aria-label="Message"
        @keydown.enter.exact.prevent="send"
      />
      <div class="composer-actions">
        <span class="composer-hint">
          <kbd>Enter</kbd> to send · <kbd>Shift</kbd>+<kbd>Enter</kbd> for a new line
        </span>
        <Button
          v-if="sending"
          icon="pi pi-stop"
          label="Stop"
          type="button"
          size="small"
          severity="danger"
          outlined
          @click="emit('stop')"
        />
        <Button
          v-else
          icon="pi pi-send"
          label="Send"
          type="submit"
          size="small"
          :disabled="loading || !draft.trim()"
        />
      </div>
    </div>
  </form>
</template>
