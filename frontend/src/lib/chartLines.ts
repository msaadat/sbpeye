/** Dated values made ready to draw: rates that hold until changed, and several series on one set of days. */

/** `[YYYY-MM-DD, value]` */
export type Point = [string, number]

export interface ChartLine {
  label: string
  /** A null breaks the line: there is no value then, rather than none held. */
  points: Array<[string, number | null]>
  /** In force until the next value, so it is drawn as steps. */
  holds?: boolean
}

const DAY = 86_400_000
export const dayTime = (day: string) => Date.parse(`${day}T00:00:00Z`)
const dayText = (time: number) => new Date(time).toISOString().slice(0, 10)

/** A rate that holds until changed, over a period. `observed` keeps SBP's own dates, so its
    first may be before `start`; `levels` is the value on the first day, each change and the last. */
export function inForce(points: Point[], start: string, end: string): { observed: Point[]; levels: Point[] } {
  const before = points.filter(([day]) => day <= start).slice(-1)
  const observed = [...before, ...points.filter(([day]) => day > start && day <= end)]
  if (!observed.length) return { observed, levels: [] }
  const levels = observed.map(([day, value]): Point => [day < start ? start : day, value])
  const [lastDay, lastValue] = levels[levels.length - 1]
  if (lastDay < end) levels.push([end, lastValue])
  return { observed, levels }
}

/** Every line on the same days, so one pointer position reads them all. A day a line has no
    value for is null, except that a holding rate has one on every day it covers. */
export function alignLines(lines: ChartLine[]): { days: string[]; values: Array<Array<number | null>>; stops: number[] } {
  const own = new Set(lines.flatMap((line) => line.points.map(([day]) => day)))
  const all = new Set(own)
  // Between two changes there is nothing to point at, unless the days are there.
  if (lines.length && own.size && lines.every((line) => line.holds)) {
    const sorted = [...own].sort()
    for (let time = dayTime(sorted[0]); time < dayTime(sorted[sorted.length - 1]); time += DAY) all.add(dayText(time))
  }
  const days = [...all].sort()
  const values = lines.map((line) => {
    const at = new Map(line.points)
    const last = line.points[line.points.length - 1]?.[0] ?? ''
    let held: number | null = null
    return days.map((day) => {
      const value = at.get(day) ?? null
      if (!line.holds) return value
      held = value ?? held
      return day <= last ? held : null
    })
  })
  return { days, values, stops: days.flatMap((day, index) => (own.has(day) ? [index] : [])) }
}

/** Dates people read along the bottom: the first of a month or year, at most `most` of them. */
export function dateTicks(first: number, last: number, most: number): { times: number[]; yearly: boolean; daily: boolean } {
  const span = (last - first) / DAY
  if (span < 62) {
    const step = [1, 2, 7, 14, 31].find((days) => span / days < most) ?? 31
    const times = []
    for (let time = first; time <= last; time += step * DAY) times.push(time)
    return { times, yearly: false, daily: true }
  }
  const months = span / 30.44
  const step = [1, 2, 3, 6, 12, 24, 60, 120, 240].find((count) => months / count < most) ?? 480
  const start = new Date(first)
  const times = []
  for (let month = Math.ceil((start.getUTCFullYear() * 12 + start.getUTCMonth()) / step) * step; ; month += step) {
    const time = Date.UTC(Math.floor(month / 12), month % 12, 1)
    if (time > last) break
    if (time >= first) times.push(time)
  }
  return { times, yearly: step >= 12, daily: false }
}
