/**
 * Formatting shared by the admin console tabs.
 *
 * One module because the same three questions come up on every tab — how big, how long
 * ago, what fraction — and five copies of "what do we print when the number is null"
 * is five chances to render `NaN%` at an operator who is trying to decide whether the
 * corpus is healthy.
 */

/** An em dash for absent values, so a missing number never reads as a zero. */
export const ABSENT = '—'

export function formatCount(value: number | null | undefined): string {
  return typeof value === 'number' ? value.toLocaleString() : ABSENT
}

/**
 * A server timestamp as a Date. The server writes UTC without saying so, and a browser
 * reads a bare `2026-01-01T04:00:00` as local time: five hours out in Pakistan.
 */
function parseServerTime(value: string): Date {
  const hasZone = /(?:Z|[+-]\d{2}:?\d{2})$/i.test(value)
  return new Date(hasZone || !value.includes('T') ? value : `${value}Z`)
}

export function formatDate(value?: string | null): string {
  if (!value) return ABSENT
  const parsed = parseServerTime(value)
  return Number.isNaN(parsed.getTime()) ? ABSENT : parsed.toLocaleString()
}

/** `today at 09:00`, `tomorrow at 09:00`, `28 Dec at 11:05`: when something was or will be. */
export function formatWhen(value?: string | null): string {
  if (!value) return ABSENT
  const date = parseServerTime(value)
  if (Number.isNaN(date.getTime())) return ABSENT
  const midnight = (day: Date) => new Date(day.getFullYear(), day.getMonth(), day.getDate()).getTime()
  const days = Math.round((midnight(date) - midnight(new Date())) / 86_400_000)
  const named = { '-1': 'yesterday', '0': 'today', '1': 'tomorrow' }[String(days)]
  const sameYear = date.getFullYear() === new Date().getFullYear()
  const day = named ?? date.toLocaleDateString(undefined, {
    day: 'numeric', month: 'short', year: sameYear ? undefined : 'numeric',
  })
  return `${day} at ${date.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}`
}

/** A calendar date with no time in it, such as a circular's own. Never shifted by zone. */
export function formatDay(value?: string | null): string {
  if (!value) return ABSENT
  const [year, month, day] = value.slice(0, 10).split('-').map(Number)
  const date = new Date(year, month - 1, day)
  return Number.isNaN(date.getTime()) ? ABSENT
    : date.toLocaleDateString(undefined, { day: 'numeric', month: 'short', year: 'numeric' })
}

export function plural(count: number, noun: string, many = `${noun}s`): string {
  return `${count.toLocaleString()} ${count === 1 ? noun : many}`
}

export function capitalize(value: string): string {
  return value ? value[0].toUpperCase() + value.slice(1) : value
}

export function formatBytes(value: number | null | undefined): string {
  if (typeof value !== 'number') return ABSENT
  if (value < 1024) return `${value} B`
  const units = ['KB', 'MB', 'GB', 'TB']
  let size = value / 1024
  let unit = 0
  while (size >= 1024 && unit < units.length - 1) {
    size /= 1024
    unit += 1
  }
  return `${size.toFixed(size >= 100 ? 0 : 1)} ${units[unit]}`
}

export function formatDuration(seconds: number | null | undefined): string {
  if (typeof seconds !== 'number') return ABSENT
  if (seconds < 1) return `${Math.round(seconds * 1000)} ms`
  if (seconds < 60) return `${seconds.toFixed(1)} s`
  const minutes = Math.floor(seconds / 60)
  const rest = Math.round(seconds % 60)
  if (minutes < 60) return `${minutes}m ${rest}s`
  return `${Math.floor(minutes / 60)}h ${minutes % 60}m`
}

/**
 * `generated / total` as a percentage.
 *
 * Zero total returns 0 rather than NaN: an empty corpus has no coverage, and that is a
 * legible answer. The caller decides whether to show "0%" or "nothing to analyse yet".
 */
export function percent(generated: number, total: number): number {
  if (!total) return 0
  return Math.round((generated / total) * 100)
}

/** `{a: 1, b: 2}` as sorted `{label, count}` rows, largest first — for tables. */
export function facetRows(counts: Record<string, number> | undefined): Array<{ label: string; count: number }> {
  return Object.entries(counts || {})
    .map(([label, count]) => ({ label, count }))
    .sort((left, right) => right.count - left.count || left.label.localeCompare(right.label))
}

/** Turn `extraction_error` / `law_version` into `Extraction error` / `Law version`. */
export function humanize(value: string): string {
  const spaced = value.replace(/[._-]+/g, ' ').trim()
  return spaced ? spaced[0].toUpperCase() + spaced.slice(1) : value
}

