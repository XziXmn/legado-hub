"""Subscription/library APIs for shared aggregate books.

Copyright (c) 2026 moo. All rights reserved.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import re
import sqlite3
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from app.core.legado_source import generate_legado_source
from app.services.aggregate_processor import AggregateProcessor
from app.services.aggregate_virtual_source import VIRTUAL_SOURCE_ID, unpack_aggregate_chapter_url
from app.services.library_books import library_books_service
from app.services.reading_search_ranking import (
    MAX_TIER4_AUTHOR_PARTIAL_ITEMS,
    count_tier4_items,
    rank_reading_items,
)
from app.services.shared_book_job_types import SharedBookJobType
from app.services.shared_book_scheduler import SharedBookScheduler
from app.services.subscription_search import subscription_search_service
from app.services.user_subscriptions import (
    SubscriptionLimitError,
    subscription_rate_limiter,
    user_subscriptions_service,
)
from app.services.user_auth import READING_LOGIN_REQUIRED_MESSAGE, auth_service
from app.source_plugins.id_codec import decode_book_id, decode_chapter_id
from app.core.public_security import get_public_base_url, reading_network_lane
from app.services.reading_limits import reading_access_limiter
from app.services.search_jobs import SearchJobService

router = APIRouter(prefix="/api/subscribe")
public_router = APIRouter(prefix="/api/subscribe")
logger = logging.getLogger(__name__)
_shared_book_creation_lock = threading.Lock()
_MAX_SUBSCRIPTION_SEARCH_PAGE = 1000
_MAX_LIBRARY_CHAPTER_PAGE = 100_000
_MAX_LIBRARY_CHAPTER_PAGE_SIZE = 200
_LEGADO_IDENTIFIER_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+$")
_TERMINAL_SEARCH_STATUSES = {"completed", "partial", "timed_out", "failed", "cancelled"}
# Legado book-source search is one HTTP call per page. Progressive UX:
# page1 short-wait → return library + first remotes; page2+ short-wait → new remotes;
# job hard-stop at 120s. Do not hold a single page for the full 120s.
_READING_SEARCH_TIMEOUT_MS = 120_000
_READING_SEARCH_PAGE1_WAIT_MS = 6_000
_READING_SEARCH_FOLLOW_WAIT_MS = 20_000
_READING_SEARCH_POLL_SECONDS = 0.1
_READING_SEARCH_PAGE_SIZE = 20
_READING_SEARCH_RETRY_WINDOW_SECONDS = 2.0
_READING_SEARCH_SESSION_TTL_SECONDS = 1800.0
_READING_SEARCH_SESSION_MAX_COUNT = 200
_READING_SEARCH_SESSION_MAX_BYTES = 16 * 1024 * 1024
_READING_SEARCH_LOCAL_POOL_SIZE = 200
_MAX_READING_SEARCH_OWNERS = 1024
_legado_search_service: SearchJobService | None = None
_legado_search_service_init_token = None
_legado_search_owners: dict[str, set[str]] = {}
_legado_search_owners_lock = threading.Lock()
# user_id + keyword -> progressive third-party job state
_legado_search_progress: dict[str, dict[str, Any]] = {}
_legado_search_progress_lock = threading.Lock()
_legado_deadline_tasks: dict[str, asyncio.Task[None]] = {}
_LIBRARY_CHAPTER_STATUSES = {
    "all",
    "pending",
    "placeholder",
    "processing",
    "unknown",
    "readable",
    "supplemented",
    "proofread_complete",
    "fetched",
    "preview",
    "suspect",
    "failed",
    "error",
    "fallback",
    "processed",
    "skipped",
}


@asynccontextmanager
async def _shared_book_creation_guard():
    # ponytail: process-wide polling lock; replace with a DB reservation for multi-process deployment.
    while not _shared_book_creation_lock.acquire(blocking=False):
        await asyncio.sleep(0.01)
    try:
        yield
    finally:
        _shared_book_creation_lock.release()

_USER_BOOK_FIELDS = {
    "aggregateBookId",
    "name",
    "author",
    "coverUrl",
    "intro",
    "wordCount",
    "bookStatus",
    "totalChapters",
    "processedChapters",
    "visibleProcessedChapters",
    "failedChapters",
    "status",
    "searchVisibilityStatus",
    "lastSourceChapterTitle",
    "lastLocalChapterTitle",
    "createdAt",
    "updatedAt",
}


def _limit_detail(exc: SubscriptionLimitError) -> dict:
    detail = {"code": exc.code, "message": str(exc), "retryable": exc.retryable}
    if exc.retry_after_seconds is not None:
        detail["retryAfterSeconds"] = exc.retry_after_seconds
    return detail


def _limit_exception(exc: SubscriptionLimitError) -> HTTPException:
    headers = (
        {"Retry-After": str(exc.retry_after_seconds)}
        if exc.retry_after_seconds is not None
        else None
    )
    return HTTPException(status_code=429, detail=_limit_detail(exc), headers=headers)


def _start_chapter_index(payload: dict, default: int = 1) -> int:
    value = payload.get("startChapterIndex", default)
    if isinstance(value, bool):
        raise HTTPException(status_code=422, detail="startChapterIndex 必须是大于等于 1 的整数")
    if isinstance(value, int):
        parsed = value
    elif isinstance(value, str) and value.strip().isdigit():
        parsed = int(value.strip())
    else:
        raise HTTPException(status_code=422, detail="startChapterIndex 必须是大于等于 1 的整数")
    if parsed < 1:
        raise HTTPException(status_code=422, detail="startChapterIndex 必须是大于等于 1 的整数")
    return parsed


def _auto_archive_on_complete(payload: dict, default: bool = True) -> bool:
    value = payload.get("autoArchiveOnComplete", default)
    if not isinstance(value, bool):
        raise HTTPException(status_code=422, detail="autoArchiveOnComplete 必须是布尔值")
    return value


def _search_page(payload: dict) -> int:
    value = payload.get("page", 1)
    if value is None or value == "":
        return 1
    if isinstance(value, bool):
        raise HTTPException(status_code=422, detail=f"page 必须是 1 到 {_MAX_SUBSCRIPTION_SEARCH_PAGE} 的整数")
    if isinstance(value, int):
        page = value
    elif isinstance(value, str) and value.strip().isdigit():
        page = int(value.strip())
    else:
        raise HTTPException(status_code=422, detail=f"page 必须是 1 到 {_MAX_SUBSCRIPTION_SEARCH_PAGE} 的整数")
    if not 1 <= page <= _MAX_SUBSCRIPTION_SEARCH_PAGE:
        raise HTTPException(status_code=422, detail=f"page 必须是 1 到 {_MAX_SUBSCRIPTION_SEARCH_PAGE} 的整数")
    return page


def _reject_legado_query_anomalies(request: Request, allowed: set[str]) -> None:
    unknown = set(request.query_params.keys()) - allowed
    repeated = {key for key in allowed if len(request.query_params.getlist(key)) > 1}
    if unknown or repeated:
        raise HTTPException(status_code=422, detail="查询参数无效")


def _validated_legado_text(value: str, *, field: str, max_length: int) -> str:
    normalized = str(value or "").strip()
    if len(normalized) > max_length or any(ord(character) < 32 for character in normalized):
        raise HTTPException(status_code=422, detail=f"{field} 长度或内容无效")
    return normalized


def _validated_legado_identifier(value: str, *, field: str, allow_empty: bool = False) -> str:
    normalized = str(value or "").strip()
    if not normalized and allow_empty:
        return ""
    if not normalized or len(normalized) > 128 or not _LEGADO_IDENTIFIER_PATTERN.fullmatch(normalized):
        raise HTTPException(status_code=422, detail=f"{field} 无效")
    return normalized


def _legado_query_int(value: str, *, field: str, minimum: int, maximum: int) -> int:
    normalized = str(value or "").strip()
    if not normalized.isascii() or not normalized.isdigit():
        raise HTTPException(status_code=422, detail=f"{field} 必须是整数")
    parsed = int(normalized)
    if not minimum <= parsed <= maximum:
        raise HTTPException(status_code=422, detail=f"{field} 超出允许范围")
    return parsed


def _get_legado_search_service() -> SearchJobService:
    global _legado_search_service, _legado_search_service_init_token
    init_token = SearchJobService.__init__
    if _legado_search_service is None or _legado_search_service_init_token is not init_token:
        _legado_search_service = SearchJobService()
        _legado_search_service_init_token = init_token
        with _legado_search_owners_lock:
            _legado_search_owners.clear()
    return _legado_search_service


def _third_party_search_source_ids(search_service: SearchJobService) -> list[str]:
    scheduler = search_service.scheduler
    plugins = scheduler._search_priority_plugins(scheduler._enabled_plugins())
    return [
        plugin.metadata.id
        for plugin in plugins
        if "search" in plugin.capabilities and not plugin.metadata.is_official_source()
    ]


def _remember_legado_search_owner(job_id: str, user_id: str) -> None:
    with _legado_search_owners_lock:
        owners = _legado_search_owners.setdefault(job_id, set())
        owners.add(user_id)
        while len(_legado_search_owners) > _MAX_READING_SEARCH_OWNERS:
            oldest_job_id = next(iter(_legado_search_owners))
            if oldest_job_id == job_id and len(_legado_search_owners) == 1:
                break
            _legado_search_owners.pop(oldest_job_id, None)


def _owns_legado_search(job_id: str, user_id: str) -> bool:
    with _legado_search_owners_lock:
        return user_id in _legado_search_owners.get(job_id, set())


def _public_search_text(value: object, *, max_length: int) -> str:
    return str(value or "").strip()[:max_length]


def _lane_source_name(source_name: str, *, lane: str, is_aggregate: bool) -> str:
    """Keep LAN aggregate results visually distinct from the public channel.

    Third-party plugin names stay unchanged; only Hub library/aggregate rows get
    the ·内网 mark so multi-source UI does not look like one fused catalog.
    """
    name = (source_name or "").strip()
    if lane != "lan" or not is_aggregate:
        return name
    if "·内网" in name or name.endswith("内网"):
        return name
    return f"{name}·内网" if name else "LegadoHub·内网"


def _public_legado_search_item(
    item: dict,
    *,
    base_api: str,
    allowed_source_ids: set[str],
) -> dict | None:
    source_id = _public_search_text(item.get("sourceId"), max_length=128)
    if source_id != VIRTUAL_SOURCE_ID and source_id not in allowed_source_ids:
        return None
    book_id = _public_search_text(item.get("bookId"), max_length=8192)
    try:
        encoded_source_id, _ = decode_book_id(book_id)
    except Exception:
        return None
    if encoded_source_id != source_id:
        return None

    lane = reading_network_lane(base_api)
    is_aggregate = source_id == VIRTUAL_SOURCE_ID
    source_name = _lane_source_name(
        _public_search_text(
            item.get("readingSourceName") or item.get("sourceName") or source_id,
            max_length=200,
        ),
        lane=lane,
        is_aggregate=is_aggregate,
    )
    last_chapter = _public_search_text(item.get("lastChapter"), max_length=500)
    local_last_chapter = (
        _public_search_text(item.get("localPublishedLastChapter"), max_length=500)
        if is_aggregate
        else ""
    )
    default_reading_last_chapter = " · ".join(
        part for part in (source_name, last_chapter) if part
    )
    if local_last_chapter and local_last_chapter != last_chapter:
        # The site's latest title and our published tail are different facts;
        # the Reading row must never pass a preview off as a full chapter.
        default_reading_last_chapter = " · ".join(
            part
            for part in (
                source_name,
                f"本地已发布 {local_last_chapter}",
                f"站点 {last_chapter}" if last_chapter else "",
            )
            if part
        )
    reading_last_chapter = _public_search_text(
        item.get("readingLastChapter") or default_reading_last_chapter,
        max_length=800,
    )
    # Lane-scoped bookUrl host already differs; for multi-source fusion, also
    # stamp a stable lane token into the public bookUrl query so Reading does
    # not collapse LAN/public rows that share the same bookId path.
    book_url = f"{base_api}/api/legado/book/{book_id}"
    if lane == "lan":
        book_url = f"{book_url}?lane=lan"
    public_item = {
        "displayType": "aggregate" if is_aggregate else "source",
        "resultKind": "aggregate" if is_aggregate else "source",
        "sourceId": source_id,
        "sourceName": source_name,
        "readingSourceName": source_name,
        "name": _public_search_text(item.get("name"), max_length=500),
        "author": _public_search_text(item.get("author"), max_length=300),
        "coverUrl": _public_search_text(item.get("coverUrl"), max_length=4096),
        "intro": _public_search_text(item.get("intro"), max_length=6000),
        "kind": _public_search_text(item.get("kind"), max_length=500),
        "lastChapter": last_chapter,
        "readingLastChapter": reading_last_chapter,
        "wordCount": item.get("wordCount", ""),
        "bookId": book_id,
        "bookUrl": book_url,
        "networkLane": lane,
    }
    if source_id == VIRTUAL_SOURCE_ID:
        for key in (
            "aggregateBookId",
            "libraryStatus",
            "searchVisibilityStatus",
            "processedChapters",
            "visibleProcessedChapters",
            "totalChapters",
        ):
            if key in item:
                public_item[key] = item[key]
    return public_item


def _user_subscribed_book_ids(user_id: str) -> set[str]:
    """Return only the caller's active/paused subscriptions.

    Archived rows never earn personal ranking, and another user's subscription
    must never influence this session. Any failure degrades to an empty set:
    ranking metadata is never a reason to fail a search.
    """
    user = str(user_id or "").strip()
    if not user:
        return set()
    db_path = getattr(user_subscriptions_service, "db_path", None) or getattr(
        library_books_service, "db_path", None
    )
    if not db_path:
        try:
            from app.config import DB_PATH

            db_path = DB_PATH
        except Exception:
            return set()
    try:
        conn = sqlite3.connect(str(db_path), timeout=5.0)
    except Exception:
        logger.debug("Subscribed book id lookup failed to open the database", exc_info=True)
        return set()
    try:
        rows = conn.execute(
            """
            SELECT aggregate_book_id
            FROM user_book_subscriptions
            WHERE user_id = ? AND status IN ('active', 'paused')
            """,
            (user,),
        ).fetchall()
    except Exception:
        logger.debug("Subscribed book id lookup failed", exc_info=True)
        return set()
    finally:
        conn.close()
    return {str(row[0]) for row in rows if row and str(row[0] or "")}


def _collect_library_search_items(
    *,
    keyword: str,
    page: int,
    base_api: str,
    user_id: str,
    limit: int = _READING_SEARCH_PAGE_SIZE,
) -> list[dict]:
    """Subscription library first, then published shared books (same keyword).

    Only used on Legado search page=1 so later pages can carry third-party hits
    without re-emitting the same library rows. ``limit`` freezes the local page
    pool; the default keeps the historical first-screen size.
    """
    raw_items: list[dict] = []
    if not keyword.strip() or page > 1:
        return raw_items
    safe_limit = max(1, min(int(limit or _READING_SEARCH_PAGE_SIZE), 200))
    try:
        fast_query = getattr(
            user_subscriptions_service, "list_visible_books_for_search", None
        )
        if callable(fast_query):
            books = fast_query(user_id, keyword=keyword, limit=safe_limit)
            raw_items.extend(
                library_books_service.build_search_injected_item(book, base_api=base_api)
                for book in books
                if isinstance(book, dict)
                and book.get("searchVisibilityStatus") == "visible"
                and int(book.get("visibleProcessedChapters", 0) or 0) > 0
            )
            return raw_items
    except Exception:
        logger.exception("Reading shared-book fast search failed")

    try:
        subscribed_books = user_subscriptions_service.list_books(
            user_id,
            library_books_service,
            keyword=keyword,
        )
        raw_items.extend(
            library_books_service.build_search_injected_item(book, base_api=base_api)
            for book in subscribed_books
            if isinstance(book.get("subscription"), dict)
            and book["subscription"].get("status") in {"active", "paused"}
            and book.get("searchVisibilityStatus") == "visible"
            and int(book.get("visibleProcessedChapters", 0) or 0) > 0
        )
    except Exception:
        logger.exception("Reading subscribed-book search failed")

    try:
        published = library_books_service.page_published_books(
            keyword=keyword,
            page=1,
            page_size=min(safe_limit, 100),
        )
        raw_items.extend(
            library_books_service.build_search_injected_item(book, base_api=base_api)
            for book in published["items"]
        )
    except Exception:
        logger.exception("Reading published-book search failed")
    return raw_items


def _publicize_search_items(
    raw_items: list[dict],
    *,
    base_api: str,
    allowed_source_ids: set[str],
) -> list[dict]:
    items: list[dict] = []
    seen_book_ids: set[str] = set()
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        public_item = _public_legado_search_item(
            item,
            base_api=base_api,
            allowed_source_ids=allowed_source_ids,
        )
        if public_item is None:
            continue
        book_id = public_item["bookId"]
        if book_id in seen_book_ids:
            continue
        seen_book_ids.add(book_id)
        items.append(public_item)
    return items


def _legado_search_payload(
    *,
    keyword: str,
    page: int,
    base_api: str,
    user_id: str,
    allowed_source_ids: set[str],
    snapshot: dict | None = None,
    library_items: list[dict] | None = None,
    third_party_items: list[dict] | None = None,
) -> dict:
    if third_party_items is None:
        snapshot_items = (snapshot or {}).get("items", [])
        third_party_items = [
            item
            for item in snapshot_items
            if isinstance(item, dict) and item.get("sourceId") != VIRTUAL_SOURCE_ID
        ] if isinstance(snapshot_items, list) else []
    raw_items: list[dict] = []
    if library_items is not None:
        raw_items.extend(library_items)
    elif keyword.strip() and page <= 1:
        raw_items.extend(
            _collect_library_search_items(
                keyword=keyword,
                page=1,
                base_api=base_api,
                user_id=user_id,
            )
        )

    raw_items.extend(third_party_items or [])
    items = _publicize_search_items(
        raw_items,
        base_api=base_api,
        allowed_source_ids=allowed_source_ids,
    )

    return {
        "implemented": True,
        "keyword": keyword,
        "page": page,
        "items": items,
        "jobId": str((snapshot or {}).get("jobId", "") or ""),
        "status": str((snapshot or {}).get("status", "completed") or "completed"),
        "liveSearchPending": bool((snapshot or {}).get("liveSearchPending", False)),
    }


def _progress_key(user_id: str, keyword: str, *, lane: str = "public") -> str:
    """Per-user, per-keyword, per-network-lane search pagination state.

    LAN and public book sources must not share page2 continuation / emitted_ids,
    or dual-import multi-source search fuses progressive batches.
    """
    lane_key = "lan" if str(lane or "").strip().lower() == "lan" else "public"
    return f"{user_id}\n{keyword.strip().casefold()}\n{lane_key}"


def _legado_search_mode_for_lane(lane: str) -> str:
    """Isolate SearchCoordinator sessions by network lane without changing plugins."""
    return "source_lan" if str(lane or "").strip().lower() == "lan" else "source"


class ReadingSearchSession:
    """One Reading search page pool for a ``(user, keyword, lane)`` triplet.

    State is stored in a plain dict (``legacy_dict``) so callers and tests that
    already inspect ``_legado_search_progress[key]`` keep working: every typed
    property reads and writes the same mapping object.
    """

    def __init__(self, legacy_dict: dict[str, Any] | None = None) -> None:
        self.legacy_dict: dict[str, Any] = (
            legacy_dict if legacy_dict is not None else {}
        )

    # -- dict compatibility ------------------------------------------------
    def get(self, key: str, default: Any = None) -> Any:
        return self.legacy_dict.get(key, default)

    def setdefault(self, key: str, default: Any) -> Any:
        return self.legacy_dict.setdefault(key, default)

    def __getitem__(self, key: str) -> Any:
        return self.legacy_dict[key]

    def __setitem__(self, key: str, value: Any) -> None:
        self.legacy_dict[key] = value

    def __contains__(self, key: str) -> bool:
        return key in self.legacy_dict

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"ReadingSearchSession({self.legacy_dict!r})"

    # -- typed views --------------------------------------------------------
    def _float(self, key: str) -> float:
        try:
            return float(self.legacy_dict.get(key) or 0.0)
        except (TypeError, ValueError):
            return 0.0

    def _int(self, key: str) -> int:
        try:
            return int(self.legacy_dict.get(key) or 0)
        except (TypeError, ValueError):
            return 0

    @property
    def job_id(self) -> str:
        return str(self.legacy_dict.get("job_id") or "")

    @job_id.setter
    def job_id(self, value: str) -> None:
        self.legacy_dict["job_id"] = str(value or "")

    @property
    def started_at(self) -> float:
        return self._float("started_at")

    @started_at.setter
    def started_at(self, value: float) -> None:
        self.legacy_dict["started_at"] = float(value or 0.0)

    @property
    def generation(self) -> int:
        return self._int("generation")

    @generation.setter
    def generation(self, value: int) -> None:
        self.legacy_dict["generation"] = int(value or 0)

    @property
    def last_page1_at(self) -> float:
        return self._float("last_page1_at")

    @last_page1_at.setter
    def last_page1_at(self, value: float) -> None:
        self.legacy_dict["last_page1_at"] = float(value or 0.0)

    @property
    def last_accessed_at(self) -> float:
        return self._float("last_accessed_at")

    @last_accessed_at.setter
    def last_accessed_at(self, value: float) -> None:
        self.legacy_dict["last_accessed_at"] = float(value or 0.0)

    @property
    def expires_at(self) -> float:
        return self._float("expires_at")

    @expires_at.setter
    def expires_at(self, value: float) -> None:
        self.legacy_dict["expires_at"] = float(value or 0.0)

    @property
    def emitted_ids(self) -> set[str]:
        value = self.legacy_dict.get("emitted_ids")
        if not isinstance(value, set):
            value = set(value or ())
            self.legacy_dict["emitted_ids"] = value
        return value

    @emitted_ids.setter
    def emitted_ids(self, value: set[str]) -> None:
        self.legacy_dict["emitted_ids"] = set(value or ())

    @property
    def pages(self) -> dict[int, list[str]]:
        value = self.legacy_dict.get("pages")
        if not isinstance(value, dict):
            value = {}
            self.legacy_dict["pages"] = value
        return value

    @pages.setter
    def pages(self, value: dict[int, list[str]]) -> None:
        self.legacy_dict["pages"] = dict(value or {})

    @property
    def items_by_id(self) -> dict[str, dict]:
        value = self.legacy_dict.get("items_by_id")
        if not isinstance(value, dict):
            value = {}
            self.legacy_dict["items_by_id"] = value
        return value

    @property
    def local_pool_ids(self) -> list[str]:
        value = self.legacy_dict.get("local_pool_ids")
        if not isinstance(value, list):
            value = []
            self.legacy_dict["local_pool_ids"] = value
        return value

    @property
    def local_cursor(self) -> int:
        return self._int("local_cursor")

    @local_cursor.setter
    def local_cursor(self, value: int) -> None:
        self.legacy_dict["local_cursor"] = max(0, int(value or 0))

    @property
    def page_locks(self) -> dict[int, Any]:
        value = self.legacy_dict.get("page_locks")
        if not isinstance(value, dict):
            value = {}
            self.legacy_dict["page_locks"] = value
        return value

    @property
    def subscribed_book_ids(self) -> set[str]:
        value = self.legacy_dict.get("subscribed_book_ids")
        if not isinstance(value, set):
            value = {str(item) for item in (value or []) if str(item)}
            self.legacy_dict["subscribed_book_ids"] = value
        return value

    @subscribed_book_ids.setter
    def subscribed_book_ids(self, value: Any) -> None:
        self.legacy_dict["subscribed_book_ids"] = {
            str(item) for item in (value or set()) if str(item)
        }

    @property
    def emitted_tier4_count(self) -> int:
        return self._int("emitted_tier4_count")

    @emitted_tier4_count.setter
    def emitted_tier4_count(self, value: int) -> None:
        self.legacy_dict["emitted_tier4_count"] = max(0, int(value or 0))


def _coerce_reading_session(entry: Any) -> ReadingSearchSession | None:
    if isinstance(entry, ReadingSearchSession):
        return entry
    if isinstance(entry, dict):
        return ReadingSearchSession(entry)
    return None


def _load_reading_session(progress_key: str) -> ReadingSearchSession | None:
    with _legado_search_progress_lock:
        entry = _legado_search_progress.get(progress_key)
    session = _coerce_reading_session(entry)
    if session is not None:
        session.last_accessed_at = _reading_search_now()
    return session


def _store_reading_session(
    progress_key: str, session: ReadingSearchSession
) -> ReadingSearchSession:
    session.last_accessed_at = _reading_search_now()
    with _legado_search_progress_lock:
        _legado_search_progress[progress_key] = session.legacy_dict
    _evict_reading_search_sessions()
    return session


def _reading_session_value(entry: Any, key: str, default: Any = None) -> Any:
    """Read one field from a typed session, a raw dict, or a stub object."""
    if isinstance(entry, ReadingSearchSession):
        return entry.legacy_dict.get(key, default)
    if isinstance(entry, dict):
        return entry.get(key, default)
    return getattr(entry, key, default)


def _reading_session_float(entry: Any, key: str, default: float = 0.0) -> float:
    try:
        return float(_reading_session_value(entry, key, default) or default)
    except (TypeError, ValueError):
        return default


def _estimate_reading_payload_bytes(value: Any) -> int:
    """Cheap size estimate used only for the in-memory session budget."""
    if value is None:
        return 0
    if isinstance(value, str):
        return len(value.encode("utf-8", "ignore")) + 8
    if isinstance(value, (bytes, bytearray)):
        return len(value) + 8
    if isinstance(value, (bool, int, float)):
        return 8
    if isinstance(value, dict):
        return 16 + sum(
            _estimate_reading_payload_bytes(key)
            + _estimate_reading_payload_bytes(item)
            for key, item in value.items()
        )
    if isinstance(value, (list, tuple, set, frozenset)):
        return 16 + sum(_estimate_reading_payload_bytes(item) for item in value)
    return len(str(value).encode("utf-8", "ignore")) + 8


def _estimate_reading_session_bytes(entry: Any) -> int:
    total = 0
    for key in (
        "emitted_ids",
        "pages",
        "items_by_id",
        "local_pool_ids",
        "subscribed_book_ids",
    ):
        total += _estimate_reading_payload_bytes(_reading_session_value(entry, key))
    return max(total, 1)


def _reading_session_is_active(entry: Any, now: float) -> bool:
    """Active means the retry window is open or a backend job is still running."""
    expires_at = _reading_session_float(entry, "expires_at")
    if expires_at and expires_at <= now:
        return False
    last_page1_at = _reading_session_float(entry, "last_page1_at")
    if last_page1_at and now - last_page1_at <= _READING_SEARCH_RETRY_WINDOW_SECONDS:
        return True
    job_id = str(_reading_session_value(entry, "job_id", "") or "")
    if not job_id or _legado_search_service is None:
        return False
    return _search_session_status(_legado_search_service, job_id) in {
        "pending",
        "running",
    }


def _evict_reading_search_sessions(now: float | None = None) -> int:
    """Bound the Reading search session pool by TTL, count and bytes.

    Expired entries always go; an entry inside its retry window or backed by a
    running job is never evicted, so a reader paging through results cannot lose
    continuation state to a background cleanup.
    """
    current = float(_reading_search_now() if now is None else now)
    with _legado_search_progress_lock:
        entries = dict(_legado_search_progress)
    if not entries:
        return 0

    def expired(key: str, entry: Any) -> bool:
        expires_at = _reading_session_float(entry, "expires_at")
        return bool(expires_at) and expires_at <= current

    evicted_keys = [key for key, entry in entries.items() if expired(key, entry)]
    remaining = {
        key: entry for key, entry in entries.items() if key not in set(evicted_keys)
    }

    def within_budget() -> bool:
        if len(remaining) > _READING_SEARCH_SESSION_MAX_COUNT:
            return False
        return (
            sum(_estimate_reading_session_bytes(entry) for entry in remaining.values())
            <= _READING_SEARCH_SESSION_MAX_BYTES
        )

    if not within_budget():
        ordered = sorted(
            remaining.items(),
            key=lambda pair: (
                _reading_session_float(pair[1], "last_accessed_at"),
                _reading_session_float(pair[1], "started_at"),
            ),
        )
        for key, entry in ordered:
            if within_budget():
                break
            if _reading_session_is_active(entry, current):
                continue
            evicted_keys.append(key)
            remaining.pop(key, None)

    if not evicted_keys:
        return 0

    evicted_set = set(evicted_keys)
    with _legado_search_progress_lock:
        for key in evicted_set:
            _legado_search_progress.pop(key, None)
        active_job_ids = {
            str(_reading_session_value(entry, "job_id", "") or "")
            for entry in _legado_search_progress.values()
        }
        active_job_ids.discard("")

    with _legado_search_owners_lock:
        for job_id in list(_legado_search_owners):
            if not job_id or job_id in active_job_ids:
                continue
            task = _legado_deadline_tasks.get(job_id)
            if task is not None and not task.done():
                continue
            _legado_search_owners.pop(job_id, None)

    for job_id in list(_legado_deadline_tasks):
        if not job_id or job_id in active_job_ids:
            continue
        task = _legado_deadline_tasks.get(job_id)
        if task is None or task.done():
            _legado_deadline_tasks.pop(job_id, None)

    return len(evicted_keys)


def _search_session_status(search_service: Any, job_id: str) -> str:
    if not job_id:
        return ""
    getter = getattr(search_service, "get_session", None)
    if not callable(getter):
        return ""
    try:
        session = getter(job_id)
    except Exception:
        logger.debug("Reading search session lookup failed", exc_info=True)
        return ""
    return str(getattr(session, "status", "") or "")


def _reading_session_snapshot(
    session: ReadingSearchSession,
    search_service: Any,
    *,
    status_hint: str = "",
) -> dict:
    job_id = session.job_id
    if not job_id:
        return {"jobId": "", "status": "completed", "liveSearchPending": False}
    status = (
        status_hint
        or _search_session_status(search_service, job_id)
        or "running"
    )
    return {
        "jobId": job_id,
        "status": status,
        "liveSearchPending": status not in _TERMINAL_SEARCH_STATUSES,
    }


def _reading_session_usable(
    session: ReadingSearchSession, *, user_id: str
) -> bool:
    """True when a later page has an unexpired page1 to continue."""
    if session.pages or session.local_pool_ids:
        return True
    job_id = session.job_id
    return bool(job_id and _owns_legado_search(job_id, user_id))


def _empty_reading_search_page(
    *,
    keyword: str,
    page: int,
    base_api: str,
    user_id: str,
    allowed_source_ids: set[str],
) -> dict:
    return _legado_search_payload(
        keyword=keyword,
        page=page,
        base_api=base_api,
        user_id=user_id,
        allowed_source_ids=allowed_source_ids,
        library_items=[],
        third_party_items=[],
        snapshot={"jobId": "", "status": "completed", "liveSearchPending": False},
    )


def _visible_library_book_ids(aggregate_book_ids: list[str]) -> set[str]:
    """Light SQL check that frozen shared-book ids are still searchable."""
    ids = {str(value or "").strip() for value in aggregate_book_ids}
    ids.discard("")
    if not ids:
        return set()
    db_path = getattr(library_books_service, "db_path", None)
    if not db_path:
        return ids
    placeholders = ",".join("?" for _ in ids)
    try:
        with sqlite3.connect(str(db_path)) as conn:
            rows = conn.execute(
                f"""
                SELECT aggregate_book_id
                FROM aggregate_book_tasks
                WHERE aggregate_book_id IN ({placeholders})
                  AND search_visibility_status = 'visible'
                  AND COALESCE(visible_processed_chapters, 0) > 0
                """,
                tuple(sorted(ids)),
            ).fetchall()
    except sqlite3.Error:
        logger.debug("Reading search replay visibility check failed", exc_info=True)
        return ids
    return {str(row[0] or "") for row in rows}


def _replay_page_items(
    session: ReadingSearchSession,
    page: int,
    *,
    base_api: str,
    allowed_source_ids: set[str],
) -> list[dict]:
    """Re-validate one already-fixed page without backfilling removed rows."""
    page_ids = session.pages.get(page) or []
    if not page_ids:
        return []
    items_by_id = session.items_by_id
    raw_items: list[dict] = []
    local_ids: list[str] = []
    for book_id in page_ids:
        item = items_by_id.get(book_id)
        if not isinstance(item, dict):
            continue
        if str(item.get("sourceId") or "") == VIRTUAL_SOURCE_ID:
            aggregate_book_id = str(item.get("aggregateBookId") or "").strip()
            if aggregate_book_id:
                local_ids.append(aggregate_book_id)
        raw_items.append(item)
    if local_ids:
        visible = _visible_library_book_ids(local_ids)
        raw_items = [
            item
            for item in raw_items
            if str(item.get("sourceId") or "") != VIRTUAL_SOURCE_ID
            or not str(item.get("aggregateBookId") or "").strip()
            or str(item.get("aggregateBookId") or "") in visible
        ]
    return [
        item
        for item in raw_items
        if str(item.get("sourceId") or "") in allowed_source_ids
        or str(item.get("sourceId") or "") == VIRTUAL_SOURCE_ID
    ]


def _remember_reading_items(
    session: ReadingSearchSession,
    items: list[dict],
    *,
    base_api: str,
    allowed_source_ids: set[str],
) -> list[tuple[str, dict]]:
    remembered: list[tuple[str, dict]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        book_id = _item_book_id(
            item, base_api=base_api, allowed_source_ids=allowed_source_ids
        )
        if not book_id:
            continue
        if book_id not in session.items_by_id:
            session.items_by_id[book_id] = dict(item)
        remembered.append((book_id, session.items_by_id[book_id]))
    return remembered


def _page_lock(session: ReadingSearchSession, page: int) -> asyncio.Lock:
    """Per-page single-flight lock, rebound when the event loop changes."""
    loop = asyncio.get_running_loop()
    with _legado_search_progress_lock:
        locks = session.page_locks
        entry = locks.get(page)
        stored_loop: Any = None
        lock: asyncio.Lock | None = None
        if isinstance(entry, tuple) and len(entry) == 2:
            stored_loop, lock = entry
            if not isinstance(lock, asyncio.Lock):
                lock = None
        if lock is None or stored_loop is not loop:
            lock = asyncio.Lock()
            locks[page] = (loop, lock)
        return lock


def _filter_supported_kwargs(fn: Any, kwargs: dict[str, Any]) -> dict[str, Any]:
    """Drop optional kwargs a duck-typed search service does not accept.

    Keeps one call site working against both the real ``SearchJobService`` and
    lightweight test doubles that predate newly added optional parameters.
    Only parameter names are filtered; no exception is swallowed.
    """
    try:
        signature = inspect.signature(fn)
    except (TypeError, ValueError):
        return dict(kwargs)
    parameters = signature.parameters
    if any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD
        for parameter in parameters.values()
    ):
        return dict(kwargs)
    return {key: value for key, value in kwargs.items() if key in parameters}


def _third_party_snapshot_items(
    search_service: SearchJobService,
    job_id: str,
    *,
    base_api: str,
) -> tuple[list[dict], dict | None]:
    snapshot = search_service.session_snapshot(
        job_id,
        **_filter_supported_kwargs(
            search_service.session_snapshot,
            {
                "base_api": base_api,
                "include_official_sources": False,
                "reading_author_match": True,
                "include_library_injection": False,
            },
        ),
    )
    if not isinstance(snapshot, dict):
        return [], None
    items = [
        item
        for item in (snapshot.get("items") or [])
        if isinstance(item, dict) and item.get("sourceId") != VIRTUAL_SOURCE_ID
    ]
    return items, snapshot


def _item_book_id(item: dict, *, base_api: str, allowed_source_ids: set[str]) -> str:
    public_item = _public_legado_search_item(
        item,
        base_api=base_api,
        allowed_source_ids=allowed_source_ids,
    )
    return str((public_item or {}).get("bookId") or "")


def _normalize_search_text(value: str) -> str:
    return "".join(str(value or "").lower().split())


def _has_exact_title_hit(items: list[dict], keyword: str) -> bool:
    """True when one item's title is exactly the searched keyword."""
    target = _normalize_search_text(keyword)
    if not target:
        return False
    for item in items:
        if not isinstance(item, dict):
            continue
        if _normalize_search_text(item.get("name", "")) == target:
            return True
    return False


