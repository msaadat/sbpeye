import type { CircularEntity } from '@/lib/api'

const DATE_TYPES = new Set(['deadline', 'effective_date'])
const ORDER = ['monetary_threshold', 'ratio', 'percentage_limit', 'numeric_limit']
const MAX_FIGURES = 3
const MAX_DATES = 2

export interface EntitySplit {
  figures: CircularEntity[]
  dates: CircularEntity[]
  /** What the card does not show, for the full list below it. */
  rest: CircularEntity[]
}

/**
 * Which values lead the details panel, set large.
 *
 * All of them or none: a circular stating two limits is about those limits, but choosing
 * three out of twenty-three would be a claim about importance that nothing in the data makes.
 */
export function splitEntities(entities: CircularEntity[]): EntitySplit {
  const figures = entities
    .filter((entity) => !DATE_TYPES.has(entity.entity_type))
    .sort((a, b) => ORDER.indexOf(a.entity_type) - ORDER.indexOf(b.entity_type))
  const dates = entities.filter((entity) => DATE_TYPES.has(entity.entity_type))
  if (!entities.length || figures.length > MAX_FIGURES || dates.length > MAX_DATES) {
    return { figures: [], dates: [], rest: entities }
  }
  return { figures, dates, rest: [] }
}
