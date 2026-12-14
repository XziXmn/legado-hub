"""User-owned subscription relationships for shared aggregate books."""

from __future__ import annotations

import json
import math
import sqlite3
import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from app.config import DB_PATH
from app.core.app_config import AppConfig
from app.services.audit import audit_service
from app.storage.db import initialize_database


SUBSCRIPTION_STATUSES = {"active", "paused", "archived"}


class SubscriptionLimitError(RuntimeError):
    def __init__(
        self,
        code: str,
        message: str,
        *,
        retryable: bool = False,
        retry_after_seconds: int | None = None,
    ):
        super().__init__(message)
        self.code = code
        self.retryable = retryable
        self.retry_after_seconds = retry_after_seconds


class SubscriptionRateLimiter:
    def __init__(self, clock=None):
        self._clock = clock or time.monotonic
        self._events: dict[tuple[str, str], deque[float]] = {}
        self._lock = threading.Lock()

    def check(self, user_id: str, action: str) -> None:
        limits = AppConfig.get().subscription
        action_limits = {
            "search": limits.search_rate_limit_per_window,
            "create": limits.create_rate_limit_per_window,
            "update": limits.update_rate_limit_per_window,
        }
        if action not in action_limits:
            raise ValueError(f"unsupported subscription rate-limit action: {action}")
        now = self._clock()
        window_seconds = limits.rate_limit_window_seconds
        key = (user_id, action)
        with self._lock:
            events = self._events.setdefault(key, deque())
            cutoff = now - window_seconds
            while events and events[0] <= cutoff:
                events.popleft()
            if len(events) >= action_limits[action]:
                retry_after = max(1, math.ceil(window_seconds - (now - events[0])))
                labels = {"search": "搜索", "create": "订阅", "update": "订阅设置更新"}
                raise SubscriptionLimitError(
                    f"subscription_{action}_rate_limited",
                    f"{labels[action]}操作过于频繁，请稍后重试",
                    retryable=True,
                    retry_after_seconds=retry_after,
                )
            events.append(now)

    def reset(self) -> None:
        with self._lock:
            self._events.clear()


