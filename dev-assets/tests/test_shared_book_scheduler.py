from __future__ import annotations

import asyncio
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend"))

from app.services.shared_book_scheduler import SharedBookScheduler
from app.services.shared_book_lock import SharedBookLockError


class FakeProcessor:
    def __init__(self):
        self.run_calls: list[str] = []
        self.run_call_limits: list[int | None] = []
        self.bootstrap_calls: list[str] = []
        self.due_books: list[dict[str, object]] = []
        self.list_due_books_calls = 0
        self._books: dict[str, dict[str, str]] = {}
        self.pending_counts: dict[str, int] = {}
        self.invalidated_toc_books: list[str] = []

    def list_due_books(self, limit: int = 10) -> list[dict[str, object]]:
        self.list_due_books_calls += 1
        return list(self.due_books[:limit])

    async def run_book_task(self, aggregate_book_id: str, chapter_limit: int | None = None) -> dict[str, object]:
        self.run_calls.append(aggregate_book_id)
        self.run_call_limits.append(chapter_limit)
        await asyncio.sleep(0)
        return {"bookId": aggregate_book_id, "success": True}

    async def bootstrap_book_until_visible(self, aggregate_book_id: str, max_rounds: int = 20) -> dict[str, object]:
        self.bootstrap_calls.append(aggregate_book_id)
        await asyncio.sleep(0)
        return {"bookId": aggregate_book_id, "success": True, "visible": True}

    def _library_books(self):
        return self

    def get_book(self, aggregate_book_id: str) -> dict[str, str] | None:
        return self._books.get(aggregate_book_id)

    def _pending_chapter_count(self, aggregate_book_id: str) -> int:
        return int(self.pending_counts.get(aggregate_book_id, 0))

    def backlog_chapter_limit(self, aggregate_book_id: str) -> int:
        return 25

    def invalidate_candidate_toc_cache(self, aggregate_book_id: str) -> None:
        self.invalidated_toc_books.append(aggregate_book_id)


class FakeLockService:
    def __init__(self):
        self.active: set[str] = set()
        self.acquire_calls: list[str] = []

    def acquire(self, *, aggregate_book_id: str):
        self.acquire_calls.append(aggregate_book_id)
        if aggregate_book_id in self.active:
            return None
        self.active.add(aggregate_book_id)
        return _FakeLease(self, aggregate_book_id)


class _FakeLease:
    def __init__(self, service: FakeLockService, aggregate_book_id: str):
        self._service = service
        self._aggregate_book_id = aggregate_book_id
        self.aggregate_book_id = aggregate_book_id
        self.stop_requested = False

    def release(self) -> None:
        self._service.active.discard(self._aggregate_book_id)

    @property
    def renewal_interval_seconds(self) -> float:
        return float(getattr(self, "_renewal_interval_seconds", 60.0))

    def renew(self) -> bool:
        return True


class FailingLockService(FakeLockService):
    def acquire(self, *, aggregate_book_id: str):
        lease = super().acquire(aggregate_book_id=aggregate_book_id)
        if lease is None:
            return None
        lease._renewal_interval_seconds = 0.01
        lease.renew = lambda: False
        return lease


class FakeLibraryBooks:
    def __init__(self):
        self._states: dict[str, dict[str, object]] = {}

    def source_map_refresh_state(self, aggregate_book_id: str) -> dict[str, object]:
        return dict(self._states.get(aggregate_book_id, {}))

    def mark_completed(self, aggregate_book_id: str) -> None:
        self._states[aggregate_book_id] = {
            "completed": True,
            "lastVerifiedAt": "2026-06-27T00:00:00+08:00",
            "status": "healthy",
            "missingCriticalSource": False,
        }


class FakeSourceMapService:
    def __init__(self):
        self.refresh_calls: list[tuple[str, dict[str, object] | None, bool]] = []
        self.library_books = FakeLibraryBooks()
        self.refresh_started = asyncio.Event()
        self.release_refresh = asyncio.Event()

    def should_refresh(self, aggregate_book_id: str, *, payload=None):
        state = self.library_books.source_map_refresh_state(aggregate_book_id)
        return (not bool(state.get("completed")), "missing_health")

    async def refresh_for_book(self, aggregate_book_id: str, *, payload=None, force: bool = False):
        self.refresh_calls.append((aggregate_book_id, payload, force))
        self.refresh_started.set()
        await self.release_refresh.wait()
        self.library_books.mark_completed(aggregate_book_id)
        return {
            "bookId": aggregate_book_id,
            "success": True,
            "refreshed": True,
        }


class FlakySourceMapService:
    def __init__(self):
        self.refresh_calls: list[str] = []
        self.library_books = FakeLibraryBooks()

    def should_refresh(self, aggregate_book_id: str, *, payload=None):
        state = self.library_books.source_map_refresh_state(aggregate_book_id)
        return (not bool(state.get("completed")), "missing_health")

    async def refresh_for_book(self, aggregate_book_id: str, *, payload=None, force: bool = False):
        self.refresh_calls.append(aggregate_book_id)
        if len(self.refresh_calls) == 1:
            return {
                "bookId": aggregate_book_id,
                "success": False,
                "refreshed": False,
            }
        self.library_books.mark_completed(aggregate_book_id)
        return {
            "bookId": aggregate_book_id,
            "success": True,
            "refreshed": True,
        }


@pytest.mark.asyncio
async def test_startup_recovery_runs_before_periodic_loop():
    events: list[str] = []
    processor = FakeProcessor()
    processor.due_books = [
        {"aggregateBookId": "book-recover", "payload": {"name": "恢复书", "author": "作者甲"}},
        {"aggregateBookId": "book-periodic", "payload": {"name": "周期书", "author": "作者乙"}},
    ]

    def recovery_scanner() -> list[dict[str, object]]:
        events.append("recovery_scan")
        return [
            {"aggregateBookId": "book-recover", "payload": {"name": "恢复书", "author": "作者甲"}},
        ]

    scheduler = SharedBookScheduler(
        processor=processor,
        lock_service=FakeLockService(),
        recovery_scanner=recovery_scanner,
    )

    original_process_book = scheduler._process_book

    async def instrumented_process_book(aggregate_book_id: str, *, trigger: str, payload=None):
        events.append(f"{trigger}:{aggregate_book_id}")
        return await original_process_book(aggregate_book_id, trigger=trigger, payload=payload)

    scheduler._process_book = instrumented_process_book

    recovery_result = await scheduler.startup_recovery_scan()
    periodic_result = await scheduler.run_periodic_once(wait_for_recovery=True)

    assert recovery_result["processedBooks"] == 1
    assert periodic_result["processedBooks"] == 1
    assert periodic_result["skippedStartupRecoveryProcessedBooks"] == 1
    assert events[:2] == [
        "recovery_scan",
        "startup_recovery_scan:book-recover",
    ]
    assert "book_update_check:book-periodic" in events
    assert "book_update_check:book-recover" not in events
    assert processor.run_calls == ["book-recover", "book-periodic"]


@pytest.mark.asyncio
async def test_startup_recovery_deduplicates_duplicate_candidates():
    processor = FakeProcessor()
    scheduler = SharedBookScheduler(
        processor=processor,
        lock_service=FakeLockService(),
        recovery_scanner=lambda: [
            {"aggregateBookId": "book-recover", "payload": {"name": "恢复书", "author": "作者甲"}},
            {"aggregateBookId": "book-recover", "payload": {"name": "恢复书", "author": "作者甲"}},
        ],
    )

    result = await scheduler.startup_recovery_scan()

    assert result["queuedBooks"] == 1
    assert result["processedBooks"] == 1
    assert processor.run_calls == ["book-recover"]


@pytest.mark.asyncio
async def test_periodic_loop_waits_for_recovery_completion():
    processor = FakeProcessor()
    processor.due_books = [
        {"aggregateBookId": "book-periodic", "payload": {"name": "周期书", "author": "作者甲"}},
    ]
    recovery_started = asyncio.Event()
    release_recovery = asyncio.Event()

    def recovery_scanner() -> list[dict[str, object]]:
        return [
            {"aggregateBookId": "book-recover", "payload": {"name": "恢复书", "author": "作者乙"}},
        ]

    scheduler = SharedBookScheduler(
        processor=processor,
        lock_service=FakeLockService(),
        recovery_scanner=recovery_scanner,
    )

    original_process_book = scheduler._process_book

    async def instrumented_process_book(aggregate_book_id: str, *, trigger: str, payload=None):
        if trigger == "startup_recovery_scan":
            recovery_started.set()
            await release_recovery.wait()
        return await original_process_book(aggregate_book_id, trigger=trigger, payload=payload)

    scheduler._process_book = instrumented_process_book

    recovery_task = asyncio.create_task(scheduler.startup_recovery_scan())
    await recovery_started.wait()

    periodic_task = asyncio.create_task(scheduler.run_periodic_once())
    await asyncio.sleep(0.05)
    assert periodic_task.done() is False

    release_recovery.set()
    await recovery_task
    periodic_result = await periodic_task

    assert periodic_result["processedBooks"] == 1
    assert processor.run_calls == ["book-recover", "book-periodic"]


