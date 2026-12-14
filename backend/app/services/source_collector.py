"""Independent source-side collector for shared books.

The collector owns everything that used to be implicit inside the aggregator:
catalog persistence, chapter capture, recheck scheduling and budget accounting.
It never computes aggregation and never publishes a target chapter, so a book
can keep collecting while aggregation is disabled, offline or rebuilding.

Contract highlights (mirrors ``docs/architecture/aggregation-evolution-roadmap``
§4):

* catalog facts are stored per ``(aggregate_book_id, source_id, source_book_id)``
  and chapter identity comes from the source-side chapter id, never the target
  position;
* raw bodies are written to immutable hash-named files and reused when the same
  source text is observed again;
* a cached/stale upstream response never refreshes ``last_live_success_at`` and
  never clears a recheck deadline;
* incomplete bodies are kept for diagnostics only, and a previously confirmed
  full version is retained as ``best_full_version_id`` when a later body is
  shorter;
* disabled sources, paused/archived books and exhausted budgets issue no
  request at all.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Iterable

from app.services.shared_book_storage import SharedBookStorage

COLLECTOR_BUDGET_30M = 12
COLLECTOR_BUDGET_DAILY = 144
RECHECK_STEPS_MINUTES = (30, 120, 360, 1440, 4320, 10080)
MIN_COMPLETE_CHARS = 200
DEFAULT_PARSER_VERSION = "collector-v1"
COMPLETION_REVIEW_MAX_DAYS = 7
HISTORY_INVENTORY_MATCH_BASIS = "history_inventory"
HISTORY_INVENTORY_SOURCE_ID = "__local__"
HISTORY_INVENTORY_POLICY_VERSION = "history-inventory-v1"
COLLECTOR_LINK_MATCH_BASIS = "collector_catalog_match"
COLLECTOR_LINK_POLICY_VERSION = "collector-link-v1"

SYNC_STATUS_IDLE = "idle"
SYNC_STATUS_RUNNING = "running"
SYNC_STATUS_ERROR = "error"

ENTRY_UNCOLLECTED = "uncollected"
ENTRY_INCOMPLETE = "incomplete"
ENTRY_COLLECTED = "collected"
ENTRY_FAILED = "failed"
ENTRY_REVIEW_DUE = "review_due"

_ACTIVE_BOOK_STATUSES = {"active"}
_ERROR_PAGE_MARKERS = (
    "404 not found",
    "403 forbidden",
    "登录后",
    "请先登录",
    "访问验证",
    "cloudflare",
    "javascript is required",
    "just a moment",
)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _toc_ordinal_from_title(title: str) -> int | None:
    """Ordinal extractor shared with the production TOC matcher."""
    from app.services.toc_matcher import chapter_ordinal_from_title

    return chapter_ordinal_from_title(title)


def _format_time(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _parse_time(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M:%S.%f"):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _book_settings(raw: Any) -> dict[str, Any]:
    text = str(raw or "").strip()
    if not text:
        return {}
    try:
        value = json.loads(text)
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _stable_spread_seconds(seed_parts: Iterable[str], *, spread_seconds: int) -> int:
    if spread_seconds <= 0:
        return 0
    seed = "|".join(str(part or "") for part in seed_parts)
    digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()
    return int(digest[:12], 16) % spread_seconds


def recheck_delay_minutes(failure_count: int) -> int:
    """Backoff step for one incomplete/failed source chapter.

    The last step repeats forever: a long-lived incomplete chapter is never
   注销 just because the retry budget was consumed.
    """
    index = max(0, min(int(failure_count or 0), len(RECHECK_STEPS_MINUTES) - 1))
    return RECHECK_STEPS_MINUTES[index]


def stable_jitter_seconds(
    *, source_book_id: str, source_chapter_id: str, attempt: int
) -> int:
    """Deterministic ±10% jitter so retries do not stampede one site."""
    seed = f"{source_book_id}:{source_chapter_id}:{int(attempt)}"
    digest = hashlib.sha256(seed.encode("utf-8")).digest()
    ratio = (digest[0] / 255.0) * 0.2 - 0.1
    base = recheck_delay_minutes(attempt) * 60
    return int(base * ratio)


class SourceCollector:
    """Persist source-side catalog, bodies and recheck state."""

    def __init__(
        self,
        *,
        db_path: str | Path | None = None,
        storage: SharedBookStorage | None = None,
        storage_root: str | Path | None = None,
        catalog: Any | None = None,
        budget_30m: int = COLLECTOR_BUDGET_30M,
        budget_daily: int = COLLECTOR_BUDGET_DAILY,
        conn_factory: Callable[[], sqlite3.Connection] | None = None,
    ) -> None:
        self._db_path = Path(db_path) if db_path is not None else None
        self._storage = storage
        self._storage_root = Path(storage_root) if storage_root is not None else None
        self._catalog = catalog
        self._budget_30m = max(1, int(budget_30m))
        self._budget_daily = max(1, int(budget_daily))
        self._conn_factory = conn_factory

    # ------------------------------------------------------------------
    # Connections and storage
    # ------------------------------------------------------------------

    @property
    def db_path(self) -> Path:
        if self._db_path is not None:
            return self._db_path
        from app.config import DB_PATH as configured

        return Path(configured)

    def _conn(self) -> sqlite3.Connection:
        if self._conn_factory is not None:
            return self._conn_factory()
        from app.storage.db import ensure_database_initialized

        path = self.db_path
        ensure_database_initialized(path)
        return sqlite3.connect(path)

    @property
    def storage(self) -> SharedBookStorage:
        if self._storage is None:
            root = self._storage_root
            if root is None:
                root = self.db_path.parent / "library"
            self._storage = SharedBookStorage(root=root)
        return self._storage

    def _version_dir(self, *, book_name: str, author: str, source_id: str) -> Path:
        base = self.storage.shared_book_dir(book_name=book_name, author=author)
        return base / "_source_versions" / _safe_segment(source_id)

    # ------------------------------------------------------------------
    # Guards
    # ------------------------------------------------------------------

    def _book_guard(
        self,
        conn: sqlite3.Connection,
        aggregate_book_id: str,
        *,
        now: datetime | None = None,
    ) -> tuple[str, str, str]:
        """Return ``(blocked_reason, book_name, book_author)``."""
        row = conn.execute(
            """
            SELECT status, name, author, book_status, settings_json
            FROM aggregate_book_tasks
            WHERE aggregate_book_id = ?
            """,
            (aggregate_book_id,),
        ).fetchone()
        if row is None:
            return "book_not_found", "", ""
        status = str(row[0] or "").strip().lower()
        if status and status not in _ACTIVE_BOOK_STATUSES:
            return "book_inactive", str(row[1] or ""), str(row[2] or "")
        book_status = str(row[3] or "").strip().lower()
        if book_status == "completed":
            settings = _book_settings(row[4])
            deadline = _parse_time(settings.get("completionReviewDeadlineAt", ""))
            if deadline is not None and (now or _utc_now()) >= deadline:
                return "completion_window_expired", str(row[1] or ""), str(row[2] or "")
        return "", str(row[1] or ""), str(row[2] or "")

    # ------------------------------------------------------------------
    # Offline inventory and completion freeze
    # ------------------------------------------------------------------

    def backfill_due_schedules(
        self,
        aggregate_book_id: str | None = None,
        *,
        now: datetime | None = None,
        max_spread_minutes: int = 360,
    ) -> dict[str, Any]:
        """Give already-observed inputs a local due time and review generation.

        The first offline inventory must not wait for a fresh live request:
        catalog entries captured before scheduling existed get a staggered local
        deadline, and target chapters that never produced a published full body
        get a ``history_inventory`` binding so the local aggregator can review
        them from bodies that are already on disk. ``preview_retry_count`` stays
        untouched: this inventory is not a network retry.
        """
        current = now or _utc_now()
        spread_seconds = max(0, int(max_spread_minutes or 0)) * 60
        only_book = str(aggregate_book_id or "").strip()
        with self._conn() as conn:
            if only_book:
                books = conn.execute(
                    """
                    SELECT aggregate_book_id, book_status, settings_json
                    FROM aggregate_book_tasks
                    WHERE aggregate_book_id = ? AND status = 'active'
                    """,
                    (only_book,),
                ).fetchall()
            else:
                books = conn.execute(
                    """
                    SELECT aggregate_book_id, book_status, settings_json
                    FROM aggregate_book_tasks
                    WHERE status = 'active'
                    ORDER BY aggregate_book_id ASC
                    """
                ).fetchall()

            stamp = _format_time(current)
            scheduled_entries = 0
            queued_targets = 0
            books_report: list[dict[str, Any]] = []
            for book_row in books:
                book_id = str(book_row[0] or "")
                if not book_id:
                    continue
                settings = _book_settings(book_row[2])
                if str(book_row[1] or "").strip().lower() == "completed":
                    deadline = _parse_time(
                        settings.get("completionReviewDeadlineAt", "")
                    )
                    if deadline is not None and current >= deadline:
                        continue

                entries = conn.execute(
                    """
                    SELECT source_id, source_book_id, source_chapter_id
                    FROM source_catalog_entries
                    WHERE aggregate_book_id = ?
                      AND collect_status IN ('uncollected', 'incomplete', 'failed')
                      AND (next_recheck_at IS NULL OR next_recheck_at = '')
                    ORDER BY source_id ASC, source_book_id ASC, raw_order ASC
                    """,
                    (book_id,),
                ).fetchall()
                book_scheduled = 0
                for source_id, source_book_id, source_chapter_id in entries:
                    offset = _stable_spread_seconds(
                        (
                            book_id,
                            str(source_id or ""),
                            str(source_book_id or ""),
                            str(source_chapter_id or ""),
                        ),
                        spread_seconds=spread_seconds,
                    )
                    conn.execute(
                        """
                        UPDATE source_catalog_entries
                        SET next_recheck_at = ?, updated_at = ?
                        WHERE aggregate_book_id = ? AND source_id = ?
                          AND source_book_id = ? AND source_chapter_id = ?
                        """,
                        (
                            _format_time(current + timedelta(seconds=offset)),
                            stamp,
                            book_id,
                            str(source_id or ""),
                            str(source_book_id or ""),
                            str(source_chapter_id or ""),
                        ),
                    )
                    book_scheduled += 1
                scheduled_entries += book_scheduled

                chapter_rows = conn.execute(
                    """
                    SELECT chapter_id
                    FROM aggregate_chapter_tasks
                    WHERE aggregate_book_id = ? AND chapter_index > 0
                      AND COALESCE(manual_supplement, 0) = 0
                      AND NOT (
                          status IN ('processed', 'fallback')
                          AND COALESCE(preview_only, 0) = 0
                          AND COALESCE(content_length, 0) > 0
                      )
                    ORDER BY chapter_index ASC
                    """,
                    (book_id,),
                ).fetchall()
                book_queued = 0
                for (target_chapter_id,) in chapter_rows:
                    target = str(target_chapter_id or "")
                    if not target:
                        continue
                    state = conn.execute(
                        """
                        SELECT
                            COALESCE(MAX(pending_generation), 0),
                            COALESCE(MAX(processed_generation), 0),
                            MAX(
                                CASE
                                    WHEN COALESCE(pending_generation, 0)
                                         > COALESCE(processed_generation, 0)
                                    THEN 1 ELSE 0
                                END
                            )
                        FROM target_chapter_bindings
                        WHERE aggregate_book_id = ? AND target_chapter_id = ?
                        """,
                        (book_id, target),
                    ).fetchone()
                    max_pending = int((state or (0, 0, 0))[0] or 0)
                    max_processed = int((state or (0, 0, 0))[1] or 0)
                    has_pending = int((state or (0, 0, 0))[2] or 0)
                    if has_pending:
                        continue
                    conn.execute(
                        """
                        INSERT INTO target_chapter_bindings (
                            aggregate_book_id, target_chapter_id, source_id,
                            source_book_id, source_chapter_id, source_version_id,
                            anchor_version, match_basis, confidence,
                            policy_version, pending_generation,
                            processed_generation, status, reject_reason,
                            updated_at
                        ) VALUES (?, ?, ?, '', ?, '', '', ?, 0.0, ?, ?, 0,
                                  'pending', '', ?)
                        ON CONFLICT(
                            aggregate_book_id, target_chapter_id, source_id,
                            source_book_id, source_chapter_id
                        ) DO UPDATE SET
                            pending_generation = excluded.pending_generation,
                            match_basis = excluded.match_basis,
                            confidence = excluded.confidence,
                            policy_version = excluded.policy_version,
                            status = excluded.status,
                            reject_reason = excluded.reject_reason,
                            updated_at = excluded.updated_at
                        """,
                        (
                            book_id,
                            target,
                            HISTORY_INVENTORY_SOURCE_ID,
                            target,
                            HISTORY_INVENTORY_MATCH_BASIS,
                            HISTORY_INVENTORY_POLICY_VERSION,
                            max(max_pending, max_processed) + 1,
                            stamp,
                        ),
                    )
                    book_queued += 1
                queued_targets += book_queued
                books_report.append(
                    {
                        "bookId": book_id,
                        "scheduledEntries": book_scheduled,
                        "queuedReviewTargets": book_queued,
                    }
                )
            conn.commit()
        return {
            "scheduledEntries": scheduled_entries,
            "queuedReviewTargets": queued_targets,
            "books": books_report,
        }

    def freeze_completed_book_window(
        self, aggregate_book_id: str, *, now: datetime | None = None
    ) -> dict[str, Any]:
        """Freeze the seven-day completion review window (idempotent).

        A completed book keeps a bounded review window: the unresolved target
        chapters observed at freeze time stay reviewable, and a second call
        never extends the deadline.
        """
        current = now or _utc_now()
        book_id = str(aggregate_book_id or "").strip()
        if not book_id:
            return {
                "bookId": "",
                "frozen": False,
                "reason": "missing_book_id",
                "expired": False,
            }
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT status, book_status, settings_json
                FROM aggregate_book_tasks
                WHERE aggregate_book_id = ?
                """,
                (book_id,),
            ).fetchone()
            if row is None:
                return {
                    "bookId": book_id,
                    "frozen": False,
                    "reason": "book_not_found",
                    "expired": False,
                }
            status = str(row[0] or "").strip().lower()
            book_status = str(row[1] or "").strip().lower()
            settings = _book_settings(row[2])
            if book_status != "completed":
                return {
                    "bookId": book_id,
                    "frozen": False,
                    "reason": "book_not_completed",
                    "expired": False,
                }
            if status != "active":
                return {
                    "bookId": book_id,
                    "frozen": False,
                    "reason": "book_inactive",
                    "expired": False,
                }
            deadline = _parse_time(settings.get("completionReviewDeadlineAt", ""))
            deadline_existed = deadline is not None
            freeze_at = str(settings.get("completionReviewFreezeAt") or "")
            if deadline is None:
                freeze_at = _format_time(current)
                deadline = current + timedelta(days=COMPLETION_REVIEW_MAX_DAYS)
                settings["completionReviewFreezeAt"] = freeze_at
                settings["completionReviewDeadlineAt"] = _format_time(deadline)
            rows = conn.execute(
                """
                SELECT chapter_id
                FROM aggregate_chapter_tasks
                WHERE aggregate_book_id = ? AND chapter_index > 0
                  AND COALESCE(manual_supplement, 0) = 0
                  AND NOT (
                      status IN ('processed', 'fallback')
                      AND COALESCE(preview_only, 0) = 0
                      AND COALESCE(content_length, 0) > 0
                  )
                ORDER BY chapter_index ASC
                """,
                (book_id,),
            ).fetchall()
            unresolved = {str(item[0] or "") for item in rows if str(item[0] or "")}
            raw_existing = settings.get("completionFrozenChapterIds")
            existing = (
                {str(item) for item in raw_existing if str(item)}
                if isinstance(raw_existing, list)
                else set()
            )
            if deadline_existed and isinstance(raw_existing, list):
                # A second freeze is a no-op for the scope: the chapter list and
                # the deadline are both frozen at the first call.
                frozen_ids = sorted(existing)
            else:
                frozen_ids = sorted(existing | unresolved)
            settings["completionFrozenChapterIds"] = frozen_ids
            conn.execute(
                """
                UPDATE aggregate_book_tasks
                SET settings_json = ?, updated_at = ?
                WHERE aggregate_book_id = ?
                """,
                (json.dumps(settings, ensure_ascii=False), _format_time(current), book_id),
            )
            conn.commit()
        return {
            "bookId": book_id,
            "frozen": True,
            "freezeAt": freeze_at,
            "deadlineAt": str(settings.get("completionReviewDeadlineAt") or ""),
            "frozenChapterCount": len(frozen_ids),
            "unresolvedChapterCount": len(unresolved),
            "expired": bool(deadline is not None and current >= deadline),
        }

    def _source_guard(
        self,
        conn: sqlite3.Connection,
        *,
        aggregate_book_id: str,
        source_id: str,
        source_book_id: str,
    ) -> str:
        row = conn.execute(
            """
            SELECT enabled, source_book_id
            FROM aggregate_book_sources
            WHERE aggregate_book_id = ? AND source_id = ?
              AND (source_book_id = ? OR ? = '')
            ORDER BY CASE role WHEN 'primary' THEN 0 ELSE 1 END
            LIMIT 1
            """,
            (aggregate_book_id, source_id, source_book_id, source_book_id),
        ).fetchone()
        if row is None:
            # No explicit mapping: the caller supplied the identity, allow it.
            return ""
        if not int(row[0] or 0):
            return "source_disabled"
        mapped = str(row[1] or "").strip()
        if mapped and source_book_id and mapped != source_book_id:
            return "source_identity_changed"
        return ""

    # ------------------------------------------------------------------
    # Budget
    # ------------------------------------------------------------------

    def _budget_windows(self, now: datetime) -> list[tuple[str, str, int]]:
        bucket_30m = now.replace(
            minute=(now.minute // 30) * 30, second=0, microsecond=0
        )
        return [
            ("30m", bucket_30m.strftime("%Y-%m-%d %H:%M:%S"), self._budget_30m),
            ("daily", now.strftime("%Y-%m-%d"), self._budget_daily),
        ]

    def _budget_available(
        self,
        conn: sqlite3.Connection,
        *,
        aggregate_book_id: str,
        source_id: str,
        now: datetime,
    ) -> bool:
        for window_type, window_key, limit in self._budget_windows(now):
            row = conn.execute(
                """
                SELECT request_count FROM collector_budget_usage
                WHERE aggregate_book_id = ? AND source_id = ?
                  AND window_type = ? AND window_key = ?
                """,
                (aggregate_book_id, source_id, window_type, window_key),
            ).fetchone()
            if row is not None and int(row[0] or 0) >= limit:
                return False
        return True

    def _consume_budget(
        self,
        conn: sqlite3.Connection,
        *,
        aggregate_book_id: str,
        source_id: str,
        now: datetime,
    ) -> bool:
        if not self._budget_available(
            conn,
            aggregate_book_id=aggregate_book_id,
            source_id=source_id,
            now=now,
        ):
            return False
        stamp = _format_time(now)
        for window_type, window_key, _limit in self._budget_windows(now):
            conn.execute(
                """
                INSERT INTO collector_budget_usage
                    (aggregate_book_id, source_id, window_type, window_key,
                     request_count, updated_at)
                VALUES (?, ?, ?, ?, 1, ?)
                ON CONFLICT(aggregate_book_id, source_id, window_type, window_key)
                DO UPDATE SET request_count = request_count + 1,
                              updated_at = excluded.updated_at
                """,
                (aggregate_book_id, source_id, window_type, window_key, stamp),
            )
        return True

    # ------------------------------------------------------------------
    # Sync state
    # ------------------------------------------------------------------

    def _load_sync_state(
        self,
        conn: sqlite3.Connection,
        *,
        aggregate_book_id: str,
        source_id: str,
        source_book_id: str,
    ) -> dict[str, Any]:
        row = conn.execute(
            """
            SELECT mapping_generation, catalog_version, last_live_success_at,
                   last_attempt_at, next_catalog_check_at, history_cursor,
                   pending_count, status, last_error
            FROM source_sync_states
            WHERE aggregate_book_id = ? AND source_id = ? AND source_book_id = ?
            """,
            (aggregate_book_id, source_id, source_book_id),
        ).fetchone()
        if row is None:
            conn.execute(
                """
                INSERT OR IGNORE INTO source_sync_states
                    (aggregate_book_id, source_id, source_book_id, status, updated_at)
                VALUES (?, ?, ?, 'idle', ?)
                """,
                (
                    aggregate_book_id,
                    source_id,
                    source_book_id,
                    _format_time(_utc_now()),
                ),
            )
            return {
                "mappingGeneration": 1,
                "catalogVersion": 0,
                "lastLiveSuccessAt": "",
                "lastAttemptAt": "",
                "nextCatalogCheckAt": "",
                "historyCursor": 0,
                "pendingCount": 0,
                "status": SYNC_STATUS_IDLE,
                "lastError": "",
            }
        return {
            "mappingGeneration": int(row[0] or 1),
            "catalogVersion": int(row[1] or 0),
            "lastLiveSuccessAt": str(row[2] or ""),
            "lastAttemptAt": str(row[3] or ""),
            "nextCatalogCheckAt": str(row[4] or ""),
            "historyCursor": int(row[5] or 0),
            "pendingCount": int(row[6] or 0),
            "status": str(row[7] or SYNC_STATUS_IDLE),
            "lastError": str(row[8] or ""),
        }

    # ------------------------------------------------------------------
    # Catalog
    # ------------------------------------------------------------------

    def sync_catalog(
        self,
        *,
        aggregate_book_id: str,
        source_id: str,
        source_book_id: str,
        chapters: Iterable[dict[str, Any]],
        catalog_check_minutes: int = 60,
        live_observed: bool = True,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Persist one observed source catalog without touching publication.

        ``live_observed=False`` means the TOC came from an expired cache: the
        entries are still stored, but the real-network success time and the
        next check deadline are not refreshed.
        """
        items = [chapter for chapter in chapters if isinstance(chapter, dict)]
        if not items:
            return {"ok": False, "reason": "empty_catalog", "discovered": 0}
        now = now or _utc_now()
        with self._conn() as conn:
            blocked, _name, _author = self._book_guard(
                conn, aggregate_book_id, now=now
            )
            if blocked:
                return {"ok": False, "reason": blocked, "discovered": 0}
            guard = self._source_guard(
                conn,
                aggregate_book_id=aggregate_book_id,
                source_id=source_id,
                source_book_id=source_book_id,
            )
            if guard:
                return {"ok": False, "reason": guard, "discovered": 0}

            state = self._load_sync_state(
                conn,
                aggregate_book_id=aggregate_book_id,
                source_id=source_id,
                source_book_id=source_book_id,
            )
            catalog_version = state["catalogVersion"] + 1
            stamp = _format_time(now)
            stored = 0
            unverified = 0
            for order, chapter in enumerate(items, start=1):
                # A plugin catalog exposes the raw chapter URL as
                # ``rawChapterUrl``; ``chapterUrl`` has already been rewritten
                # to an ``/api/legado/chapter/...`` link by the catalog layer and
                # is therefore the wrong fetch target.
                raw_url = str(
                    chapter.get("rawChapterUrl")
                    or chapter.get("chapterUrl")
                    or chapter.get("url")
                    or ""
                ).strip()
                raw_id = str(
                    chapter.get("chapterId")
                    or chapter.get("sourceChapterId")
                    or ""
                ).strip()
                if not raw_id and raw_url:
                    from app.source_plugins.id_codec import encode_chapter_id

                    raw_id = encode_chapter_id(source_id, raw_url)
                if not raw_id:
                    raw_id = f"unverified:{order}"
                stable = bool(raw_url) and not raw_id.startswith("unverified:")
                if not stable:
                    unverified += 1
                conn.execute(
                    """
                    INSERT INTO source_catalog_entries
                        (aggregate_book_id, source_id, source_book_id,
                         source_chapter_id, raw_order, title, volume_title, raw_url,
                         stable_id_verified, last_seen_generation, collect_status,
                         updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'uncollected', ?)
                    ON CONFLICT(
                        aggregate_book_id, source_id, source_book_id, source_chapter_id
                    ) DO UPDATE SET
                        raw_order = excluded.raw_order,
                        title = excluded.title,
                        volume_title = excluded.volume_title,
                        raw_url = excluded.raw_url,
                        stable_id_verified = excluded.stable_id_verified,
                        last_seen_generation = excluded.last_seen_generation,
                        updated_at = excluded.updated_at
                    """,
                    (
                        aggregate_book_id,
                        source_id,
                        source_book_id,
                        raw_id,
                        order,
                        str(chapter.get("title") or ""),
                        str(
                            chapter.get("volumeName")
                            or (chapter.get("extra") or {}).get("volumeName")
                            or ""
                        ),
                        raw_url,
                        1 if stable else 0,
                        catalog_version,
                        stamp,
                    ),
                )
                stored += 1

            next_check = ""
            last_live = state["lastLiveSuccessAt"]
            if live_observed:
                last_live = stamp
                next_check = _format_time(now + timedelta(minutes=catalog_check_minutes))
            else:
                next_check = state["nextCatalogCheckAt"] or _format_time(
                    now + timedelta(minutes=catalog_check_minutes)
                )
            pending = conn.execute(
                """
                SELECT COUNT(*) FROM source_catalog_entries
                WHERE aggregate_book_id = ? AND source_id = ? AND source_book_id = ?
                  AND collect_status IN ('uncollected', 'incomplete', 'failed', 'review_due')
                """,
                (aggregate_book_id, source_id, source_book_id),
            ).fetchone()[0]
            conn.execute(
                """
                UPDATE source_sync_states
                SET catalog_version = ?, last_live_success_at = ?,
                    last_attempt_at = ?, next_catalog_check_at = ?,
                    pending_count = ?, status = 'idle', last_error = '', updated_at = ?
                WHERE aggregate_book_id = ? AND source_id = ? AND source_book_id = ?
                """,
                (
                    catalog_version,
                    last_live,
                    stamp,
                    next_check,
                    int(pending or 0),
                    stamp,
                    aggregate_book_id,
                    source_id,
                    source_book_id,
                ),
            )
            conn.commit()
        return {
            "ok": True,
            "discovered": stored,
            "catalogVersion": catalog_version,
            "unverifiedEntries": unverified,
            "liveObserved": bool(live_observed),
            "nextCatalogCheckAt": next_check,
            "pendingCount": int(pending or 0),
        }

    # ------------------------------------------------------------------
    # Chapter collection
    # ------------------------------------------------------------------

    async def sync_catalog_if_due(
        self,
        *,
        aggregate_book_id: str,
        source_id: str,
        source_book_id: str,
        fetch_toc: Callable[[str, str], Awaitable[dict[str, Any]]],
        catalog_check_minutes: int = 360,
        force: bool = False,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Refresh one source catalog only when its own deadline has passed.

        The guards run before ``fetch_toc`` so a paused book, a disabled source
        or a re-pointed identity issues no request at all. ``fetch_toc``
        receives ``(source_id, source_book_id)`` and returns
        ``{"chapters": [...], "liveObserved": bool, "error": str}``.
        """
        current = now or _utc_now()
        interval = max(1, int(catalog_check_minutes or 360))
        with self._conn() as conn:
            blocked, _name, _author = self._book_guard(
                conn, aggregate_book_id, now=current
            )
            if blocked:
                return {"ok": False, "skipped": True, "reason": blocked}
            guard = self._source_guard(
                conn,
                aggregate_book_id=aggregate_book_id,
                source_id=source_id,
                source_book_id=source_book_id,
            )
            if guard:
                return {"ok": False, "skipped": True, "reason": guard}
            state = self._load_sync_state(
                conn,
                aggregate_book_id=aggregate_book_id,
                source_id=source_id,
                source_book_id=source_book_id,
            )
            conn.commit()
        next_check = _parse_time(state.get("nextCatalogCheckAt", ""))
        if not force and int(state.get("catalogVersion") or 0) > 0 and next_check is not None:
            if next_check > current:
                return {
                    "ok": True,
                    "skipped": True,
                    "reason": "catalog_fresh",
                    "nextCatalogCheckAt": state.get("nextCatalogCheckAt", ""),
                }

        try:
            response = await fetch_toc(source_id, source_book_id)
        except Exception as exc:  # noqa: BLE001 - recorded as a sync error
            response = {"chapters": [], "error": str(exc)}
        payload = response if isinstance(response, dict) else {}
        chapters = [
            chapter
            for chapter in (payload.get("chapters") or [])
            if isinstance(chapter, dict)
        ]
        error = str(payload.get("error") or "").strip()
        if chapters and not error:
            synced = self.sync_catalog(
                aggregate_book_id=aggregate_book_id,
                source_id=source_id,
                source_book_id=source_book_id,
                chapters=chapters,
                catalog_check_minutes=interval,
                live_observed=bool(payload.get("liveObserved", True)),
                now=current,
            )
            return {**synced, "skipped": False}

        reason = error or "empty_catalog"
        stamp = _format_time(current)
        retry_minutes = min(interval, 60)
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE source_sync_states
                SET last_attempt_at = ?, next_catalog_check_at = ?,
                    status = 'error', last_error = ?, updated_at = ?
                WHERE aggregate_book_id = ? AND source_id = ? AND source_book_id = ?
                """,
                (
                    stamp,
                    _format_time(current + timedelta(minutes=retry_minutes)),
                    reason,
                    stamp,
                    aggregate_book_id,
                    source_id,
                    source_book_id,
                ),
            )
            conn.commit()
        return {
            "ok": False,
            "skipped": False,
            "reason": reason,
            "catalogCheckMinutes": retry_minutes,
        }

    def due_entries(
        self,
        *,
        aggregate_book_id: str,
        source_id: str,
        source_book_id: str,
        limit: int = 8,
        now: datetime | None = None,
        prioritize_unresolved: bool = False,
    ) -> list[dict[str, Any]]:
        """Return the source entries the collector may fetch now.

        ``prioritize_unresolved=False`` keeps the historical ordering
        (``collect_status`` then ``raw_order ASC``). ``True`` first spends the
        window on catalog rows that match a still-unresolved target chapter of
        the book, newest gap first, because a long standing book otherwise
        drains its whole budget on the first few hundred rows and the tail gap
        is never reached.
        """
        current = now or _utc_now()
        stamp = _format_time(current)
        limit_value = max(1, int(limit))
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT source_chapter_id, raw_order, title, raw_url, collect_status,
                       failure_count, latest_version_id, best_full_version_id
                FROM source_catalog_entries
                WHERE aggregate_book_id = ? AND source_id = ? AND source_book_id = ?
                  AND stable_id_verified = 1
                  AND raw_url <> ''
                  AND (next_recheck_at IS NULL OR next_recheck_at <= ?)
                  AND collect_status IN
                      ('uncollected', 'incomplete', 'failed', 'review_due')
                ORDER BY
                    CASE collect_status
                        WHEN 'uncollected' THEN 0
                        WHEN 'incomplete' THEN 1
                        WHEN 'review_due' THEN 2
                        ELSE 3
                    END,
                    raw_order ASC
                """,
                (aggregate_book_id, source_id, source_book_id, stamp),
            ).fetchall()
            if prioritize_unresolved:
                rows = self._prioritize_due_rows(
                    conn,
                    aggregate_book_id=aggregate_book_id,
                    source_id=source_id,
                    source_book_id=source_book_id,
                    rows=rows,
                    limit=limit_value,
                )
            else:
                rows = rows[:limit_value]
        return [
            {
                "sourceChapterId": str(row[0] or ""),
                "rawOrder": int(row[1] or 0),
                "title": str(row[2] or ""),
                "rawUrl": str(row[3] or ""),
                "collectStatus": str(row[4] or ENTRY_UNCOLLECTED),
                "failureCount": int(row[5] or 0),
                "latestVersionId": str(row[6] or ""),
                "bestFullVersionId": str(row[7] or ""),
            }
            for row in rows
        ]

    def _prioritize_due_rows(
        self,
        conn: sqlite3.Connection,
        *,
        aggregate_book_id: str,
        source_id: str,
        source_book_id: str,
        rows: list[tuple[Any, ...]],
        limit: int,
    ) -> list[tuple[Any, ...]]:
        """Put catalog rows that close a real target gap first.

        Matching is best-effort: any failure or an unmatched target silently
        falls back to the historical ordering so a catalog shape the matcher
        does not understand can never stop collection.
        """
        if not rows:
            return []
        targets = self._unresolved_target_rows(conn, aggregate_book_id, limit=400)
        if not targets:
            return rows[:limit]
        catalog_rows = conn.execute(
            """
            SELECT source_chapter_id, raw_order, title
            FROM source_catalog_entries
            WHERE aggregate_book_id = ? AND source_id = ? AND source_book_id = ?
            ORDER BY raw_order ASC
            """,
            (aggregate_book_id, source_id, source_book_id),
        ).fetchall()
        if not catalog_rows:
            return rows[:limit]
        catalog = [
            {
                "index": int(item[1] or 0),
                "title": str(item[2] or ""),
                "sourceChapterId": str(item[0] or ""),
            }
            for item in catalog_rows
        ]
        priority_ids: set[str] = set()
        try:
            from app.services.toc_matcher import build_toc_index, match_toc_entries

            toc_index = build_toc_index(
                catalog, ordinal_extractor=_toc_ordinal_from_title
            )
            for chapter_index, _chapter_id, title in targets:
                matches = match_toc_entries(
                    cand_chapters=catalog,
                    target_index=int(chapter_index or 0),
                    target_title=str(title or ""),
                    max_matches=1,
                    toc_index=toc_index,
                )
                if len(matches) == 1:
                    matched_id = str(matches[0].get("sourceChapterId") or "")
                    if matched_id:
                        priority_ids.add(matched_id)
        except Exception:  # pragma: no cover - defensive, never blocks collection
            return rows[:limit]
        due_ids = {str(row[0] or "") for row in rows}
        priority_ids &= due_ids
        if not priority_ids:
            return rows[:limit]
        rank = {
            ENTRY_UNCOLLECTED: 0,
            ENTRY_INCOMPLETE: 1,
            ENTRY_REVIEW_DUE: 2,
            ENTRY_FAILED: 3,
        }
        priority_rows = [row for row in rows if str(row[0] or "") in priority_ids]
        priority_rows.sort(
            key=lambda row: (rank.get(str(row[4] or ""), 9), -int(row[1] or 0))
        )
        rest_rows = [row for row in rows if str(row[0] or "") not in priority_ids]
        return (priority_rows + rest_rows)[:limit]

    def _unresolved_target_rows(
        self,
        conn: sqlite3.Connection,
        aggregate_book_id: str,
        *,
        limit: int = 1000,
    ) -> list[tuple[int, str, str]]:
        """Unresolved, non-manual targets newest-first, conflicts excluded."""
        rows = conn.execute(
            """
            SELECT t.chapter_index, t.chapter_id, t.title
            FROM aggregate_chapter_tasks t
            WHERE t.aggregate_book_id = ? AND t.chapter_index > 0
              AND COALESCE(t.manual_supplement, 0) = 0
              AND NOT (
                  t.status IN ('processed', 'fallback')
                  AND COALESCE(t.preview_only, 0) = 0
                  AND COALESCE(t.content_length, 0) > 0
              )
              AND NOT EXISTS (
                  SELECT 1 FROM aggregate_chapter_tasks c
                  WHERE c.aggregate_book_id = t.aggregate_book_id
                    AND c.chapter_index = t.chapter_index
                    AND c.chapter_id <> t.chapter_id
              )
            ORDER BY t.chapter_index DESC
            LIMIT ?
            """,
            (aggregate_book_id, max(1, int(limit))),
        ).fetchall()
        return [
            (int(row[0] or 0), str(row[1] or ""), str(row[2] or "")) for row in rows
        ]

    async def collect_due(
        self,
        *,
        aggregate_book_id: str,
        source_id: str,
        source_book_id: str,
        fetch_chapter: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]],
        limit: int = 8,
        now: datetime | None = None,
        prioritize_unresolved: bool = False,
    ) -> dict[str, Any]:
        """Collect due source chapters through ``fetch_chapter``.

        ``fetch_chapter`` receives one due-entry dict and must return
        ``{"content": str, "title"?: str, "freshness"?: "live"|"cached",
        "isComplete"?: bool, "paginationEndReason"?: str, "error"?: str}``.
        """
        current = now or _utc_now()
        with self._conn() as conn:
            blocked, book_name, book_author = self._book_guard(
                conn, aggregate_book_id, now=current
            )
            if blocked:
                return {"ok": False, "reason": blocked, "collected": 0, "attempted": 0}
            guard = self._source_guard(
                conn,
                aggregate_book_id=aggregate_book_id,
                source_id=source_id,
                source_book_id=source_book_id,
            )
            if guard:
                return {"ok": False, "reason": guard, "collected": 0, "attempted": 0}
            if not self._budget_available(
                conn,
                aggregate_book_id=aggregate_book_id,
                source_id=source_id,
                now=current,
            ):
                return {
                    "ok": False,
                    "reason": "budget_exhausted",
                    "collected": 0,
                    "attempted": 0,
                }

        entries = self.due_entries(
            aggregate_book_id=aggregate_book_id,
            source_id=source_id,
            source_book_id=source_book_id,
            limit=limit,
            now=current,
            prioritize_unresolved=prioritize_unresolved,
        )
        if not entries:
            return {"ok": True, "reason": "", "collected": 0, "attempted": 0}

        attempted = 0
        collected = 0
        failed = 0
        budget_reached = False
        last_order = 0
        for entry in entries:
            with self._conn() as conn:
                if not self._consume_budget(
                    conn,
                    aggregate_book_id=aggregate_book_id,
                    source_id=source_id,
                    now=current,
                ):
                    conn.commit()
                    budget_reached = True
                    break
                conn.commit()
            attempted += 1
            last_order = int(entry["rawOrder"] or 0)
            try:
                response = await fetch_chapter(entry)
            except Exception as exc:  # noqa: BLE001 - failure feeds backoff only
                response = {"error": str(exc)}
            outcome = self._persist_result(
                aggregate_book_id=aggregate_book_id,
                source_id=source_id,
                source_book_id=source_book_id,
                book_name=book_name,
                book_author=book_author,
                entry=entry,
                response=response if isinstance(response, dict) else {},
                now=current,
            )
            if outcome.get("collected"):
                collected += 1
            else:
                failed += 1

        with self._conn() as conn:
            stamp = _format_time(current)
            conn.execute(
                """
                UPDATE source_sync_states
                SET last_attempt_at = ?, history_cursor = ?, updated_at = ?
                WHERE aggregate_book_id = ? AND source_id = ? AND source_book_id = ?
                """,
                (
                    stamp,
                    last_order,
                    stamp,
                    aggregate_book_id,
                    source_id,
                    source_book_id,
                ),
            )
            pending = conn.execute(
                """
                SELECT COUNT(*) FROM source_catalog_entries
                WHERE aggregate_book_id = ? AND source_id = ? AND source_book_id = ?
                  AND collect_status IN ('uncollected', 'incomplete', 'failed', 'review_due')
                """,
                (aggregate_book_id, source_id, source_book_id),
            ).fetchone()[0]
            conn.execute(
                """
                UPDATE source_sync_states
                SET pending_count = ?, updated_at = ?
                WHERE aggregate_book_id = ? AND source_id = ? AND source_book_id = ?
                """,
                (
                    int(pending or 0),
                    stamp,
                    aggregate_book_id,
                    source_id,
                    source_book_id,
                ),
            )
            conn.commit()
        return {
            "ok": True,
            "reason": "budget_exhausted" if budget_reached else "",
            "collected": collected,
            "failed": failed,
            "attempted": attempted,
            "pendingCount": int(pending or 0),
        }

    def link_collected_versions_to_targets(
        self, aggregate_book_id: str, *, now: datetime | None = None
    ) -> dict[str, Any]:
        """Bind collected full bodies to the target chapters they resolve.

        This is the bridge the background loop was missing: the collector used
        to write catalog entries and versions that nothing ever read, so the
        local aggregator only ever saw the legacy snapshot table. Every binding
        here points at an already stored version (no network), is scoped to
        enabled non-primary sources, skips conflicted positions, and is
        idempotent: re-linking the same version never bumps the generation.
        """
        current = now or _utc_now()
        book_id = str(aggregate_book_id or "").strip()
        if not book_id:
            return {
                "bookId": "",
                "linked": 0,
                "targetsTouched": 0,
                "unresolvedTargets": 0,
            }
        stamp = _format_time(current)
        with self._conn() as conn:
            book = conn.execute(
                """
                SELECT primary_source_id FROM aggregate_book_tasks
                WHERE aggregate_book_id = ?
                """,
                (book_id,),
            ).fetchone()
            primary_source_id = str((book or [""])[0] or "").strip()
            source_rows = conn.execute(
                """
                SELECT source_id, source_book_id
                FROM aggregate_book_sources
                WHERE aggregate_book_id = ? AND enabled = 1
                  AND COALESCE(role, '') <> 'primary'
                ORDER BY source_id ASC
                """,
                (book_id,),
            ).fetchall()
            sources: dict[str, str] = {}
            for source_id, source_book_id in source_rows:
                sid = str(source_id or "").strip()
                if not sid or sid == primary_source_id:
                    continue
                if sid.startswith("qidian_com_"):
                    # Official Qidian plugins are the primary mirror, never a
                    # third-party candidate; re-collecting them duplicates work.
                    continue
                sources.setdefault(sid, str(source_book_id or "").strip())

            targets = self._unresolved_target_rows(conn, book_id, limit=1000)
            if not targets or not sources:
                return {
                    "bookId": book_id,
                    "linked": 0,
                    "targetsTouched": 0,
                    "unresolvedTargets": len(targets),
                }

            from app.services.toc_matcher import build_toc_index, match_toc_entries

            linked = 0
            touched: set[str] = set()
            for source_id, source_book_id in sources.items():
                catalog_rows = conn.execute(
                    """
                    SELECT source_chapter_id, raw_order, title, source_book_id,
                           best_full_version_id
                    FROM source_catalog_entries
                    WHERE aggregate_book_id = ? AND source_id = ?
                      AND (source_book_id = ? OR ? = '')
                    ORDER BY raw_order ASC
                    """,
                    (book_id, source_id, source_book_id, source_book_id),
                ).fetchall()
                if not catalog_rows:
                    continue
                catalog: list[dict[str, Any]] = []
                for row in catalog_rows:
                    catalog.append(
                        {
                            "index": int(row[1] or 0),
                            "title": str(row[2] or ""),
                            "sourceChapterId": str(row[0] or ""),
                            "sourceBookId": str(row[3] or ""),
                            "bestFullVersionId": str(row[4] or ""),
                        }
                    )
                toc_index = build_toc_index(
                    catalog, ordinal_extractor=_toc_ordinal_from_title
                )
                for chapter_index, chapter_id, title in targets:
                    matches = match_toc_entries(
                        cand_chapters=catalog,
                        target_index=int(chapter_index or 0),
                        target_title=title,
                        max_matches=1,
                        toc_index=toc_index,
                    )
                    if len(matches) != 1:
                        continue
                    matched = matches[0]
                    version_id = str(matched.get("bestFullVersionId") or "")
                    if not version_id:
                        continue
                    matched_source_chapter_id = str(
                        matched.get("sourceChapterId") or ""
                    )
                    if not matched_source_chapter_id:
                        continue
                    matched_source_book_id = str(matched.get("sourceBookId") or "")
                    existing = conn.execute(
                        """
                        SELECT source_version_id, status
                        FROM target_chapter_bindings
                        WHERE aggregate_book_id = ? AND target_chapter_id = ?
                          AND source_id = ? AND source_book_id = ?
                          AND source_chapter_id = ?
                        """,
                        (
                            book_id,
                            chapter_id,
                            source_id,
                            matched_source_book_id,
                            matched_source_chapter_id,
                        ),
                    ).fetchone()
                    if (
                        existing is not None
                        and str(existing[0] or "") == version_id
                        and str(existing[1] or "") != "rejected"
                    ):
                        continue
                    state = conn.execute(
                        """
                        SELECT COALESCE(MAX(pending_generation), 0),
                               COALESCE(MAX(processed_generation), 0)
                        FROM target_chapter_bindings
                        WHERE aggregate_book_id = ? AND target_chapter_id = ?
                        """,
                        (book_id, chapter_id),
                    ).fetchone()
                    max_pending = int((state or (0, 0))[0] or 0)
                    max_processed = int((state or (0, 0))[1] or 0)
                    next_generation = max(max_pending, max_processed) + 1
                    conn.execute(
                        """
                        INSERT INTO target_chapter_bindings (
                            aggregate_book_id, target_chapter_id, source_id,
                            source_book_id, source_chapter_id, source_version_id,
                            anchor_version, match_basis, confidence,
                            policy_version, pending_generation,
                            processed_generation, status, reject_reason,
                            updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, '', ?, 0.85, ?, ?, 0,
                                  'pending', '', ?)
                        ON CONFLICT(
                            aggregate_book_id, target_chapter_id, source_id,
                            source_book_id, source_chapter_id
                        ) DO UPDATE SET
                            source_version_id = excluded.source_version_id,
                            anchor_version = '',
                            match_basis = excluded.match_basis,
                            confidence = excluded.confidence,
                            policy_version = excluded.policy_version,
                            pending_generation = excluded.pending_generation,
                            status = excluded.status,
                            reject_reason = '',
                            updated_at = excluded.updated_at
                        """,
                        (
                            book_id,
                            chapter_id,
                            source_id,
                            matched_source_book_id,
                            matched_source_chapter_id,
                            version_id,
                            COLLECTOR_LINK_MATCH_BASIS,
                            COLLECTOR_LINK_POLICY_VERSION,
                            next_generation,
                            stamp,
                        ),
                    )
                    linked += 1
                    touched.add(chapter_id)
            conn.commit()
        return {
            "bookId": book_id,
            "linked": linked,
            "targetsTouched": len(touched),
            "unresolvedTargets": len(targets),
        }

    def _persist_result(
        self,
        *,
        aggregate_book_id: str,
        source_id: str,
        source_book_id: str,
        book_name: str,
        book_author: str,
        entry: dict[str, Any],
        response: dict[str, Any],
        now: datetime,
    ) -> dict[str, Any]:
        source_chapter_id = str(entry["sourceChapterId"] or "")
        title = str(response.get("title") or entry.get("title") or "")
        raw_url = str(entry.get("rawUrl") or "")
        freshness = str(response.get("freshness") or "live").strip().lower()
        cached_response = freshness in {"cached", "stale"}
        content = str(response.get("content") or "")
        error = str(response.get("error") or "")
        failure_count = int(entry.get("failureCount") or 0)

        quality, reason = self._classify(
            content,
            error=error,
            is_complete=bool(response.get("isComplete", True)),
        )
        complete = quality == ENTRY_COLLECTED
        # The first failed attempt (failure_count == 0) uses the shortest step,
        # the second reuses step 1, and so on. ``failure_count`` is the number of
        # attempts that already failed, so it is also the backoff step index.
        attempt = 0 if complete else max(0, failure_count)
        next_recheck = ""
        if not complete or cached_response:
            delay = recheck_delay_minutes(attempt)
            jitter = stable_jitter_seconds(
                source_book_id=source_book_id,
                source_chapter_id=source_chapter_id,
                attempt=attempt,
            )
            next_recheck = _format_time(now + timedelta(minutes=delay, seconds=jitter))

        version_id = ""
        content_length = 0
        if quality != ENTRY_FAILED or not error:
            raw_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
            version_id, content_length = self._write_version(
                aggregate_book_id=aggregate_book_id,
                source_id=source_id,
                source_book_id=source_book_id,
                source_chapter_id=source_chapter_id,
                book_name=book_name,
                book_author=book_author,
                raw_content=content,
                raw_hash=raw_hash,
                complete=complete,
                quality_reason=reason,
                pagination_end_reason=str(response.get("paginationEndReason") or ""),
                now=now,
            )

        collected = False
        with self._conn() as conn:
            previous = conn.execute(
                """
                SELECT latest_version_id, best_full_version_id, collect_status
                FROM source_catalog_entries
                WHERE aggregate_book_id = ? AND source_id = ? AND source_book_id = ?
                  AND source_chapter_id = ?
                """,
                (
                    aggregate_book_id,
                    source_id,
                    source_book_id,
                    source_chapter_id,
                ),
            ).fetchone()
            previous_best = str((previous or ["", ""])[1] or "")
            best = previous_best
            if complete and version_id:
                best_length = self._version_length(conn, previous_best)
                if not previous_best or content_length >= best_length:
                    best = version_id
            status = self._entry_status(
                quality=quality,
                cached_response=cached_response,
                has_version=bool(version_id),
                shorter_than_best=bool(
                    complete
                    and previous_best
                    and version_id
                    and content_length < self._version_length(conn, previous_best)
                ),
            )
            stamp = _format_time(now)
            conn.execute(
                """
                UPDATE source_catalog_entries
                SET collect_status = ?, latest_version_id = ?,
                    best_full_version_id = ?, last_attempt_at = ?,
                    next_recheck_at = ?, failure_count = ?, last_error = ?,
                    updated_at = ?
                WHERE aggregate_book_id = ? AND source_id = ?
                  AND source_book_id = ? AND source_chapter_id = ?
                """,
                (
                    status,
                    version_id or str((previous or ["", ""])[0] or ""),
                    best,
                    stamp,
                    next_recheck or None,
                    0 if complete else failure_count + 1,
                    reason or error,
                    stamp,
                    aggregate_book_id,
                    source_id,
                    source_book_id,
                    source_chapter_id,
                ),
            )
            if version_id and quality != ENTRY_FAILED:
                self._dual_write_snapshot(
                    conn,
                    aggregate_book_id=aggregate_book_id,
                    source_id=source_id,
                    source_book_id=source_book_id,
                    source_chapter_id=source_chapter_id,
                    source_chapter_url=raw_url,
                    title=title,
                    raw_content=content,
                    classification="full" if complete else "partial",
                    word_count=content_length,
                )
            if cached_response and not complete:
                conn.execute(
                    """
                    UPDATE source_sync_states
                    SET status = 'idle', last_error = ?, updated_at = ?
                    WHERE aggregate_book_id = ? AND source_id = ?
                      AND source_book_id = ?
                    """,
                    (reason or "cached_response", stamp, aggregate_book_id, source_id, source_book_id),
                )
            conn.commit()
        if quality == ENTRY_COLLECTED:
            collected = True
        return {
            "collected": collected,
            "status": status,
            "versionId": version_id,
            "sourceChapterId": source_chapter_id,
        }

    @staticmethod
    def _classify(
        content: str, *, error: str, is_complete: bool
    ) -> tuple[str, str]:
        text = str(content or "").strip()
        if error:
            return ENTRY_FAILED, error
        if not text:
            return ENTRY_FAILED, "empty_response"
        lowered = text[:600].lower()
        if len(text) < 500 and any(marker in lowered for marker in _ERROR_PAGE_MARKERS):
            return ENTRY_FAILED, "error_page"
        if not is_complete:
            return ENTRY_INCOMPLETE, "incomplete_pagination"
        if len(text) < MIN_COMPLETE_CHARS:
            return ENTRY_INCOMPLETE, "content_too_short"
        return ENTRY_COLLECTED, ""

    @staticmethod
    def _entry_status(
        *,
        quality: str,
        cached_response: bool,
        has_version: bool,
        shorter_than_best: bool,
    ) -> str:
        if quality == ENTRY_FAILED:
            return ENTRY_FAILED
        if cached_response:
            return ENTRY_REVIEW_DUE
        if shorter_than_best:
            return ENTRY_REVIEW_DUE
        if quality == ENTRY_INCOMPLETE:
            return ENTRY_INCOMPLETE
        return ENTRY_COLLECTED if has_version else ENTRY_INCOMPLETE

    # ------------------------------------------------------------------
    # Version storage
    # ------------------------------------------------------------------

    def _version_path(
        self,
        *,
        book_name: str,
        author: str,
        source_id: str,
        raw_hash: str,
    ) -> Path:
        directory = self._version_dir(
            book_name=book_name, author=author, source_id=source_id
        )
        return directory / f"{raw_hash[:16]}.txt"

    def _write_version(
        self,
        *,
        aggregate_book_id: str,
        source_id: str,
        source_book_id: str,
        source_chapter_id: str,
        book_name: str,
        book_author: str,
        raw_content: str,
        raw_hash: str,
        complete: bool,
        quality_reason: str,
        pagination_end_reason: str,
        now: datetime,
    ) -> tuple[str, int]:
        version_id = hashlib.sha256(
            "|".join(
                (
                    aggregate_book_id,
                    source_id,
                    source_book_id,
                    source_chapter_id,
                    raw_hash,
                    DEFAULT_PARSER_VERSION,
                )
            ).encode("utf-8")
        ).hexdigest()[:32]
        text = str(raw_content or "")
        path = self._version_path(
            book_name=book_name,
            author=book_author,
            source_id=source_id,
            raw_hash=raw_hash,
        )
        stamp = _format_time(now)
        with self._conn() as conn:
            existing = conn.execute(
                "SELECT content_path, content_length FROM source_chapter_versions WHERE version_id = ?",
                (version_id,),
            ).fetchone()
            if existing is not None:
                conn.execute(
                    "UPDATE source_chapter_versions SET last_seen_at = ? WHERE version_id = ?",
                    (stamp, version_id),
                )
                conn.commit()
                return version_id, int(existing[1] or len(text))
            conn.execute(
                """
                INSERT INTO source_chapter_versions
                    (version_id, aggregate_book_id, source_id, source_book_id,
                     source_chapter_id, raw_content_hash, clean_content_hash,
                     content_path, parser_version, pagination_end_reason,
                     is_complete, quality_flag, content_length,
                     first_seen_at, last_seen_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    version_id,
                    aggregate_book_id,
                    source_id,
                    source_book_id,
                    source_chapter_id,
                    raw_hash,
                    raw_hash,
                    str(path),
                    DEFAULT_PARSER_VERSION,
                    pagination_end_reason,
                    1 if complete else 0,
                    "ok" if complete else (quality_reason or "incomplete"),
                    len(text),
                    stamp,
                    stamp,
                ),
            )
            conn.commit()
        self._write_verified_text(path, text, expected_hash=raw_hash)
        return version_id, len(text)

    @staticmethod
    def _write_verified_text(path: Path, text: str, *, expected_hash: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.is_file():
            try:
                if hashlib.sha256(path.read_text(encoding="utf-8").encode("utf-8")).hexdigest() == expected_hash:
                    return
            except OSError:
                pass
        path.write_text(text, encoding="utf-8")
        written = path.read_text(encoding="utf-8")
        if hashlib.sha256(written.encode("utf-8")).hexdigest() != expected_hash:
            raise ValueError("source version file verification failed")

    @staticmethod
    def _version_length(conn: sqlite3.Connection, version_id: str) -> int:
        if not version_id:
            return 0
        row = conn.execute(
            "SELECT content_length FROM source_chapter_versions WHERE version_id = ?",
            (version_id,),
        ).fetchone()
        return int(row[0] or 0) if row else 0

    # ------------------------------------------------------------------
    # Compatibility snapshot write
    # ------------------------------------------------------------------

    def _dual_write_snapshot(
        self,
        conn: sqlite3.Connection,
        *,
        aggregate_book_id: str,
        source_id: str,
        source_book_id: str,
        source_chapter_id: str,
        source_chapter_url: str,
        title: str,
        raw_content: str,
        classification: str,
        word_count: int,
    ) -> bool:
        """Mirror a collected body into ``aggregate_source_snapshots``.

        Only a chapter that already maps to one unambiguous target position is
        mirrored. Manual bodies, conflicted positions and a different
        source-side book are never overwritten.
        """
        target = conn.execute(
            """
            SELECT chapter_index FROM aggregate_chapter_tasks
            WHERE aggregate_book_id = ? AND source_chapter_id = ?
              AND COALESCE(manual_supplement, 0) = 0
            LIMIT 1
            """,
            (aggregate_book_id, source_chapter_id),
        ).fetchone()
        if target is None:
            return False
        chapter_index = int(target[0] or 0)
        if chapter_index <= 0:
            return False
        conflict = conn.execute(
            """
            SELECT COUNT(*) FROM aggregate_chapter_tasks
            WHERE aggregate_book_id = ? AND chapter_index = ?
            """,
            (aggregate_book_id, chapter_index),
        ).fetchone()[0]
        if int(conflict or 0) > 1:
            return False
        existing = conn.execute(
            """
            SELECT source_book_id FROM aggregate_source_snapshots
            WHERE aggregate_book_id = ? AND chapter_index = ? AND source_id = ?
            """,
            (aggregate_book_id, chapter_index, source_id),
        ).fetchone()
        if existing is not None:
            mapped = str(existing[0] or "").strip()
            if mapped and source_book_id and mapped != source_book_id:
                return False
        from app.services.content_purify import purify_content_with_audit

        clean_content, purify_audit = purify_content_with_audit(
            raw_content,
            ad_patterns=[],
            chapter_title=title,
        )
        stamp = _format_time(_utc_now())
        content_hash = hashlib.sha256(clean_content.encode("utf-8")).hexdigest()
        conn.execute(
            """
            INSERT INTO aggregate_source_snapshots
                (aggregate_book_id, chapter_index, source_id, source_book_id,
                 source_chapter_id, title, source_chapter_url, raw_content,
                 clean_content, content_hash, word_count, purify_audit_json,
                 classification, fetched_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(aggregate_book_id, chapter_index, source_id) DO UPDATE SET
                source_book_id = excluded.source_book_id,
                source_chapter_id = excluded.source_chapter_id,
                title = excluded.title,
                source_chapter_url = excluded.source_chapter_url,
                raw_content = excluded.raw_content,
                clean_content = excluded.clean_content,
                content_hash = excluded.content_hash,
                word_count = excluded.word_count,
                purify_audit_json = excluded.purify_audit_json,
                classification = excluded.classification,
                fetched_at = excluded.fetched_at,
                updated_at = excluded.updated_at
            """,
            (
                aggregate_book_id,
                chapter_index,
                source_id,
                source_book_id,
                source_chapter_id,
                title,
                source_chapter_url,
                raw_content,
                clean_content,
                content_hash,
                int(word_count or 0),
                json.dumps(purify_audit or [], ensure_ascii=False),
                classification,
                stamp,
                stamp,
            ),
        )
        return True


def _safe_segment(value: str, *, max_length: int = 80) -> str:
    text = str(value or "").strip()
    text = "".join(
        "_" if char in '<>:"/\\|?*' or ord(char) < 32 else char for char in text
    )
    text = text.strip(" .")
    return (text or "unknown")[:max_length]
