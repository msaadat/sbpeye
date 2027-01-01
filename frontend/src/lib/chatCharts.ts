/** Charts inside a chat answer. The server checks and completes each one before the answer
    is saved (`chat_charts.py`), and only a chart it marked `checked` is drawn. */

export interface ChartPoint { date: string; value: number }

/** A stored rate or series: the values come from the server, for the days saved here. */
export interface SeriesLine {
  indicator: string
  title: string
  unit: string
  source: string
  start: string
  end: string
  /** In force until changed: `count` is then its changes, not its values. */
  step?: boolean
  count: number
  first: ChartPoint
  last: ChartPoint
  lowest: ChartPoint
  highest: ChartPoint
}

export interface SeriesChartSpec extends SeriesLine { type: 'line' | 'bar' }

/** Several of them on one axis. */
export interface CombinedChartSpec {
  type: 'line'
  title: string
  unit: string
  source: string
  start: string
  end: string
  series: SeriesLine[]
}

export interface ItemsChartSpec {
  type: 'bar' | 'pie'
  title: string
  unit: string
  data: Array<{ label: string; value: number }>
}

export type ChartSpec = SeriesChartSpec | CombinedChartSpec | ItemsChartSpec
export type AnswerSegment = { kind: 'text'; text: string } | { kind: 'chart'; chart: ChartSpec | null }

const chartBlock = () => /^[ \t]*```chart[ \t]*\r?\n([\s\S]*?)(?:^[ \t]*```[ \t]*\r?$|(?![\s\S]))/gm

export const isSeries = (chart: ChartSpec): chart is SeriesChartSpec | CombinedChartSpec => !('data' in chart)
export const seriesLines = (chart: SeriesChartSpec | CombinedChartSpec): SeriesLine[] =>
  ('series' in chart ? chart.series : [chart])

export const figure = (value: number) => value.toLocaleString(undefined, { maximumFractionDigits: 4 })

/** A value with its unit: "11.2%", "2,400 USD million". */
export const withUnit = (value: number, unit: string) =>
  `${figure(value)}${unit === '%' ? '%' : unit ? ` ${unit}` : ''}`

/** The chart, or null while it is still being written or if the server never checked it. */
function parse(source: string): ChartSpec | null {
  try {
    const chart = JSON.parse(source)
    return chart?.checked === true ? chart as ChartSpec : null
  } catch {
    return null
  }
}

/** The answer in reading order: prose, chart, prose. */
export function answerSegments(content: string): AnswerSegment[] {
  const segments: AnswerSegment[] = []
  let from = 0
  for (const match of content.matchAll(chartBlock())) {
    const text = content.slice(from, match.index)
    if (text.trim()) segments.push({ kind: 'text', text })
    segments.push({ kind: 'chart', chart: parse(match[1]) })
    from = match.index + match[0].length
  }
  const rest = content.slice(from)
  if (rest.trim() || !segments.length) segments.push({ kind: 'text', text: rest })
  return segments
}

/** Charts as words and tables, for the clipboard and the file download. */
export function chartsAsText(content: string): string {
  return content.replace(chartBlock(), (_match, source: string) => {
    const chart = parse(source)
    if (!chart) return '(chart)'
    if (isSeries(chart)) {
      const at = (point: ChartPoint) => `${figure(point.value)} on ${point.date}`
      const words = (line: SeriesLine) =>
        `first ${at(line.first)}, last ${at(line.last)}, lowest ${at(line.lowest)}, highest ${at(line.highest)}.`
      const head = `${chart.title}${chart.unit ? ` (${chart.unit})` : ''}, ${chart.start} to ${chart.end}:`
      if (!('series' in chart)) return `${head} ${words(chart)} Source: ${chart.source}.`
      return [head, '', ...chart.series.map((line) => `- ${line.title}: ${words(line)}`), '', `Source: ${chart.source}.`].join('\n')
    }
    const rows = chart.data.map((row) => `| ${row.label.replace(/\|/g, '/')} | ${figure(row.value)} |`)
    return [chart.title, '', `| | ${chart.unit || 'Value'} |`, '|---|---:|', ...rows].join('\n')
  })
}