@pytest.mark.asyncio
async def test_manual_reenqueue_allows_recovery_processed_book_to_run_again():
    processor = FakeProcessor()
    processor.due_books = [
        {"aggregateBookId": "book-recover", "payload": {"name": "恢复书", "author": "作者甲"}},
    ]
    scheduler = SharedBookScheduler(
        processor=processor,
        lock_service=FakeLockService(),
        recovery_scanner=lambda: [
            {"aggregateBookId": "book-recover", "payload": {"name": "恢复书", "author": "作者甲"}},
        ],
    )

    await scheduler.startup_recovery_scan()
    enqueue_result = scheduler.enqueue_manual_update("book-recover", book_name="恢复书", author="作者甲")
    periodic_result = await scheduler.run_periodic_once(wait_for_recovery=True)

    assert enqueue_result["queued"] is True
    assert periodic_result["processedBooks"] == 1
    assert periodic_result["skippedStartupRecoveryProcessedBooks"] == 0
    assert processor.run_calls == ["book-recover", "book-recover"]


@pytest.mark.asyncio
async def test_initial_subscription_runs_source_map_refresh_before_bootstrap():
    processor = FakeProcessor()
    source_map_service = FakeSourceMapService()
    scheduler = SharedBookScheduler(
        processor=processor,
        lock_service=FakeLockService(),
        recovery_scanner=lambda: [],
        source_map_service=source_map_service,
    )
    scheduler._recovery_complete.set()

    enqueue_result = scheduler.enqueue_initial_subscription(
        "book-subscribe",
        payload={"name": "订阅书", "author": "作者甲"},
        book_name="订阅书",
        author="作者甲",
    )
    periodic_task = asyncio.create_task(
        scheduler.run_periodic_once(wait_for_recovery=True, include_due_books=False)
    )

    await source_map_service.refresh_started.wait()
    await asyncio.sleep(0.05)
    assert processor.bootstrap_calls == []

    source_map_service.release_refresh.set()
    periodic_result = await periodic_task

    assert enqueue_result["queued"] is True
    assert [item["trigger"] for item in periodic_result["items"]] == [
        "book_source_map_refresh",
        "book_bootstrap",
    ]
    assert processor.bootstrap_calls == ["book-subscribe"]
    assert processor.invalidated_toc_books == ["book-subscribe"]
    assert periodic_result["deferredBootstrapBooks"] == 0


@pytest.mark.asyncio
async def test_bootstrap_is_deferred_until_source_map_completion():
    processor = FakeProcessor()
    source_map_service = FakeSourceMapService()
    scheduler = SharedBookScheduler(
        processor=processor,
        lock_service=FakeLockService(),
        recovery_scanner=lambda: [],
        source_map_service=source_map_service,
    )
    scheduler._recovery_complete.set()
    scheduler._initial_source_map_pending_books.add("book-subscribe")
    scheduler.enqueue_manual_update(
        "book-subscribe",
        reason="book_bootstrap",
        payload={"name": "订阅书", "author": "作者甲"},
        book_name="订阅书",
        author="作者甲",
    )

    first_result = await scheduler.run_periodic_once(wait_for_recovery=True, include_due_books=False)

    assert first_result["processedBooks"] == 0
    assert first_result["deferredBootstrapBooks"] == 1
    assert processor.bootstrap_calls == []

    scheduler.enqueue_manual_update(
        "book-subscribe",
        reason="book_source_map_refresh",
        payload={"name": "订阅书", "author": "作者甲"},
        book_name="订阅书",
        author="作者甲",
    )
    source_map_service.release_refresh.set()
    second_result = await scheduler.run_periodic_once(wait_for_recovery=True, include_due_books=False)
    third_result = await scheduler.run_periodic_once(wait_for_recovery=True, include_due_books=False)

    assert [item["trigger"] for item in second_result["items"]] == ["book_source_map_refresh"]
    assert third_result["processedBooks"] == 1
    assert [item["trigger"] for item in third_result["items"]] == ["book_bootstrap"]
    assert processor.bootstrap_calls == ["book-subscribe"]


@pytest.mark.asyncio
async def test_manual_failure_is_requeued_without_blocking_later_books():
    class FailingOnceProcessor(FakeProcessor):
        def __init__(self):
            super().__init__()
            self.failed = False

        async def run_book_task(
            self,
            aggregate_book_id: str,
            chapter_limit: int | None = None,
        ) -> dict[str, object]:
            self.run_calls.append(aggregate_book_id)
            if aggregate_book_id == "book-fails" and not self.failed:
                self.failed = True
                raise RuntimeError("first attempt failed")
            return {"bookId": aggregate_book_id, "success": True}

    processor = FailingOnceProcessor()
    scheduler = SharedBookScheduler(
        processor=processor,
        lock_service=FakeLockService(),
        recovery_scanner=lambda: [],
    )
    scheduler._recovery_complete.set()
    scheduler.enqueue_manual_update("book-fails", reason="manual")
    scheduler.enqueue_manual_update("book-succeeds", reason="manual")

    first = await scheduler.run_periodic_once(
        wait_for_recovery=False,
        include_due_books=False,
    )

    assert processor.run_calls == ["book-fails", "book-succeeds"]
    assert first["failedBooks"] == 1
    assert first["requeuedBooks"] == 1
    assert first["pendingManualBooks"] == 1
    assert first["items"][0]["success"] is False
    assert first["items"][1]["success"] is True

    second = await scheduler.run_periodic_once(
        wait_for_recovery=False,
        include_due_books=False,
    )
    assert second["failedBooks"] == 0
    assert second["pendingManualBooks"] == 0
    assert processor.run_calls == ["book-fails", "book-succeeds", "book-fails"]


@pytest.mark.asyncio
async def test_distinct_manual_reasons_for_same_book_are_deferred_not_dropped():
    processor = FakeProcessor()
    scheduler = SharedBookScheduler(
        processor=processor,
        lock_service=FakeLockService(),
        recovery_scanner=lambda: [],
    )
    scheduler._recovery_complete.set()
    scheduler.enqueue_manual_update("book-two-reasons", reason="manual-first")
    scheduler.enqueue_manual_update("book-two-reasons", reason="manual-second")

    first = await scheduler.run_periodic_once(
        wait_for_recovery=False,
        include_due_books=False,
    )
    second = await scheduler.run_periodic_once(
        wait_for_recovery=False,
        include_due_books=False,
    )

    assert first["processedBooks"] == 1
    assert first["deferredDuplicateManualBooks"] == 1
    assert first["pendingManualBooks"] == 1
    assert second["processedBooks"] == 1
    assert second["pendingManualBooks"] == 0
    assert processor.run_calls == ["book-two-reasons", "book-two-reasons"]


@pytest.mark.asyncio
async def test_initial_subscription_retries_refresh_before_bootstrap_within_bound():
    processor = FakeProcessor()
    source_map_service = FlakySourceMapService()
    scheduler = SharedBookScheduler(
        processor=processor,
        lock_service=FakeLockService(),
        recovery_scanner=lambda: [],
        source_map_service=source_map_service,
    )
    scheduler.enqueue_initial_subscription(
        "book-retry",
        payload={"name": "重试书", "author": "作者"},
        book_name="重试书",
        author="作者",
    )

    result = await scheduler.run_manual_until_idle(
        max_passes=3,
        retry_delays=(0.0, 0.0),
    )

    assert result["completed"] is True
    assert result["passes"] == 2
    assert source_map_service.refresh_calls == ["book-retry", "book-retry"]
    assert processor.bootstrap_calls == ["book-retry"]


@pytest.mark.asyncio
async def test_initial_subscription_allows_five_retries_after_first_failure():
    class AlwaysFailSourceMapService(FlakySourceMapService):
        async def refresh_for_book(self, aggregate_book_id: str, *, payload=None, force: bool = False):
            self.refresh_calls.append(aggregate_book_id)
            return {
                "bookId": aggregate_book_id,
                "success": False,
                "refreshed": False,
            }

    source_map_service = AlwaysFailSourceMapService()
    scheduler = SharedBookScheduler(
        processor=FakeProcessor(),
        lock_service=FakeLockService(),
        recovery_scanner=lambda: [],
        source_map_service=source_map_service,
    )
    scheduler.enqueue_initial_subscription(
        "book-five-retries",
        payload={"name": "五次重试书", "author": "作者"},
        book_name="五次重试书",
        author="作者",
    )

    result = await scheduler.run_manual_until_idle(retry_delays=(0.0,))

    assert result["passes"] == 6
    assert result["completed"] is False
    assert source_map_service.refresh_calls == ["book-five-retries"] * 6


@pytest.mark.asyncio
async def test_periodic_pass_skips_books_already_in_recovery_queue():
    processor = FakeProcessor()
    processor.due_books = [
        {"aggregateBookId": "book-recover", "payload": {"name": "恢复书", "author": "作者甲"}},
        {"aggregateBookId": "book-other", "payload": {"name": "其他书", "author": "作者乙"}},
    ]
    scheduler = SharedBookScheduler(
        processor=processor,
        lock_service=FakeLockService(),
        recovery_scanner=lambda: [],
    )

    scheduler._recovery_complete.set()
    scheduler.enqueue_recovery_book("book-recover", book_name="恢复书", author="作者甲")

    result = await scheduler.run_periodic_once(wait_for_recovery=True)

    assert result["skippedRecoveryBooks"] == 1
    assert result["processedBooks"] == 1
    assert processor.run_calls == ["book-other"]


