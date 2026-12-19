<script setup lang="ts">
import { defineAsyncComponent, ref } from 'vue'
import Button from 'primevue/button'

// Keep PrimeVue Sidebar + ScrollPanel out of the initial entry bundle until the user
// actually opens the news drawer.
const SbpNewsDrawer = defineAsyncComponent(() => import('@/components/SbpNewsDrawer.vue'))

const visible = ref(false)
const hasOpened = ref(false)

function openNews() {
  hasOpened.value = true
  visible.value = true
}
</script>

<template>
  <div class="sbp-news-trigger">
    <Button
      icon="pi pi-megaphone"
      text
      rounded
      aria-label="SBP News"
      title="SBP News & Press Releases"
      @click="openNews"
    />
    <SbpNewsDrawer v-if="hasOpened" v-model:visible="visible" />
  </div>
</template>

<style scoped>
.sbp-news-trigger {
  display: inline-flex;
}
</style>