def _has_strong_reading_hit(items: list[dict], keyword: str) -> bool:
    """Exact title, exact real author, or a score at the global filter."""
    from app.services.live_acceptance import normalize_author_key

    target = _normalize_search_text(keyword)
    if not target:
        return False
    author_target = normalize_author_key(keyword)
    for item in items:
        if not isinstance(item, dict):
            continue
        if _normalize_search_text(item.get("name", "")) == target:
            return True
        author = normalize_author_key(str(item.get("author", "") or ""))
        if author and author_target and author == author_target:
            return True
        if int(item.get("score", 0) or 0) >= 100:
            return True
    return False


async def _wait_for_legado_search(
    search_service: SearchJobService,
    job_id: str,
    wait_ms: int,
    *,
    stop_on_first_result: bool = False,
    known_book_ids: set[str] | None = None,
    base_api: str = "",
    allowed_source_ids: set[str] | None = None,
) -> str:
    """Wait briefly for third-party progress on one Legado search page.

    Returns:
    - ``ready``: new book ids appeared (or first hit when known_book_ids empty)
    - ``terminal``: job finished
    - ``deadline``: page wait elapsed
    """
    known = known_book_ids or set()
    allowed = allowed_source_ids or set()
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max(0, wait_ms) / 1000
    while True:
        session = search_service.get_session(job_id)
        if session is None or session.status in _TERMINAL_SEARCH_STATUSES:
            return "terminal"
        if stop_on_first_result:
            visible_getter = getattr(search_service, "reading_visible_items", None)
            if callable(visible_getter):
                visible = visible_getter(
                    job_id,
                    base_api=base_api,
                    include_official_sources=False,
                )
            else:
                visible = [
                    dict(item)
                    for item in (getattr(session, "live_items", None) or [])
                    if isinstance(item, dict)
                ]
            public_items = _publicize_search_items(
                visible,
                base_api=base_api,
                allowed_source_ids=allowed,
            )
            for item in public_items:
                book_id = str(item.get("bookId") or "")
                if book_id and book_id not in known:
                    return "ready"
        remaining = deadline - loop.time()
        if remaining <= 0:
            return "deadline"
        await asyncio.sleep(min(_READING_SEARCH_POLL_SECONDS, remaining))