class UserSubscriptionsService:
    def __init__(self, db_path=DB_PATH):
        self.db_path = db_path

    def _conn(self) -> sqlite3.Connection:
        initialize_database(self.db_path)
        conn = sqlite3.connect(self.db_path, timeout=5.0)
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    @staticmethod
    def _row_to_dict(row: tuple[Any, ...] | None) -> dict[str, Any] | None:
        if not row:
            return None
        return {
            "userId": row[0],
            "aggregateBookId": row[1],
            "status": row[2],
            "startChapterIndex": int(row[3] or 1),
            "autoArchiveOnComplete": bool(row[4]),
            "createdAt": row[5] or "",
            "updatedAt": row[6] or "",
        }

    def get(self, user_id: str, aggregate_book_id: str) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT user_id, aggregate_book_id, status, start_chapter_index,
                       auto_archive_on_complete, created_at, updated_at
                FROM user_book_subscriptions
                WHERE user_id = ? AND aggregate_book_id = ?
                """,
                (user_id, aggregate_book_id),
            ).fetchone()
        return self._row_to_dict(row)

    def require(self, user_id: str, aggregate_book_id: str) -> dict[str, Any]:
        subscription = self.get(user_id, aggregate_book_id)
        if not subscription:
            raise KeyError(aggregate_book_id)
        return subscription

    def _check_capacity(
        self,
        conn: sqlite3.Connection,
        user_id: str,
        *,
        creates_shared_book: bool,
    ) -> None:
        limits = AppConfig.get().subscription
        active_count = conn.execute(
            """
            SELECT COUNT(*) FROM user_book_subscriptions
            WHERE user_id = ? AND status IN ('active', 'paused')
            """,
            (user_id,),
        ).fetchone()[0]
        if int(active_count or 0) >= limits.max_active_per_user:
            raise SubscriptionLimitError("subscription_limit_reached", "已达到当前订阅上限")

        if not creates_shared_book:
            return
        cutoff = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
        created_count = conn.execute(
            """
            SELECT COUNT(*) FROM aggregate_operation_logs
            WHERE actor_user_id = ? AND operation_type = 'create'
              AND created_at >= ?
            """,
            (user_id, cutoff),
        ).fetchone()[0]
        if int(created_count or 0) >= limits.max_new_shared_books_per_day:
            raise SubscriptionLimitError("shared_book_daily_limit_reached", "今日新建共享书数量已达上限")

        provisioning_count = conn.execute(
            """
            SELECT COUNT(*) FROM aggregate_book_tasks
            WHERE status IN ('active', 'error')
              AND search_visibility_status = 'hidden'
              AND processed_chapters = 0
            """
        ).fetchone()[0]
        if int(provisioning_count or 0) >= limits.max_global_provisioning_books:
            raise SubscriptionLimitError("provisioning_capacity_reached", "当前共享处理队列已满")

    def check_capacity(self, user_id: str, *, creates_shared_book: bool) -> None:
        with self._conn() as conn:
            self._check_capacity(conn, user_id, creates_shared_book=creates_shared_book)

    def ensure(
        self,
        user_id: str,
        aggregate_book_id: str,
        *,
        start_chapter_index: int = 1,
        auto_archive_on_complete: bool = True,
    ) -> tuple[dict[str, Any], bool]:
        start_index = max(1, int(start_chapter_index or 1))
        now = datetime.now(timezone.utc).isoformat()
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            book_row = conn.execute(
                "SELECT status FROM aggregate_book_tasks WHERE aggregate_book_id = ?",
                (aggregate_book_id,),
            ).fetchone()
            if not book_row:
                raise KeyError(aggregate_book_id)
            target_status = "archived" if str(book_row[0] or "") == "archived" else "active"
            before_row = conn.execute(
                """
                SELECT user_id, aggregate_book_id, status, start_chapter_index,
                       auto_archive_on_complete, created_at, updated_at
                FROM user_book_subscriptions
                WHERE user_id = ? AND aggregate_book_id = ?
                """,
                (user_id, aggregate_book_id),
            ).fetchone()
            before = self._row_to_dict(before_row)
            if (
                before
                and before["status"] == target_status
                and before["startChapterIndex"] == start_index
                and before["autoArchiveOnComplete"] == bool(auto_archive_on_complete)
            ):
                conn.commit()
                return before, False
            if target_status == "active" and (not before or before["status"] == "archived"):
                self._check_capacity(conn, user_id, creates_shared_book=False)
            conn.execute(
                """
                INSERT INTO user_book_subscriptions (
                    user_id, aggregate_book_id, status, start_chapter_index,
                    auto_archive_on_complete, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id, aggregate_book_id) DO UPDATE SET
                    status = excluded.status,
                    start_chapter_index = excluded.start_chapter_index,
                    auto_archive_on_complete = excluded.auto_archive_on_complete,
                    updated_at = excluded.updated_at
                """,
                (user_id, aggregate_book_id, target_status, start_index, int(auto_archive_on_complete), now, now),
            )
            after = conn.execute(
                """
                SELECT user_id, aggregate_book_id, status, start_chapter_index,
                       auto_archive_on_complete, created_at, updated_at
                FROM user_book_subscriptions
                WHERE user_id = ? AND aggregate_book_id = ?
                """,
                (user_id, aggregate_book_id),
            ).fetchone()
            conn.execute(
                """
                INSERT INTO aggregate_operation_logs (
                    aggregate_book_id, actor_user_id, actor_role, operation_type,
                    before_json, after_json, created_at
                ) VALUES (?, ?, 'user', ?, ?, ?, ?)
                """,
                (
                    aggregate_book_id,
                    user_id,
                    "subscription.create" if before is None else "subscription.update",
                    json.dumps(before or {}, ensure_ascii=False),
                    json.dumps(self._row_to_dict(after), ensure_ascii=False),
                    now,
                ),
            )
            after_dict = self._row_to_dict(after) or {}
            audit_service.record(
                action="subscription.create" if before is None else "subscription.update",
                actor_user_id=user_id,
                actor_role="user",
                target_type="subscription",
                target_id=f"{user_id}:{aggregate_book_id}",
                summary={
                    "status": after_dict.get("status"),
                    "startChapterIndex": after_dict.get("startChapterIndex"),
                    "autoArchiveOnComplete": after_dict.get("autoArchiveOnComplete"),
                    "subscriptionCreated": before is None,
                },
                conn=conn,
            )
            conn.commit()
        return self._row_to_dict(after) or {}, before is None

    def update(
        self,
        user_id: str,
        aggregate_book_id: str,
        changes: dict[str, Any],
        *,
        before_change: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        allowed = {"status", "startChapterIndex", "autoArchiveOnComplete"}
        unknown = set(changes) - allowed
        if unknown:
            raise ValueError(f"unsupported fields: {', '.join(sorted(unknown))}")

        now = datetime.now(timezone.utc).isoformat()
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            before_row = conn.execute(
                """
                SELECT user_id, aggregate_book_id, status, start_chapter_index,
                       auto_archive_on_complete, created_at, updated_at
                FROM user_book_subscriptions
                WHERE user_id = ? AND aggregate_book_id = ?
                """,
                (user_id, aggregate_book_id),
            ).fetchone()
            before = self._row_to_dict(before_row)
            if not before:
                raise KeyError(aggregate_book_id)
            status = str(changes.get("status", before["status"]) or "").strip().lower()
            if status not in SUBSCRIPTION_STATUSES:
                raise ValueError("invalid subscription status")
            if status in {"active", "paused"}:
                book_status = conn.execute(
                    "SELECT status FROM aggregate_book_tasks WHERE aggregate_book_id = ?",
                    (aggregate_book_id,),
                ).fetchone()
                if book_status and str(book_status[0] or "") == "archived":
                    raise ValueError("completed shared book cannot resume subscription activity")
            start_index = max(1, int(changes.get("startChapterIndex", before["startChapterIndex"]) or 1))
            auto_archive = bool(changes.get("autoArchiveOnComplete", before["autoArchiveOnComplete"]))
            if (
                status == before["status"]
                and start_index == before["startChapterIndex"]
                and auto_archive == before["autoArchiveOnComplete"]
            ):
                conn.commit()
                return before
            if before["status"] == "archived" and status in {"active", "paused"}:
                self._check_capacity(conn, user_id, creates_shared_book=False)
            if before_change:
                before_change()
            conn.execute(
                """
                UPDATE user_book_subscriptions
                SET status = ?, start_chapter_index = ?, auto_archive_on_complete = ?, updated_at = ?
                WHERE user_id = ? AND aggregate_book_id = ?
                """,
                (status, start_index, int(auto_archive), now, user_id, aggregate_book_id),
            )
            after = conn.execute(
                """
                SELECT user_id, aggregate_book_id, status, start_chapter_index,
                       auto_archive_on_complete, created_at, updated_at
                FROM user_book_subscriptions
                WHERE user_id = ? AND aggregate_book_id = ?
                """,
                (user_id, aggregate_book_id),
            ).fetchone()
            conn.execute(
                """
                INSERT INTO aggregate_operation_logs (
                    aggregate_book_id, actor_user_id, actor_role, operation_type,
                    before_json, after_json, created_at
                ) VALUES (?, ?, 'user', 'subscription.update', ?, ?, ?)
                """,
                (
                    aggregate_book_id,
                    user_id,
                    json.dumps(before, ensure_ascii=False),
                    json.dumps(self._row_to_dict(after), ensure_ascii=False),
                    now,
                ),
            )
            after_dict = self._row_to_dict(after) or {}
            audit_service.record(
                action="subscription.update",
                actor_user_id=user_id,
                actor_role="user",
                target_type="subscription",
                target_id=f"{user_id}:{aggregate_book_id}",
                summary={
                    "previousStatus": before.get("status"),
                    "status": after_dict.get("status"),
                    "startChapterIndex": after_dict.get("startChapterIndex"),
                    "autoArchiveOnComplete": after_dict.get("autoArchiveOnComplete"),
                },
                conn=conn,
            )
            conn.commit()
        return self._row_to_dict(after) or {}

    def remove(self, user_id: str, aggregate_book_id: str) -> dict[str, Any]:
        """Remove one user's subscription without deleting the shared book."""
        now = datetime.now(timezone.utc).isoformat()
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            before_row = conn.execute(
                """
                SELECT user_id, aggregate_book_id, status, start_chapter_index,
                       auto_archive_on_complete, created_at, updated_at
                FROM user_book_subscriptions
                WHERE user_id = ? AND aggregate_book_id = ?
                """,
                (user_id, aggregate_book_id),
            ).fetchone()
            before = self._row_to_dict(before_row)
            if not before:
                raise KeyError(aggregate_book_id)
            conn.execute(
                "DELETE FROM user_book_subscriptions WHERE user_id = ? AND aggregate_book_id = ?",
                (user_id, aggregate_book_id),
            )
            conn.execute(
                """
                INSERT INTO aggregate_operation_logs (
                    aggregate_book_id, actor_user_id, actor_role, operation_type,
                    before_json, after_json, created_at
                ) VALUES (?, ?, 'user', 'subscription.delete', ?, '{}', ?)
                """,
                (aggregate_book_id, user_id, json.dumps(before, ensure_ascii=False), now),
            )
            audit_service.record(
                action="subscription.delete",
                actor_user_id=user_id,
                actor_role="user",
                target_type="subscription",
                target_id=f"{user_id}:{aggregate_book_id}",
                summary={"previousStatus": before.get("status")},
                conn=conn,
            )
            conn.commit()
        return {"aggregateBookId": aggregate_book_id, "deleted": True}

    def list_books(self, user_id: str, library_service: Any, *, keyword: str = "") -> list[dict[str, Any]]:
        params: list[Any] = [user_id]
        keyword_clause = ""
        if keyword:
            keyword_clause = "AND (books.name LIKE ? OR books.author LIKE ?)"
            params.extend([f"%{keyword}%", f"%{keyword}%"])
        with self._conn() as conn:
            rows = conn.execute(
                f"""
                SELECT subscriptions.aggregate_book_id
                FROM user_book_subscriptions AS subscriptions
                JOIN aggregate_book_tasks AS books
                  ON books.aggregate_book_id = subscriptions.aggregate_book_id
                WHERE subscriptions.user_id = ? {keyword_clause}
                ORDER BY subscriptions.updated_at DESC
                """,
                params,
            ).fetchall()
        items: list[dict[str, Any]] = []
        for row in rows:
            book = library_service.get_book(row[0])
            subscription = self.get(user_id, row[0])
            if not book or not subscription:
                continue
            library_service._attach_book_state_summary(book)
            delivery = library_service.subscription_delivery_summary(
                row[0],
                start_chapter_index=subscription.get("startChapterIndex", 1),
            )
            book["subscription"] = subscription
            book["personalProgress"] = delivery["personalProgress"]
            book["provisioning"] = delivery["provisioning"]
            items.append(book)
        return items

    def list_visible_books_for_search(
        self,
        user_id: str,
        *,
        keyword: str = "",
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Published, visible shared books for the Reading search page.

        One SQL statement: no per-book ``get_book`` call and no chapter-file
        read. The current user's active/paused subscriptions sort first, while
        archived and never-subscribed books still appear without the bonus.
        """
        from app.services.live_acceptance import normalize_author_key, normalize_text

        raw_keyword = str(keyword or "").strip()
        normalized_keyword = normalize_text(raw_keyword)
        clause = ""
        params: list[Any] = [user_id]
        if raw_keyword:
            clause = """
              AND (
                  books.name LIKE ?
                  OR books.author LIKE ?
                  OR books.canonical_name LIKE ?
                  OR books.canonical_author LIKE ?
              )
            """
            like = f"%{raw_keyword}%"
            author_key = normalize_author_key(raw_keyword) or normalized_keyword
            params.extend(
                [like, like, f"%{normalized_keyword}%", f"%{author_key}%"]
            )
        params.extend([normalized_keyword, normalized_keyword])
        params.append(max(1, min(int(limit or 100), 200)))
        with self._conn() as conn:
            rows = conn.execute(
                f"""
                SELECT books.aggregate_book_id, books.name, books.author,
                       books.cover_url, books.intro, books.word_count,
                       books.book_status, books.total_chapters,
                       books.processed_chapters, books.visible_processed_chapters,
                       books.search_visibility_status,
                       books.last_source_chapter_title, books.updated_at,
                       subscriptions.status AS subscription_status
                FROM aggregate_book_tasks AS books
                LEFT JOIN user_book_subscriptions AS subscriptions
                  ON subscriptions.aggregate_book_id = books.aggregate_book_id
                 AND subscriptions.user_id = ?
                WHERE books.search_visibility_status = 'visible'
                  AND COALESCE(books.visible_processed_chapters, 0) > 0
                  {clause}
                ORDER BY
                    CASE
                        WHEN subscriptions.status IN ('active', 'paused') THEN 0
                        ELSE 1
                    END ASC,
                    CASE
                        WHEN ? <> ''
                         AND COALESCE(books.canonical_name, '') = ?
                        THEN 0
                        ELSE 1
                    END ASC,
                    books.updated_at DESC,
                    books.aggregate_book_id ASC
                LIMIT ?
                """,
                params,
            ).fetchall()

        items: list[dict[str, Any]] = []
        for row in rows:
            subscription_status = str(row[13] or "")
            item = {
                "aggregateBookId": str(row[0] or ""),
                "name": str(row[1] or ""),
                "author": str(row[2] or ""),
                "coverUrl": str(row[3] or ""),
                "intro": str(row[4] or ""),
                "wordCount": str(row[5] or ""),
                "bookStatus": str(row[6] or ""),
                "totalChapters": int(row[7] or 0),
                "processedChapters": int(row[8] or 0),
                "visibleProcessedChapters": int(row[9] or 0),
                "searchVisibilityStatus": str(row[10] or ""),
                "lastSourceChapterTitle": str(row[11] or ""),
                "updatedAt": str(row[12] or ""),
                "subscriptionStatus": subscription_status,
            }
            if subscription_status:
                item["subscription"] = {"status": subscription_status}
            items.append(item)
        return items

    def progress(self, subscription: dict[str, Any], library_service: Any) -> dict[str, Any]:
        return library_service.subscription_delivery_summary(
            subscription["aggregateBookId"],
            start_chapter_index=subscription.get("startChapterIndex", 1),
        )["personalProgress"]

    def archive_completed_for_book(self, aggregate_book_id: str) -> int:
        now = datetime.now(timezone.utc).isoformat()
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                """
                SELECT user_id, aggregate_book_id, status, start_chapter_index,
                       auto_archive_on_complete, created_at, updated_at
                FROM user_book_subscriptions
                WHERE aggregate_book_id = ? AND status IN ('active', 'paused')
                """,
                (aggregate_book_id,),
            ).fetchall()
            conn.execute(
                """
                UPDATE user_book_subscriptions
                SET status = 'archived', updated_at = ?
                WHERE aggregate_book_id = ? AND status IN ('active', 'paused')
                """,
                (now, aggregate_book_id),
            )
            for row in rows:
                before = self._row_to_dict(row) or {}
                after = {**before, "status": "archived", "updatedAt": now}
                conn.execute(
                    """
                    INSERT INTO aggregate_operation_logs (
                        aggregate_book_id, actor_user_id, actor_role, operation_type,
                        before_json, after_json, created_at
                    ) VALUES (?, '', 'system', 'subscription.auto_archive', ?, ?, ?)
                    """,
                    (
                        aggregate_book_id,
                        json.dumps(before, ensure_ascii=False),
                        json.dumps(after, ensure_ascii=False),
                        now,
                    ),
                )
                audit_service.record(
                    action="subscription.auto_archive",
                    actor_role="system",
                    target_type="subscription",
                    target_id=f"{before.get('userId', '')}:{aggregate_book_id}",
                    summary={"previousStatus": "active", "status": "archived"},
                    conn=conn,
                )
            conn.commit()
            return len(rows)


user_subscriptions_service = UserSubscriptionsService()
subscription_rate_limiter = SubscriptionRateLimiter()