@pytest.mark.asyncio
async def test_per_book_mutual_exclusion_still_applies():
    processor = FakeProcessor()
    processor._books["book-1"] = {"aggregateBookId": "book-1", "name": "同一本书", "author": "作者甲"}
    lock_service = FakeLockService()
    scheduler = SharedBookScheduler(
        processor=processor,
        lock_service=lock_service,
        recovery_scanner=lambda: [],
    )

    busy_lease = lock_service.acquire(aggregate_book_id="book-1")
    assert busy_lease is not None

    result = await scheduler._process_book("book-1", trigger="book_update_check")

    assert result["skipped"] is True
    assert result["reason"] == "lock_busy"
    assert processor.run_calls == []
    busy_lease.release()


@pytest.mark.asyncio
async def test_lease_renewal_failure_cancels_active_book_processing():
    class BlockingProcessor(FakeProcessor):
        def __init__(self):
            super().__init__()
            self.cancelled = False

        async def run_book_task(
            self,
            aggregate_book_id: str,
            chapter_limit: int | None = None,
        ) -> dict[str, object]:
            self.run_calls.append(aggregate_book_id)
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                self.cancelled = True
                raise
            return {"bookId": aggregate_book_id, "success": True}

    processor = BlockingProcessor()
    processor._books["book-lease-loss"] = {
        "aggregateBookId": "book-lease-loss",
        "name": "失锁测试",
        "author": "作者甲",
    }
    scheduler = SharedBookScheduler(
        processor=processor,
        lock_service=FailingLockService(),
        recovery_scanner=lambda: [],
    )

    with pytest.raises(SharedBookLockError, match="lease lost"):
        await scheduler._process_book("book-lease-loss", trigger="book_update_check")

    assert processor.cancelled is True


@pytest.mark.asyncio
async def test_processor_timeout_releases_lock_and_closes_snapshot_progress(monkeypatch):
    class BlockingProcessor(FakeProcessor):
        def __init__(self):
            super().__init__()
            self.cancelled = False
            self.interrupted: list[tuple[str, str]] = []

        async def run_book_task(
            self,
            aggregate_book_id: str,
            chapter_limit: int | None = None,
        ) -> dict[str, object]:
            raise TimeoutError("订阅任务超过 180 秒，已中断并等待重试")

        def mark_running_snapshots_interrupted(self, aggregate_book_id: str, reason: str) -> None:
            self.interrupted.append((aggregate_book_id, reason))

    processor = BlockingProcessor()
    processor._books["book-timeout"] = {
        "aggregateBookId": "book-timeout",
        "name": "超时测试",
        "author": "作者甲",
    }
    lock_service = FakeLockService()
    scheduler = SharedBookScheduler(
        processor=processor,
        lock_service=lock_service,
        recovery_scanner=lambda: [],
    )
    with pytest.raises(TimeoutError, match="已中断并等待重试"):
        await scheduler._process_book("book-timeout", trigger="book_update_check")

    assert processor.cancelled is False
    assert processor.interrupted == [("book-timeout", "job_timeout")]
    assert lock_service.active == set()


@pytest.mark.asyncio
async def test_bootstrap_uses_processor_round_timeouts_instead_of_outer_job_timeout(monkeypatch):
    class SlowBootstrapProcessor(FakeProcessor):
        async def bootstrap_book_until_visible(
            self,
            aggregate_book_id: str,
            max_rounds: int = 20,
        ) -> dict[str, object]:
            await asyncio.sleep(0.02)
            return {"bookId": aggregate_book_id, "success": True, "visible": True}

    processor = SlowBootstrapProcessor()
    processor._books["book-bootstrap"] = {
        "aggregateBookId": "book-bootstrap",
        "name": "启动测试",
        "author": "作者甲",
    }
    scheduler = SharedBookScheduler(
        processor=processor,
        lock_service=FakeLockService(),
        recovery_scanner=lambda: [],
    )
    monkeypatch.setattr(scheduler, "_job_timeout_seconds", lambda: 0.01)

    result = await scheduler._process_book("book-bootstrap", trigger="book_bootstrap")

    assert result["success"] is True


@pytest.mark.asyncio
async def test_update_check_uses_backlog_window_when_pending_chapters_exist():
    processor = FakeProcessor()
    processor._books["book-backlog"] = {"aggregateBookId": "book-backlog", "name": "积压书", "author": "作者甲"}
    processor.pending_counts["book-backlog"] = 120
    scheduler = SharedBookScheduler(
        processor=processor,
        lock_service=FakeLockService(),
        recovery_scanner=lambda: [],
    )

    result = await scheduler._process_book("book-backlog", trigger="book_update_check")

    assert result["success"] is True
    assert processor.run_calls == ["book-backlog"]
    assert processor.run_call_limits == [25]
    assert processor.invalidated_toc_books == []


@pytest.mark.asyncio
async def test_update_check_refreshes_candidate_toc_without_backlog():
    processor = FakeProcessor()
    processor._books["book-current"] = {"aggregateBookId": "book-current", "name": "追更书", "author": "作者甲"}
    scheduler = SharedBookScheduler(
        processor=processor,
        lock_service=FakeLockService(),
        recovery_scanner=lambda: [],
    )

    result = await scheduler._process_book("book-current", trigger="book_update_check")

    assert result["success"] is True
    assert processor.run_call_limits == [None]
    assert processor.invalidated_toc_books == ["book-current"]


@pytest.mark.asyncio
async def test_initial_subscription_jobs_requeue_when_lock_busy():
    processor = FakeProcessor()
    processor._books["book-locked"] = {"aggregateBookId": "book-locked", "name": "锁中书", "author": "作者甲"}
    lock_service = FakeLockService()
    scheduler = SharedBookScheduler(
        processor=processor,
        lock_service=lock_service,
        recovery_scanner=lambda: [],
    )

    busy_lease = lock_service.acquire(aggregate_book_id="book-locked")
    assert busy_lease is not None

    result = await scheduler._process_book("book-locked", trigger="book_bootstrap")

    assert result["skipped"] is True
    assert result["reason"] == "lock_busy"
    assert processor.bootstrap_calls == []
    assert len(scheduler._manual_queue) == 1
    assert scheduler._manual_queue[0][0] == "book-locked"
    assert scheduler._manual_queue[0][1] == "book_bootstrap"
    busy_lease.release()


