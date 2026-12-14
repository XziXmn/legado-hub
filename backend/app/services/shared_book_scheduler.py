"""Shared-book scheduler skeleton for startup recovery and periodic updates."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from app.core.app_config import AppConfig
from app.services.aggregate_processor import AggregateProcessor
from app.services.shared_book_job_types import SharedBookJobType
from app.services.shared_book_lock import SharedBookLockError, SharedBookLockService
from app.services.shared_book_runtime import SharedBookProcessLogger
from app.services.shared_book_source_map import SharedBookSourceMapService
from app.services.source_collector import SourceCollector

logger = logging.getLogger(__name__)

BookContext = dict[str, str]
BookItem = dict[str, Any]
ManualQueueEntry = tuple[str, str, dict[str, Any] | None]
MAX_BOOK_CONCURRENCY = 2


@dataclass
class _SchedulerMetrics:
    """Per-phase timings and back-pressure counters for one scheduler.

    Values accumulate across passes; ``reset()`` clears all of them. The
    operator-facing snapshot in :meth:`SharedBookScheduler.scheduler_metrics`
    adds the live concurrency configuration on top.
    """

    extract_ms: float = 0.0
    queue_ms: float = 0.0
    exec_ms: float = 0.0
    lock_wait_ms: float = 0.0
    renew_ms: float = 0.0
    lock_busy_count: int = 0
    lock_timeout_count: int = 0
    fallback_count: int = 0
    queue_depth: int = 0
    max_queue_depth: int = 0
    peak_active_books: int = 0

    def reset(self) -> None:
        self.extract_ms = 0.0
        self.queue_ms = 0.0
        self.exec_ms = 0.0
        self.lock_wait_ms = 0.0
        self.renew_ms = 0.0
        self.lock_busy_count = 0
        self.lock_timeout_count = 0
        self.fallback_count = 0
        self.queue_depth = 0
        self.max_queue_depth = 0
        self.peak_active_books = 0


class SharedBookScheduler:
    """Lightweight scheduler that decides when AggregateProcessor should run."""

    def __init__(
        self,
        processor: AggregateProcessor | None = None,
        *,
        lock_service: SharedBookLockService | None = None,
        recovery_limit: int = 20,
        periodic_limit: int = 5,
        recovery_scanner: Callable[[], list[BookItem]] | None = None,
        book_context_provider: Callable[[str], dict[str, Any] | None] | None = None,
        source_map_service: SharedBookSourceMapService | None = None,
        process_logger: SharedBookProcessLogger | None = None,
        enable_process_logging: bool = True,
        source_collector: SourceCollector | None = None,
        max_book_concurrency: int | None = None,
        enable_continuous_collection: bool = False,
    ):
        self.processor = processor or AggregateProcessor()
        self.lock_service = lock_service or SharedBookLockService()
        self.source_map_service = source_map_service or SharedBookSourceMapService()
        self.process_logger = process_logger or SharedBookProcessLogger()
        self.source_collector = source_collector or SourceCollector(
            db_path=getattr(self.processor, "db_path", None)
        )
        self.enable_process_logging = bool(enable_process_logging)
        # Continuous collection is opt-in so a test or a read-only deployment
        # never opens upstream requests from the periodic loop; the production
        # entrypoint in ``app.main`` turns it on explicitly.
        self.enable_continuous_collection = bool(enable_continuous_collection)
        self._collection_book_cursor = 0
        self.recovery_limit = int(recovery_limit)
        self.periodic_limit = int(periodic_limit)
        self.recovery_scanner = recovery_scanner or self._default_recovery_scanner
        self.book_context_provider = book_context_provider or self._default_book_context_provider

        self._startup_recovery_lock = asyncio.Lock()
        self._startup_recovery_done = False
        self._startup_recovery_result: dict[str, Any] | None = None
        self._recovery_complete = asyncio.Event()
        self._recovery_pending_books: set[str] = set()
        self._startup_recovery_processed_books: set[str] = set()
        self._startup_periodic_skip_pending = False
        self._manual_queue: deque[ManualQueueEntry] = deque()
        self._manual_pending_entries: set[tuple[str, str]] = set()
        self._initial_source_map_pending_books: set[str] = set()
        self._book_contexts: dict[str, BookContext] = {}
        self.configured_max_book_concurrency = self._resolve_max_book_concurrency(max_book_concurrency)
        self._effective_book_concurrency = self.configured_max_book_concurrency
        self._concurrency_fallback_reason = ""
        self._metrics = _SchedulerMetrics()

    @staticmethod
    def _resolve_max_book_concurrency(explicit: int | None) -> int:
        """Clamp the cross-book limit to the supported 1..2 range.

        ``None`` reads ``search.aggregateBookConcurrency`` so operators can run
        the documented 1-vs-2 load comparison without touching code. The value
        is clamped because every additional concurrent book multiplies the
        upstream request budget of one host.
        """
        raw: Any = explicit
        if raw is None:
            try:
                raw = AppConfig.get().search.aggregate_book_concurrency
            except Exception:
                raw = 1
        try:
            value = int(raw)
        except (TypeError, ValueError):
            value = 1
        return max(1, min(MAX_BOOK_CONCURRENCY, value))

    def scheduler_metrics(self) -> dict[str, Any]:
        """Return a shallow snapshot of timings plus the live concurrency state."""
        metrics = self._metrics
        return {
            "extractMs": metrics.extract_ms,
            "queueMs": metrics.queue_ms,
            "execMs": metrics.exec_ms,
            "lockWaitMs": metrics.lock_wait_ms,
            "renewMs": metrics.renew_ms,
            "lockBusyCount": metrics.lock_busy_count,
            "lockTimeoutCount": metrics.lock_timeout_count,
            "fallbackCount": metrics.fallback_count,
            "queueDepth": metrics.queue_depth,
            "maxQueueDepth": metrics.max_queue_depth,
            "peakActiveBooks": metrics.peak_active_books,
            "configuredBookConcurrency": self.configured_max_book_concurrency,
            "effectiveBookConcurrency": self._effective_book_concurrency,
            "fallbackReason": self._concurrency_fallback_reason,
        }

    def reset_book_concurrency(self) -> None:
        """Restore the configured concurrency and clear the fallback reason.

        Counters are preserved; an operator resets after the pressure that
        caused the fallback has cleared, then re-measures with
        :meth:`scheduler_metrics`.
        """
        self._effective_book_concurrency = self.configured_max_book_concurrency
        self._concurrency_fallback_reason = ""

    def _mark_concurrency_fallback(self, reason: str) -> None:
        if self._effective_book_concurrency <= 1 and self._concurrency_fallback_reason:
            return
        self._effective_book_concurrency = 1
        self._concurrency_fallback_reason = reason
        self._metrics.fallback_count += 1
        logger.warning(
            "Shared-book scheduler reduced cross-book concurrency to 1 (%s)",
            reason,
        )

    def _job_timeout_seconds(self) -> float:
        try:
            value = float(AppConfig.get().search.aggregate_overall_timeout_seconds)
        except Exception:
            value = 180.0
        return max(30.0, value)

    async def startup_recovery_scan(self) -> dict[str, Any]:
        """Run one startup recovery pass before the periodic loop begins."""
        if self._startup_recovery_done and self._startup_recovery_result is not None:
            return self._startup_recovery_result

        async with self._startup_recovery_lock:
            if self._startup_recovery_done and self._startup_recovery_result is not None:
                return self._startup_recovery_result

            logger.info("Shared-book startup recovery scan started")
            try:
                candidates = list(self.recovery_scanner() or [])
            except Exception as exc:
                logger.warning("Shared-book startup recovery scan failed to enumerate books", exc_info=True)
                result = {
                    "jobType": SharedBookJobType.STARTUP_RECOVERY_SCAN.value,
                    "queuedBooks": 0,
                    "processedBooks": 0,
                    "items": [],
                    "error": str(exc),
                }
                self._startup_recovery_done = True
                self._startup_recovery_result = result
                self._recovery_complete.set()
                return result

            items: list[dict[str, Any]] = []
            queued_book_ids: list[str] = []
            queued_candidates: list[tuple[str, dict[str, Any]]] = []
            seen_book_ids: set[str] = set()
            for item in candidates:
                book_id = self._book_id_from_item(item)
                if not book_id or book_id in seen_book_ids or book_id in self._recovery_pending_books:
                    continue
                seen_book_ids.add(book_id)
                queued_book_ids.append(book_id)
                queued_candidates.append((book_id, item))
                self._recovery_pending_books.add(book_id)
                self._remember_book_context(
                    book_id,
                    payload=item.get("payload"),
                    book_name=item.get("bookName") or item.get("name"),
                    author=item.get("author"),
                )

            try:
                for book_id, item in queued_candidates:
                    if book_id not in self._recovery_pending_books:
                        continue
                    try:
                        result = await self._process_book(
                            book_id,
                            trigger=SharedBookJobType.STARTUP_RECOVERY_SCAN.value,
                            payload=item.get("payload"),
                        )
                    except Exception as exc:
                        logger.warning("Shared-book recovery failed for %s", book_id, exc_info=True)
                        result = {
                            "bookId": book_id,
                            "trigger": SharedBookJobType.STARTUP_RECOVERY_SCAN.value,
                            "success": False,
                            "skipped": False,
                            "error": str(exc),
                        }
                    finally:
                        self._recovery_pending_books.discard(book_id)
                        self._startup_recovery_processed_books.add(book_id)
                    items.append(result)
            finally:
                self._recovery_complete.set()

            result = {
                "jobType": SharedBookJobType.STARTUP_RECOVERY_SCAN.value,
                "queuedBooks": len(queued_book_ids),
                "processedBooks": len(items),
                "items": items,
            }
            self._startup_periodic_skip_pending = True
            self._startup_recovery_done = True
            self._startup_recovery_result = result
            logger.info(
                "Shared-book startup recovery scan finished: queuedBooks=%d, processedBooks=%d",
                result["queuedBooks"],
                result["processedBooks"],
            )
            return result

    def enqueue_manual_update(
        self,
        aggregate_book_id: str,
        *,
        reason: str = "manual",
        book_name: str | None = None,
        author: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Queue one book for the next scheduler pass."""
        book_id = str(aggregate_book_id or "").strip()
        normalized_reason = str(reason or "manual").strip() or "manual"
        if not book_id:
            return {"queued": False, "reason": "missing_book_id", "bookId": ""}
        if book_id in self._recovery_pending_books:
            return {"queued": False, "reason": "already_in_recovery_queue", "bookId": book_id}
        backlog_state = self._stage3_backlog_state(book_id)
        if backlog_state["exceeded"]:
            return {
                "queued": False,
                "reason": "stage3_backlog_limit_exceeded",
                "bookId": book_id,
                "stage3Backlog": backlog_state["backlog"],
                "stage3BacklogLimit": backlog_state["limit"],
            }
        entry_key = (book_id, normalized_reason)
        if entry_key in self._manual_pending_entries:
            return {"queued": False, "reason": "already_queued", "bookId": book_id, "trigger": normalized_reason}

        self._remember_book_context(book_id, payload=payload, book_name=book_name, author=author)
        self._startup_recovery_processed_books.discard(book_id)
        self._manual_queue.append((book_id, normalized_reason, dict(payload) if isinstance(payload, dict) else None))
        self._manual_pending_entries.add(entry_key)
        return {"queued": True, "reason": normalized_reason, "bookId": book_id, "trigger": normalized_reason}

    def enqueue_initial_subscription(
        self,
        aggregate_book_id: str,
        *,
        payload: dict[str, Any] | None = None,
        book_name: str | None = None,
        author: str | None = None,
    ) -> dict[str, Any]:
        """Queue the initial source-map refresh before the first bootstrap."""
        book_id = str(aggregate_book_id or "").strip()
        if not book_id:
            return {"queued": False, "reason": "missing_book_id", "bookId": ""}

        self._initial_source_map_pending_books.add(book_id)
        self._remember_book_context(book_id, payload=payload, book_name=book_name, author=author)
        refresh_result = self.enqueue_manual_update(
            book_id,
            reason=SharedBookJobType.BOOK_SOURCE_MAP_REFRESH.value,
            book_name=book_name,
            author=author,
            payload=payload,
        )
        bootstrap_result = self.enqueue_manual_update(
            book_id,
            reason=SharedBookJobType.BOOK_BOOTSTRAP.value,
            book_name=book_name,
            author=author,
            payload=payload,
        )
        return {
            "queued": bool(refresh_result.get("queued")) or bool(bootstrap_result.get("queued")),
            "bookId": book_id,
            "items": [refresh_result, bootstrap_result],
        }

    def enqueue_recovery_book(
        self,
        aggregate_book_id: str,
        *,
        book_name: str | None = None,
        author: str | None = None,
    ) -> dict[str, Any]:
        """Compatibility entrypoint for explicit recovery queueing."""
        book_id = str(aggregate_book_id or "").strip()
        if not book_id:
            return {"queued": False, "reason": "missing_book_id", "bookId": ""}
        if book_id in self._recovery_pending_books:
            return {"queued": False, "reason": "already_in_recovery_queue", "bookId": book_id}

        self._remember_book_context(book_id, book_name=book_name, author=author)
        self._recovery_pending_books.add(book_id)
        return {"queued": True, "reason": SharedBookJobType.STARTUP_RECOVERY_SCAN.value, "bookId": book_id}

    async def run_periodic_once(
        self,
        *,
        limit: int | None = None,
        wait_for_recovery: bool = True,
        include_due_books: bool = True,
    ) -> dict[str, Any]:
        """Run one periodic scheduling pass after startup recovery."""
        if wait_for_recovery:
            await self._recovery_complete.wait()

        effective_limit = int(limit or self.periodic_limit)
        extract_started = time.perf_counter()
        manual_items = self._drain_manual_queue()
        manual_entry_keys = {
            (book_id, reason) for book_id, reason, _payload in manual_items
        }
        due_items = list(self.processor.list_due_books(limit=effective_limit) or []) if include_due_books else []
        self._metrics.extract_ms += (time.perf_counter() - extract_started) * 1000.0

        scheduled: list[ManualQueueEntry] = []
        seen_book_ids: set[str] = set()
        skipped_recovery = 0
        skipped_startup_recovery_processed = 0
        skipped_stage3_backlog = 0
        deferred_bootstrap = 0
        deferred_duplicate_manual = 0

        for book_id, reason, payload in manual_items:
            if book_id in self._recovery_pending_books:
                self._requeue_manual_entry(book_id, reason, payload)
                skipped_recovery += 1
                continue
            backlog_state = self._stage3_backlog_state(book_id)
            if backlog_state["exceeded"]:
                self._requeue_manual_entry(book_id, reason, payload)
                skipped_stage3_backlog += 1
                continue
            if reason != SharedBookJobType.BOOK_BOOTSTRAP.value and book_id in seen_book_ids:
                self._requeue_manual_entry(book_id, reason, payload)
                deferred_duplicate_manual += 1
                continue
            if reason != SharedBookJobType.BOOK_BOOTSTRAP.value:
                seen_book_ids.add(book_id)
            scheduled.append((book_id, reason, payload))

        for item in due_items:
            book_id = self._book_id_from_item(item)
            if not book_id:
                continue
            if book_id in self._recovery_pending_books:
                skipped_recovery += 1
                continue
            if self._startup_periodic_skip_pending and book_id in self._startup_recovery_processed_books:
                skipped_startup_recovery_processed += 1
                continue
            backlog_state = self._stage3_backlog_state(book_id)
            if backlog_state["exceeded"]:
                skipped_stage3_backlog += 1
                continue
            if book_id in seen_book_ids:
                continue
            seen_book_ids.add(book_id)
            self._remember_book_context(
                book_id,
                payload=item.get("payload"),
                book_name=item.get("bookName") or item.get("name"),
                author=item.get("author"),
            )
            payload = item.get("payload") if isinstance(item.get("payload"), dict) else None
            should_refresh, _reason = self.source_map_service.should_refresh(book_id, payload=payload)
            trigger = (
                SharedBookJobType.BOOK_SOURCE_MAP_REFRESH.value
                if should_refresh
                else SharedBookJobType.BOOK_UPDATE_CHECK.value
            )
            scheduled.append((book_id, trigger, payload))

        processed_items: list[dict[str, Any]] = []
        failed_books = 0
        requeued_books = 0
        lock_busy_count = 0
        lock_timeout_count = 0
        self._metrics.queue_depth = len(scheduled)
        self._metrics.max_queue_depth = max(self._metrics.max_queue_depth, len(scheduled))

        book_concurrency = max(1, min(MAX_BOOK_CONCURRENCY, self._effective_book_concurrency))
        if book_concurrency <= 1:
            for index, (book_id, trigger, payload) in enumerate(scheduled):
                if trigger == SharedBookJobType.BOOK_BOOTSTRAP.value and self._should_defer_bootstrap(book_id):
                    self._requeue_manual_entry(book_id, trigger, payload)
                    deferred_bootstrap += 1
                    continue
                try:
                    self._metrics.peak_active_books = max(self._metrics.peak_active_books, 1)
                    stage = await self._process_scheduled_entry(
                        book_id,
                        trigger,
                        payload,
                        manual_entry_keys=manual_entry_keys,
                    )
                except asyncio.CancelledError:
                    for pending_book_id, pending_trigger, pending_payload in scheduled[index:]:
                        if (pending_book_id, pending_trigger) in manual_entry_keys:
                            self._requeue_manual_entry(
                                pending_book_id,
                                pending_trigger,
                                pending_payload,
                            )
                    raise
                processed_items.append(stage["entry"])
                failed_books += int(stage["failedIncrement"])
                requeued_books += int(stage["requeueIncrement"])
                if stage.get("lockBusy"):
                    lock_busy_count += 1
                if stage.get("lockTimeout"):
                    lock_timeout_count += 1
        else:
            parallel = await self._run_scheduled_parallel(
                scheduled,
                manual_entry_keys=manual_entry_keys,
                book_concurrency=book_concurrency,
            )
            processed_items = parallel["items"]
            failed_books = parallel["failedBooks"]
            requeued_books = parallel["requeuedBooks"]
            lock_busy_count = parallel["lockBusyCount"]
            lock_timeout_count = parallel["lockTimeoutCount"]
            deferred_bootstrap += parallel["deferredBootstrap"]

        self._metrics.lock_busy_count += lock_busy_count
        self._metrics.lock_timeout_count += lock_timeout_count
        if book_concurrency > 1:
            self._apply_concurrency_fallback(
                lock_busy_count=lock_busy_count,
                lock_timeout_count=lock_timeout_count,
                failed_books=failed_books,
                effective_limit=effective_limit,
                due_count=len(due_items),
            )

        result = {
            "processedBooks": len(processed_items),
            "dueBooks": len(due_items),
            "manualBooks": len(manual_items),
            "skippedRecoveryBooks": skipped_recovery,
            "skippedStartupRecoveryProcessedBooks": skipped_startup_recovery_processed,
            "skippedStage3BacklogBooks": skipped_stage3_backlog,
            "deferredBootstrapBooks": deferred_bootstrap,
            "deferredDuplicateManualBooks": deferred_duplicate_manual,
            "failedBooks": failed_books,
            "requeuedBooks": requeued_books,
            "pendingManualBooks": len(self._manual_queue),
            "lockBusyBooks": lock_busy_count,
            "lockTimeoutBooks": lock_timeout_count,
            "effectiveBookConcurrency": self._effective_book_concurrency,
            "fallbackReason": self._concurrency_fallback_reason,
            "metrics": self.scheduler_metrics(),
            "items": processed_items,
        }
        if self._startup_periodic_skip_pending:
            self._startup_periodic_skip_pending = False
            self._startup_recovery_processed_books.clear()
        return result

    async def _process_scheduled_entry(
        self,
        book_id: str,
        trigger: str,
        payload: dict[str, Any] | None,
        *,
        manual_entry_keys: set[tuple[str, str]],
    ) -> dict[str, Any]:
        """Run one scheduled item and collapse its outcome into increments.

        One failing book must not abort a pass, so every non-cancellation
        exception becomes a recorded failure with the same requeue rules the
        serial loop always used.
        """
        started_at = time.perf_counter()
        try:
            processed = await self._process_book(book_id, trigger=trigger, payload=payload)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "Shared-book scheduled item failed: bookId=%s trigger=%s",
                book_id,
                trigger,
                exc_info=True,
            )
            requeued = 0
            if (book_id, trigger) in manual_entry_keys:
                self._requeue_manual_entry(book_id, trigger, payload)
                requeued = 1
            return {
                "entry": {
                    "bookId": book_id,
                    "trigger": trigger,
                    "success": False,
                    "skipped": False,
                    "error": str(exc),
                },
                "failedIncrement": 1,
                "requeueIncrement": requeued,
                "lockBusy": False,
                "lockTimeout": isinstance(exc, (SharedBookLockError, TimeoutError)),
            }
        finally:
            self._metrics.exec_ms += (time.perf_counter() - started_at) * 1000.0

        succeeded = bool(processed.get("success", False))
        requeued = 0
        if (book_id, trigger) in manual_entry_keys and not succeeded:
            self._requeue_manual_entry(book_id, trigger, payload)
            requeued += 1
        if trigger == SharedBookJobType.BOOK_SOURCE_MAP_REFRESH.value and succeeded:
            if self._source_map_refresh_completed(book_id):
                self._initial_source_map_pending_books.discard(book_id)
            elif (book_id, trigger) in manual_entry_keys:
                self._requeue_manual_entry(book_id, trigger, payload)
                requeued += 1
        return {
            "entry": processed,
            "failedIncrement": 0 if succeeded else 1,
            "requeueIncrement": requeued,
            "lockBusy": str(processed.get("reason") or "") == "lock_busy",
            "lockTimeout": False,
        }

    async def _run_scheduled_parallel(
        self,
        scheduled: list[ManualQueueEntry],
        *,
        manual_entry_keys: set[tuple[str, str]],
        book_concurrency: int,
    ) -> dict[str, Any]:
        """Run distinct books in parallel while keeping one writer per book.

        Items are grouped by book id, so a book's bootstrap / source-map /
        update order never changes. Distinct groups share a bounded slot pool
        and yield after every item so a long book cannot starve a short one.
        """
        groups: dict[str, list[int]] = {}
        for index, (book_id, _trigger, _payload) in enumerate(scheduled):
            groups.setdefault(book_id, []).append(index)

        slots: list[dict[str, Any] | None] = [None] * len(scheduled)
        counters = {
            "failed": 0,
            "requeued": 0,
            "lockBusy": 0,
            "lockTimeout": 0,
            "deferredBootstrap": 0,
        }
        semaphore = asyncio.Semaphore(book_concurrency)
        active = 0
        peak = 0

        async def run_group(indices: list[int]) -> None:
            nonlocal active, peak
            for index in indices:
                book_id, trigger, payload = scheduled[index]
                if (
                    trigger == SharedBookJobType.BOOK_BOOTSTRAP.value
                    and self._should_defer_bootstrap(book_id)
                ):
                    self._requeue_manual_entry(book_id, trigger, payload)
                    counters["deferredBootstrap"] += 1
                    continue
                waited_from = time.perf_counter()
                await semaphore.acquire()
                self._metrics.queue_ms += (time.perf_counter() - waited_from) * 1000.0
                try:
                    active += 1
                    peak = max(peak, active)
                    stage = await self._process_scheduled_entry(
                        book_id,
                        trigger,
                        payload,
                        manual_entry_keys=manual_entry_keys,
                    )
                finally:
                    active -= 1
                    semaphore.release()
                slots[index] = stage
                counters["failed"] += int(stage["failedIncrement"])
                counters["requeued"] += int(stage["requeueIncrement"])
                if stage["lockBusy"]:
                    counters["lockBusy"] += 1
                if stage["lockTimeout"]:
                    counters["lockTimeout"] += 1
                await asyncio.sleep(0)

        tasks = [asyncio.create_task(run_group(indices)) for indices in groups.values()]
        try:
            await asyncio.gather(*tasks)
        except asyncio.CancelledError:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            for index, slot in enumerate(slots):
                if slot is not None:
                    continue
                pending_book_id, pending_trigger, pending_payload = scheduled[index]
                if (pending_book_id, pending_trigger) in manual_entry_keys:
                    self._requeue_manual_entry(
                        pending_book_id,
                        pending_trigger,
                        pending_payload,
                    )
            raise
        finally:
            self._metrics.peak_active_books = max(
                self._metrics.peak_active_books,
                peak,
            )

        return {
            "items": [slot["entry"] for slot in slots if slot is not None],
            "failedBooks": counters["failed"],
            "requeuedBooks": counters["requeued"],
            "lockBusyCount": counters["lockBusy"],
            "lockTimeoutCount": counters["lockTimeout"],
            "deferredBootstrap": counters["deferredBootstrap"],
        }

    def _apply_concurrency_fallback(
        self,
        *,
        lock_busy_count: int,
        lock_timeout_count: int,
        failed_books: int,
        effective_limit: int,
        due_count: int,
    ) -> None:
        """Step back to one book when the host shows write-lock pressure.

        The roadmap names a rising lock-timeout trend, a persisting queue and a
        P95 chase-latency overshoot as signals to return to serial scheduling.
        The first two are observable here.
        """
        if lock_timeout_count > 0:
            self._mark_concurrency_fallback("lock_timeout")
            return
        if lock_busy_count >= 2:
            self._mark_concurrency_fallback("lock_contention")
            return
        backlog = len(self._manual_queue) + int(due_count)
        if backlog > max(int(effective_limit) * 2, 10) and (failed_books + lock_busy_count) > 0:
            self._mark_concurrency_fallback("backlog_pressure")

    async def run_manual_until_idle(
        self,
        *,
        max_passes: int = 6,
        retry_delays: tuple[float, ...] = (1.0, 5.0),
    ) -> dict[str, Any]:
        """Drain manual work once, then allow up to five bounded retries.

        The aggregate task remains due in SQLite, so exhausting this bounded
        runner does not remove the periodic recovery path.
        """
        pass_limit = max(1, int(max_passes or 1))
        results: list[dict[str, Any]] = []
        for pass_index in range(pass_limit):
            if not self._manual_queue:
                break
            if pass_index > 0:
                delay_index = min(pass_index - 1, max(0, len(retry_delays) - 1))
                delay = float(retry_delays[delay_index]) if retry_delays else 0.0
                if delay > 0:
                    await asyncio.sleep(delay)
            results.append(
                await self.run_periodic_once(
                    wait_for_recovery=False,
                    include_due_books=False,
                )
            )
        return {
            "passes": len(results),
            "pendingManualBooks": len(self._manual_queue),
            "completed": not self._manual_queue,
            "items": results,
        }

    async def run_forever(self, stop_event: asyncio.Event, poll_seconds: int = 60) -> None:
        """Run startup recovery once, then continue periodic checks."""
        logger.info("Shared-book scheduler started, pollSeconds=%d", poll_seconds)
        try:
            await self.startup_recovery_scan()
            while not stop_event.is_set():
                try:
                    result = await self.run_periodic_once(wait_for_recovery=False)
                    if result.get("processedBooks", 0) > 0:
                        logger.info(
                            "Shared-book scheduler pass completed: processedBooks=%d, dueBooks=%d, manualBooks=%d",
                            result.get("processedBooks", 0),
                            result.get("dueBooks", 0),
                            result.get("manualBooks", 0),
                        )
                except Exception:
                    logger.warning("Shared-book scheduler periodic pass failed", exc_info=True)

                if self.enable_continuous_collection and not stop_event.is_set():
                    try:
                        collected = await self.run_continuous_collection_pass()
                        if (
                            collected.get("catalogsSynced", 0) > 0
                            or collected.get("chaptersCollected", 0) > 0
                            or collected.get("targetsApplied", 0) > 0
                        ):
                            logger.info(
                                "Shared-book continuous collection: books=%d catalogs=%d chapters=%d linked=%d applied=%d",
                                collected.get("processedBooks", 0),
                                collected.get("catalogsSynced", 0),
                                collected.get("chaptersCollected", 0),
                                collected.get("versionsLinked", 0),
                                collected.get("targetsApplied", 0),
                            )
                    except Exception:
                        logger.warning(
                            "Shared-book continuous collection pass failed",
                            exc_info=True,
                        )

                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=poll_seconds)
                except asyncio.TimeoutError:
                    continue
        finally:
            logger.info("Shared-book scheduler stopped")

    async def _process_book(
        self,
        aggregate_book_id: str,
        *,
        trigger: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        book_context = self._resolve_book_context(aggregate_book_id, payload=payload)
        book_name = book_context["bookName"]
        author = book_context["author"]
        lock_started = time.perf_counter()
        lease = self.lock_service.acquire(aggregate_book_id=aggregate_book_id)
        self._metrics.lock_wait_ms += (time.perf_counter() - lock_started) * 1000.0
        if lease is None:
            if trigger in {
                SharedBookJobType.BOOK_SOURCE_MAP_REFRESH.value,
                SharedBookJobType.BOOK_BOOTSTRAP.value,
            }:
                self._requeue_manual_entry(aggregate_book_id, trigger, payload)
            self._log(
                book_name=book_name,
                author=author,
                event="job_skipped",
                book_id=aggregate_book_id,
                payload={"trigger": trigger, "reason": "lock_busy"},
            )
            return {
                "bookId": aggregate_book_id,
                "trigger": trigger,
                "success": False,
                "skipped": True,
                "reason": "lock_busy",
            }

        renewal_stop = asyncio.Event()
        owner_task = asyncio.current_task()
        renewal_task = asyncio.create_task(
            self._renew_lease_until_stopped(lease, renewal_stop, owner_task=owner_task)
        )
        job_timeout = self._job_timeout_seconds()
        self._log(
            book_name=book_name,
            author=author,
            event="job_start",
            book_id=aggregate_book_id,
            payload={"trigger": trigger, "timeoutSeconds": job_timeout},
        )
        try:
            if trigger == SharedBookJobType.BOOK_SOURCE_MAP_REFRESH.value:
                force_refresh = aggregate_book_id in self._initial_source_map_pending_books
                result = await asyncio.wait_for(
                    self.source_map_service.refresh_for_book(
                        aggregate_book_id,
                        payload=payload,
                        force=force_refresh,
                    ),
                    timeout=job_timeout,
                )
                invalidate_toc = getattr(self.processor, "invalidate_candidate_toc_cache", None)
                if callable(invalidate_toc):
                    invalidate_toc(aggregate_book_id)
                self._log(
                    book_name=book_name,
                    author=author,
                    event="job_complete",
                    book_id=aggregate_book_id,
                    payload={"trigger": trigger, "success": bool(result.get("success", True))},
                )
                return {
                    "bookId": aggregate_book_id,
                    "trigger": trigger,
                    "success": bool(result.get("success", True)),
                    "skipped": False,
                    "result": result,
                }
            if trigger == SharedBookJobType.BOOK_BOOTSTRAP.value:
                result = await self.processor.bootstrap_book_until_visible(aggregate_book_id)
                self._log(
                    book_name=book_name,
                    author=author,
                    event="job_complete",
                    book_id=aggregate_book_id,
                    payload={"trigger": trigger, "success": bool(result.get("success", True))},
                )
                return {
                    "bookId": aggregate_book_id,
                    "trigger": trigger,
                    "success": bool(result.get("success", True)),
                    "skipped": False,
                    "result": result,
                }
            chapter_limit = None
            if trigger == SharedBookJobType.BOOK_UPDATE_CHECK.value:
                pending_count = self._pending_chapter_count(aggregate_book_id)
                if pending_count > 0:
                    limit_resolver = getattr(self.processor, "backlog_chapter_limit", None)
                    if callable(limit_resolver):
                        chapter_limit = int(limit_resolver(aggregate_book_id))
                else:
                    invalidate_toc = getattr(self.processor, "invalidate_candidate_toc_cache", None)
                    if callable(invalidate_toc):
                        invalidate_toc(aggregate_book_id)
            if chapter_limit:
                operation = self.processor.run_book_task(aggregate_book_id, chapter_limit=chapter_limit)
            else:
                operation = self.processor.run_book_task(aggregate_book_id)
            result = await operation
            if trigger == SharedBookJobType.STARTUP_RECOVERY_SCAN.value and not result.get("skipped", False):
                self._startup_recovery_processed_books.add(aggregate_book_id)
            self._log(
                book_name=book_name,
                author=author,
                event="job_complete",
                book_id=aggregate_book_id,
                payload={"trigger": trigger, "success": bool(result.get("success", True))},
            )
            return {
                "bookId": aggregate_book_id,
                "trigger": trigger,
                "success": bool(result.get("success", True)),
                "skipped": False,
                "result": result,
            }
        except asyncio.TimeoutError as exc:
            message = str(exc).strip() or f"订阅任务超过 {job_timeout:g} 秒，已中断并等待重试"
            mark_interrupted = getattr(self.processor, "mark_running_snapshots_interrupted", None)
            if callable(mark_interrupted):
                mark_interrupted(aggregate_book_id, "job_timeout")
            self._log(
                book_name=book_name,
                author=author,
                event="job_timeout",
                book_id=aggregate_book_id,
                payload={"trigger": trigger, "step": message, "timeoutSeconds": job_timeout},
            )
            raise TimeoutError(message) from exc
        except asyncio.CancelledError as exc:
            if bool(getattr(lease, "stop_requested", False)):
                self._log(
                    book_name=book_name,
                    author=author,
                    event="job_error",
                    book_id=aggregate_book_id,
                    payload={"trigger": trigger, "error": "lease_lost"},
                )
                raise SharedBookLockError(
                    f"shared-book lease lost while processing '{aggregate_book_id}'"
                ) from exc
            raise
        except Exception as exc:
            self._log(
                book_name=book_name,
                author=author,
                event="job_error",
                book_id=aggregate_book_id,
                payload={"trigger": trigger, "error": str(exc)},
            )
            raise
        finally:
            renewal_stop.set()
            try:
                await renewal_task
            except asyncio.CancelledError:
                pass
            lease.release()

    async def _renew_lease_until_stopped(
        self,
        lease: Any,
        stop_event: asyncio.Event,
        *,
        owner_task: asyncio.Task | None,
    ) -> None:
        interval = max(0.05, float(getattr(lease, "renewal_interval_seconds", 10.0) or 10.0))
        while not stop_event.is_set():
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=interval)
                break
            except asyncio.TimeoutError:
                renew = getattr(lease, "renew", None)
                renew_started = time.perf_counter()
                try:
                    if callable(renew) and not renew():
                        lease.stop_requested = True
                        logger.warning(
                            "Shared-book lease renewal failed for %s",
                            getattr(lease, "aggregate_book_id", ""),
                        )
                        if owner_task is not None and not owner_task.done():
                            owner_task.cancel()
                        break
                except Exception:
                    lease.stop_requested = True
                    logger.warning(
                        "Shared-book lease renewal raised for %s",
                        getattr(lease, "aggregate_book_id", ""),
                        exc_info=True,
                    )
                    if owner_task is not None and not owner_task.done():
                        owner_task.cancel()
                    break
                finally:
                    self._metrics.renew_ms += (time.perf_counter() - renew_started) * 1000.0

    def _default_recovery_scanner(self) -> list[BookItem]:
        return list(self.processor.list_due_books(limit=self.recovery_limit) or [])

    def _default_book_context_provider(self, aggregate_book_id: str) -> dict[str, Any] | None:
        library_getter = getattr(self.processor, "_library_books", None)
        if not callable(library_getter):
            return None
        try:
            service = library_getter()
            if service is None or not hasattr(service, "get_book"):
                return None
            return service.get_book(aggregate_book_id)
        except Exception:
            logger.debug("Failed to resolve shared-book context for %s", aggregate_book_id, exc_info=True)
            return None

    async def collect_due_sources(
        self,
        aggregate_book_id: str,
        *,
        source_id: str = "",
        source_book_id: str = "",
        limit: int = 8,
        fetch_chapter: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]] | None = None,
    ) -> dict[str, Any]:
        """Collect due source chapters without running the aggregator.

        Each enabled source of the book advances on its own state: catalog
        additions, reorders and chapter bodies are recorded locally, so a book
        keeps making progress while aggregation is paused or disabled.
        """
        book_id = str(aggregate_book_id or "").strip()
        if not book_id:
            return {"bookId": "", "collected": 0, "reason": "missing_book_id", "sources": []}
        if source_id:
            targets = [(str(source_id), str(source_book_id or ""))]
        else:
            targets = self._collector_targets(book_id)
        if not targets:
            return {
                "bookId": book_id,
                "collected": 0,
                "reason": "no_enabled_sources",
                "sources": [],
            }
        results: list[dict[str, Any]] = []
        for target_source_id, target_source_book_id in targets:
            fetcher = fetch_chapter or self._default_source_chapter_fetcher(target_source_id)
            result = await self.source_collector.collect_due(
                aggregate_book_id=book_id,
                source_id=target_source_id,
                source_book_id=target_source_book_id,
                fetch_chapter=fetcher,
                limit=limit,
            )
            results.append(
                {
                    "sourceId": target_source_id,
                    "sourceBookId": target_source_book_id,
                    **result,
                }
            )
        return {
            "bookId": book_id,
            "collected": sum(int(item.get("collected", 0) or 0) for item in results),
            "failed": sum(int(item.get("failed", 0) or 0) for item in results),
            "sources": results,
        }

    def _collector_targets(self, aggregate_book_id: str) -> list[tuple[str, str]]:
        from app.storage.db import ensure_database_initialized

        db_path = self.processor.db_path
        ensure_database_initialized(db_path)
        import sqlite3

        with sqlite3.connect(db_path) as conn:
            rows = conn.execute(
                """
                SELECT source_id, source_book_id
                FROM aggregate_book_sources
                WHERE aggregate_book_id = ? AND enabled = 1
                ORDER BY CASE role WHEN 'primary' THEN 0 ELSE 1 END, source_id ASC
                """,
                (aggregate_book_id,),
            ).fetchall()
        targets: list[tuple[str, str]] = []
        seen: set[tuple[str, str]] = set()
        for row in rows:
            key = (str(row[0] or ""), str(row[1] or ""))
            if not key[0] or key in seen:
                continue
            seen.add(key)
            targets.append(key)
        return targets

    def _default_source_chapter_fetcher(self, source_id: str):
        async def fetch(entry: dict[str, Any]) -> dict[str, Any]:
            from app.services.book_catalog import BookCatalog
            from app.source_plugins.id_codec import encode_chapter_id

            raw_url = str(entry.get("rawUrl") or "").strip()
            if not raw_url:
                return {"error": "missing_chapter_url"}
            catalog = BookCatalog()
            try:
                payload = await asyncio.wait_for(
                    catalog.chapter(encode_chapter_id(source_id, raw_url)),
                    timeout=35.0,
                )
            except asyncio.TimeoutError:
                return {"error": "chapter_fetch_timeout"}
            data = payload if isinstance(payload, dict) else {}
            debug = data.get("debug") if isinstance(data.get("debug"), dict) else {}
            return {
                "title": str(data.get("title") or ""),
                "content": str(data.get("content") or ""),
                "freshness": "cached"
                if data.get("cached") or data.get("stale")
                else "live",
                "isComplete": not bool(data.get("truncated")),
                "error": str(debug.get("error") or data.get("error") or ""),
            }

        return fetch

    def _default_source_toc_fetcher(self):
        """Fetch one plain source catalog for the continuous collector.

        This is deliberately separate from ``_collector_targets``: the loop
        needs a cheap, cached-friendly catalog read, while the compatibility
        entrypoint ``collect_due_sources`` keeps accepting an injected fetcher.
        """

        async def fetch(source_id: str, source_book_id: str) -> dict[str, Any]:
            from app.services.book_catalog import BookCatalog

            target = str(source_book_id or "").strip()
            if not target:
                return {"chapters": [], "error": "missing_source_book_id"}
            try:
                payload = await asyncio.wait_for(
                    BookCatalog().toc(target), timeout=45.0
                )
            except asyncio.TimeoutError:
                return {"chapters": [], "error": "toc_fetch_timeout"}
            except Exception as exc:  # noqa: BLE001 - feeds catalog backoff
                return {"chapters": [], "error": str(exc) or "toc_fetch_failed"}
            data = payload if isinstance(payload, dict) else {}
            chapters = data.get("chapters")
            debug = data.get("debug") if isinstance(data.get("debug"), dict) else {}
            return {
                "chapters": chapters if isinstance(chapters, list) else [],
                "liveObserved": not bool(
                    debug.get("cacheHit") or data.get("cached") or data.get("stale")
                ),
                "error": str(debug.get("error") or data.get("error") or ""),
            }

        return fetch

    def _continuous_collection_targets(
        self, aggregate_book_id: str
    ) -> list[tuple[str, str]]:
        """Enabled third-party sources; the primary/official mirror is skipped.

        Re-reading the primary source here would duplicate the official update
        path, and an official plugin is already covered by the aggregator.
        """
        import sqlite3

        from app.storage.db import ensure_database_initialized

        db_path = self.processor.db_path
        ensure_database_initialized(db_path)
        with sqlite3.connect(db_path) as conn:
            book = conn.execute(
                """
                SELECT primary_source_id FROM aggregate_book_tasks
                WHERE aggregate_book_id = ?
                """,
                (aggregate_book_id,),
            ).fetchone()
            primary_source_id = str((book or [""])[0] or "").strip()
            rows = conn.execute(
                """
                SELECT source_id, source_book_id, role
                FROM aggregate_book_sources
                WHERE aggregate_book_id = ? AND enabled = 1
                ORDER BY CASE role WHEN 'primary' THEN 0 ELSE 1 END, source_id ASC
                """,
                (aggregate_book_id,),
            ).fetchall()
        targets: list[tuple[str, str]] = []
        seen: set[tuple[str, str]] = set()
        for source_id, source_book_id, role in rows:
            sid = str(source_id or "").strip()
            if not sid or sid == primary_source_id:
                continue
            if str(role or "").strip().lower() == "primary":
                continue
            if sid.startswith("qidian_com_"):
                continue
            key = (sid, str(source_book_id or "").strip())
            if key in seen:
                continue
            seen.add(key)
            targets.append(key)
        return targets

    def _select_collection_books(
        self, *, book_ids: list[str] | None, limit_books: int
    ) -> list[str]:
        requested = [str(item or "").strip() for item in (book_ids or [])]
        ordered = list(dict.fromkeys([item for item in requested if item]))
        if ordered:
            return ordered
        import sqlite3

        from app.storage.db import ensure_database_initialized

        db_path = self.processor.db_path
        ensure_database_initialized(db_path)
        with sqlite3.connect(db_path) as conn:
            rows = conn.execute(
                """
                SELECT aggregate_book_id FROM aggregate_book_tasks
                WHERE status = 'active'
                ORDER BY aggregate_book_id ASC
                """
            ).fetchall()
        active = [str(row[0] or "") for row in rows if str(row[0] or "")]
        if not active:
            return []
        take = max(1, min(int(limit_books or 1), len(active)))
        start = self._collection_book_cursor % len(active)
        selected = [active[(start + offset) % len(active)] for offset in range(take)]
        self._collection_book_cursor = (start + take) % len(active)
        return selected

    async def run_continuous_collection_pass(
        self,
        *,
        book_ids: list[str] | None = None,
        limit_books: int = 3,
        per_source_limit: int = 6,
        catalog_check_minutes: int = 360,
        force_catalog_sync: bool = False,
        review_budget_30m: int | None = None,
        review_budget_daily: int | None = None,
        fetch_toc: Callable[[str, str], Awaitable[dict[str, Any]]] | None = None,
        fetch_chapter: Callable[
            [str], Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]
        ]
        | None = None,
    ) -> dict[str, Any]:
        """One end-to-end collection pass that also publishes what it found.

        Catalog sync, chapter capture and version-to-target linking were each
        already implemented but nothing called them from the scheduler, which is
        why the collector tables stayed empty in production. This pass runs all
        four steps under the book lease and then hands the new versions to the
        local aggregator, so a preview chapter can become full text without a
        manual script.
        """
        selected = self._select_collection_books(
            book_ids=book_ids, limit_books=limit_books
        )
        toc_fetcher = fetch_toc or self._default_source_toc_fetcher()
        wanted_chapter_fetcher = fetch_chapter
        budget_kwargs: dict[str, Any] = {}
        if review_budget_30m is not None:
            budget_kwargs["budget_30m"] = int(review_budget_30m)
        if review_budget_daily is not None:
            budget_kwargs["budget_daily"] = int(review_budget_daily)

        books_report: list[dict[str, Any]] = []
        totals = {
            "catalogsSynced": 0,
            "chaptersCollected": 0,
            "versionsLinked": 0,
            "targetsReviewed": 0,
            "targetsApplied": 0,
        }
        for book_id in selected:
            lease = self.lock_service.acquire(aggregate_book_id=book_id)
            if lease is None:
                books_report.append(
                    {"bookId": book_id, "skipped": True, "reason": "lock_busy"}
                )
                continue
            renewal_stop = asyncio.Event()
            owner_task = asyncio.current_task()
            renewal_task = asyncio.create_task(
                self._renew_lease_until_stopped(
                    lease, renewal_stop, owner_task=owner_task
                )
            )
            try:
                entry: dict[str, Any] = {
                    "bookId": book_id,
                    "skipped": False,
                    "reason": "",
                    "catalogsSynced": 0,
                    "catalogFailures": 0,
                    "chaptersCollected": 0,
                    "chaptersFailed": 0,
                    "versionsLinked": 0,
                    "targetsReviewed": 0,
                    "targetsApplied": 0,
                    "sources": [],
                }
                targets = self._continuous_collection_targets(book_id)
                for source_id, source_book_id in targets:
                    catalog_result = await self.source_collector.sync_catalog_if_due(
                        aggregate_book_id=book_id,
                        source_id=source_id,
                        source_book_id=source_book_id,
                        fetch_toc=toc_fetcher,
                        catalog_check_minutes=catalog_check_minutes,
                        force=force_catalog_sync,
                    )
                    if not catalog_result.get("skipped") and catalog_result.get("ok"):
                        entry["catalogsSynced"] += 1
                    elif not catalog_result.get("skipped"):
                        entry["catalogFailures"] += 1
                    chapter_fetcher = (
                        wanted_chapter_fetcher(source_id)
                        if callable(wanted_chapter_fetcher)
                        else self._default_source_chapter_fetcher(source_id)
                    )
                    collect_result = await self.source_collector.collect_due(
                        aggregate_book_id=book_id,
                        source_id=source_id,
                        source_book_id=source_book_id,
                        fetch_chapter=chapter_fetcher,
                        limit=per_source_limit,
                        prioritize_unresolved=True,
                    )
                    entry["chaptersCollected"] += int(
                        collect_result.get("collected", 0) or 0
                    )
                    entry["chaptersFailed"] += int(
                        collect_result.get("failed", 0) or 0
                    )
                    entry["sources"].append(
                        {
                            "sourceId": source_id,
                            "sourceBookId": source_book_id,
                            "catalog": catalog_result,
                            "collect": collect_result,
                        }
                    )

                link_result = self.source_collector.link_collected_versions_to_targets(
                    book_id
                )
                linked = int(link_result.get("linked", 0) or 0)
                entry["versionsLinked"] = linked

                if entry["chaptersCollected"] > 0 or linked > 0 or self._has_pending_bindings(book_id):
                    from app.services.local_aggregator import LocalAggregator

                    aggregator = LocalAggregator(self.processor)
                    review = await aggregator.run_historical_review_batch(
                        book_id,
                        apply_publish=True,
                        use_versioned_publication=False,
                        lease=lease,
                        **budget_kwargs,
                    )
                    entry["targetsReviewed"] = int(
                        review.get("reviewedCount", 0) or 0
                    )
                    entry["targetsApplied"] = int(review.get("appliedCount", 0) or 0)
                    entry["reviewStoppedReason"] = str(
                        review.get("stoppedReason") or ""
                    )
                totals["catalogsSynced"] += entry["catalogsSynced"]
                totals["chaptersCollected"] += entry["chaptersCollected"]
                totals["versionsLinked"] += entry["versionsLinked"]
                totals["targetsReviewed"] += entry["targetsReviewed"]
                totals["targetsApplied"] += entry["targetsApplied"]
                books_report.append(entry)
            finally:
                renewal_stop.set()
                try:
                    await renewal_task
                except asyncio.CancelledError:
                    pass
                lease.release()

        return {
            "processedBooks": sum(
                1 for item in books_report if not item.get("skipped")
            ),
            **totals,
            "books": books_report,
        }

    def _has_pending_bindings(self, aggregate_book_id: str) -> bool:
        import sqlite3

        from app.storage.db import ensure_database_initialized

        db_path = self.processor.db_path
        ensure_database_initialized(db_path)
        with sqlite3.connect(db_path) as conn:
            row = conn.execute(
                """
                SELECT 1 FROM target_chapter_bindings
                WHERE aggregate_book_id = ? AND source_id <> '__local__'
                  AND COALESCE(pending_generation, 0)
                      > COALESCE(processed_generation, 0)
                LIMIT 1
                """,
                (aggregate_book_id,),
            ).fetchone()
        return row is not None

    async def run_source_map_refresh_now(
        self,
        aggregate_book_id: str,
        *,
        payload: dict[str, Any] | None = None,
        force: bool = True,
    ) -> dict[str, Any]:
        """Minimal admin/manual entrypoint for an immediate source-map refresh."""
        book_id = str(aggregate_book_id or "").strip()
        if not book_id:
            return {"bookId": "", "success": False, "error": "missing_book_id"}
        return await self.source_map_service.refresh_for_book(book_id, payload=payload, force=force)

    def _drain_manual_queue(self) -> list[ManualQueueEntry]:
        drained: list[ManualQueueEntry] = []
        while self._manual_queue:
            book_id, reason, payload = self._manual_queue.popleft()
            self._manual_pending_entries.discard((book_id, reason))
            drained.append((book_id, reason, payload))
        return drained

    def _requeue_manual_entry(
        self,
        aggregate_book_id: str,
        reason: str,
        payload: dict[str, Any] | None = None,
    ) -> None:
        entry_key = (aggregate_book_id, reason)
        if entry_key in self._manual_pending_entries:
            return
        self._manual_queue.append((aggregate_book_id, reason, dict(payload) if isinstance(payload, dict) else None))
        self._manual_pending_entries.add(entry_key)

    def _remember_book_context(
        self,
        aggregate_book_id: str,
        *,
        payload: dict[str, Any] | None = None,
        book_name: str | None = None,
        author: str | None = None,
    ) -> None:
        current = self._book_contexts.get(aggregate_book_id, {})
        payload = payload if isinstance(payload, dict) else {}
        resolved_name = str(book_name or payload.get("name") or payload.get("bookName") or current.get("bookName", "")).strip()
        resolved_author = str(author or payload.get("author") or current.get("author", "")).strip()
        if resolved_name or resolved_author:
            self._book_contexts[aggregate_book_id] = {
                "bookName": resolved_name,
                "author": resolved_author,
            }

    def _resolve_book_context(
        self,
        aggregate_book_id: str,
        *,
        payload: dict[str, Any] | None = None,
    ) -> BookContext:
        self._remember_book_context(aggregate_book_id, payload=payload)
        current = self._book_contexts.get(aggregate_book_id)
        if current and current.get("bookName"):
            return {
                "bookName": current.get("bookName", aggregate_book_id) or aggregate_book_id,
                "author": current.get("author", "") or "",
            }

        provided = self.book_context_provider(aggregate_book_id) or {}
        provided_name = str(provided.get("name") or provided.get("bookName") or aggregate_book_id).strip() or aggregate_book_id
        provided_author = str(provided.get("author") or "").strip()
        resolved = {"bookName": provided_name, "author": provided_author}
        self._book_contexts[aggregate_book_id] = resolved
        return resolved

    def _should_defer_bootstrap(self, aggregate_book_id: str) -> bool:
        if aggregate_book_id in self._initial_source_map_pending_books:
            return True
        return not self._source_map_refresh_completed(aggregate_book_id)

    def _source_map_refresh_completed(self, aggregate_book_id: str) -> bool:
        library_books = getattr(self.source_map_service, "library_books", None)
        if library_books is None or not hasattr(library_books, "source_map_refresh_state"):
            return True
        state = library_books.source_map_refresh_state(aggregate_book_id)
        return bool(state.get("completed"))

    def _log(
        self,
        *,
        book_name: str,
        author: str,
        event: str,
        book_id: str,
        payload: dict[str, Any] | None = None,
    ) -> None:
        if not self.enable_process_logging or not book_name or not author:
            return
        try:
            self.process_logger.append(
                book_name=book_name,
                author=author,
                event=event,
                book_id=book_id,
                payload=payload,
            )
        except Exception:
            logger.debug("Failed to write shared-book process log", exc_info=True)

    def _book_id_from_item(self, item: dict[str, Any]) -> str:
        if not isinstance(item, dict):
            return ""
        return str(item.get("aggregateBookId") or item.get("bookId") or "").strip()

    def _stage3_backlog_state(self, aggregate_book_id: str) -> dict[str, Any]:
        resolver = getattr(self.processor, "stage3_backlog_state", None)
        if not callable(resolver):
            return {
                "bookId": aggregate_book_id,
                "backlog": 0,
                "limit": 0,
                "enabled": False,
                "exceeded": False,
            }
        try:
            state = resolver(aggregate_book_id)
        except Exception:
            logger.debug("Failed to resolve Stage 3 backlog state for %s", aggregate_book_id, exc_info=True)
            return {
                "bookId": aggregate_book_id,
                "backlog": 0,
                "limit": 0,
                "enabled": False,
                "exceeded": False,
            }
        if isinstance(state, dict):
            return {
                "bookId": aggregate_book_id,
                "backlog": int(state.get("backlog", 0) or 0),
                "limit": int(state.get("limit", 0) or 0),
                "enabled": bool(state.get("enabled", False)),
                "exceeded": bool(state.get("exceeded", False)),
            }
        return {
            "bookId": aggregate_book_id,
            "backlog": 0,
            "limit": 0,
            "enabled": False,
            "exceeded": False,
        }

    def _pending_chapter_count(self, aggregate_book_id: str) -> int:
        resolver = getattr(self.processor, "_pending_chapter_count", None)
        if not callable(resolver):
            return 0
        try:
            return max(0, int(resolver(aggregate_book_id) or 0))
        except Exception:
            logger.debug("Failed to resolve pending chapter count for %s", aggregate_book_id, exc_info=True)
            return 0
