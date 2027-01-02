/**
 * The text taken from a law's PDF, put back into paragraphs.
 *
 * Extraction gives the page as printed: every line ends where the paper did, and a footnote's
 * number sticks to what follows it, so section 4 with footnote 24 arrives as "244. Share
 * capital". This joins the lines, and lifts those numbers out. It never changes a word: what
 * it leaves out is the page's own header, footer and number, and nothing else.
 */

export interface TextRun { text: string; note?: string; strong?: boolean }

export interface LawBlock {
  kind: 'chapter' | 'heading' | 'text'
  runs: TextRun[]
  /** How deep in the numbering: 0 for a section or (1), 1 for (a), 2 for (i). */
  depth: number
}

export interface LawPage {
  number: number
  blocks: LawBlock[]
  notes: { number: string; text: string }[]
}

export interface LawText {
  pages: LawPage[]
  /** False for forms, code lists and tables, whose text makes sense only on the page, and
      where a section number may still have a footnote's stuck to it. */
  readable: boolean
}

const PAGE = /\[\[SBPEYE_PAGE:(\d+)\]\]/
const NOTE = /^(\d{1,3})\s?(?=(?:Subs\b|Ins\b|(?:Om|Omm|Add|Del|Rep)\.|Subst?it?uted|Substitution|Inserted|Insertion|Omitted|Ommitted|Omission|Added|Addition|Deleted|Deletion|Amended|Amendment made|Repealed|Re-?numbered|Previously|New (?:section|sub|clause)|(?:The )?(?:[Ww]ords?|figures?|commas?|brackets?)|(?:Section|Sub-section|Clause|Proviso|Paragraph)s? .{0,40}(?:substituted|inserted|omitted|added|deleted|amended)|Original)(?![a-z]))/
const PAGE_NUMBER = /^[-–\s]*(?:p\s*a\s*g\s*e\s*[:|]?\s*)?[\divxlc]{1,5}(?:\s*(?:of|\/)\s*\d{1,4})?\s*(?:\|\s*p\s*a\s*g\s*e)?[-–\s.]*$/i
const CHAPTER = /^(?:CHAPTER|PART|SCHEDULE|(?:THE )?(?:FIRST|SECOND|THIRD|FOURTH) SCHEDULE|ANNEX(?:URE)?|APPENDIX)\b[\s\-–—:]*[\dIVXLC]*[A-Z]?\b/
const LABEL = /^(?:\((?:\d{1,3}[A-Za-z]{0,2}|[a-z]{1,2}|[ivxl]{1,6}|[A-Z]{1,2})\)|\d{1,3}(?:\.\d{1,3}){1,3}\.?(?=\s)|\d{1,3}[A-Z]{0,2}\.(?=\s|[A-Z(“"])|[a-zA-Z][.)](?=\s)|[ivxl]{1,6}[.)](?=\s)|[•▪●○➢✓*](?=\s)|[-–](?=\s))/
// A line that starts "(2) shall apply" goes on from a line that ended "under sub-section".
const REFERS_ON = /\b(?:sections?|sub-?\s?sections?|clauses?|sub-?clauses?|paragraphs?|paras?|rules?|regulations?|articles?|chapters?|no\.?|nos\.?|form|annexure|of|under|and|or|to|in|by|with|the)$/i

function edgeKey(line: string): string {
  return line.replace(/\d+/g, '#').replace(/\s+/g, '').toLowerCase()
}

/** Lines printed at the top or bottom of page after page. */
function furniture(pages: string[][]): Set<string> {
  const seen = new Map<string, number>()
  for (const lines of pages) {
    const edges = new Set([...lines.slice(0, 2), ...lines.slice(-2)].map(edgeKey))
    for (const key of edges) seen.set(key, (seen.get(key) ?? 0) + 1)
  }
  const needed = Math.max(3, pages.length * 0.3)
  return new Set([...seen].filter(([key, count]) => count >= needed && key.length > 1).map(([key]) => key))
}

function trimEdges(lines: string[], repeated: Set<string>): string[] {
  const isEdge = (line: string) => PAGE_NUMBER.test(line)
    || (repeated.has(edgeKey(line)) && !CHAPTER.test(line) && !LABEL.test(line))
  let from = 0
  let to = lines.length
  while (from < to && from < 2 && (!lines[from] || isEdge(lines[from]))) from += 1
  while (to > from && lines.length - to < 2 && (!lines[to - 1] || isEdge(lines[to - 1]))) to -= 1
  return lines.slice(from, to)
}

/** The footnotes are the last thing on a page, so they start at the first line from which
    every numbered line is one. */
function splitNotes(lines: string[]): { body: string[]; notes: LawPage['notes'] } {
  const first = lines.findIndex((line, index) => NOTE.test(line)
    && lines.slice(index).every((next) => !/^\d{1,3}[A-Z]?\.\s/.test(next) || NOTE.test(next)))
  if (first < 0) return { body: lines, notes: [] }
  const notes: LawPage['notes'] = []
  for (const line of lines.slice(first)) {
    // Once among them, the next number is the next note, whatever words it opens with.
    const next = /^(\d{1,3})\s(?=[A-Z])/.exec(line)
    const match = NOTE.exec(line)
      ?? (notes.length && Number(next?.[1]) === Number(notes[notes.length - 1].number) + 1 ? next : null)
    if (match) notes.push({ number: match[1], text: line.slice(match[0].length) })
    else if (line) notes[notes.length - 1].text += ` ${line}`
  }
  return { body: lines.slice(0, first), notes }
}

const sectionNumber = (text: string) => Number(/^(\d{1,4})[A-Z]{0,2}\./.exec(text)?.[1] ?? NaN)

/** What the numbering has reached, which tells section 24 from section 4 with footnote 2. */
interface Numbering { known: Set<number>; recent: number[] }

const comesNext = ({ recent }: Numbering, value: number) =>
  recent.some((number) => value === number || (value > number && value <= number + 3))

/** A section number with its neighbours elsewhere in the document is one, whatever it looks like. */
const inSequence = ({ known }: Numbering, value: number) =>
  value < 1000 && (known.has(value - 1) || known.has(value + 1))

/**
 * Footnote numbers, lifted out of the text they stuck to.
 *
 * Only a number with a footnote on the same page counts, and they are taken in order. One may
 * instead be the start of a section number ("24" in "244."), which the numbering decides.
 */
function liftNotes(line: string, waiting: string[], numbering: Numbering): TextRun[] {
  const runs: TextRun[] = []
  let rest = line
  let atStart = true
  while (waiting.length) {
    const found = waiting.slice(0, 4).map((number, skip) => {
      const pattern = new RegExp(`(^|[\\s(“",;.])${number}(?=[A-Z“"‘\\[*]|\\s?[(“\\[]|\\s?\\d{1,3}[A-Z]{0,2}\\.)|([;:.,”"]\\s?)${number}$`
        // Or stuck to the end of a word ("five42 years", "promptly10.", "Record keeping.19—").
        + `|([A-Za-z]{2}[,;:]?|[)\\]”"])${number}(?![\\dA-Za-z%]|\\.\\d)|([A-Za-z]{2}\\.)\\s?${number}(?=\\s?[–—])`)
      const match = pattern.exec(rest)
      if (!match) return null
      const at = match.index + match[0].lastIndexOf(number)
      const after = rest.slice(at + number.length)
      if (/^\d/.test(after)) {
        if (!atStart || at > 0) return null
        const whole = sectionNumber(rest)
        if (inSequence(numbering, whole)
          && (comesNext(numbering, whole) || !comesNext(numbering, sectionNumber(after)))) return null
      }
      return { skip, at, after, number }
    }).filter((item) => item !== null).sort((a, b) => a.at - b.at)[0]
    if (!found) break
    if (found.at) runs.push({ text: rest.slice(0, found.at) })
    runs.push({ text: '', note: found.number })
    waiting.splice(0, found.skip + 1)
    // A space after the number belongs to it, unless the number ended a word.
    rest = /[A-Za-z]$/.test(rest.slice(0, found.at)) ? found.after : found.after.trimStart()
    atStart = false
  }
  if (rest) runs.push({ text: rest })
  return runs
}

const plain = (runs: TextRun[]) => runs.map((run) => run.text).join('')

function isCapitals(text: string): boolean {
  const letters = text.replace(/[^A-Za-z]/g, '')
  return letters.length > 3 && letters === letters.toUpperCase()
}

function depthOf(text: string, previous: string): number {
  const label = /^\(([^)]+)\)|^([a-zA-Z]|[ivxl]+)[.)]\s/.exec(text)
  const value = label?.[1] ?? label?.[2]
  if (!value) return /^[•▪●○➢✓*\-–]\s/.test(text) ? 1 : 0
  if (/^\d/.test(value)) return 0
  // (i) is the letter after (h), and a numeral otherwise.
  const letterNext = previous.length === 1 && value.length === 1
    && value.charCodeAt(0) === previous.charCodeAt(0) + 1
  return /^[ivxl]+$/.test(value) && !letterNext ? 2 : 1
}

/**
 * A section's title: a heading where it has a line of its own ("3. Establishment of the
 * Bank."), and bold where the section runs on after it ("4. Share capital. — (1) The ...").
 */
function markTitle(block: LawBlock) {
  block.runs = block.runs.reduce<TextRun[]>((runs, run) => {
    const last = runs[runs.length - 1]
    if (last && !last.note && !run.note) last.text += run.text
    else runs.push({ ...run })
    return runs
  }, [])
  const text = plain(block.runs)
  const numbered = /^\d{1,3}[A-Z]{0,2}\.\s?[A-Z]/.test(text)
  if (!numbered && !/^(?:Regulation|Rule|Article|Section)\s[A-Z]{0,2}-?\d+[A-Z]?\s?[:.–-]/.test(text)) return
  if (text.length < 110 && !/[,;:]$/.test(text)
    && !/\b(?:shall|may|is|are|has|have|be|will|must|should|means)\b/.test(text)) {
    block.kind = 'heading'
    return
  }
  const index = block.runs.findIndex((run) => run.text)
  const title = /^\d{1,3}[A-Z]{0,2}\.\s?[^.;:—]{3,140}[.:]?\s?(?:—|–|-{2,}|\.-)[\s—–-]*/.exec(block.runs[index].text)?.[0]
  if (!title) return
  const rest = block.runs[index].text.slice(title.length)
  block.runs.splice(index, 1, { text: title, strong: true }, ...(rest ? [{ text: rest }] : []))
}

export function parseLawText(content: string): LawText {
  const parts = content.replace(/\r/g, '').split(PAGE)
  const raw = parts.length > 1
    ? parts.slice(1).flatMap((part, index, all) => (index % 2 ? [] : [{ number: Number(part), text: all[index + 1] }]))
    : [{ number: 1, text: content }]
  const lined = raw.map(({ number, text }) => ({
    number,
    lines: text.trim().split('\n').map((line) => line.replace(/\s+/g, ' ').trim()),
  }))
  const repeated = furniture(lined.map((page) => page.lines.filter(Boolean)))

  const known = new Set(lined.flatMap((page) => page.lines.map(sectionNumber)))
  const numbering: Numbering = { known, recent: [0] }
  let doubtful = 0
  let label = ''
  let total = 0
  let stubs = 0
  const pages: LawPage[] = []
  for (const { number, lines } of lined) {
    const { body, notes } = splitNotes(trimEdges(lines, repeated))
    const waiting = notes.map((note) => note.number)
    const lengths = body.filter(Boolean).map((line) => line.length).sort((a, b) => a - b)
    const width = lengths[Math.floor(lengths.length * 0.9)] ?? 0
    const blocks: LawBlock[] = []
    let last = ''
    let gap = true
    for (const line of body) {
      if (!line) {
        gap = true
        continue
      }
      total += 1
      if (line.length < 25) stubs += 1
      const runs = liftNotes(line, waiting, numbering)
      const text = plain(runs)
      const current = blocks[blocks.length - 1]
      const labelled = LABEL.test(text) && !(!gap && REFERS_ON.test(last) && !/[;,:] ?(?:or|and)$/.test(last) && !/^\d/.test(text))
      const chapter = CHAPTER.test(text) && text.length < 90
      const capitals = isCapitals(text) && text.length < 110 && !labelled
      const full = last.length > width * 0.7

      const continues = current && !labelled && !chapter && (
        current.kind === 'text'
          ? !capitals && (/^[a-z,;]/.test(text) || (!gap && full) || (!gap && REFERS_ON.test(last)))
          : current.kind === 'chapter' ? capitals && !gap : false)

      if (continues) {
        // A word broken over the line keeps its hyphen: "sub-" and "section" need it, and
        // nothing here can tell those from a printer's break.
        if (!last.endsWith('-')) current.runs.push({ text: ' ' })
        current.runs.push(...runs)
      } else {
        const numbered = sectionNumber(text)
        if (labelled && numbered < 1000) numbering.recent = [numbered, ...numbering.recent].slice(0, 6)
        if (numbered >= 100 && !inSequence(numbering, numbered)) doubtful += 1
        blocks.push({
          kind: chapter || capitals ? 'chapter' : 'text',
          runs,
          depth: labelled ? depthOf(text, label) : 0,
        })
        if (labelled) label = /^\(?([^).\s]+)/.exec(text)?.[1] ?? ''
      }
      last = text
      gap = false
    }
    for (const block of blocks) if (block.kind === 'text') markTitle(block)
    pages.push({ number, blocks, notes })
  }
  return { pages, readable: total > 0 && stubs / total < 0.3 && !doubtful }
}