@pytest.mark.asyncio
async def test_main_lifespan_starts_shared_book_scheduler(monkeypatch):
    import app.main as main_module

    started: list[tuple[str, object]] = []

    class FakeScheduler:
        async def run_forever(self, stop_event):
            started.append(("scheduler", stop_event))
            await stop_event.wait()

    class FakePingScheduler:
        async def run_forever(self, stop_event):
            started.append(("ping", stop_event))
            await stop_event.wait()

    async def fake_update_lexicon_on_startup():
        started.append(("lexicon", None))

    class FakeAuthService:
        def ensure_default_admin(self, **_kwargs):
            return None

    class FakeOfficialAuthManager:
        async def probe_saved_cookie_file(self, plugin_id: str):
            return None

    class FakeSearchJobService:
        def list_jobs(self, limit=500):
            return []

        def cancel_job(self, job_id):
            return None

    class FakeSubscriptionSearchService:
        def recover_interrupted_jobs(self):
            started.append(("subscription-search-recovery", None))
            return 0

    class FakeCookieStore:
        def list_plugin_ids(self):
            return []

    monkeypatch.setattr(main_module, "initialize_database", lambda: None)
    monkeypatch.setattr(main_module, "SharedBookScheduler", lambda: FakeScheduler())
    monkeypatch.setattr(main_module, "SourcePingScheduler", lambda: FakePingScheduler())
    monkeypatch.setattr(main_module, "_update_lexicon_on_startup", fake_update_lexicon_on_startup)

    import types

    monkeypatch.setitem(sys.modules, "app.services.user_auth", types.SimpleNamespace(auth_service=FakeAuthService()))
    monkeypatch.setitem(
        sys.modules,
        "app.services.official_auth.manager",
        types.SimpleNamespace(official_auth_manager=FakeOfficialAuthManager()),
    )
    monkeypatch.setitem(
        sys.modules,
        "app.services.search_jobs",
        types.SimpleNamespace(SearchJobService=FakeSearchJobService),
    )
    monkeypatch.setitem(
        sys.modules,
        "app.services.subscription_search",
        types.SimpleNamespace(
            subscription_search_service=FakeSubscriptionSearchService()
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "app.services.cookie_store",
        types.SimpleNamespace(
            migrate_legacy_plugin_cookies=lambda: None,
            CookieStore=FakeCookieStore,
        ),
    )
    async with main_module.lifespan(main_module.app):
        await asyncio.sleep(0)

    assert len(started) == 4
    assert started[0][0] == "subscription-search-recovery"
    assert started[1][0] == "scheduler"
    assert started[2][0] == "ping"
    assert started[3][0] == "lexicon"


@pytest.mark.asyncio
async def test_saved_cookie_probe_continues_after_one_plugin_failure(monkeypatch, caplog):
    import logging
    import types

    import app.main as main_module

    calls: list[str] = []

    class FakeCookieStore:
        def list_plugin_ids(self):
            return ["broken", "healthy"]

    class FakeOfficialAuthManager:
        async def probe_saved_cookie_file(self, plugin_id: str):
            calls.append(plugin_id)
            if plugin_id == "broken":
                raise RuntimeError("probe failed")

    monkeypatch.setitem(
        sys.modules,
        "app.services.cookie_store",
        types.SimpleNamespace(CookieStore=FakeCookieStore),
    )

    with caplog.at_level(logging.WARNING):
        await main_module._probe_saved_plugin_cookies(FakeOfficialAuthManager())

    assert calls == ["broken", "healthy"]
    assert "Failed to probe saved cookies for plugin broken" in caplog.text


# ── phase 2 (0.4.9): independent source collector ────────────────────────────


def _collector_fixture(tmp_path, *, budget_30m=None, budget_daily=None):
    import sqlite3

    from app.services.source_collector import (
        COLLECTOR_BUDGET_30M,
        COLLECTOR_BUDGET_DAILY,
        SourceCollector,
    )
    from app.storage.db import initialize_database

    db_path = tmp_path / "collector.db"
    initialize_database(db_path)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO aggregate_book_tasks (aggregate_book_id, name, author, status)
            VALUES ('book-1', '采集测试书', '作者', 'active')
            """
        )
        conn.execute(
            """
            INSERT INTO aggregate_book_sources
                (aggregate_book_id, source_id, source_book_id, role, enabled)
            VALUES ('book-1', 'source_a', 'source_a:book', 'candidate', 1)
            """
        )
        conn.commit()
    collector = SourceCollector(
        db_path=db_path,
        storage_root=tmp_path / "library",
        budget_30m=budget_30m or COLLECTOR_BUDGET_30M,
        budget_daily=budget_daily or COLLECTOR_BUDGET_DAILY,
    )
    return db_path, collector


def _catalog_chapters(count=2):
    return [
        {
            "chapterId": f"c{index}",
            "chapterUrl": f"https://example.test/chapter/{index}",
            "title": f"第{index}章",
        }
        for index in range(1, count + 1)
    ]


def _entry_rows(db_path):
    import sqlite3

    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        return [
            dict(row)
            for row in conn.execute(
                """
                SELECT source_chapter_id, raw_order, collect_status, failure_count,
                       next_recheck_at, latest_version_id, best_full_version_id
                FROM source_catalog_entries
                ORDER BY source_chapter_id ASC
                """
            ).fetchall()
        ]


@pytest.mark.asyncio
async def test_source_collector_advances_without_aggregation(tmp_path):
    db_path, collector = _collector_fixture(tmp_path)
    body = "这是独立采集的完整正文内容，不依赖聚合器。" * 20

    first = collector.sync_catalog(
        aggregate_book_id="book-1",
        source_id="source_a",
        source_book_id="source_a:book",
        chapters=_catalog_chapters(1),
    )
    assert first["ok"] is True
    assert first["discovered"] == 1
    assert first["catalogVersion"] == 1

    # A reorder must rewrite raw_order in place, not duplicate entries.
    reordered = _catalog_chapters(2)[::-1]
    second = collector.sync_catalog(
        aggregate_book_id="book-1",
        source_id="source_a",
        source_book_id="source_a:book",
        chapters=reordered,
    )
    assert second["catalogVersion"] == 2
    rows = {row["source_chapter_id"]: row for row in _entry_rows(db_path)}
    assert rows["c2"]["raw_order"] == 1
    assert rows["c1"]["raw_order"] == 2
    assert len(rows) == 2

    async def fetch(entry):
        return {"content": body, "isComplete": True}

    collected = await collector.collect_due(
        aggregate_book_id="book-1",
        source_id="source_a",
        source_book_id="source_a:book",
        fetch_chapter=fetch,
    )
    assert collected["collected"] == 2
    rows = {row["source_chapter_id"]: row for row in _entry_rows(db_path)}
    assert {row["collect_status"] for row in rows.values()} == {"collected"}
    assert all(row["next_recheck_at"] is None for row in rows.values())

    # The catalog did not change, yet an incomplete chapter is still rechecked.
    import sqlite3

    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            UPDATE source_catalog_entries
            SET collect_status = 'incomplete', next_recheck_at = NULL
            WHERE source_chapter_id = 'c1'
            """
        )
        conn.commit()
    third = collector.sync_catalog(
        aggregate_book_id="book-1",
        source_id="source_a",
        source_book_id="source_a:book",
        chapters=reordered,
    )
    assert third["ok"] is True
    with sqlite3.connect(db_path) as conn:
        pending_after_sync = conn.execute(
            """
            SELECT collect_status FROM source_catalog_entries
            WHERE source_chapter_id = 'c1'
            """
        ).fetchone()[0]
    assert pending_after_sync == "incomplete"
    retry = await collector.collect_due(
        aggregate_book_id="book-1",
        source_id="source_a",
        source_book_id="source_a:book",
        fetch_chapter=fetch,
    )
    assert retry["attempted"] == 1
    assert retry["collected"] == 1


@pytest.mark.asyncio
async def test_source_collector_budget_blocks_extra_requests(tmp_path):
    db_path, collector = _collector_fixture(tmp_path, budget_30m=1, budget_daily=10)
    collector.sync_catalog(
        aggregate_book_id="book-1",
        source_id="source_a",
        source_book_id="source_a:book",
        chapters=_catalog_chapters(3),
    )
    body = "预算测试正文内容。" * 30
    calls: list[str] = []

    async def fetch(entry):
        calls.append(entry["sourceChapterId"])
        return {"content": body, "isComplete": True}

    first = await collector.collect_due(
        aggregate_book_id="book-1",
        source_id="source_a",
        source_book_id="source_a:book",
        fetch_chapter=fetch,
    )
    assert first["attempted"] == 1
    assert first["reason"] == "budget_exhausted"
    assert len(calls) == 1

    second = await collector.collect_due(
        aggregate_book_id="book-1",
        source_id="source_a",
        source_book_id="source_a:book",
        fetch_chapter=fetch,
    )
    assert second["reason"] == "budget_exhausted"
    assert second["attempted"] == 0
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_source_collector_schedules_backoff_for_failed_chapter(tmp_path):
    from datetime import datetime, timezone

    db_path, collector = _collector_fixture(tmp_path)
    collector.sync_catalog(
        aggregate_book_id="book-1",
        source_id="source_a",
        source_book_id="source_a:book",
        chapters=_catalog_chapters(1),
    )

    async def failing(entry):
        return {"content": "", "isComplete": True}

    result = await collector.collect_due(
        aggregate_book_id="book-1",
        source_id="source_a",
        source_book_id="source_a:book",
        fetch_chapter=failing,
    )
    assert result["collected"] == 0
    row = _entry_rows(db_path)[0]
    assert row["collect_status"] == "failed"
    assert row["failure_count"] == 1
    assert row["next_recheck_at"]
    due = collector.due_entries(
        aggregate_book_id="book-1",
        source_id="source_a",
        source_book_id="source_a:book",
        now=datetime.now(timezone.utc),
    )
    assert due == []
    recheck_at = datetime.strptime(row["next_recheck_at"], "%Y-%m-%d %H:%M:%S").replace(
        tzinfo=timezone.utc
    )
    delta_minutes = (recheck_at - datetime.now(timezone.utc)).total_seconds() / 60
    assert 20 <= delta_minutes <= 40


@pytest.mark.asyncio
async def test_source_collector_cached_response_keeps_live_success_time(tmp_path):
    import sqlite3

    db_path, collector = _collector_fixture(tmp_path)
    collector.sync_catalog(
        aggregate_book_id="book-1",
        source_id="source_a",
        source_book_id="source_a:book",
        chapters=_catalog_chapters(1),
    )
    with sqlite3.connect(db_path) as conn:
        before = conn.execute(
            """
            SELECT last_live_success_at, next_catalog_check_at
            FROM source_sync_states WHERE source_id = 'source_a'
            """
        ).fetchone()

    stale = collector.sync_catalog(
        aggregate_book_id="book-1",
        source_id="source_a",
        source_book_id="source_a:book",
        chapters=_catalog_chapters(1),
        live_observed=False,
    )
    assert stale["liveObserved"] is False
    with sqlite3.connect(db_path) as conn:
        after = conn.execute(
            """
            SELECT last_live_success_at, next_catalog_check_at
            FROM source_sync_states WHERE source_id = 'source_a'
            """
        ).fetchone()
    assert after == before

    body = "缓存回退的正文内容。" * 30

    async def cached_fetch(entry):
        return {"content": body, "isComplete": True, "freshness": "cached"}

    result = await collector.collect_due(
        aggregate_book_id="book-1",
        source_id="source_a",
        source_book_id="source_a:book",
        fetch_chapter=cached_fetch,
    )
    assert result["collected"] == 1
    row = _entry_rows(db_path)[0]
    assert row["collect_status"] == "review_due"
    assert row["next_recheck_at"]
    with sqlite3.connect(db_path) as conn:
        live_after = conn.execute(
            "SELECT last_live_success_at FROM source_sync_states WHERE source_id = 'source_a'"
        ).fetchone()[0]
    assert live_after == before[0]


