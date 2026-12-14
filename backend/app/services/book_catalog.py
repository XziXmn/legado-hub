"""Enhanced book catalog with reader support, fallback, and tracing."""

from __future__ import annotations

import asyncio
import sqlite3
from dataclasses import dataclass
from typing import Any
from weakref import WeakKeyDictionary
from app.config import DB_PATH, HOST, PORT
from app.core.app_config import AppConfig
from app.core.proxy import ProxyConfig
from app.source_plugins.id_codec import decode_chapter_id
from app.services.cache import Cache
from app.source_plugins.scheduler import PluginScheduler, get_plugin_scheduler


@dataclass
class _InflightTocEntry:
    """One shared TOC fetch plus the number of coroutines waiting on it."""

    task: asyncio.Task[dict]
    waiters: int = 0


# Per-event-loop bucket so tests/runners each get their own registry and no
# asyncio primitive is ever created outside a running loop.
_INFLIGHT_TOC: "WeakKeyDictionary[asyncio.AbstractEventLoop, dict[str, _InflightTocEntry]]" = (
    WeakKeyDictionary()
)


def _toc_inflight_bucket() -> dict[str, _InflightTocEntry]:
    loop = asyncio.get_running_loop()
    bucket = _INFLIGHT_TOC.get(loop)
    if bucket is None:
        bucket = {}
        _INFLIGHT_TOC[loop] = bucket
    return bucket


def _release_inflight_toc(
    bucket: dict[str, _InflightTocEntry],
    key: str,
    entry: _InflightTocEntry,
) -> None:
    if bucket.get(key) is entry:
        bucket.pop(key, None)


class _NoOpHealthRepo:
    """Health persistence is being removed in Phase 1."""

    def record_attempt(self, **kwargs: Any) -> None:
        pass

    def record_success(self, source_id: str, latency_ms: int) -> None:
        pass


