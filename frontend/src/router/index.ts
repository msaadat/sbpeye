import { createRouter, createWebHistory, type LocationQuery } from 'vue-router'
import { trackNavigation } from '@/lib/navigation'

const setting = (open: string) => ({ path: '/admin/settings', query: { open } })
const OLD_ADMIN_PATHS: Record<string, { path: string; query?: Record<string, string> }> = {
  overview: { path: '/admin/home' },
  ingest: { path: '/admin/home' },
  'ingest/audit': { path: '/admin/home' },
  'ingest/gaps': { path: '/admin/home' },
  'ingest/backfill': { path: '/admin/home' },
  'ingest/source': setting('connection'),
  mirror: { path: '/admin/home' },
  sync: { path: '/admin/home' },
  documents: { path: '/admin/content' },
  'documents/workbench': { path: '/admin/content' },
  'documents/corpus': { path: '/admin/content' },
  'documents/library': { path: '/admin/content/laws' },
  corpus: { path: '/admin/content' },
  analysis: { path: '/admin/content', query: { show: 'no_summary' } },
  'search-index': { path: '/admin/content', query: { show: 'search' } },
  jobs: { path: '/admin/activity' },
  runs: { path: '/admin/activity' },
  system: { path: '/admin/settings' },
  'system/search-index': setting('search'),
  index: setting('search'),
  'system/storage': setting('storage'),
  deployment: setting('storage'),
  'system/users': setting('users'),
  users: setting('users'),
}

const router = createRouter({
  history: createWebHistory('/'),
  routes: [
    {
      path: '/',
      redirect: '/circulars',
    },
    {
      path: '/circulars',
      name: 'circulars',
      component: () => import('@/views/CircularsView.vue'),
    },
    {
      path: '/circulars/open',
      name: 'circular-open',
      component: () => import('@/views/CircularUrlView.vue'),
    },
    {
      path: '/circulars/:id',
      name: 'circular-detail',
      component: () => import('@/views/CircularsView.vue'),
    },
    {
      path: '/laws',
      name: 'laws',
      component: () => import('@/views/LawsView.vue'),
    },
    {
      path: '/laws/:id',
      name: 'law-detail',
      component: () => import('@/views/LawsView.vue'),
    },
    {
      path: '/chat',
      name: 'chat',
      component: () => import('@/views/ChatView.vue'),
    },
    {
      // Conversations are addressable so a thread can be bookmarked, shared and
      // survive a reload. Workspace sessions carry a "workspace:" prefix, which
      // the router encodes into the single param.
      path: '/chat/:sessionId',
      name: 'chat-session',
      component: () => import('@/views/ChatView.vue'),
    },
    {
      path: '/documents/open',
      name: 'document-open',
      component: () => import('@/views/DocumentView.vue'),
    },
    {
      path: '/values',
      name: 'values',
      component: () => import('@/views/RegulatoryValuesView.vue'),
    },
    {
      path: '/ecodata',
      name: 'ecodata',
      component: () => import('@/views/EcoDataView.vue'),
    },
    {
      path: '/settings',
      name: 'settings',
      component: () => import('@/views/SettingsView.vue'),
    },
    {
      // Admin-only server-side too; the view explains itself rather than 403-ing blankly.
      //
      // Tabs are child routes rather than local state so each one is addressable: a
      // link to the index-health tab is a thing an operator wants to send someone, and
      // a reload has to land back where they were rather than on the default.
      path: '/admin',
      component: () => import('@/views/AdminView.vue'),
      children: [
        { path: '', redirect: '/admin/home' },
        { path: 'home', name: 'admin-home', component: () => import('@/views/admin/AdminHomeTab.vue') },
        // One component for both kinds, so the counts on its two chips survive the switch.
        { path: 'content', name: 'admin-content', component: () => import('@/views/admin/AdminContentTab.vue') },
        { path: 'content/laws', name: 'admin-laws', component: () => import('@/views/admin/AdminContentTab.vue') },
        { path: 'activity', name: 'admin-activity', component: () => import('@/views/admin/AdminActivityTab.vue') },
        { path: 'settings', name: 'admin-settings', component: () => import('@/views/admin/AdminSettingsTab.vue') },

        // Where the earlier consoles kept these. People have them bookmarked.
        ...Object.entries(OLD_ADMIN_PATHS).map(([path, to]) => ({
          path, redirect: (from: { query: LocationQuery }) => ({ ...to, query: { ...from.query, ...to.query } }),
        })),
        { path: ':rest(.*)*', redirect: '/admin/home' },
      ],
    },
    {
      path: '/debug',
      name: 'debug',
      component: () => import('@/views/DebugView.vue'),
    },
    {
      path: '/:pathMatch(.*)*',
      redirect: '/circulars',
    },
  ],
})

trackNavigation(router)

export default router