@pytest.mark.asyncio
async def test_source_collector_reuses_same_hash_and_keeps_best_full_version(tmp_path):
    db_path, collector = _collector_fixture(tmp_path)
    collector.sync_catalog(
        aggregate_book_id="book-1",
        source_id="source_a",
        source_book_id="source_a:book",
        chapters=_catalog_chapters(1),
    )
    long_body = "完整的长正文内容。" * 60

    async def long_fetch(entry):
        return {"content": long_body, "isComplete": True}

    await collector.collect_due(
        aggregate_book_id="book-1",
        source_id="source_a",
        source_book_id="source_a:book",
        fetch_chapter=long_fetch,
    )
    first_row = _entry_rows(db_path)[0]
    best_before = first_row["best_full_version_id"]
    assert best_before

    import sqlite3

    with sqlite3.connect(db_path) as conn:
        versions = conn.execute(
            "SELECT COUNT(*) FROM source_chapter_versions"
        ).fetchone()[0]
        files = [
            path
            for path in (tmp_path / "library").rglob("*.txt")
        ]
    assert versions == 1
    assert len(files) == 1

    # Re-observing the same body must not duplicate the stored version.
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            UPDATE source_catalog_entries
            SET collect_status = 'review_due', next_recheck_at = NULL
            """
        )
        conn.commit()
    await collector.collect_due(
        aggregate_book_id="book-1",
        source_id="source_a",
        source_book_id="source_a:book",
        fetch_chapter=long_fetch,
    )
    with sqlite3.connect(db_path) as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM source_chapter_versions"
        ).fetchone()[0] == 1

    # A shorter confirmed body keeps the previous best full version.
    short_body = "较短的正文内容。" * 30
    assert len(short_body) < len(long_body)

    async def short_fetch(entry):
        return {"content": short_body, "isComplete": True}

    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            UPDATE source_catalog_entries
            SET collect_status = 'review_due', next_recheck_at = NULL
            """
        )
        conn.commit()
    await collector.collect_due(
        aggregate_book_id="book-1",
        source_id="source_a",
        source_book_id="source_a:book",
        fetch_chapter=short_fetch,
    )
    row = _entry_rows(db_path)[0]
    assert row["best_full_version_id"] == best_before
    assert row["latest_version_id"] != best_before
    assert row["collect_status"] == "review_due"


@pytest.mark.asyncio
async def test_source_collector_resumes_from_persisted_state(tmp_path):
    db_path, collector = _collector_fixture(tmp_path)
    collector.sync_catalog(
        aggregate_book_id="book-1",
        source_id="source_a",
        source_book_id="source_a:book",
        chapters=_catalog_chapters(2),
    )
    body = "断点恢复测试正文。" * 30

    async def fetch_once(entry):
        if entry["sourceChapterId"] == "c1":
            return {"content": body, "isComplete": True}
        return {"content": "", "isComplete": True}

    await collector.collect_due(
        aggregate_book_id="book-1",
        source_id="source_a",
        source_book_id="source_a:book",
        fetch_chapter=fetch_once,
    )

    from app.services.source_collector import SourceCollector

    restarted = SourceCollector(db_path=db_path, storage_root=tmp_path / "library")
    # The empty body is a real failure, so the collector parks c2 behind its
    # backoff window instead of retrying it in the same sweep.
    assert restarted.due_entries(
        aggregate_book_id="book-1",
        source_id="source_a",
        source_book_id="source_a:book",
    ) == []
    after_failure = {row["source_chapter_id"]: row for row in _entry_rows(db_path)}
    assert after_failure["c1"]["collect_status"] == "collected"
    assert after_failure["c2"]["collect_status"] == "failed"
    assert int(after_failure["c2"]["failure_count"]) == 1
    assert after_failure["c2"]["next_recheck_at"]

    # A later sweep is due once the backoff window has elapsed; clearing the
    # window is the equivalent of that wait without sleeping in the test.
    import sqlite3

    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            UPDATE source_catalog_entries
            SET collect_status = 'uncollected', next_recheck_at = NULL,
                failure_count = 0
            WHERE source_chapter_id = 'c2'
            """
        )
        conn.commit()

    due = restarted.due_entries(
        aggregate_book_id="book-1",
        source_id="source_a",
        source_book_id="source_a:book",
    )
    assert [entry["sourceChapterId"] for entry in due] == ["c2"]

    async def fetch_rest(entry):
        return {"content": body + entry["sourceChapterId"], "isComplete": True}

    result = await restarted.collect_due(
        aggregate_book_id="book-1",
        source_id="source_a",
        source_book_id="source_a:book",
        fetch_chapter=fetch_rest,
    )
    assert result["collected"] == 1
    rows = {row["source_chapter_id"]: row for row in _entry_rows(db_path)}
    assert rows["c1"]["collect_status"] == "collected"
    assert rows["c2"]["collect_status"] == "collected"

    import sqlite3

    with sqlite3.connect(db_path) as conn:
        state = conn.execute(
            """
            SELECT catalog_version, history_cursor FROM source_sync_states
            WHERE source_id = 'source_a'
            """
        ).fetchone()
    assert state[0] == 1
    assert state[1] == 2


@pytest.mark.asyncio
async def test_source_collector_stops_when_book_or_source_is_disabled(tmp_path):
    import sqlite3

    db_path, collector = _collector_fixture(tmp_path)
    collector.sync_catalog(
        aggregate_book_id="book-1",
        source_id="source_a",
        source_book_id="source_a:book",
        chapters=_catalog_chapters(1),
    )
    calls: list[str] = []

    async def fetch(entry):
        calls.append(entry["sourceChapterId"])
        return {"content": "正文" * 100, "isComplete": True}

    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "UPDATE aggregate_book_tasks SET status = 'paused' WHERE aggregate_book_id = 'book-1'"
        )
        conn.commit()
    paused = await collector.collect_due(
        aggregate_book_id="book-1",
        source_id="source_a",
        source_book_id="source_a:book",
        fetch_chapter=fetch,
    )
    assert paused["reason"] == "book_inactive"
    assert calls == []

    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "UPDATE aggregate_book_tasks SET status = 'active' WHERE aggregate_book_id = 'book-1'"
        )
        conn.execute(
            "UPDATE aggregate_book_sources SET enabled = 0 WHERE source_id = 'source_a'"
        )
        conn.commit()
    disabled = await collector.collect_due(
        aggregate_book_id="book-1",
        source_id="source_a",
        source_book_id="source_a:book",
        fetch_chapter=fetch,
    )
    assert disabled["reason"] == "source_disabled"
    assert calls == []


@pytest.mark.asyncio
async def test_scheduler_collect_due_sources_delegates_per_source(tmp_path):
    import sqlite3

    from app.services.shared_book_scheduler import SharedBookScheduler

    class ProcessorStub:
        db_path = tmp_path / "collector.db"

    class CollectorStub:
        def __init__(self):
            self.calls: list[tuple[str, str]] = []

        async def collect_due(self, *, aggregate_book_id, source_id, source_book_id, fetch_chapter, limit):
            self.calls.append((source_id, source_book_id))
            return {"ok": True, "collected": 1, "failed": 0, "attempted": 1}

    db_path, _collector = _collector_fixture(tmp_path)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO aggregate_book_sources
                (aggregate_book_id, source_id, source_book_id, role, enabled)
            VALUES ('book-1', 'source_b', 'source_b:book', 'candidate', 1)
            """
        )
        conn.execute(
            """
            INSERT INTO aggregate_book_sources
                (aggregate_book_id, source_id, source_book_id, role, enabled)
            VALUES ('book-1', 'source_off', 'source_off:book', 'candidate', 0)
            """
        )
        conn.commit()
    stub = CollectorStub()
    scheduler = SharedBookScheduler(
        processor=ProcessorStub(),
        source_map_service=object(),
        enable_process_logging=False,
        source_collector=stub,
    )

    async def fetch(_entry):
        return {"content": "正文" * 100, "isComplete": True}

    result = await scheduler.collect_due_sources("book-1", fetch_chapter=fetch)

    assert sorted(stub.calls) == [
        ("source_a", "source_a:book"),
        ("source_b", "source_b:book"),
    ]
    assert result["collected"] == 2


# ── phase 4 (0.5.1): offline inventory, completion freeze, candidate limit ───


