<script setup lang="ts">
const query = defineModel<string>({ required: true })
const emit = defineEmits<{ clear: [] }>()

function clear() {
  query.value = ''
  emit('clear')
}
</script>

<template>
  <span class="sbp-search-field">
    <i class="pi pi-search" />
    <input
      v-model="query"
      type="search"
      placeholder="Reference, title, policy..."
      aria-label="Search circulars"
    >
    <button
      v-if="query"
      type="button"
      class="sbp-search-clear"
      aria-label="Clear search"
      title="Clear search"
      @click="clear"
    ><i class="pi pi-times" /></button>
  </span>
</template>
