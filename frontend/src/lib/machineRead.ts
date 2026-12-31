/** `1-3, 7`: consecutive pages as a range. */
export function pageRanges(pages: number[]): string {
  const ranges: Array<[number, number]> = []
  for (const page of [...pages].sort((a, b) => a - b)) {
    const last = ranges[ranges.length - 1]
    if (last && page === last[1] + 1) last[1] = page
    else ranges.push([page, page])
  }
  return ranges.map(([from, to]) => (from === to ? `${from}` : `${from}-${to}`)).join(', ')
}

/** Said wherever a reader may meet text that a model read off a scan. */
export function machineReadNote(pages: number[], filename = ''): string {
  const where = `${pages.length === 1 ? 'Page' : 'Pages'} ${pageRanges(pages)}${filename ? ` of ${filename}` : ''}`
  return `${where} ${pages.length === 1 ? 'is a scan' : 'are scans'} read by an AI model. Check figures against the original.`
}
