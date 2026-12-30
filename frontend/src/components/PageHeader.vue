<script setup lang="ts">
/**
 * The heading of a page that is not a reader or a workspace: Values, EcoData, Settings,
 * Admin and Debug. The eyebrow repeats the navigation label, the title says what the page
 * holds, and actions on the page as a whole go in the default slot.
 */
defineProps<{ eyebrow?: string; title: string; description?: string }>()
</script>

<template>
  <header class="page-header">
    <div class="page-header-text">
      <p v-if="eyebrow" class="page-eyebrow">{{ eyebrow }}</p>
      <h1>{{ title }}</h1>
      <p v-if="description" class="page-description">{{ description }}</p>
    </div>
    <div v-if="$slots.default" class="page-header-actions">
      <slot />
    </div>
  </header>
</template>

<style scoped>
.page-header {
  display: flex;
  flex-wrap: wrap;
  align-items: flex-end;
  justify-content: space-between;
  gap: 0.75rem 1.5rem;
}

.page-header-text {
  min-width: 0;
}

.page-eyebrow {
  margin: 0 0 0.25rem;
  color: var(--sbp-muted);
  font-size: var(--sbp-fs-eyebrow);
  font-weight: 600;
  letter-spacing: 0.08em;
  text-transform: uppercase;
}

h1 {
  margin: 0;
  color: var(--sbp-text);
  font-family: var(--sbp-font-serif);
  font-size: clamp(1.5rem, 2.2vw, var(--sbp-fs-display));
  font-weight: 600;
  line-height: 1.15;
  letter-spacing: -0.01em;
}

.page-description {
  max-width: 44rem;
  margin: 0.4rem 0 0;
  color: var(--sbp-muted);
  font-size: var(--sbp-fs-body);
  line-height: 1.45;
}

.page-header-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 0.4rem;
}
</style>