def _insert_inventory_chapter(
    db_path,
    book_id,
    index,
    *,
    status="pending",
    preview_only=0,
    content_length=0,
    manual_supplement=0,
    preview_retry_count=0,
):
    import sqlite3

    chapter_id = f"{book_id}:inventory{index}"
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO aggregate_chapter_tasks
                (chapter_id, aggregate_book_id, source_chapter_id, chapter_index,
                 title, status, preview_only, content_length, manual_supplement,
                 preview_retry_count, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'), datetime('now'))
            """,
            (
                chapter_id,
                book_id,
                f"official_src:ch{index}",
                index,
                f"第{index}章",
                status,
                preview_only,
                content_length,
                manual_supplement,
                preview_retry_count,
            ),
        )
        conn.commit()
    return chapter_id


def test_backfill_due_schedules_staggers_entries_and_queues_only_unresolved(tmp_path):
    import sqlite3
    from datetime import datetime, timedelta, timezone

    db_path, collector = _collector_fixture(tmp_path)
    collector.sync_catalog(
        aggregate_book_id="book-1",
        source_id="source_a",
        source_book_id="source_a:book",
        chapters=_catalog_chapters(2),
    )
    _insert_inventory_chapter(
        db_path, "book-1", 1, status="processed", content_length=1200
    )
    retry_chapter = _insert_inventory_chapter(
        db_path,
        "book-1",
        2,
        status="fallback",
        preview_only=1,
        content_length=120,
        preview_retry_count=3,
    )
    _insert_inventory_chapter(
        db_path,
        "book-1",
        3,
        status="processed",
        content_length=1200,
        manual_supplement=1,
    )
    now = datetime(2026, 1, 1, 0, 0, 0, tzinfo=timezone.utc)

    first = collector.backfill_due_schedules(
        "book-1", now=now, max_spread_minutes=60
    )

    assert first["scheduledEntries"] == 2
    assert first["queuedReviewTargets"] == 1
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        entries = conn.execute(
            """
            SELECT source_chapter_id, next_recheck_at
            FROM source_catalog_entries
            ORDER BY source_chapter_id ASC
            """
        ).fetchall()
        binding = conn.execute(
            """
            SELECT target_chapter_id, source_id, match_basis, pending_generation,
                   processed_generation, status
            FROM target_chapter_bindings
            """
        ).fetchall()
        retry = conn.execute(
            "SELECT preview_retry_count FROM aggregate_chapter_tasks WHERE chapter_id = ?",
            (retry_chapter,),
        ).fetchone()
    for entry in entries:
        assert entry["next_recheck_at"]
        scheduled = datetime.fromisoformat(entry["next_recheck_at"]).replace(
            tzinfo=timezone.utc
        )
        assert now <= scheduled <= now + timedelta(minutes=60)
    assert [row["target_chapter_id"] for row in binding] == [retry_chapter]
    assert binding[0]["source_id"] == "__local__"
    assert binding[0]["match_basis"] == "history_inventory"
    assert binding[0]["pending_generation"] == 1
    assert binding[0]["processed_generation"] == 0
    assert binding[0]["status"] == "pending"
    assert retry["preview_retry_count"] == 3

    second = collector.backfill_due_schedules(
        "book-1", now=now + timedelta(minutes=5), max_spread_minutes=60
    )

    assert second["scheduledEntries"] == 0
    assert second["queuedReviewTargets"] == 0


def test_freeze_completed_book_window_never_extends_or_expands_scope(tmp_path):
    import sqlite3
    from datetime import datetime, timedelta, timezone

    db_path, collector = _collector_fixture(tmp_path)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            UPDATE aggregate_book_tasks
            SET book_status = 'completed', settings_json = '{}'
            WHERE aggregate_book_id = 'book-1'
            """
        )
        conn.commit()
    _insert_inventory_chapter(db_path, "book-1", 1, status="pending")
    _insert_inventory_chapter(
        db_path, "book-1", 2, status="processed", content_length=1200
    )
    now = datetime(2026, 2, 1, 0, 0, 0, tzinfo=timezone.utc)

    first = collector.freeze_completed_book_window("book-1", now=now)

    assert first["frozen"] is True
    assert first["frozenChapterCount"] == 1
    assert first["deadlineAt"] == "2026-02-08 00:00:00"
    assert first["expired"] is False

    _insert_inventory_chapter(db_path, "book-1", 3, status="pending")
    second = collector.freeze_completed_book_window(
        "book-1", now=now + timedelta(days=1)
    )

    assert second["frozen"] is True
    assert second["deadlineAt"] == "2026-02-08 00:00:00"
    assert second["frozenChapterCount"] == 1
    assert second["unresolvedChapterCount"] == 2
    assert second["expired"] is False

    calls: list[str] = []

    async def fetch(entry):
        calls.append(entry["sourceChapterId"])
        return {"content": "正文" * 100, "isComplete": True}

    import asyncio

    expired = asyncio.run(
        collector.collect_due(
            aggregate_book_id="book-1",
            source_id="source_a",
            source_book_id="source_a:book",
            fetch_chapter=fetch,
            now=now + timedelta(days=8),
        )
    )

    assert expired["reason"] == "completion_window_expired"
    assert calls == []


def test_collector_targets_ignore_source_candidate_limit(tmp_path):
    import sqlite3

    from app.services.shared_book_scheduler import SharedBookScheduler

    db_path, collector = _collector_fixture(tmp_path)
    with sqlite3.connect(db_path) as conn:
        for index in range(2, 5):
            conn.execute(
                """
                INSERT INTO aggregate_book_sources
                    (aggregate_book_id, source_id, source_book_id, role, enabled)
                VALUES ('book-1', ?, ?, 'candidate', 1)
                """,
                (f"source_{index}", f"source_{index}:book"),
            )
        conn.execute(
            """
            UPDATE aggregate_book_tasks
            SET settings_json = '{"sourceCandidateLimit": 1}'
            WHERE aggregate_book_id = 'book-1'
            """
        )
        conn.commit()

    class ProcessorStub:
        pass

    processor = ProcessorStub()
    processor.db_path = db_path
    scheduler = SharedBookScheduler(
        processor=processor,
        source_map_service=object(),
        enable_process_logging=False,
        source_collector=collector,
    )

    targets = scheduler._collector_targets("book-1")

    assert [item[0] for item in targets] == [
        "source_2",
        "source_3",
        "source_4",
        "source_a",
    ]


class _ConcurrencyProbeProcessor(FakeProcessor):
    """Records peak parallelism and per-book overlap for one scheduler pass."""

    def __init__(self, durations: dict[str, float]):
        super().__init__()
        self.durations = dict(durations)
        self.active = 0
        self.peak = 0
        self.started: list[str] = []
        self.finished: list[str] = []
        self._per_book_active: dict[str, int] = {}
        self.overlapped_same_book = False

    async def run_book_task(
        self, aggregate_book_id: str, chapter_limit: int | None = None
    ) -> dict[str, object]:
        self.run_calls.append(aggregate_book_id)
        self.run_call_limits.append(chapter_limit)
        self.started.append(aggregate_book_id)
        self._per_book_active[aggregate_book_id] = (
            self._per_book_active.get(aggregate_book_id, 0) + 1
        )
        if self._per_book_active[aggregate_book_id] > 1:
            self.overlapped_same_book = True
        self.active += 1
        self.peak = max(self.peak, self.active)
        try:
            await asyncio.sleep(self.durations.get(aggregate_book_id, 0.0))
        finally:
            self.active -= 1
            self._per_book_active[aggregate_book_id] -= 1
        self.finished.append(aggregate_book_id)
        return {"bookId": aggregate_book_id, "success": True}


class _BusyLockService(FakeLockService):
    """Returns no lease for the configured books, mimicking cross-process use."""

    def __init__(self, busy_books: set[str]):
        super().__init__()
        self.busy_books = set(busy_books)

    def acquire(self, *, aggregate_book_id: str):
        self.acquire_calls.append(aggregate_book_id)
        if aggregate_book_id in self.busy_books:
            return None
        self.active.add(aggregate_book_id)
        return _FakeLease(self, aggregate_book_id)


class _TimeoutProcessor(_ConcurrencyProbeProcessor):
    async def run_book_task(
        self, aggregate_book_id: str, chapter_limit: int | None = None
    ) -> dict[str, object]:
        self.run_calls.append(aggregate_book_id)
        raise TimeoutError("job deadline")


def test_max_book_concurrency_two_runs_distinct_books_in_parallel_without_starvation():
    async def scenario():
        durations = {"book-long": 0.20, "book-short": 0.02, "book-other": 0.02}
        processor = _ConcurrencyProbeProcessor(durations)
        processor.due_books = [
            {"bookId": "book-long", "bookName": "长书", "author": "作者"},
            {"bookId": "book-short", "bookName": "短书", "author": "作者"},
            {"bookId": "book-other", "bookName": "另一本", "author": "作者"},
        ]
        source_map = FakeSourceMapService()
        for book_id in durations:
            source_map.library_books.mark_completed(book_id)
        scheduler = SharedBookScheduler(
            processor=processor,
            lock_service=FakeLockService(),
            source_map_service=source_map,
            enable_process_logging=False,
            max_book_concurrency=2,
        )

        result = await scheduler.run_periodic_once(wait_for_recovery=False)

        assert result["processedBooks"] == 3
        assert result["effectiveBookConcurrency"] == 2
        assert result["fallbackReason"] == ""
        assert processor.peak == 2
        assert result["metrics"]["peakActiveBooks"] == 2
        assert processor.overlapped_same_book is False
        # The short book must finish while the long one is still running.
        assert processor.finished.index("book-short") < processor.finished.index(
            "book-long"
        )

        serial_processor = _ConcurrencyProbeProcessor(durations)
        serial_processor.due_books = [
            {"bookId": "book-long", "bookName": "长书", "author": "作者"},
            {"bookId": "book-short", "bookName": "短书", "author": "作者"},
            {"bookId": "book-other", "bookName": "另一本", "author": "作者"},
        ]
        serial_scheduler = SharedBookScheduler(
            processor=serial_processor,
            lock_service=FakeLockService(),
            source_map_service=source_map,
            enable_process_logging=False,
            max_book_concurrency=1,
        )
        serial_result = await serial_scheduler.run_periodic_once(wait_for_recovery=False)

        assert serial_processor.peak == 1
        assert serial_result["metrics"]["peakActiveBooks"] == 1
        assert serial_result["effectiveBookConcurrency"] == 1

    asyncio.run(scenario())