async def _enforce_legado_search_deadline(
    search_service: SearchJobService,
    job_id: str,
    wait_ms: int,
) -> None:
    try:
        await asyncio.sleep(max(0, wait_ms) / 1000)
        session = search_service.get_session(job_id)
        if session is None or session.status in _TERMINAL_SEARCH_STATUSES:
            return
        search_service.cancel_job(job_id)
    except Exception:
        logger.debug("Failed to enforce reading search deadline for %s", job_id, exc_info=True)


def _track_legado_deadline_task(job_id: str, task: asyncio.Task[None]) -> None:
    # Keep a strong ref so the hard-stop task is not GC'd mid-flight, and never
    # register two deadlines for the same reused job.
    existing = _legado_deadline_tasks.get(job_id)
    if existing is not None and not existing.done():
        task.cancel()
        return
    _legado_deadline_tasks[job_id] = task

    def _forget(completed: asyncio.Task[None]) -> None:
        if _legado_deadline_tasks.get(job_id) is completed:
            _legado_deadline_tasks.pop(job_id, None)

    task.add_done_callback(_forget)


def _validated_aggregate_book_id(value: str) -> str:
    return _validated_legado_identifier(value, field="aggregateBookId")


async def _create_or_get_book_for_subscription(group: dict, user_id: str, existing: dict | None) -> dict:
    current_subscription = (
        user_subscriptions_service.get(user_id, existing["aggregateBookId"])
        if existing else None
    )
    if not current_subscription or current_subscription.get("status") == "archived":
        user_subscriptions_service.check_capacity(
            user_id, creates_shared_book=existing is None
        )
    try:
        return await library_books_service.create_or_get_shared_book(
            group, actor_user_id=user_id
        )
    except sqlite3.IntegrityError:
        raced_book = library_books_service.find_existing_book(group)
        if not raced_book:
            raise
        return {"created": False, "book": raced_book}


