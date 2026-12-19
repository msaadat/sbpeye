/**
 * Lightweight in-memory TTL + LRU cache with in-flight request deduplication.
 *
 * Keeps recently visited circular/law details and slowly-changing facets warm across
 * navigation and hover prefetches without holding stale data indefinitely.
 */
interface CacheEntry<T> {
  value: T
  expiresAt: number
}

function abortError(): DOMException {
  return new DOMException('The operation was aborted.', 'AbortError')
}

function raceSignal<T>(promise: Promise<T>, signal?: AbortSignal): Promise<T> {
  if (!signal) return promise
  if (signal.aborted) return Promise.reject(abortError())
  return new Promise<T>((resolve, reject) => {
    const onAbort = () => reject(abortError())
    signal.addEventListener('abort', onAbort, { once: true })
    promise.then(
      (value) => {
        signal.removeEventListener('abort', onAbort)
        resolve(value)
      },
      (error) => {
        signal.removeEventListener('abort', onAbort)
        reject(error)
      },
    )
  })
}

export class TtlLruCache<T> {
  private readonly entries = new Map<string, CacheEntry<T>>()
  private readonly inFlight = new Map<string, Promise<T>>()

  constructor(
    private readonly maxEntries: number,
    private readonly ttlMs: number,
  ) {}

  get(key: string): T | undefined {
    const entry = this.entries.get(key)
    if (!entry) return undefined
    if (Date.now() > entry.expiresAt) {
      this.entries.delete(key)
      return undefined
    }
    // Refresh recency for LRU ordering.
    this.entries.delete(key)
    this.entries.set(key, entry)
    return entry.value
  }

  hasFresh(key: string): boolean {
    return this.get(key) !== undefined
  }

  set(key: string, value: T): void {
    if (this.entries.has(key)) {
      this.entries.delete(key)
    } else if (this.entries.size >= this.maxEntries) {
      const oldestKey = this.entries.keys().next().value
      if (oldestKey !== undefined) this.entries.delete(oldestKey)
    }
    this.entries.set(key, { value, expiresAt: Date.now() + this.ttlMs })
  }

  delete(key: string): void {
    this.entries.delete(key)
    this.inFlight.delete(key)
  }

  clear(): void {
    this.entries.clear()
    this.inFlight.clear()
  }

  /**
   * Resolve from cache, coalesce concurrent callers onto one shared fetch, and still
   * honour an individual caller's AbortSignal without cancelling a shared warm-up.
   */
  async getOrFetch(
    key: string,
    fetcher: () => Promise<T>,
    options: { signal?: AbortSignal; force?: boolean } = {},
  ): Promise<T> {
    if (options.signal?.aborted) {
      throw abortError()
    }
    if (!options.force) {
      const cached = this.get(key)
      if (cached !== undefined) return cached
      const existing = this.inFlight.get(key)
      if (existing) return raceSignal(existing, options.signal)
    }

    const request = fetcher()
      .then((value) => {
        this.set(key, value)
        return value
      })
      .finally(() => {
        if (this.inFlight.get(key) === request) {
          this.inFlight.delete(key)
        }
      })

    this.inFlight.set(key, request)
    return raceSignal(request, options.signal)
  }
}
