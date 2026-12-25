import { onActivated, onDeactivated, watch } from 'vue'
import { useRoute } from 'vue-router'

interface SavedScroll {
  selector: string
  top: number
  anchor: Element | null
  /** Where the anchor sat relative to the top of its scroller. */
  offset: number
}

/**
 * Put a kept-alive view's scrollers back where they were.
 *
 * KeepAlive detaches the view's DOM, and a detached element loses its scroll offset. The
 * row at the top is remembered as well as the offset, because the list can come back at a
 * different width (a circular open beside it, then not) with every row a different height.
 */
export function useKeepScroll(selectors: string[]): void {
  const route = useRoute()
  let active = true
  let saved: SavedScroll[] = []

  function capture(selector: string): SavedScroll {
    const el = document.querySelector<HTMLElement>(selector)
    if (!el || !el.scrollTop) return { selector, top: 0, anchor: null, offset: 0 }
    const edge = el.getBoundingClientRect().top
    const anchor = [...el.querySelectorAll('button, article')]
      .find((item) => item.getBoundingClientRect().bottom > edge) ?? null
    return {
      selector,
      top: el.scrollTop,
      anchor,
      offset: anchor ? anchor.getBoundingClientRect().top - edge : 0,
    }
  }

  // Synchronous, so it reads the offsets before Vue renders the next view: by the time
  // onDeactivated runs the DOM is already detached and every one of them is zero.
  watch(() => route.path, () => {
    if (active) saved = selectors.map(capture)
  }, { flush: 'sync' })

  onDeactivated(() => { active = false })

  onActivated(() => {
    active = true
    for (const { selector, top, anchor, offset } of saved) {
      const el = document.querySelector<HTMLElement>(selector)
      if (!el || !top) continue
      el.scrollTop = top
      if (anchor && el.contains(anchor)) {
        el.scrollTop += anchor.getBoundingClientRect().top - el.getBoundingClientRect().top - offset
      }
    }
  })
}