def _safe_user_book(book: dict | None) -> dict:
    source = book or {}
    result = {key: source[key] for key in _USER_BOOK_FIELDS if key in source}
    for key in ("subscription", "personalProgress", "provisioning", "bookState"):
        value = source.get(key)
        if isinstance(value, dict):
            result[key] = dict(value)
    return result


def _require_book_access(user, aggregate_book_id: str) -> dict | None:
    if user.role == "admin":
        return user_subscriptions_service.get(user.user_id, aggregate_book_id)
    subscription = user_subscriptions_service.get(user.user_id, aggregate_book_id)
    if not subscription:
        raise HTTPException(status_code=404, detail="书籍不存在")
    return subscription


def _book_needs_subscription_wake(
    book: dict,
    provisioning: dict,
) -> bool:
    shared_status = str(book.get("status", "") or "active").lower()
    if shared_status in {"paused", "archived"}:
        return False
    return bool(
        book.get("searchVisibilityStatus") != "visible"
        or shared_status == "error"
        or not provisioning.get("firstReadableChapter")
    )


async def _run_subscription_wake(scheduler: SharedBookScheduler) -> None:
    try:
        await scheduler.run_manual_until_idle()
    except Exception:
        logger.warning("Subscription provisioning runner failed", exc_info=True)


def _schedule_subscription_wake(
    book: dict,
    *,
    payload: dict | None,
    provisioning: dict,
) -> bool:
    """Wake shared processing without changing any personal subscription setting."""
    if not _book_needs_subscription_wake(book, provisioning):
        return False
    aggregate_book_id = str(book.get("aggregateBookId", "") or "")
    processing_payload = (
        dict(payload)
        if isinstance(payload, dict) and payload
        else library_books_service.load_payload(aggregate_book_id)
    )
    if not aggregate_book_id or not processing_payload:
        logger.warning(
            "Skipped subscription wake because processing payload is missing: bookId=%s",
            aggregate_book_id,
        )
        return False
    try:
        processor = AggregateProcessor()
        enqueue_result = processor.enqueue_book(
            aggregate_book_id,
            processing_payload,
            next_check_time=datetime.now(timezone.utc).isoformat(),
        )
        if not enqueue_result.get("queued"):
            return False
        scheduler = SharedBookScheduler(processor=processor)
        if (
            book.get("searchVisibilityStatus") != "visible"
            or not provisioning.get("firstReadableChapter")
        ):
            scheduler.enqueue_initial_subscription(
                aggregate_book_id,
                payload=processing_payload,
                book_name=book.get("name", ""),
                author=book.get("author", ""),
            )
        else:
            scheduler.enqueue_manual_update(
                aggregate_book_id,
                reason=SharedBookJobType.BOOK_UPDATE_CHECK.value,
                payload=processing_payload,
                book_name=book.get("name", ""),
                author=book.get("author", ""),
            )
        asyncio.create_task(_run_subscription_wake(scheduler))
        return True
    except Exception:
        logger.warning(
            "Failed to wake shared processing for %s",
            aggregate_book_id,
            exc_info=True,
        )
        return False


