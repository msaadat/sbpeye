/** The key figures at the end of a saved answer. The server checks them before it is saved
    (`answer_figures.py`), and only ones it marked `checked` are shown. */
export interface AnswerFigure { value: string; label: string }

const figuresBlock = () => /^[ \t]*```figures[ \t]*\r?\n([\s\S]*?)(?:^[ \t]*```[ \t]*\r?$|(?![\s\S]))/gm
/** A fence still being typed: its first line could yet turn out to be this one. */
const openingFence = /(?:^|\n)[ \t]*`{1,3}[a-z]*$/

export function withoutFigures(content: string, writing = false): string {
  const text = content.replace(figuresBlock(), '')
  return writing ? text.replace(openingFence, '') : text
}

export function answerFigures(content: string): AnswerFigure[] {
  const source = figuresBlock().exec(content)?.[1]
  if (!source) return []
  try {
    const saved = JSON.parse(source)
    return saved?.checked === true && Array.isArray(saved.figures) ? saved.figures : []
  } catch {
    return []
  }
}
