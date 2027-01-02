/**
 * Shared, cached Intl.DateTimeFormat instances.
 *
 * Constructing `new Intl.DateTimeFormat(...)` inside template helpers allocates an ICU
 * formatter on every row render. Module-level singletons eliminate that overhead across
 * result lists, chat session rails, and value tables.
 */
const DATE_FORMATTER = new Intl.DateTimeFormat(undefined, {
  year: 'numeric',
  month: 'short',
  day: '2-digit',
})

const MONTH_FORMATTER = new Intl.DateTimeFormat(undefined, {
  year: 'numeric',
  month: 'short',
})

const LONG_DATE_FORMATTER = new Intl.DateTimeFormat(undefined, {
  year: 'numeric',
  month: 'long',
  day: 'numeric',
})

const TIME_FORMATTER = new Intl.DateTimeFormat(undefined, {
  hour: 'numeric',
  minute: '2-digit',
})

export function formatDate(value?: string | null, fallback = ''): string {
  if (!value) return fallback
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? fallback : DATE_FORMATTER.format(date)
}

export function formatLongDate(value?: string | null, fallback = ''): string {
  if (!value) return fallback
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? fallback : LONG_DATE_FORMATTER.format(date)
}

export function formatMonth(value?: string | null, fallback = ''): string {
  if (!value) return fallback
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? fallback : MONTH_FORMATTER.format(date)
}

export function formatTime(date: Date): string {
  return Number.isNaN(date.getTime()) ? '' : TIME_FORMATTER.format(date)
}
