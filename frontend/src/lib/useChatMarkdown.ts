import { ref } from 'vue'
import { Marked } from 'marked'
import DOMPurify from 'dompurify'
import { withoutFigures } from '@/lib/answerFigures'
import { chartsAsText } from '@/lib/chatCharts'
import { getCircularDetail, type CircularSummary } from '@/lib/api'

/** One renderer per chat view. Keep only citation labels after loading a document. */
export function useChatMarkdown() {
  const circularCitationCache = new Map<string, string>()
  const circularCitationLoads = new Set<string>()
  const uuidPattern = /\b[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}\b/gi
  // The id segment accepts anything that is not a delimiter: attachments are cited
  // by filename, so restricting it to [a-zA-Z0-9-] left tokens like
  // [[attachment:c2-AML-CFT-Regulations.pdf|…]] unmatched and printed raw.
  const citationTokenPattern = /\[{1,2}\s*(circular|attachment|law)\s*:\s*([^|\]\s]+)\s*\|\s*([^\]\n]+?)\s*\]{1,2}/gi
  const blockCitationPattern = /\[\[\s*(circular|attachment|law)\s*:\s*([^|\]\s]+)\s*\|\s*([\s\S]*?)\s*\]\]/g

  const marked = new Marked({
    breaks: true,
    gfm: true,
  })

  function escapeHtml(value: string): string {
    return value.replace(/[&<>"']/g, (character) => ({
      '&': '&amp;',
      '<': '&lt;',
      '>': '&gt;',
      '"': '&quot;',
      "'": '&#39;',
    }[character] || character))
  }

  function cacheCircularCitation(circular: CircularSummary) {
    const id = circular.id.toLowerCase()
    const label = circular.reference || circular.title || 'Circular'
    if (circularCitationCache.get(id) !== label) {
      circularCitationCache.set(id, label)
      citationVersion.value++
    }
  }

  function circularCitationLabel(id: string): string {
    return circularCitationCache.get(id.toLowerCase()) || 'Circular'
  }

  function circularCitationHtml(id: string, label = circularCitationLabel(id)): string {
    const href = `/circulars/${encodeURIComponent(id)}`
    return `<a href="${href}" class="citation-link" data-document-link="true">${escapeHtml(label)}</a>`
  }

  /** The page in a citation's label ("C8-Annex.pdf, p. 15"), put there by the server
      (`citation_pages.py`) once it is known to be a page the answer was written from. */
  function labelPage(label: string): string {
    return label.trim().match(/,? p\. (\d{1,4})$/)?.[1] ?? ''
  }

  function citationHtml(kind: string, id: string, label: string): string {
    const page = labelPage(label)
    if (kind === 'circular') {
      return circularCitationHtml(id, label.trim() || circularCitationLabel(id))
    }

    // A regulation opens in the laws reader. Unlike a circular there is no id-to-label
    // cache to fall back on, so an unlabelled token degrades to the corpus's own word.
    if (kind === 'law') {
      const href = `/laws/${encodeURIComponent(id)}${page && `?page=${page}`}`
      return `<a href="${href}" class="citation-link" data-document-link="true">${escapeHtml(label.trim() || 'Regulation')}</a>`
    }

    const href = `/documents/open?id=${encodeURIComponent(id)}${page && `&amp;page=${page}`}`
    return `<a href="${href}" class="citation-link" data-document-link="true">${escapeHtml(label.trim() || 'Attachment')}</a>`
  }

  function normalizeCitationTokens(content: string): string {
    return content
      .replace(
        blockCitationPattern,
        (_match, kind: string, id: string, label: string) => citationHtml(kind, id, label),
      )
      .replace(
        citationTokenPattern,
        (_match, kind: string, id: string, label: string) => citationHtml(kind, id, label),
      )
  }

  /** Plain-text form for the clipboard and file export: citation tokens collapse to
      their human label so a pasted answer does not carry raw markup. */
  function messageToPlainText(content: string): string {
    return chartsAsText(withoutFigures(content).trimEnd())
      .replace(blockCitationPattern, (_match, _kind: string, _id: string, label: string) => label.trim())
      .replace(citationTokenPattern, (_match, _kind: string, _id: string, label: string) => label.trim())
      .replace(uuidPattern, (id) => circularCitationLabel(id))
  }

  function collectCircularIds(content: string): string[] {
    // Tokens that already carry a label need no lookup — resolving them was the
    // bulk of the request storm (and of the 404s for non-circular ids).
    const stripped = content.replace(blockCitationPattern, ' ').replace(citationTokenPattern, ' ')
    const ids = new Set<string>()
    for (const match of stripped.matchAll(uuidPattern)) {
      ids.add(match[0].toLowerCase())
    }
    return [...ids]
  }

  async function loadCircularCitation(id: string) {
    const normalized = id.toLowerCase()
    if (circularCitationCache.has(normalized) || circularCitationLoads.has(normalized)) {
      return
    }

    circularCitationLoads.add(normalized)
    try {
      const circular = await getCircularDetail(normalized)
      cacheCircularCitation(circular)
    } catch {
      if (!circularCitationCache.has(normalized)) circularCitationCache.set(normalized, 'Circular')
    } finally {
      circularCitationLoads.delete(normalized)
    }
  }

  function preloadCircularCitations(messages: {role: string; content: string}[]) {
    for (const message of messages) {
      if (message.role !== 'assistant') continue
      for (const id of collectCircularIds(message.content)) {
        void loadCircularCitation(id)
      }
    }
  }

  function replaceBareCircularIds(root: DocumentFragment) {
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT)
    const replacements: Text[] = []

    while (walker.nextNode()) {
      const node = walker.currentNode
      if (!(node instanceof Text) || !node.nodeValue) {
        continue
      }

      const hasCitation = citationTokenPattern.test(node.nodeValue)
      const hasUuid = uuidPattern.test(node.nodeValue)
      citationTokenPattern.lastIndex = 0
      uuidPattern.lastIndex = 0
      if (!hasCitation && !hasUuid) {
        uuidPattern.lastIndex = 0
        continue
      }

      const parent = node.parentElement
      if (parent?.closest('a, code, pre')) {
        uuidPattern.lastIndex = 0
        continue
      }

      replacements.push(node)
      uuidPattern.lastIndex = 0
    }

    for (const node of replacements) {
      const text = node.nodeValue || ''
      const fragment = document.createDocumentFragment()
      let lastIndex = 0
      const pattern = citationTokenPattern.test(text) ? citationTokenPattern : uuidPattern
      citationTokenPattern.lastIndex = 0
      pattern.lastIndex = 0

      for (const match of text.matchAll(pattern)) {
        const kind = match[1]
        const id = pattern === citationTokenPattern ? match[2] : match[0]
        const label = pattern === citationTokenPattern ? match[3] : undefined
        const index = match.index || 0
        if (index > lastIndex) {
          fragment.append(document.createTextNode(text.slice(lastIndex, index)))
        }

        const template = document.createElement('template')
        template.innerHTML = pattern === citationTokenPattern
          ? citationHtml(kind, id, label || '')
          : circularCitationHtml(id)
        fragment.append(template.content)
        lastIndex = index + match[0].length
      }

      if (lastIndex < text.length) {
        fragment.append(document.createTextNode(text.slice(lastIndex)))
      }

      node.replaceWith(fragment)
      pattern.lastIndex = 0
    }
  }

  // The template calls this per message per render, and a streaming turn renders once a
  // frame, so parsing a 12k-character answer through marked + DOMPurify and a tree walk
  // each time is the difference between a smooth stream and a stuttering one. Completed
  // messages are rendered once.
  const markdownCache = new Map<string, string>()
  const citationVersion = ref(0)
  let cachedCitationVersion = 0

  function renderMarkdown(content: string, cacheable = true): string {
    // Keyed on the content string itself rather than on a version-prefixed copy of it:
    // that template allocated, and so re-hashed, the message's entire text on every
    // lookup — several hundred KB per frame across a long thread, for a cache whose job
    // is to avoid work. An untouched message keeps the same string reference, so this
    // lookup is a pointer compare. `citationVersion` is still read, both to invalidate
    // the cache and to keep the render subscribed to it.
    if (cachedCitationVersion !== citationVersion.value) {
      cachedCitationVersion = citationVersion.value
      markdownCache.clear()
    }
    if (cacheable) {
      const cached = markdownCache.get(content)
      if (cached !== undefined) {
        // Refresh LRU recency so active thread messages are never evicted.
        markdownCache.delete(content)
        markdownCache.set(content, cached)
        return cached
      }
    }

    const withCitations = normalizeCitationTokens(content)
    const sanitized = DOMPurify.sanitize(marked.parse(withCitations) as string, {
      USE_PROFILES: { html: true },
    })
    const template = document.createElement('template')
    template.innerHTML = sanitized
    template.content.querySelectorAll<HTMLAnchorElement>('a[href]').forEach((anchor) => {
      const href = anchor.getAttribute('href') || ''
      if (href.startsWith('/circulars/') || href.startsWith('/documents/')) {
        anchor.classList.add('citation-link')
        anchor.dataset.documentLink = 'true'
      }
    })
    // A model comparing a dozen circulars emits a table wider than the bubble, and
    // an unwrapped one pushed the whole thread into a horizontal scroll.
    template.content.querySelectorAll('table').forEach((table) => {
      const wrapper = document.createElement('div')
      wrapper.className = 'markdown-table-scroll'
      table.replaceWith(wrapper)
      wrapper.append(table)
    })
    replaceBareCircularIds(template.content)

    const html = template.innerHTML
    if (cacheable) {
      if (markdownCache.size >= 400) {
        const oldest = markdownCache.keys().next().value
        if (oldest !== undefined) markdownCache.delete(oldest)
      }
      markdownCache.set(content, html)
    }
    return html
  }

  return { cacheCircularCitation, preloadCircularCitations, messageToPlainText, normalizeCitationTokens, renderMarkdown }
}
