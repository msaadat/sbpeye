/** Saving values already on the page as a CSV file. */

type Cell = string | number | null | undefined

function cell(value: Cell): string {
  if (typeof value === 'number') return String(value)
  // A spreadsheet runs text that starts like a formula, and a chart's labels are the model's.
  const text = (value ?? '').replace(/^(?=[=+\-@\t\r])/, "'")
  return /[",\r\n]/.test(text) ? `"${text.replace(/"/g, '""')}"` : text
}

/** `name` becomes the file name, so it can be a title as written. */
export function downloadCsv(name: string, header: string[], rows: Cell[][]): void {
  // Excel reads a file without the mark as its local encoding, not UTF-8.
  const text = `\uFEFF${[header, ...rows].map((row) => `${row.map(cell).join(',')}\r\n`).join('')}`
  const url = URL.createObjectURL(new Blob([text], { type: 'text/csv;charset=utf-8' }))
  const anchor = document.createElement('a')
  anchor.href = url
  anchor.download = `${name.replace(/[^\p{L}\p{N}]+/gu, '-').replace(/^-|-$/g, '').slice(0, 100) || 'sbpeye-data'}.csv`
  anchor.click()
  URL.revokeObjectURL(url)
}

/** One indicator's values. Every row names it, so files can be stacked. */
export function downloadSeriesCsv(
  series: { name: string; unit: string | null; source: string },
  points: Array<[string, number]>,
): void {
  if (!points.length) return
  downloadCsv(
    `${series.name} ${points[0][0]} to ${points[points.length - 1][0]}`,
    ['Date', 'Value', 'Unit', 'Indicator', 'Source'],
    points.map(([day, value]) => [day, value, series.unit, series.name, series.source]),
  )
}
