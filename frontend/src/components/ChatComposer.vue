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
        rows="1"
        auto-resize
        :placeholder="placeholder"
        aria-label="Your question"
        @keydown.enter.exact.prevent="send"
      />
      <div class="composer-actions">
        <slot />
        <Button v-if="sending" icon="pi pi-stop" label="Stop" type="button" severity="secondary" outlined @click="emit('stop')" />
        <Button
          v-else
          icon="pi pi-arrow-right"
          icon-pos="right"
          label="Send"
          type="submit"
          title="Enter sends. Shift and Enter starts a new line."
          :disabled="loading || !draft.trim()"
        />
      </div>
    </div>
  </form>
</template>

<style scoped>
.composer {
  flex: 0 0 auto;
  padding: 0 1.5rem 1.25rem;
}

.composer-shell {
  position: relative;
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 0.25rem;
  max-width: 51rem;
  margin-inline: auto;
  padding: 0.6rem 0.65rem 0.65rem;
  border: 1px solid transparent;
  border-radius: 0.75rem;
  background: var(--sbp-surface);
  box-shadow: var(--sbp-shadow-paper);
}

.composer-shell:has(textarea:focus) {
  border-color: color-mix(in srgb, var(--sbp-green) 45%, var(--sbp-border));
}

.composer-shell .p-textarea {
  width: 100%;
  max-height: 40vh;
  padding: 0.5rem 0.65rem;
  border: 0;
  background: transparent;
  box-shadow: none;
  resize: none;
}

.composer-shell .p-textarea:enabled:focus {
  border: 0;
  box-shadow: none;
}

.composer-actions {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 0.5rem;
}

.composer-actions .p-button {
  flex: 0 0 auto;
}

@media (max-width: 768px) and (min-height: 480px) {
  .composer {
    padding: 0 0.75rem 0.75rem;
  }

  .composer-actions .p-button {
    min-height: 2.75rem;
  }
}
</style>