@router.post("/search")
@public_router.post("/search")
async def subscription_search(request: Request, payload: dict):
    user = auth_service.require_user(request)
    unknown = set(payload) - {"keyword", "page"}
    if unknown:
        raise HTTPException(status_code=422, detail=f"不支持的字段: {', '.join(sorted(unknown))}")
    raw_keyword = payload.get("keyword", "")
    if not isinstance(raw_keyword, str):
        raise HTTPException(status_code=422, detail="keyword 必须是字符串")
    keyword = raw_keyword.strip()
    if len(keyword) > 200 or any(ord(character) < 32 for character in keyword):
        raise HTTPException(status_code=422, detail="keyword 长度或内容无效")
    page = _search_page(payload)
    if not keyword:
        return {
            "implemented": True,
            "jobId": "",
            "keyword": keyword,
            "page": page,
            "cards": [],
            "status": "completed",
            "liveSearchPending": False,
        }
    try:
        subscription_rate_limiter.check(user.user_id, "search")
    except SubscriptionLimitError as exc:
        raise _limit_exception(exc) from exc

    job = subscription_search_service.create_job(
        keyword=keyword, page=page, owner_user_id=user.user_id
    )
    snapshot = subscription_search_service.snapshot(job.job_id)
    snapshot["viewer"] = {"userId": user.user_id, "role": user.role}
    return snapshot


@router.get("/search/{job_id}")
@public_router.get("/search/{job_id}")
def get_subscription_search(request: Request, job_id: str):
    user = auth_service.require_user(request)
    if not subscription_search_service.get_job_for_user(job_id, user.user_id):
        raise HTTPException(status_code=404, detail="搜索任务不存在")
    return subscription_search_service.snapshot(job_id)


@router.post("/search/{job_id}/cards/{candidate_id}/subscribe")
@public_router.post("/search/{job_id}/cards/{candidate_id}/subscribe")
async def subscribe_candidate(request: Request, job_id: str, candidate_id: str, payload: dict | None = None):
    user = auth_service.require_user(request)
    group = subscription_search_service.find_card_group_for_user(
        job_id, candidate_id, user.user_id
    )
    if not group:
        raise HTTPException(status_code=404, detail="候选书籍不存在")
    payload = payload or {}
    unknown = set(payload) - {"startChapterIndex", "autoArchiveOnComplete"}
    if unknown:
        raise HTTPException(status_code=422, detail=f"不支持的字段: {', '.join(sorted(unknown))}")
    start_chapter_index = _start_chapter_index(payload)
    auto_archive = _auto_archive_on_complete(payload)
    try:
        subscription_rate_limiter.check(user.user_id, "create")
    except SubscriptionLimitError as exc:
        raise _limit_exception(exc) from exc
    existing = library_books_service.find_existing_book(group)
    previous_subscription = (
        user_subscriptions_service.get(user.user_id, existing["aggregateBookId"])
        if existing
        else None
    )
    try:
        if existing is None:
            async with _shared_book_creation_guard():
                existing = library_books_service.find_existing_book(group)
                created = await _create_or_get_book_for_subscription(
                    group, user.user_id, existing
                )
                subscription, subscription_created = user_subscriptions_service.ensure(
                    user.user_id,
                    created["book"]["aggregateBookId"],
                    start_chapter_index=start_chapter_index,
                    auto_archive_on_complete=auto_archive,
                )
        else:
            created = await _create_or_get_book_for_subscription(
                group, user.user_id, existing
            )
            subscription, subscription_created = user_subscriptions_service.ensure(
                user.user_id,
                created["book"]["aggregateBookId"],
                start_chapter_index=start_chapter_index,
                auto_archive_on_complete=auto_archive,
            )
    except SubscriptionLimitError as exc:
        raise _limit_exception(exc) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    book = created["book"]
    safe_book = _safe_user_book(book)
    provisioning = library_books_service.provisioning_summary(
        book["aggregateBookId"],
        start_chapter_index=subscription["startChapterIndex"],
    )
    subscription_activated = bool(
        created.get("created")
        or subscription_created
        or not previous_subscription
        or previous_subscription.get("status") != "active"
    )
    wake_requested = bool(
        subscription_activated
        and _schedule_subscription_wake(
            book,
            payload=created.get("payload"),
            provisioning=provisioning,
        )
    )
    return {
        "ok": True,
        "created": bool(created.get("created")),
        "sharedBookCreated": bool(created.get("created")),
        "subscriptionCreated": subscription_created,
        "book": safe_book,
        "subscription": subscription,
        "provisioning": provisioning,
        "processingWakeRequested": wake_requested,
        "subscriptionConfig": {
            "coverUrl": book.get("coverUrl", ""),
            "name": book.get("name", ""),
            "author": book.get("author", ""),
            "intro": book.get("intro", ""),
            "bookStatus": book.get("bookStatus", ""),
            "totalChaptersAtSubscribe": book.get("totalChaptersAtSubscribe", 0),
            "startChapterIndex": subscription["startChapterIndex"],
            "autoArchiveOnComplete": subscription["autoArchiveOnComplete"],
            "primarySourceName": book.get("primarySourceName", ""),
        },
    }


@router.post("/books/{aggregate_book_id}/source-map/refresh")
async def refresh_library_book_source_map(request: Request, aggregate_book_id: str, payload: dict | None = None):
    auth_service.require_admin(request)
    _reject_legado_query_anomalies(request, set())
    aggregate_book_id = _validated_aggregate_book_id(aggregate_book_id)
    from app.api.console import _manual_source_map_refresh

    result = _manual_source_map_refresh(aggregate_book_id, payload=payload)
    if asyncio.iscoroutine(result):
        result = await result
    if not result.get("ok") and result.get("error") == "书籍不存在":
        raise HTTPException(status_code=404, detail="书籍不存在")
    return result


@router.get("/library")
def list_library(request: Request, keyword: str = ""):
    auth_service.require_admin(request)
    _reject_legado_query_anomalies(request, {"keyword"})
    keyword = _validated_legado_text(keyword, field="keyword", max_length=200)
    items = library_books_service.list_books(keyword=keyword, include_hidden=True)
    return {"items": items, "total": len(items)}


@router.get("/library/mine")
@public_router.get("/library/mine")
def list_my_library(request: Request, keyword: str = ""):
    user = auth_service.require_user(request)
    _reject_legado_query_anomalies(request, {"keyword"})
    keyword = _validated_legado_text(keyword, field="keyword", max_length=200)
    items = user_subscriptions_service.list_books(
        user.user_id, library_books_service, keyword=keyword
    )
    return {"items": [_safe_user_book(item) for item in items], "total": len(items)}


@router.get("/books/{aggregate_book_id}")
@public_router.get("/books/{aggregate_book_id}")
def get_library_book(request: Request, aggregate_book_id: str):
    user = auth_service.require_user(request)
    _reject_legado_query_anomalies(request, set())
    aggregate_book_id = _validated_aggregate_book_id(aggregate_book_id)
    subscription = _require_book_access(user, aggregate_book_id)
    detail = library_books_service.get_shared_book_detail(aggregate_book_id)
    if not detail.get("found"):
        raise HTTPException(status_code=404, detail="书籍不存在")
    detail = {
        "bookId": aggregate_book_id,
        "found": True,
        "book": _safe_user_book(detail.get("book")),
        "bookState": dict(detail.get("bookState") or {}),
        "sourceSnapshotProgress": detail.get("sourceSnapshotProgress"),
    }
    detail["subscription"] = subscription
    if subscription:
        delivery = library_books_service.subscription_delivery_summary(
            aggregate_book_id,
            start_chapter_index=subscription.get("startChapterIndex", 1),
        )
        detail["personalProgress"] = delivery["personalProgress"]
        detail["provisioning"] = delivery["provisioning"]
    return detail


@router.get("/books/{aggregate_book_id}/chapters")
@public_router.get("/books/{aggregate_book_id}/chapters")
def list_library_book_chapters(
    request: Request,
    aggregate_book_id: str,
    page: int = 1,
    pageSize: int = 200,
    status: str = "all",
    keyword: str = "",
):
    user = auth_service.require_user(request)
    _reject_legado_query_anomalies(request, {"page", "pageSize", "status", "keyword"})
    aggregate_book_id = _validated_aggregate_book_id(aggregate_book_id)
    if not 1 <= page <= _MAX_LIBRARY_CHAPTER_PAGE:
        raise HTTPException(status_code=422, detail="page 超出允许范围")
    if not 1 <= pageSize <= _MAX_LIBRARY_CHAPTER_PAGE_SIZE:
        raise HTTPException(status_code=422, detail="pageSize 超出允许范围")
    status = _validated_legado_text(status, field="status", max_length=32).lower() or "all"
    if status not in _LIBRARY_CHAPTER_STATUSES:
        raise HTTPException(status_code=422, detail="status 无效")
    keyword = _validated_legado_text(keyword, field="keyword", max_length=200)
    _require_book_access(user, aggregate_book_id)
    return library_books_service.list_shared_chapters(
        aggregate_book_id,
        page=page,
        pageSize=pageSize,
        status=status,
        keyword=keyword,
    )


@router.get("/books/{aggregate_book_id}/subscription")
@public_router.get("/books/{aggregate_book_id}/subscription")
def get_subscription(request: Request, aggregate_book_id: str):
    user = auth_service.require_user(request)
    _reject_legado_query_anomalies(request, set())
    aggregate_book_id = _validated_aggregate_book_id(aggregate_book_id)
    subscription = user_subscriptions_service.get(user.user_id, aggregate_book_id)
    if not subscription:
        raise HTTPException(status_code=404, detail="订阅不存在")
    return {"subscription": subscription}


@router.put("/books/{aggregate_book_id}/subscription")
@public_router.put("/books/{aggregate_book_id}/subscription")
async def put_subscription(request: Request, aggregate_book_id: str, payload: dict | None = None):
    user = auth_service.require_user(request)
    _reject_legado_query_anomalies(request, set())
    aggregate_book_id = _validated_aggregate_book_id(aggregate_book_id)
    payload = payload or {}
    unknown = set(payload) - {"startChapterIndex", "autoArchiveOnComplete"}
    if unknown:
        raise HTTPException(status_code=422, detail=f"不支持的字段: {', '.join(sorted(unknown))}")
    book = library_books_service.get_book(aggregate_book_id)
    if not book:
        raise HTTPException(status_code=404, detail="书籍不存在")
    previous_subscription = user_subscriptions_service.get(user.user_id, aggregate_book_id)
    start_chapter_index = _start_chapter_index(payload)
    auto_archive = _auto_archive_on_complete(payload)
    try:
        subscription_rate_limiter.check(user.user_id, "create")
    except SubscriptionLimitError as exc:
        raise _limit_exception(exc) from exc
    try:
        subscription, created = user_subscriptions_service.ensure(
            user.user_id,
            aggregate_book_id,
            start_chapter_index=start_chapter_index,
            auto_archive_on_complete=auto_archive,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="书籍不存在") from exc
    except SubscriptionLimitError as exc:
        raise _limit_exception(exc) from exc
    provisioning = library_books_service.provisioning_summary(
        aggregate_book_id,
        start_chapter_index=subscription["startChapterIndex"],
    )
    subscription_activated = bool(
        created
        or not previous_subscription
        or previous_subscription.get("status") != "active"
    )
    wake_requested = bool(
        subscription_activated
        and _schedule_subscription_wake(
            book,
            payload=None,
            provisioning=provisioning,
        )
    )
    return {
        "created": created,
        "subscription": subscription,
        "provisioning": provisioning,
        "processingWakeRequested": wake_requested,
    }


