/**
 * Book-detail polling policy and per-book invalidation coalescing.
 *
 * Kept out of the route component so the policy is unit-testable and so the
 * route module keeps a single component export (react-refresh). An idle,
 * fully-synced book polls once a minute instead of every five seconds; a book
 * with pending work, an active maintenance action or a running source snapshot
 * keeps the five-second cadence. A hidden page never polls.
 */

export const ACTIVE_BOOK_POLL_INTERVAL_MS = 5_000
export const IDLE_BOOK_POLL_INTERVAL_MS = 60_000
export const BOOK_SSE_INVALIDATION_DEBOUNCE_MS = 1_000

export interface BookPollSourceSnapshotProgress {
  status?: string
  runningSourceCount?: number
}

export interface BookPollBookState {
  chapterCount?: number
  processedChapterCount?: number
  failedChapterCount?: number
}

export interface BookPollSubscription {
  status?: string
}

export interface BookPollPersonalProgress {
  pendingCount?: number
}

export interface BookPollProvisioning {
  state?: string
  pendingChapterCount?: number
}

export interface BookPollActivityInput {
  found?: boolean
  status?: string
  totalChapters?: number
  processedChapters?: number
  failedChapters?: number
  bookState?: BookPollBookState
  subscription?: BookPollSubscription | null
  personalProgress?: BookPollPersonalProgress | null
  provisioning?: BookPollProvisioning | null
  sourceSnapshotProgress?: BookPollSourceSnapshotProgress | null
}

export interface BookPollActivityOptions {
  isAdmin: boolean
  maintenanceBusy?: boolean
}

export interface BookPollIntervalOptions extends BookPollActivityOptions {
  visible: boolean
}

function numeric(value: unknown): number {
  const parsed = Number(value ?? 0)
  return Number.isFinite(parsed) ? parsed : 0
}

function isRunningSnapshot(
  snapshot: BookPollSourceSnapshotProgress | null | undefined,
): boolean {
  if (!snapshot) return false
  const status = String(snapshot.status || "")
  if (status === "loading_toc" || status === "running") return true
  return numeric(snapshot.runningSourceCount) > 0
}

/**
 * True when the book still has work this page can observe progress for.
 *
 * Admin books are active while work is pending; a paused, archived, completed
 * or fully-synced book is not. A reader's book follows their own subscription
 * and provisioning state, so another user's backlog never speeds up this page.
 */
export function isBookDetailActive(
  book: BookPollActivityInput | null | undefined,
  options: BookPollActivityOptions,
): boolean {
  if (options.maintenanceBusy) return true
  if (!book || book.found === false) return false
  if (isRunningSnapshot(book.sourceSnapshotProgress)) return true

  if (options.isAdmin) {
    const status = String(book.status || "")
    if (status === "paused" || status === "archived" || status === "completed") {
      return false
    }
    const state = book.bookState || {}
    const scopeTotal = Math.max(
      0,
      numeric(book.totalChapters),
      numeric(state.chapterCount),
    )
    const processedCount = numeric(state.processedChapterCount ?? book.processedChapters)
    const failedCount = numeric(state.failedChapterCount ?? book.failedChapters)
    const pendingCount = Math.max(0, scopeTotal - processedCount - failedCount)
    if (status !== "active") return false
    return pendingCount > 0 || scopeTotal === 0
  }

  const subscriptionStatus = String(book.subscription?.status || "")
  if (subscriptionStatus === "paused" || subscriptionStatus === "archived") {
    return false
  }
  const pending = numeric(
    book.provisioning?.pendingChapterCount ?? book.personalProgress?.pendingCount,
  )
  if (String(book.provisioning?.state || "") === "processing" && pending > 0) {
    return true
  }
  return subscriptionStatus === "active" && pending > 0
}

/**
 * The refetch interval for one page, or false when polling must stop.
 *
 * A page the browser reports as hidden is paused outright; the caller resumes
 * with one immediate refetch when the page becomes visible again.
 */
export function resolveBookPollInterval(
  book: BookPollActivityInput | null | undefined,
  options: BookPollIntervalOptions,
): number | false {
  if (!options.visible) return false
  if (typeof document !== "undefined" && document.visibilityState === "hidden") {
    return false
  }
  return isBookDetailActive(book, options)
    ? ACTIVE_BOOK_POLL_INTERVAL_MS
    : IDLE_BOOK_POLL_INTERVAL_MS
}

export interface BookInvalidationCoalescer {
  schedule: (bookId: string) => void
  flushNow: (bookId: string) => void
  cancel: (bookId?: string) => void
}

/**
 * Collapse a burst of SSE records for one book into a single refresh.
 *
 * Records for another book never schedule work here, and repeating the same
 * book inside the debounce window reuses the pending timer instead of queueing
 * more refreshes.
 */
export function createBookInvalidationCoalescer(
  onFlush: (bookId: string) => void | Promise<void>,
  debounceMs: number = BOOK_SSE_INVALIDATION_DEBOUNCE_MS,
): BookInvalidationCoalescer {
  const timers = new Map<string, ReturnType<typeof setTimeout>>()

  const run = (bookId: string) => {
    void onFlush(bookId)
  }

  return {
    schedule(bookId: string) {
      const id = String(bookId || "")
      if (!id || timers.has(id)) return
      const timer = setTimeout(() => {
        timers.delete(id)
        run(id)
      }, debounceMs)
      timers.set(id, timer)
    },
    flushNow(bookId: string) {
      const id = String(bookId || "")
      if (!id) return
      const timer = timers.get(id)
      if (timer !== undefined) {
        clearTimeout(timer)
        timers.delete(id)
      }
      run(id)
    },
    cancel(bookId?: string) {
      if (bookId === undefined) {
        for (const timer of timers.values()) clearTimeout(timer)
        timers.clear()
        return
      }
      const id = String(bookId || "")
      const timer = timers.get(id)
      if (timer === undefined) return
      clearTimeout(timer)
      timers.delete(id)
    },
  }
}
