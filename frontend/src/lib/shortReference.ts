const REFERENCE = /^(.*?\bCircular(?: Letter)?)\s*(?:No\.?)?\s*(\d+)\s+of\s+(\d{4})(?:\s+of\s+\3)?$/i

/**
 * "BPRD Circular No. 05 of 2024" → "BPRD Circular 05", for a narrow row that shows the date
 * beside it. The year is dropped only when that date already says it: SBP's stored dates are
 * sometimes wrong, and then the reference is the only place the right year appears.
 */
export function shortReference(reference?: string | null, date?: string | null): string {
  const text = (reference || '').trim()
  const match = REFERENCE.exec(text)
  if (!match || !date?.startsWith(match[3])) return text
  return `${match[1].replace(/Circular Letter$/i, 'Circ. Letter')} ${match[2]}`
}