@router.patch("/books/{aggregate_book_id}/subscription")
@public_router.patch("/books/{aggregate_book_id}/subscription")
async def patch_subscription(request: Request, aggregate_book_id: str, payload: dict | None = None):
    user = auth_service.require_user(request)
    _reject_legado_query_anomalies(request, set())
    aggregate_book_id = _validated_aggregate_book_id(aggregate_book_id)
    payload = payload or {}
    unknown = set(payload) - {"status", "startChapterIndex", "autoArchiveOnComplete"}
    if unknown:
        raise HTTPException(status_code=422, detail=f"不支持的字段: {', '.join(sorted(unknown))}")
    if "startChapterIndex" in payload:
        payload["startChapterIndex"] = _start_chapter_index(payload)
    if "autoArchiveOnComplete" in payload:
        payload["autoArchiveOnComplete"] = _auto_archive_on_complete(payload)
    previous_subscription = user_subscriptions_service.get(user.user_id, aggregate_book_id)
    try:
        subscription = user_subscriptions_service.update(
            user.user_id,
            aggregate_book_id,
            payload,
            before_change=lambda: subscription_rate_limiter.check(user.user_id, "update"),
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="订阅不存在") from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except SubscriptionLimitError as exc:
        raise _limit_exception(exc) from exc
    provisioning = library_books_service.provisioning_summary(
        aggregate_book_id,
        start_chapter_index=subscription["startChapterIndex"],
    )
    subscription_activated = bool(
        subscription.get("status") == "active"
        and previous_subscription
        and previous_subscription.get("status") != "active"
    )
    book = library_books_service.get_book(aggregate_book_id) or {}
    wake_requested = bool(
        subscription_activated
        and _schedule_subscription_wake(
            book,
            payload=None,
            provisioning=provisioning,
        )
    )
    return {
        "subscription": subscription,
        "provisioning": provisioning,
        "processingWakeRequested": wake_requested,
    }


@router.delete("/books/{aggregate_book_id}/subscription")
@public_router.delete("/books/{aggregate_book_id}/subscription")
def delete_subscription(request: Request, aggregate_book_id: str):
    user = auth_service.require_user(request)
    _reject_legado_query_anomalies(request, set())
    aggregate_book_id = _validated_aggregate_book_id(aggregate_book_id)
    try:
        return user_subscriptions_service.remove(user.user_id, aggregate_book_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="订阅不存在") from exc


@router.get("/chapters/{chapter_id}")
@public_router.get("/chapters/{chapter_id}")
async def get_subscribed_chapter(request: Request, chapter_id: str):
    user = auth_service.require_user(request)
    _reject_legado_query_anomalies(request, set())
    if not chapter_id or len(chapter_id) > 4096 or any(ord(character) < 32 for character in chapter_id):
        raise HTTPException(status_code=404, detail="章节不存在")
    try:
        source_id, chapter_url = decode_chapter_id(chapter_id)
        payload = unpack_aggregate_chapter_url(chapter_url)
    except Exception as exc:
        raise HTTPException(status_code=404, detail="章节不存在") from exc
    if source_id != VIRTUAL_SOURCE_ID:
        raise HTTPException(status_code=404, detail="章节不存在")
    _require_book_access(user, str(payload.get("aggregateBookId", "") or ""))
    result = library_books_service.read_shared_chapter(
        chapter_id,
        published_only=False,
    )
    if result is None:
        raise HTTPException(status_code=404, detail="章节尚未就绪")
    return {
        "implemented": bool(result.get("implemented", True)),
        "chapterId": str(result.get("chapterId", chapter_id) or chapter_id),
        "title": str(result.get("title", "") or ""),
        "content": str(result.get("content", "") or ""),
        "authRequired": bool(result.get("authRequired", False)),
        "isPaid": bool(result.get("isPaid", False)),
        "isVip": bool(result.get("isVip", False)),
        "previewOnly": bool(result.get("previewOnly", False)),
        "extra": dict(result.get("extra") or {}) if isinstance(result.get("extra"), dict) else {},
    }


# ---- Legado virtual source (migrated from /api/legado) ----

@router.get("/legado/source")
@public_router.get("/legado/source")
def get_legado_source(request: Request, code: str = "", reader: str = "x") -> list[dict]:
    """Personal book-source JSON bound to a user access code.

    Requires ``?code=`` (no anonymous/public source export). Invalid codes
    return 401 (same family as redeem). ``reader=max`` serves the Legado Max
    flavour (review bubbles instead of the chapterComment rule); the default
    is the Legado-X protocol source. One link always yields exactly one
    source entry.
    """
    from app.core.public_security import reading_base_url, request_client_ip
    from app.services.user_auth import AuthRateLimitError, auth_rate_limiter

    access_code = str(code or "").strip()
    if not access_code:
        raise HTTPException(
            status_code=401,
            detail="请使用管理员发放的专属书源链接（需带 code 参数）",
        )
    identifier = auth_service.access_code_identifier(access_code)
    keys = (f"access:ip:{request_client_ip(request)}", f"access:id:{identifier}")
    try:
        auth_rate_limiter.check(*keys)
    except AuthRateLimitError as exc:
        raise HTTPException(
            status_code=429,
            headers={"Retry-After": str(exc.retry_after_seconds)},
            detail="认证尝试过于频繁",
        ) from exc
    try:
        auth_service.authenticate_access_code(access_code)
    except HTTPException as exc:
        if exc.status_code in {401, 403}:
            auth_rate_limiter.record_failure(*keys)
        raise

    # Always bake the reader entrypoint (8765), never admin (8766) — access/enter
    # and Reading APIs only exist on the public listener.
    if reader not in ("x", "max"):
        raise HTTPException(status_code=422, detail="reader 无效")
    return generate_legado_source(
        reading_base_url(request),
        access_code=access_code,
        reader=reader,
    )


@router.get("/legado/search")
@public_router.get("/legado/search")
async def legado_search(
    request: Request,
    keyword: str = "",
    page: str = "1",
    waitMs: str = "0",
) -> dict:
    """Legado book-source search.

    ``waitMs`` is optional and only caps the **per-page** short wait (not the
    120s job lifetime). Default 0 uses built-in page1/follow waits.
    """
    user = auth_service.require_reading_user(request, touch=False)
    _reject_legado_query_anomalies(request, {"keyword", "page", "waitMs"})
    keyword = _validated_legado_text(keyword, field="keyword", max_length=200)
    parsed_page = _legado_query_int(page, field="page", minimum=1, maximum=1000)
    parsed_wait_ms = _legado_query_int(
        waitMs,
        field="waitMs",
        minimum=0,
        maximum=_READING_SEARCH_TIMEOUT_MS,
    )
    with reading_access_limiter.guard(user.user_id, "search"):
        return await _legado_search_response(
            keyword=keyword,
            page=parsed_page,
            wait_ms=parsed_wait_ms,
            base_api=get_public_base_url(request),
            user_id=user.user_id,
        )


def _reading_search_now() -> float:
    """Wall clock for Reading search sessions; tests replace this seam."""
    return time.time()


async def _legado_search_page_one(
    *,
    keyword: str,
    base_api: str,
    user_id: str,
    lane: str,
    progress_key: str,
    search_service: Any,
    source_ids: list[str],
    allowed_source_ids: set[str],
    search_mode: str,
    page1_wait: int,
) -> dict:
    now = _reading_search_now()
    previous = _load_reading_session(progress_key)
    if (
        previous is not None
        and 1 in previous.pages
        and now - previous.last_page1_at <= _READING_SEARCH_RETRY_WINDOW_SECONDS
        and (not previous.expires_at or now < previous.expires_at)
    ):
        # A retry inside the 2s window must not restart the search: replay the
        # fixed first page, re-validating rows without backfilling removals.
        raw_items = _replay_page_items(
            previous, 1, base_api=base_api, allowed_source_ids=allowed_source_ids
        )
        snapshot = _reading_session_snapshot(previous, search_service)
        return _legado_search_payload(
            keyword=keyword,
            page=1,
            base_api=base_api,
            user_id=user_id,
            allowed_source_ids=allowed_source_ids,
            snapshot=snapshot,
            library_items=raw_items,
            third_party_items=[],
        )

    generation = (previous.generation if previous is not None else 0) + 1
    session = ReadingSearchSession(
        {
            "job_id": "",
            "started_at": now,
            "generation": generation,
            "last_page1_at": now,
            "expires_at": now + _READING_SEARCH_SESSION_TTL_SECONDS,
            "emitted_ids": set(),
            "pages": {},
            "items_by_id": {},
            "local_pool_ids": [],
            "local_cursor": 0,
            "page_locks": {},
        }
    )
    _store_reading_session(progress_key, session)

    library_items: list[dict] = []
    try:
        library_items = list(
            _collect_library_search_items(
                keyword=keyword,
                page=1,
                base_api=base_api,
                user_id=user_id,
                limit=_READING_SEARCH_LOCAL_POOL_SIZE,
            )
            or []
        )
    except Exception:
        logger.exception("Reading shared-book pool collection failed")
        library_items = []

    subscribed_ids = _user_subscribed_book_ids(user_id)
    for item in library_items:
        aggregate_id = str(item.get("aggregateBookId") or "").strip()
        if item.get("_readingSubscribed") and aggregate_id:
            subscribed_ids.add(aggregate_id)
    session.subscribed_book_ids = subscribed_ids
    library_items = rank_reading_items(
        library_items,
        keyword,
        subscribed_book_ids=subscribed_ids,
        max_tier4=MAX_TIER4_AUTHOR_PARTIAL_ITEMS,
        drop_unmatched=False,
    )
    for book_id, _item in _remember_reading_items(
        session,
        library_items,
        base_api=base_api,
        allowed_source_ids=allowed_source_ids,
    ):
        if book_id not in session.local_pool_ids:
            session.local_pool_ids.append(book_id)

    third_party_items: list[dict] = []
    if source_ids:
        try:
            job = search_service.create_job(
                **_filter_supported_kwargs(
                    search_service.create_job,
                    {
                        "keyword": keyword,
                        "page": 1,
                        "source_ids": source_ids,
                        "search_mode": search_mode,
                        "isolation_scope": f"user:{user_id}:{lane}",
                    },
                ),
            )
            session.job_id = job.job_id
            _remember_legado_search_owner(job.job_id, user_id)
            deadline_task = asyncio.create_task(
                _enforce_legado_search_deadline(
                    search_service, job.job_id, _READING_SEARCH_TIMEOUT_MS
                )
            )
            _track_legado_deadline_task(job.job_id, deadline_task)
            third_party_items = await _wait_for_page_one_items(
                keyword=keyword,
                base_api=base_api,
                user_id=user_id,
                search_service=search_service,
                job=job,
                library_items=library_items,
                allowed_source_ids=allowed_source_ids,
                page1_wait=page1_wait,
            )
        except Exception:
            logger.exception("Reading third-party page1 search failed")
            third_party_items = []

    third_party_remembered = list(
        _remember_reading_items(
            session,
            third_party_items,
            base_api=base_api,
            allowed_source_ids=allowed_source_ids,
        )
    )
    page_pool_local: list[dict] = []
    for book_id in session.local_pool_ids:
        item = session.items_by_id.get(book_id)
        if isinstance(item, dict):
            page_pool_local.append(item)
    ranked_local = rank_reading_items(
        page_pool_local,
        keyword,
        subscribed_book_ids=subscribed_ids,
        max_tier4=MAX_TIER4_AUTHOR_PARTIAL_ITEMS,
        drop_unmatched=False,
    )
    local_tier4 = count_tier4_items(ranked_local, keyword)
    ranked_third = rank_reading_items(
        [item for _book_id, item in third_party_remembered],
        keyword,
        subscribed_book_ids=subscribed_ids,
        max_tier4=max(0, MAX_TIER4_AUTHOR_PARTIAL_ITEMS - local_tier4),
        drop_unmatched=False,
    )
    # Shared books keep their own pool ahead of live third-party rows: a local
    # subscription is a deliberate reader choice, not a weak keyword echo.
    selected_items: list[dict] = (ranked_local + ranked_third)[
        :_READING_SEARCH_PAGE_SIZE
    ]
    selected_ids: list[str] = [
        str(item.get("bookId") or "") for item in selected_items
    ]
    # Pagination never relies on a cursor here: a tier-1 third-party hit may
    # move a local row off page one, and that local book must still surface on
    # the next page instead of being skipped.
    session.local_cursor = 0
    session.emitted_tier4_count = count_tier4_items(selected_items, keyword)

    current = _load_reading_session(progress_key)
    if current is not None and current.generation == generation:
        session.pages[1] = selected_ids
        session.emitted_ids.update(selected_ids)
        _store_reading_session(progress_key, session)

    snapshot = _reading_session_snapshot(session, search_service)
    return _legado_search_payload(
        keyword=keyword,
        page=1,
        base_api=base_api,
        user_id=user_id,
        allowed_source_ids=allowed_source_ids,
        snapshot=snapshot,
        library_items=selected_items,
        third_party_items=[],
    )