def test_max_book_concurrency_falls_back_to_one_on_lock_pressure():
    async def scenario():
        processor = _ConcurrencyProbeProcessor({"book-a": 0.0, "book-b": 0.0})
        processor.due_books = [
            {"bookId": "book-a", "bookName": "A", "author": "x"},
            {"bookId": "book-b", "bookName": "B", "author": "x"},
        ]
        source_map = FakeSourceMapService()
        source_map.library_books.mark_completed("book-a")
        source_map.library_books.mark_completed("book-b")
        scheduler = SharedBookScheduler(
            processor=processor,
            lock_service=_BusyLockService({"book-a", "book-b"}),
            source_map_service=source_map,
            enable_process_logging=False,
            max_book_concurrency=2,
        )

        first = await scheduler.run_periodic_once(wait_for_recovery=False)

        assert first["lockBusyBooks"] == 2
        assert first["effectiveBookConcurrency"] == 1
        assert first["fallbackReason"] == "lock_contention"
        metrics = scheduler.scheduler_metrics()
        assert metrics["configuredBookConcurrency"] == 2
        assert metrics["effectiveBookConcurrency"] == 1
        assert metrics["fallbackCount"] >= 1

        scheduler.reset_book_concurrency()
        assert scheduler.scheduler_metrics()["effectiveBookConcurrency"] == 2
        assert scheduler.scheduler_metrics()["fallbackReason"] == ""

        timeout_processor = _TimeoutProcessor({"book-c": 0.0, "book-d": 0.0})
        timeout_processor.due_books = [
            {"bookId": "book-c", "bookName": "C", "author": "x"},
            {"bookId": "book-d", "bookName": "D", "author": "x"},
        ]
        timeout_source_map = FakeSourceMapService()
        timeout_source_map.library_books.mark_completed("book-c")
        timeout_source_map.library_books.mark_completed("book-d")
        timeout_scheduler = SharedBookScheduler(
            processor=timeout_processor,
            lock_service=FakeLockService(),
            source_map_service=timeout_source_map,
            enable_process_logging=False,
            max_book_concurrency=2,
        )
        second = await timeout_scheduler.run_periodic_once(wait_for_recovery=False)

        assert second["lockTimeoutBooks"] == 2
        assert second["effectiveBookConcurrency"] == 1
        assert second["fallbackReason"] == "lock_timeout"
        assert second["failedBooks"] == 2

    asyncio.run(scenario())


# ── phase 5 (0.5.1): continuous collection wired into the main loop ──────────


def _chapter_body(index):
    return f"第{index}章正文。" + "雨落在青石板上，少年提灯出城。" * 25


def _seed_official_preview(db_path, book_id, index, *, source_id="official_src"):
    """Store a main-source *preview* so only a third-party full body upgrades it."""
    import hashlib

    full_body = _chapter_body(index)
    preview = full_body[:80]
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO aggregate_source_snapshots
                (aggregate_book_id, chapter_index, source_id, source_book_id,
                 source_chapter_id, title, source_chapter_url, raw_content,
                 clean_content, content_hash, word_count, classification,
                 fetched_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, '', ?, ?, ?, ?, 'preview',
                    datetime('now'), datetime('now'))
            """,
            (
                book_id,
                index,
                source_id,
                f"{source_id}:{book_id}",
                f"{source_id}:ch{index}",
                f"第{index}章",
                preview,
                preview,
                hashlib.sha256(preview.encode("utf-8")).hexdigest(),
                len(full_body),
            ),
        )
        conn.execute(
            """
            UPDATE aggregate_chapter_tasks SET source_word_count = ?
            WHERE aggregate_book_id = ? AND chapter_index = ?
            """,
            (len(full_body), book_id, index),
        )
        conn.commit()
    return full_body


@pytest.mark.asyncio
async def test_source_collector_sync_catalog_if_due_and_link_targets_to_local_aggregator(
    tmp_path,
):
    from datetime import datetime, timedelta, timezone

    from app.services.aggregate_processor import AggregateProcessor
    from app.services.local_aggregator import LocalAggregator
    from app.source_plugins.id_codec import decode_chapter_id

    db_path, collector = _collector_fixture(tmp_path)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            UPDATE aggregate_book_tasks SET primary_source_id = 'official_src'
            WHERE aggregate_book_id = 'book-1'
            """
        )
        conn.commit()
    pending_target = _insert_inventory_chapter(db_path, "book-1", 1, status="pending")
    preview_two = _insert_inventory_chapter(
        db_path, "book-1", 2, status="fallback", preview_only=1, content_length=120
    )
    preview_three = _insert_inventory_chapter(
        db_path, "book-1", 3, status="fallback", preview_only=1, content_length=120
    )

    # A plugin catalog exposes ``rawChapterUrl`` and no precomputed chapterId.
    chapters = [
        {"rawChapterUrl": f"https://example.test/raw/{index}", "title": f"第{index}章"}
        for index in range(1, 4)
    ]
    toc_calls: list[tuple[str, str]] = []

    async def fetch_toc(source_id, source_book_id):
        toc_calls.append((source_id, source_book_id))
        return {"chapters": chapters, "liveObserved": True}

    now = datetime(2026, 8, 1, 0, 0, 0, tzinfo=timezone.utc)
    first = await collector.sync_catalog_if_due(
        aggregate_book_id="book-1",
        source_id="source_a",
        source_book_id="source_a:book",
        fetch_toc=fetch_toc,
        catalog_check_minutes=360,
        now=now,
    )
    assert first["ok"] is True
    assert first["skipped"] is False
    assert first["discovered"] == 3
    assert first["unverifiedEntries"] == 0
    assert len(toc_calls) == 1
    with sqlite3.connect(db_path) as conn:
        verified = conn.execute(
            """
            SELECT COUNT(*) FROM source_catalog_entries
            WHERE stable_id_verified = 1 AND raw_url LIKE 'https://example.test/raw/%'
            """
        ).fetchone()[0]
    assert verified == 3

    # A catalog checked inside its own deadline issues no second request.
    fresh = await collector.sync_catalog_if_due(
        aggregate_book_id="book-1",
        source_id="source_a",
        source_book_id="source_a:book",
        fetch_toc=fetch_toc,
        catalog_check_minutes=360,
        now=now + timedelta(minutes=1),
    )
    assert fresh["skipped"] is True
    assert fresh["reason"] == "catalog_fresh"
    assert len(toc_calls) == 1

    fetched: list[str] = []

    async def fetch_chapter(entry):
        fetched.append(entry["sourceChapterId"])
        index = int(str(entry["rawUrl"]).rsplit("/", 1)[-1])
        return {"content": _chapter_body(index), "isComplete": True}

    collected = await collector.collect_due(
        aggregate_book_id="book-1",
        source_id="source_a",
        source_book_id="source_a:book",
        fetch_chapter=fetch_chapter,
        limit=2,
        prioritize_unresolved=True,
        now=now + timedelta(minutes=2),
    )
    assert collected["collected"] == 2
    # The tail gap is served first: a plain ``raw_order ASC`` sweep would have
    # spent this window on chapter 1 and never reached chapters 2/3.
    assert [decode_chapter_id(item)[1] for item in fetched] == [
        "https://example.test/raw/3",
        "https://example.test/raw/2",
    ]

    link = collector.link_collected_versions_to_targets(
        "book-1", now=now + timedelta(minutes=3)
    )
    assert link["linked"] == 2
    assert link["targetsTouched"] == 2
    assert link["unresolvedTargets"] == 3
    again = collector.link_collected_versions_to_targets(
        "book-1", now=now + timedelta(minutes=4)
    )
    assert again["linked"] == 0
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        bindings = [
            dict(row)
            for row in conn.execute(
                """
                SELECT target_chapter_id, source_id, match_basis, status,
                       pending_generation, processed_generation,
                       source_version_id
                FROM target_chapter_bindings
                WHERE aggregate_book_id = 'book-1'
                ORDER BY target_chapter_id ASC
                """
            )
        ]
    assert [row["target_chapter_id"] for row in bindings] == [
        preview_two,
        preview_three,
    ]
    assert all(row["source_id"] == "source_a" for row in bindings)
    assert all(
        row["match_basis"] == "collector_catalog_match" for row in bindings
    )
    assert all(row["status"] == "pending" for row in bindings)
    assert all(row["pending_generation"] == 1 for row in bindings)
    assert all(row["source_version_id"] for row in bindings)

    # The local aggregator now sees the collector versions and prefers a target
    # with a fresh pending generation over an older gap with no candidate.
    for index in (2, 3):
        _seed_official_preview(db_path, "book-1", index)
    aggregator = LocalAggregator(AggregateProcessor(db_path))
    review = await aggregator.run_historical_review_batch(
        "book-1",
        now=now + timedelta(minutes=5),
        budget_30m=10,
        budget_daily=100,
        apply_publish=False,
    )
    ordered = [item["chapterId"] for item in review["details"]]
    assert ordered[:2] == [preview_two, preview_three]
    assert ordered[-1] == pending_target
    actions = {
        item["chapterId"]: item["decision"]["action"] for item in review["details"]
    }
    selected = {
        item["chapterId"]: item["decision"]["selectedSourceId"]
        for item in review["details"]
    }
    assert actions[preview_two] == "publish_candidate"
    assert actions[preview_three] == "publish_candidate"
    assert selected[preview_two] == "source_a"
    assert selected[preview_three] == "source_a"