class BookCatalog:
    def __init__(self, repo: Any | None = None, cache: Cache | None = None):
        self.repo = repo or _NoOpHealthRepo()
        self.cache = cache or Cache()
        self.scheduler = get_plugin_scheduler()

    def _get_proxy_config(self) -> ProxyConfig:
        cfg = AppConfig.get().proxy
        return ProxyConfig(
            enabled=cfg.enabled,
            url=cfg.url,
            allow_auto_retry=cfg.allow_auto_retry,
        )

    def _get_search_config(self) -> dict:
        cfg = AppConfig.get()
        return {
            "proxy": {
                "enabled": cfg.proxy.enabled,
                "url": cfg.proxy.url,
                "allowAutoRetry": cfg.proxy.allow_auto_retry,
            },
            "max_concurrency": cfg.search.global_source_concurrency,
            "source_timeout_seconds": cfg.search.source_timeout_seconds,
            "overall_search_timeout_seconds": cfg.search.overall_timeout_seconds,
            "source_batch_size": 20,
            "browser_source_timeout_seconds": cfg.search.browser_source_timeout_seconds,
            "browser_search_timeout_seconds": cfg.search.browser_search_timeout_seconds,
            "default_user_agent": cfg.search.default_user_agent,
        }

    async def book_detail(self, book_id: str) -> dict:
        from app.services.catalog import Catalog
        catalog = Catalog(repo=self.repo, cache=self.cache)
        return await catalog.book_detail(book_id)

    async def toc(self, book_id: str, *, detail: dict[str, Any] | None = None) -> dict:
        """Fetch one table of contents, sharing concurrent work per book.

        ``detail`` may carry an already fetched book response; its
        ``rawTocUrl``/``tocUrl`` skip a duplicate ``book_detail`` round trip.
        Concurrent callers for the same ``book_id`` (including callers using
        different ``BookCatalog`` instances) share one upstream fetch.
        """
        toc_book_id = self._toc_book_id_from_detail(book_id, detail)
        bucket = _toc_inflight_bucket()
        entry = bucket.get(book_id)
        if entry is None or entry.task.done():
            entry = _InflightTocEntry(
                task=asyncio.create_task(self._run_toc(book_id, toc_book_id))
            )
            bucket[book_id] = entry
            entry.task.add_done_callback(
                lambda _task, key=book_id, bucket=bucket, entry=entry: _release_inflight_toc(
                    bucket, key, entry
                )
            )
        entry.waiters += 1
        try:
            result = await asyncio.shield(entry.task)
        finally:
            # A cancelled waiter must not cancel the fetch still serving peers.
            entry.waiters = max(0, entry.waiters - 1)
        return dict(result) if isinstance(result, dict) else result

    @staticmethod
    def _toc_book_id_from_detail(book_id: str, detail: dict[str, Any] | None) -> str:
        if not isinstance(detail, dict):
            return ""
        data = detail.get("data")
        if not isinstance(data, dict):
            return ""
        raw_toc_url = str(data.get("rawTocUrl") or data.get("tocUrl") or "").strip()
        if not raw_toc_url:
            return ""
        try:
            from app.source_plugins.id_codec import decode_book_id, encode_book_id

            source_id, _ = decode_book_id(book_id)
            return encode_book_id(source_id, raw_toc_url)
        except Exception:
            return ""

    async def _run_toc(self, book_id: str, toc_book_id: str) -> dict:
        from app.services.catalog import Catalog

        catalog = Catalog(repo=self.repo, cache=self.cache)
        if toc_book_id:
            return await catalog.toc(toc_book_id)
        detail = await catalog.book_detail(book_id)
        detail_data = detail.get("data") if isinstance(detail, dict) else {}
        if isinstance(detail_data, dict) and (detail_data.get("rawTocUrl") or detail_data.get("tocUrl")):
            try:
                from app.source_plugins.id_codec import decode_book_id, encode_book_id

                source_id, _ = decode_book_id(book_id)
                raw_toc_url = str(detail_data.get("rawTocUrl") or detail_data.get("tocUrl"))
                return await catalog.toc(encode_book_id(source_id, raw_toc_url))
            except Exception:
                pass
        return await catalog.toc(book_id)

    async def chapter(self, chapter_id: str) -> dict:
        from app.services.catalog import Catalog
        catalog = Catalog(repo=self.repo, cache=self.cache)
        return await catalog.chapter(chapter_id)

    async def chapter_reviews(self, chapter_id: str) -> dict:
        from app.services.catalog import Catalog

        catalog = Catalog(repo=self.repo, cache=self.cache)
        return await catalog.chapter_reviews(chapter_id)

    async def chapter_with_fallback(
        self,
        chapter_id: str,
        fallback_source_ids: list[str] | None = None,
    ) -> dict:
        """Get chapter with fallback to alternative sources."""
        primary = await self.chapter(chapter_id)
        if primary.get("content") or not fallback_source_ids:
            return {**primary, "fallbackUsed": False, "fallbackTrace": []}

        # Decode primary source and chapter URL
        try:
            primary_source_id, chapter_url = decode_chapter_id(chapter_id)
        except Exception:
            return {**primary, "fallbackUsed": False, "fallbackTrace": [{"error": "invalid chapter_id"}]}

        fallback_trace = []

        for sid in fallback_source_ids:
            if sid == primary_source_id:
                continue
            plugin = self.scheduler._plugins.get(sid)
            if not plugin or "chapter" not in plugin.capabilities:
                fallback_trace.append({"sourceId": sid, "status": "skipped", "error": "plugin not found or no chapter capability"})
                continue

            try:
                content = await self.scheduler.chapter(sid, chapter_url)
                content_text = ""
                if isinstance(content, dict):
                    content_text = content.get("content", "")
                elif hasattr(content, "content"):
                    content_text = content.content
                if content_text:
                    fallback_trace.append({"sourceId": sid, "status": "success"})
                    return {
                        "implemented": True,
                        "chapterId": chapter_id,
                        "title": content.get("title", "") if isinstance(content, dict) else getattr(content, "title", ""),
                        "content": content_text,
                        "fallbackUsed": True,
                        "fallbackSourceId": sid,
                        "fallbackTrace": fallback_trace,
                        "debug": {},
                    }
                else:
                    fallback_trace.append({"sourceId": sid, "status": "failed", "error": "empty content"})
            except Exception as e:
                fallback_trace.append({"sourceId": sid, "status": "exception", "error": str(e)})

        return {
            **primary,
            "fallbackUsed": False,
            "fallbackTrace": fallback_trace,
        }

    def get_book_sources(self, book_id: str) -> list[dict]:
        """Get candidate sources for a book by name/author."""
        import sqlite3
        with sqlite3.connect(DB_PATH) as conn:
            row = conn.execute(
                "SELECT name, author FROM book_records WHERE book_id = ?", (book_id,)
            ).fetchone()
        if not row:
            return []
        # Return enabled plugins as candidate sources
        plugins = self.scheduler._enabled_plugins()
        return [{"sourceId": p.metadata.id, "sourceName": p.metadata.name} for p in plugins]

    def get_chapter_navigation(self, book_id: str, chapter_id: str) -> dict:
        """Get previous and next chapter IDs."""
        toc = self.cache.get_toc(book_id)
        if not toc:
            return {"prev": None, "next": None}
        chapters = toc.get("chapters", [])
        for i, ch in enumerate(chapters):
            if ch.get("chapterId") == chapter_id:
                prev_ch = chapters[i - 1] if i > 0 else None
                next_ch = chapters[i + 1] if i < len(chapters) - 1 else None
                return {
                    "prev": prev_ch.get("chapterId") if prev_ch else None,
                    "next": next_ch.get("chapterId") if next_ch else None,
                    "prevTitle": prev_ch.get("title") if prev_ch else None,
                    "nextTitle": next_ch.get("title") if next_ch else None,
                }
        return {"prev": None, "next": None}
