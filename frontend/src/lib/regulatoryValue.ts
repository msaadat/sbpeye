/** How one regulatory value reads when it is set large: the figure, what kind of bound it is,
    and SBP's own words where the figure leaves something out of them. */
import type { CircularEntity } from '@/lib/api'
import { formatDate } from '@/lib/formatDate'

const number = (value: number) => value.toLocaleString(undefined, { maximumFractionDigits: 4 })

const SCALES: Array<[number, string]> = [[1e12, 'trillion'], [1e9, 'billion'], [1e6, 'million']]

function amount(value: number): string {
  const [size, word] = SCALES.find(([scale]) => Math.abs(value) >= scale) ?? [1, '']
  return `${number(value / size)} ${word}`.trim()
}

const counted = (value: number, unit: string) => `${number(value)} ${value === 1 ? unit.replace(/s$/, '') : unit}`

function measured(value: number, unit: string): string {
  if (unit === '%') return `${number(value)}%`
  if (unit === 'PKR' || unit === 'USD') return `${unit} ${amount(value)}`
  // Stored in months whatever SBP wrote, and "360 months" is not how anyone says thirty years.
  if (unit === 'months' && value >= 12 && value % 12 === 0) return counted(value / 12, 'years')
  return counted(value, unit)
}

// Words that only say again what the figure and its bound already do. "More than" and
// "exceeding" are not here: they are stricter than "at least".
const SAID = new RegExp(`\\b(${[
  'within|a|an|of|the|and|to|up|at|least|most|not|maximum|minimum|or|period',
  'rs|pkr|usd|us|million|billion|trillion|per|cent|percent|years?|months?|days?|times?',
  'one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|fifteen|eighteen|twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety|hundred|thousand',
].join('|')})\\b`, 'gi')

/** The OCR of "31st" often leaves a gap in it. */
const tidy = (text: string) => text.replace(/(\d) (st|nd|rd|th)\b/g, '$1$2').trim()

export function valueFigure(entity: CircularEntity): string {
  const { value_numeric: low, value_high: high, unit } = entity
  // Without a unit the number is of something only the words name: "up to 25 acres".
  if (low !== null && unit) {
    return entity.comparator === 'range' && high !== null
      ? `${measured(low, unit)} – ${measured(high, unit)}`
      : measured(low, unit)
  }
  if (entity.entity_type === 'effective_date' && entity.effective_date) return formatDate(entity.effective_date)
  const text = tidy(entity.value_text ?? '')
  if (low !== null && !text.replace(SAID, '').match(/\p{L}/u)) return number(low)
  // The line under the figure says "at most" already.
  if (text) return entity.comparator ? text.replace(/^(up to|at least|at most|(a )?(maximum|minimum) of) /i, '') : text
  if (entity.effective_date) return formatDate(entity.effective_date)
  return '—'
}

const BOUNDS: Record<string, string> = { min: 'at least', max: 'at most', exactly: 'exactly', range: 'between' }

/** "at most, from 30 Sep 2026" */
export function valueBound(entity: CircularEntity): string {
  const dated = entity.entity_type === 'effective_date'
  const bound = entity.comparator ? BOUNDS[entity.comparator] : ''
  const from = entity.effective_date && !dated ? `from ${formatDate(entity.effective_date)}` : dated ? 'from' : ''
  return [bound, from].filter(Boolean).join(', ')
}

const digits = (text: string) => (text.replace(/(?<=\d),(?=\d)/g, '').match(/\d+(\.\d+)?/g) ?? []).map(Number)

/** SBP's wording, or nothing where it adds nothing. */
export function valueWording(entity: CircularEntity): string {
  const text = tidy(entity.value_text ?? '')
  const figure = valueFigure(entity)
  if (!text || text === figure || text.endsWith(` ${figure}`) || (entity.entity_type === 'effective_date' && entity.effective_date)) return ''
  const shown = [...digits(figure), entity.value_numeric, entity.value_high]
  const words = text.replace(/\bor more\b/gi, '').replace(SAID, '')
  return /\p{L}/u.test(words) || digits(text).some((value) => !shown.includes(value)) ? text : ''
}