def _continuous_collection_fixture(tmp_path):
    """A real processor plus a config-isolated db for the end-to-end pass."""
    import json as _json

    from app.storage.db import initialize_database

    db_path = tmp_path / "continuous.db"
    initialize_database(db_path)
    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    config_path = config_dir / "app_config.json"
    config_path.write_text(
        _json.dumps(
            {
                "aggregate": {
                    "contentWorkflow": {
                        "autoAggregate": True,
                        "processAggregateOnRead": True,
                        "aggregateCheckIntervalMinutes": 10,
                        "purifyMode": "conservative",
                        "aiEnabled": False,
                        "useSharedBookStorage": True,
                        "sharedBookStorageDualWrite": False,
                    }
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    import app.core.app_config as _app_config_module

    _app_config_module.APP_CONFIG_PATH = config_path
    _app_config_module.AppConfig.reset()

    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO aggregate_book_tasks
                (aggregate_book_id, name, author, primary_book_id,
                 primary_source_id, aggregate_payload_json, status)
            VALUES ('book-1', '持续采集测试书', '作者',
                    'official_src:https://official.test/book/1', 'official_src',
                    '{"name":"持续采集测试书","author":"作者","sources":[]}', 'active')
            """
        )
        conn.executemany(
            """
            INSERT INTO aggregate_book_sources
                (aggregate_book_id, source_id, source_book_id, role, enabled)
            VALUES ('book-1', ?, ?, ?, ?)
            """,
            [
                ("official_src", "official_src:book", "primary", 1),
                ("source_a", "source_a:book", "candidate", 1),
                ("source_b", "source_b:book", "candidate", 0),
                ("qidian_com_web", "qidian_com_web:book", "candidate", 1),
            ],
        )
        conn.commit()
    return db_path


@pytest.mark.asyncio
async def test_scheduler_run_continuous_collection_pass_end_to_end_and_respects_disabled_flag(
    tmp_path, monkeypatch
):
    from app.services.aggregate_processor import AggregateProcessor
    from app.services.shared_book_scheduler import SharedBookScheduler
    from app.services.source_collector import SourceCollector

    db_path = _continuous_collection_fixture(tmp_path)
    preview_two = _insert_inventory_chapter(
        db_path, "book-1", 2, status="fallback", preview_only=1, content_length=120
    )
    preview_three = _insert_inventory_chapter(
        db_path, "book-1", 3, status="fallback", preview_only=1, content_length=120
    )
    _insert_inventory_chapter(db_path, "book-1", 1, status="processed", content_length=1200)
    for index in (2, 3):
        _seed_official_preview(db_path, "book-1", index)

    chapters = [
        {"rawChapterUrl": f"https://example.test/raw/{index}", "title": f"第{index}章"}
        for index in range(1, 4)
    ]
    toc_sources: list[str] = []

    async def fetch_toc(source_id, source_book_id):
        toc_sources.append(source_id)
        return {"chapters": chapters, "liveObserved": True}

    chapter_sources: list[str] = []

    def build_chapter_fetcher(source_id):
        async def fetch(entry):
            chapter_sources.append(source_id)
            index = int(str(entry["rawUrl"]).rsplit("/", 1)[-1])
            return {"content": _chapter_body(index), "isComplete": True}

        return fetch

    processor = AggregateProcessor(db_path)
    collector = SourceCollector(db_path=db_path, storage_root=tmp_path / "library")
    scheduler = SharedBookScheduler(
        processor=processor,
        lock_service=FakeLockService(),
        recovery_scanner=lambda: [],
        source_map_service=FakeSourceMapService(),
        enable_process_logging=False,
        source_collector=collector,
    )

    # 1. The switch is off by default so no test or read-only deployment opens
    #    upstream requests from the periodic loop.
    assert scheduler.enable_continuous_collection is False
    pass_calls: list[dict[str, object]] = []

    async def fake_pass(**kwargs):
        pass_calls.append(kwargs)
        return {}

    async def noop_periodic(**_kwargs):
        return {"processedBooks": 0, "dueBooks": 0, "manualBooks": 0}

    disabled_scheduler = SharedBookScheduler(
        processor=processor,
        lock_service=FakeLockService(),
        recovery_scanner=lambda: [],
        source_map_service=FakeSourceMapService(),
        enable_process_logging=False,
        source_collector=collector,
    )
    assert disabled_scheduler.enable_continuous_collection is False
    disabled_calls: list[dict[str, object]] = []

    async def disabled_pass(**kwargs):
        disabled_calls.append(kwargs)
        return {}

    monkeypatch.setattr(disabled_scheduler, "run_periodic_once", noop_periodic)
    monkeypatch.setattr(
        disabled_scheduler, "run_continuous_collection_pass", disabled_pass
    )
    stop_event = asyncio.Event()
    disabled_task = asyncio.create_task(
        disabled_scheduler.run_forever(stop_event, poll_seconds=0.01)
    )
    await asyncio.sleep(0.05)
    stop_event.set()
    await disabled_task
    assert disabled_calls == []

    enabled_scheduler = SharedBookScheduler(
        processor=processor,
        lock_service=FakeLockService(),
        recovery_scanner=lambda: [],
        source_map_service=FakeSourceMapService(),
        enable_process_logging=False,
        source_collector=collector,
    )
    enabled_scheduler.enable_continuous_collection = True
    enabled_calls: list[dict[str, object]] = []

    async def record_pass(**kwargs):
        enabled_calls.append(kwargs)
        return {}

    monkeypatch.setattr(enabled_scheduler, "run_periodic_once", noop_periodic)
    monkeypatch.setattr(
        enabled_scheduler, "run_continuous_collection_pass", record_pass
    )
    stop_event = asyncio.Event()
    enabled_task = asyncio.create_task(
        enabled_scheduler.run_forever(stop_event, poll_seconds=0.01)
    )
    await asyncio.sleep(0.05)
    stop_event.set()
    await enabled_task
    assert enabled_calls

    # 2. One explicit pass runs the whole closed loop.
    result = await scheduler.run_continuous_collection_pass(
        book_ids=["book-1"],
        force_catalog_sync=True,
        per_source_limit=6,
        fetch_toc=fetch_toc,
        fetch_chapter=build_chapter_fetcher,
    )

    assert result["processedBooks"] == 1
    # The primary mirror, the disabled source and the official plugin are all
    # skipped: only the third-party candidate is collected.
    assert toc_sources == ["source_a"]
    assert set(chapter_sources) == {"source_a"}
    assert result["catalogsSynced"] == 1
    assert result["chaptersCollected"] == 3
    assert result["versionsLinked"] == 2
    assert result["targetsApplied"] == 2
    entry = result["books"][0]
    assert entry["skipped"] is False
    assert [item["sourceId"] for item in entry["sources"]] == ["source_a"]

    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        bindings = [
            dict(row)
            for row in conn.execute(
                """
                SELECT target_chapter_id, source_id, match_basis, pending_generation
                FROM target_chapter_bindings
                WHERE aggregate_book_id = 'book-1'
                ORDER BY target_chapter_id ASC
                """
            )
        ]
        versions = conn.execute(
            "SELECT COUNT(*) FROM source_chapter_versions"
        ).fetchone()[0]
        entries = conn.execute(
            "SELECT COUNT(*) FROM source_catalog_entries"
        ).fetchone()[0]
    assert [row["target_chapter_id"] for row in bindings] == [
        preview_two,
        preview_three,
    ]
    assert all(row["match_basis"] == "collector_catalog_match" for row in bindings)
    assert all(row["pending_generation"] >= 1 for row in bindings)
    assert versions == 3
    assert entries == 3

    # The preview was replaced by the collected full body, not just relinked.
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        upgraded = {
            row["chapter_id"]: dict(row)
            for row in conn.execute(
                """
                SELECT chapter_id, preview_only, content_length, status
                FROM aggregate_chapter_tasks
                WHERE aggregate_book_id = 'book-1'
                """
            )
        }
    for chapter_id in (preview_two, preview_three):
        row = upgraded[chapter_id]
        assert int(row["preview_only"] or 0) == 0
        assert int(row["content_length"] or 0) > 200
        assert row["status"] in ("processed", "fallback")

    # 3. A busy lease skips the book instead of blocking the pass.
    busy_lock = FakeLockService()
    busy_lock.active.add("book-1")
    busy_scheduler = SharedBookScheduler(
        processor=processor,
        lock_service=busy_lock,
        recovery_scanner=lambda: [],
        source_map_service=FakeSourceMapService(),
        enable_process_logging=False,
        source_collector=collector,
    )
    busy = await busy_scheduler.run_continuous_collection_pass(book_ids=["book-1"])
    assert busy["processedBooks"] == 0
    assert busy["books"] == [
        {"bookId": "book-1", "skipped": True, "reason": "lock_busy"}
    ]
