import { onBeforeUnmount, ref } from 'vue'

interface ResizablePaneOptions {
  /** When true, dragging right shrinks the pane instead of growing it (for panes anchored on the right edge). */
  reverse?: boolean
}

export function useResizablePane(
  storageKey: string,
  defaultPx: number,
  minPx: number,
  maxPx: number,
  options: ResizablePaneOptions = {},
) {
  const stored = Number(localStorage.getItem(storageKey))
  const size = ref(Number.isFinite(stored) && stored > 0 ? clamp(stored) : defaultPx)
  const resizing = ref(false)

  let startX = 0
  let startSize = 0
  let pendingSize: number | null = null
  let rafId = 0
  let capturedEl: HTMLElement | null = null
  let capturedPointerId: number | null = null

  function clamp(value: number): number {
    return Math.min(maxPx, Math.max(minPx, value))
  }

  function flushSize() {
    rafId = 0
    if (pendingSize !== null) {
      size.value = pendingSize
      pendingSize = null
    }
  }

  function onPointerMove(event: PointerEvent) {
    const delta = event.clientX - startX
    pendingSize = clamp(startSize + (options.reverse ? -delta : delta))
    if (!rafId) {
      rafId = window.requestAnimationFrame(flushSize)
    }
  }

  function stopDrag() {
    if (!resizing.value) return
    resizing.value = false
    if (rafId) {
      window.cancelAnimationFrame(rafId)
      flushSize()
    }
    if (capturedEl && capturedPointerId !== null) {
      try {
        capturedEl.releasePointerCapture(capturedPointerId)
      } catch {
        // Pointer may already have been released by the browser.
      }
    }
    capturedEl = null
    capturedPointerId = null
    document.removeEventListener('pointermove', onPointerMove)
    document.removeEventListener('pointerup', stopDrag)
    document.removeEventListener('pointercancel', stopDrag)
    document.body.classList.remove('sbp-pane-resizing')
    document.body.style.removeProperty('cursor')
    document.body.style.removeProperty('user-select')
    localStorage.setItem(storageKey, String(size.value))
  }

  function startDrag(event: PointerEvent) {
    resizing.value = true
    startX = event.clientX
    startSize = size.value
    pendingSize = null
    if (event.currentTarget instanceof HTMLElement) {
      capturedEl = event.currentTarget
      capturedPointerId = event.pointerId
      try {
        capturedEl.setPointerCapture(event.pointerId)
      } catch {
        // Fallback to document listeners if capture is unavailable.
      }
    }
    document.addEventListener('pointermove', onPointerMove)
    document.addEventListener('pointerup', stopDrag)
    document.addEventListener('pointercancel', stopDrag)
    document.body.classList.add('sbp-pane-resizing')
    document.body.style.cursor = 'col-resize'
    document.body.style.userSelect = 'none'
    event.preventDefault()
  }

  function resetToDefault() {
    size.value = defaultPx
    localStorage.removeItem(storageKey)
  }

  onBeforeUnmount(stopDrag)

  return { size, resizing, startDrag, resetToDefault }
}