async def _wait_for_page_one_items(
    *,
    keyword: str,
    base_api: str,
    user_id: str,
    search_service: Any,
    job: Any,
    library_items: list[dict],
    allowed_source_ids: set[str],
    page1_wait: int,
) -> list[dict]:
    # First-screen budget: an exact local hit, a full local first page, or a
    # fresh cached exact hit must not block on slow sources, while the live job
    # keeps running for later pages.
    local_exact = _has_exact_title_hit(library_items, keyword)
    local_page_full = len(library_items) >= _READING_SEARCH_PAGE_SIZE
    fresh_cached: list[dict] = []
    if not local_exact and not local_page_full:
        fresh_query = getattr(
            search_service, "query_fresh_cached_third_party_books", None
        )
        if callable(fresh_query):
            try:
                fresh_cached = list(
                    fresh_query(
                        keyword,
                        allowed_source_ids=allowed_source_ids,
                        base_api=base_api,
                        limit=_READING_SEARCH_PAGE_SIZE,
                    )
                    or []
                )
            except Exception:
                fresh_cached = []
    skip_live_wait = (
        local_exact
        or local_page_full
        or _has_exact_title_hit(fresh_cached, keyword)
    )
    if not skip_live_wait:
        started_loop = asyncio.get_running_loop().time()
        wait_result = await _wait_for_legado_search(
            search_service,
            job.job_id,
            page1_wait,
            stop_on_first_result=True,
            known_book_ids=set(),
            base_api=base_api,
            allowed_source_ids=allowed_source_ids,
        )
        if wait_result == "ready":
            elapsed_ms = int((asyncio.get_running_loop().time() - started_loop) * 1000)
            remaining_ms = max(0, int(page1_wait) - elapsed_ms)
            probe_items, _probe_snapshot = _third_party_snapshot_items(
                search_service, job.job_id, base_api=base_api
            )
            strong = _has_strong_reading_hit(probe_items, keyword)
            grace_ms = min(150 if strong else 500, remaining_ms)
            if grace_ms > 0:
                await _wait_for_legado_search(
                    search_service,
                    job.job_id,
                    grace_ms,
                    stop_on_first_result=False,
                    known_book_ids=set(),
                    base_api=base_api,
                    allowed_source_ids=allowed_source_ids,
                )

    third_party_items, _snapshot = _third_party_snapshot_items(
        search_service, job.job_id, base_api=base_api
    )
    known_ids = {
        _item_book_id(
            item, base_api=base_api, allowed_source_ids=allowed_source_ids
        )
        for item in third_party_items
    }
    for cached_item in fresh_cached:
        cached_id = _item_book_id(
            cached_item,
            base_api=base_api,
            allowed_source_ids=allowed_source_ids,
        )
        if not cached_id or cached_id in known_ids:
            continue
        known_ids.add(cached_id)
        third_party_items.append(cached_item)
    return third_party_items


def _collect_unseen_third_party(
    session: ReadingSearchSession,
    items: list[dict],
    seen: set[str],
    *,
    base_api: str,
    allowed_source_ids: set[str],
) -> list[tuple[str, dict]]:
    pending: list[tuple[str, dict]] = []
    local_seen = set(seen)
    for book_id, item in _remember_reading_items(
        session,
        items,
        base_api=base_api,
        allowed_source_ids=allowed_source_ids,
    ):
        if book_id in local_seen:
            continue
        local_seen.add(book_id)
        pending.append((book_id, item))
    return pending


def _cancel_timed_out_search(search_service: Any, job_id: str) -> None:
    cancel = getattr(search_service, "cancel_job", None)
    if not callable(cancel):
        return
    try:
        cancel(job_id)
    except Exception:
        logger.debug("Reading search deadline cancel failed", exc_info=True)


async def _next_follow_page_items(
    session: ReadingSearchSession,
    *,
    base_api: str,
    user_id: str,
    search_service: Any,
    allowed_source_ids: set[str],
    follow_wait: int,
    keyword: str = "",
) -> tuple[list[str], list[dict], str]:
    selected_ids: list[str] = []
    selected_items: list[dict] = []
    seen: set[str] = set(session.emitted_ids)
    status_hint = ""

    local_pool: list[dict] = []
    known_aggregate_ids: list[str] = []
    for book_id in session.local_pool_ids:
        if book_id in seen:
            continue
        item = session.items_by_id.get(book_id)
        if not isinstance(item, dict):
            continue
        aggregate_book_id = str(item.get("aggregateBookId") or "").strip()
        if aggregate_book_id:
            known_aggregate_ids.append(aggregate_book_id)
        local_pool.append(item)

    hidden_aggregate_ids: set[str] = set()
    if known_aggregate_ids:
        visible_ids = _visible_library_book_ids(known_aggregate_ids)
        hidden_aggregate_ids = {
            value for value in known_aggregate_ids if value not in visible_ids
        }
    local_pool = [
        item
        for item in local_pool
        if str(item.get("aggregateBookId") or "").strip() not in hidden_aggregate_ids
    ]
    # A merged page never advances a cursor: every local row that page one did
    # not emit stays in the pool and is ranked again for this page.
    session.local_cursor = 0

    third_party_pool: list[dict] = []
    seen_third_ids: set[str] = set()
    for book_id, item in list(session.items_by_id.items()):
        if book_id in seen:
            continue
        if str(item.get("sourceId") or "") == VIRTUAL_SOURCE_ID:
            continue
        if str(item.get("sourceId") or "") not in allowed_source_ids:
            continue
        third_party_pool.append(item)
        seen_third_ids.add(book_id)

    if (
        len(local_pool) + len(third_party_pool) < _READING_SEARCH_PAGE_SIZE
        and session.job_id
    ):
        timed_out = bool(
            session.started_at
            and (_reading_search_now() - session.started_at) * 1000
            >= _READING_SEARCH_TIMEOUT_MS
        )
        if timed_out:
            status_hint = "timed_out"
            status = _search_session_status(search_service, session.job_id)
            if status and status not in _TERMINAL_SEARCH_STATUSES:
                _cancel_timed_out_search(search_service, session.job_id)
            third_party_items, _snapshot = _third_party_snapshot_items(
                search_service, session.job_id, base_api=base_api
            )
            pending = _collect_unseen_third_party(
                session,
                third_party_items,
                seen,
                base_api=base_api,
                allowed_source_ids=allowed_source_ids,
            )
        else:
            third_party_items, _snapshot = _third_party_snapshot_items(
                search_service, session.job_id, base_api=base_api
            )
            pending = _collect_unseen_third_party(
                session,
                third_party_items,
                seen,
                base_api=base_api,
                allowed_source_ids=allowed_source_ids,
            )
            if not local_pool and not third_party_pool and not pending:
                status = _search_session_status(search_service, session.job_id)
                if status and status not in _TERMINAL_SEARCH_STATUSES:
                    await _wait_for_legado_search(
                        search_service,
                        session.job_id,
                        follow_wait,
                        stop_on_first_result=True,
                        known_book_ids=seen,
                        base_api=base_api,
                        allowed_source_ids=allowed_source_ids,
                    )
                    third_party_items, _snapshot = _third_party_snapshot_items(
                        search_service, session.job_id, base_api=base_api
                    )
                    pending = _collect_unseen_third_party(
                        session,
                        third_party_items,
                        seen,
                        base_api=base_api,
                        allowed_source_ids=allowed_source_ids,
                    )
        for book_id, item in pending:
            if book_id in seen or book_id in seen_third_ids:
                continue
            third_party_pool.append(item)
            seen_third_ids.add(book_id)

    keyword_text = str(keyword or session.keyword or "")
    remaining_tier4 = max(
        0, MAX_TIER4_AUTHOR_PARTIAL_ITEMS - session.emitted_tier4_count
    )
    ranked_local = rank_reading_items(
        local_pool,
        keyword_text,
        subscribed_book_ids=session.subscribed_book_ids,
        max_tier4=remaining_tier4,
        drop_unmatched=False,
    )
    local_tier4 = count_tier4_items(ranked_local, keyword_text)
    ranked_third = rank_reading_items(
        third_party_pool,
        keyword_text,
        subscribed_book_ids=session.subscribed_book_ids,
        max_tier4=max(0, remaining_tier4 - local_tier4),
        drop_unmatched=False,
    )
    selected_items = (ranked_local + ranked_third)[:_READING_SEARCH_PAGE_SIZE]
    selected_ids = [str(item.get("bookId") or "") for item in selected_items]
    session.emitted_tier4_count += count_tier4_items(selected_items, keyword_text)
    return selected_ids, selected_items, status_hint


