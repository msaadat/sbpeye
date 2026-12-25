import type { Router } from 'vue-router'

let router: Router | null = null
/** Where the user has asked to go, while that navigation is still resolving. */
let pending: { path: string; fullPath: string } | null = null

export function trackNavigation(instance: Router): void {
  router = instance
  instance.beforeEach((to) => {
    pending = { path: to.path, fullPath: to.fullPath }
  })
  // Also runs for cancelled navigations, whose `to` is no longer the pending one.
  instance.afterEach((to) => {
    if (pending?.fullPath === to.fullPath) pending = null
  })
  instance.onError((_error, to) => {
    if (pending?.fullPath === to.fullPath) pending = null
  })
}

/**
 * Whether the user is in a section, or on the way to it.
 *
 * Views outlive the visit (App.vue keeps them alive), so a response can land after the user
 * has gone elsewhere. Anything that changes the route after an `await` has to ask this
 * first, or it drags them back. A navigation still loading its chunk counts as gone:
 * `route.path` has not moved yet, but a `replace` would cancel it.
 */
export function isHeadingTo(prefix: string): boolean {
  const path = pending?.path ?? router?.currentRoute.value.path ?? ''
  return path === prefix || path.startsWith(`${prefix}/`)
}