def _replay_follow_page(
    session: ReadingSearchSession,
    page: int,
    *,
    keyword: str,
    base_api: str,
    user_id: str,
    allowed_source_ids: set[str],
    search_service: Any,
) -> dict:
    raw_items = _replay_page_items(
        session, page, base_api=base_api, allowed_source_ids=allowed_source_ids
    )
    snapshot = _reading_session_snapshot(session, search_service)
    snapshot["liveSearchPending"] = bool(snapshot.get("liveSearchPending")) and bool(
        raw_items
    )
    return _legado_search_payload(
        keyword=keyword,
        page=page,
        base_api=base_api,
        user_id=user_id,
        allowed_source_ids=allowed_source_ids,
        snapshot=snapshot,
        library_items=raw_items,
        third_party_items=[],
    )


async def _legado_search_follow_page(
    *,
    keyword: str,
    page: int,
    base_api: str,
    user_id: str,
    progress_key: str,
    search_service: Any,
    allowed_source_ids: set[str],
    follow_wait: int,
) -> dict:
    now = _reading_search_now()
    session = _load_reading_session(progress_key)
    if session is None or not _reading_session_usable(session, user_id=user_id):
        return _empty_reading_search_page(
            keyword=keyword,
            page=page,
            base_api=base_api,
            user_id=user_id,
            allowed_source_ids=allowed_source_ids,
        )
    if session.expires_at and now >= session.expires_at:
        return _empty_reading_search_page(
            keyword=keyword,
            page=page,
            base_api=base_api,
            user_id=user_id,
            allowed_source_ids=allowed_source_ids,
        )
    if page in session.pages:
        return _replay_follow_page(
            session,
            page,
            keyword=keyword,
            base_api=base_api,
            user_id=user_id,
            allowed_source_ids=allowed_source_ids,
            search_service=search_service,
        )

    selected_ids: list[str] = []
    selected_items: list[dict] = []
    status_hint = ""
    lock = _page_lock(session, page)
    try:
        async with lock:
            session = _load_reading_session(progress_key) or session
            if page in session.pages:
                return _replay_follow_page(
                    session,
                    page,
                    keyword=keyword,
                    base_api=base_api,
                    user_id=user_id,
                    allowed_source_ids=allowed_source_ids,
                    search_service=search_service,
                )
            generation = session.generation
            selected_ids, selected_items, status_hint = await _next_follow_page_items(
                session,
                base_api=base_api,
                user_id=user_id,
                search_service=search_service,
                allowed_source_ids=allowed_source_ids,
                follow_wait=follow_wait,
                keyword=keyword,
            )
            current = _load_reading_session(progress_key)
            if current is None or current.generation != generation:
                # A page1 retry opened a new generation while this page was
                # waiting; the old pool must not be fixed as the new page.
                return _empty_reading_search_page(
                    keyword=keyword,
                    page=page,
                    base_api=base_api,
                    user_id=user_id,
                    allowed_source_ids=allowed_source_ids,
                )
            session.pages[page] = selected_ids
            session.emitted_ids.update(selected_ids)
            _store_reading_session(progress_key, session)
    except RuntimeError:
        # Defensive fallback: a page lock created by another event loop must
        # never deadlock this request.
        logger.debug("Reading search page lock loop mismatch", exc_info=True)
        session = _load_reading_session(progress_key) or session
        if page in session.pages:
            return _replay_follow_page(
                session,
                page,
                keyword=keyword,
                base_api=base_api,
                user_id=user_id,
                allowed_source_ids=allowed_source_ids,
                search_service=search_service,
            )
        generation = session.generation
        selected_ids, selected_items, status_hint = await _next_follow_page_items(
            session,
            base_api=base_api,
            user_id=user_id,
            search_service=search_service,
            allowed_source_ids=allowed_source_ids,
            follow_wait=follow_wait,
            keyword=keyword,
        )
        current = _load_reading_session(progress_key)
        if current is not None and current.generation == generation:
            session.pages[page] = selected_ids
            session.emitted_ids.update(selected_ids)
            _store_reading_session(progress_key, session)

    snapshot = _reading_session_snapshot(
        session, search_service, status_hint=status_hint
    )
    snapshot["liveSearchPending"] = bool(snapshot.get("liveSearchPending")) and bool(
        selected_items
    )
    return _legado_search_payload(
        keyword=keyword,
        page=page,
        base_api=base_api,
        user_id=user_id,
        allowed_source_ids=allowed_source_ids,
        snapshot=snapshot,
        library_items=selected_items,
        third_party_items=[],
    )


async def _legado_search_response(
    *,
    keyword: str,
    page: int,
    wait_ms: int,
    base_api: str,
    user_id: str,
) -> dict:
    """Progressive Legado search over one stable, unified result pool.

    page=1 freezes a local shared-book pool and merges first third-party hits;
    page>=2 continues the same fixed pool (20 rows per page) and replays an
    already-fixed page instead of re-emitting or backfilling.
    """
    if not keyword.strip():
        return _empty_reading_search_page(
            keyword=keyword,
            page=page,
            base_api=base_api,
            user_id=user_id,
            allowed_source_ids=set(),
        )

    search_service = _get_legado_search_service()
    source_ids = _third_party_search_source_ids(search_service)
    allowed_source_ids = set(source_ids)
    lane = reading_network_lane(base_api)
    search_mode = _legado_search_mode_for_lane(lane)
    progress_key = _progress_key(user_id, keyword, lane=lane)

    page1_wait = _READING_SEARCH_PAGE1_WAIT_MS
    follow_wait = _READING_SEARCH_FOLLOW_WAIT_MS
    if wait_ms > 0:
        # Optional override: only ever tightens this page's short wait.
        page1_wait = min(_READING_SEARCH_PAGE1_WAIT_MS, wait_ms)
        follow_wait = min(_READING_SEARCH_FOLLOW_WAIT_MS, wait_ms)

    try:
        if page <= 1:
            return await _legado_search_page_one(
                keyword=keyword,
                base_api=base_api,
                user_id=user_id,
                lane=lane,
                progress_key=progress_key,
                search_service=search_service,
                source_ids=source_ids,
                allowed_source_ids=allowed_source_ids,
                search_mode=search_mode,
                page1_wait=page1_wait,
            )
        return await _legado_search_follow_page(
            keyword=keyword,
            page=page,
            base_api=base_api,
            user_id=user_id,
            progress_key=progress_key,
            search_service=search_service,
            allowed_source_ids=allowed_source_ids,
            follow_wait=follow_wait,
        )
    except Exception:
        logger.exception("Reading third-party search failed")
        return _legado_search_payload(
            keyword=keyword,
            page=page,
            base_api=base_api,
            user_id=user_id,
            allowed_source_ids=allowed_source_ids,
            library_items=[],
            third_party_items=[],
            snapshot={"status": "failed", "liveSearchPending": False},
        )


@router.get("/legado/search/{job_id}")
@public_router.get("/legado/search/{job_id}")
async def get_legado_search_status(request: Request, job_id: str) -> dict:
    user = auth_service.require_reading_user(request, touch=False)
    _reject_legado_query_anomalies(request, set())
    job_id = _validated_legado_identifier(job_id, field="jobId")
    with reading_access_limiter.guard(user.user_id, "search"):
        if not _owns_legado_search(job_id, user.user_id):
            raise HTTPException(status_code=404, detail="搜索任务不存在")
        search_service = _get_legado_search_service()
        snapshot = search_service.session_snapshot(
            job_id,
            **_filter_supported_kwargs(
                search_service.session_snapshot,
                {
                    "base_api": get_public_base_url(request),
                    "include_official_sources": False,
                    "reading_author_match": True,
                },
            ),
        )
        if snapshot is None:
            raise HTTPException(status_code=404, detail="搜索任务不存在")
        source_ids = set(_third_party_search_source_ids(search_service))
        return _legado_search_payload(
            keyword=str(snapshot.get("keyword", "") or ""),
            page=int(snapshot.get("page", 1) or 1),
            base_api=get_public_base_url(request),
            user_id=user.user_id,
            allowed_source_ids=source_ids,
            snapshot=snapshot,
        )


@router.post("/legado/search/{job_id}/cancel")
async def cancel_legado_search(request: Request, job_id: str) -> dict:
    auth_service.require_admin(request)
    _reject_legado_query_anomalies(request, set())
    job_id = _validated_legado_identifier(job_id, field="jobId")
    cancelled = _get_legado_search_service().cancel_job(job_id)
    return {"jobId": job_id, "cancelled": cancelled}


@router.get("/legado/explore")
@public_router.get("/legado/explore")
async def legado_explore(request: Request, sourceId: str = "", groupId: str = "", page: str = "1"):
    try:
        user = auth_service.require_reading_user(request, touch=False)
    except HTTPException as exc:
        if exc.status_code != 401:
            raise
        # 冷启动后第一次探索请求必然先 401（书源登录头还没写入），由 loginCheckJs
        # 读到 READING_LOGIN_REQUIRED_MESSAGE 后自动兑换并重试成功。但客户端在
        # 探索链路里会把本源的 ruleBookInfo.init（"$.data"）套在这个响应上解析，
        # 401 的 {"detail": ...} 没有 data/items 会让它抛 PathNotFoundException
        # 并弹出错误窗。这里仍保持 401（否则触发不了兑换重试），只把响应体补成
        # 可解析的空结构。
        return JSONResponse(
            status_code=401,
            content={
                "detail": getattr(exc, "detail", None) or READING_LOGIN_REQUIRED_MESSAGE,
                "items": [],
                "data": {"items": []},
            },
        )
    _reject_legado_query_anomalies(request, {"sourceId", "groupId", "page"})
    source_id = _validated_legado_identifier(sourceId, field="sourceId", allow_empty=True)
    group_id = _validated_legado_text(groupId, field="groupId", max_length=128)
    parsed_page = _legado_query_int(page, field="page", minimum=1, maximum=1000)
    with reading_access_limiter.guard(user.user_id, "search"):
        base_api = get_public_base_url(request)
        published = library_books_service.page_published_books(page=parsed_page, page_size=20)
        items = [
            library_books_service.build_search_injected_item(book, base_api=base_api)
            for book in published["items"]
        ]
        payload = {
            "implemented": True,
            "sourceId": source_id,
            "groupId": group_id or "published",
            "page": published["page"],
            "items": items,
        }
        # 部分阅读端的探索链路会先跑本源的 ruleBookInfo.init（= "$.data"）再跑
        # ruleExplore.bookList（= "$.items"）。这里补一个同构的 data 节点，
        # 让两种上下文下 $.data / $.items 都能解析到同一份列表（顶层 items 不变）。
        payload["data"] = {"page": published["page"], "items": items}
        total = published.get("total")
        if isinstance(total, int):
            payload["data"]["total"] = total
        return payload
