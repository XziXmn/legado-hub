"""Host search coordinator: unified realtime search execution.

SearchCoordinator owns the lifecycle of search jobs: task queueing, per-source
concurrency, staged execution (fast / normal / browser), result aggregation,
persistence, and snapshot rendering. It replaces the internal execution logic
that previously lived in SearchJobService while keeping the public surface
compatible with app/api/console.py and app/api/legado.py.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
import uuid
from datetime import datetime, timezone
from dataclasses import dataclass, field
from typing import Any

from app.config import DB_PATH, HOST, PORT
from app.core.app_config import AppConfig
from app.services.aggregate_processor import AggregateProcessor
from app.services.aggregate_virtual_source import aggregate_items_for_groups
from app.services.bookshelf import record_bookshelf_items
from app.services.library_books import library_books_service
from app.services.live_acceptance import candidate_id_for, group_candidates, normalize_text, score_candidate
from app.services.public_catalog_index import (
    PublicCatalogIndex,
    normalize_catalog_key,
    simplified_catalog_key,
)
from app.source_plugins.id_codec import encode_book_id
from app.source_plugins.models import LoadedPlugin
from app.source_plugins.scheduler import get_plugin_scheduler


@dataclass
class SearchJob:
    job_id: str
    keyword: str
    page: int
    status: str  # pending, running, completed, partial, timed_out, failed, cancelled
    created_at: float
    sources: list[dict] = field(default_factory=list)
    events: list[dict] = field(default_factory=list)
    result: dict | None = None
    candidate_groups: list[dict] = field(default_factory=list)
    error_count: int = 0
    success_count: int = 0
    completed_count: int = 0
    timeout_count: int = 0
    elapsed_ms: int = 0
    cancel_requested: bool = False
    overall_timeout: bool = False
    stage_boundary: str | None = None
    source_scope: str = ""
    search_mode: str = "source"
    isolation_scope: str = ""


BOOK_CACHE_TTL_DAYS = 7


@dataclass
class SearchSession:
    """In-memory search session.  Cleared on process restart."""
    job_id: str
    keyword: str
    page: int
    status: str            # "running" | "completed" | "timed_out" | "failed" | "cancelled"
    created_at: float
    deadline_at: float
    live_items: list[dict] = field(default_factory=list)
    cached_fallback_items: list[dict] = field(default_factory=list)
    aggregate_items: list[dict] = field(default_factory=list)
    candidate_groups: list[dict] = field(default_factory=list)
    events: list[dict] = field(default_factory=list)
    completed_sources: int = 0
    success_count: int = 0
    error_count: int = 0
    timeout_count: int = 0
    cancel_requested: bool = False
    sources: list[dict] = field(default_factory=list)
    source_scope: str = ""
    search_mode: str = "source"  # "source" | "aggregate"
    isolation_scope: str = ""
    aggregate_phase_started: bool = False
    aggregate_phase_completed: bool = False


class SearchCoordinator:
    """Coordinate search jobs across configured sources with bounded concurrency."""

    MAX_EVENTS_PER_JOB = 500
    PERSIST_INTERVAL_SECONDS = 1.0
    STALE_RUNNING_SECONDS = 90.0
    TERMINAL_SESSION_TTL_SECONDS = 1800.0
    TERMINAL_SESSION_MAX_COUNT = 200
    TERMINAL_SESSION_MAX_BYTES = 16 * 1024 * 1024
    ACTIVE_STATUSES = frozenset({"pending", "running"})

    def __init__(
        self,
        *,
        terminal_session_ttl_seconds: float | None = None,
        terminal_session_max_count: int | None = None,
        terminal_session_max_bytes: int | None = None,
    ):
        self.scheduler = get_plugin_scheduler()
        self._jobs: dict[str, SearchJob] = {}
        self._jobs_by_key: dict[tuple, SearchJob] = {}
        self._sessions: dict[str, SearchSession] = {}
        self._session_touched_at: dict[str, float] = {}
        self._session_bytes: dict[str, int] = {}
        self._lock = asyncio.Lock()

        self._terminal_session_ttl_seconds = max(
            0.0,
            float(
                self.TERMINAL_SESSION_TTL_SECONDS
                if terminal_session_ttl_seconds is None
                else terminal_session_ttl_seconds
            ),
        )
        self._terminal_session_max_count = max(
            1,
            self._positive_int(
                self.TERMINAL_SESSION_MAX_COUNT
                if terminal_session_max_count is None
                else terminal_session_max_count,
                self.TERMINAL_SESSION_MAX_COUNT,
            ),
        )
        self._terminal_session_max_bytes = max(
            1,
            self._positive_int(
                self.TERMINAL_SESSION_MAX_BYTES
                if terminal_session_max_bytes is None
                else terminal_session_max_bytes,
                self.TERMINAL_SESSION_MAX_BYTES,
            ),
        )

        cfg = AppConfig.get().search
        self._task_sem = asyncio.Semaphore(max(1, cfg.task_concurrency))
        self._global_source_sem = asyncio.Semaphore(max(1, cfg.global_source_concurrency))
        self._browser_sem = asyncio.Semaphore(max(1, cfg.browser_source_concurrency))
        self._site_concurrency = max(1, cfg.site_concurrency)
        self._site_sems: dict[str, asyncio.Semaphore] = {}
        self._site_sems_lock = asyncio.Lock()

    # ------------------------------------------------------------------
    # Configuration helpers
    # ------------------------------------------------------------------

    @property
    def _cfg(self):
        return AppConfig.get().search

    @staticmethod
    def _normalize_keyword(keyword: str) -> str:
        return " ".join(keyword.split())

    @staticmethod
    def _scope_key(source_ids: list[str] | None) -> str:
        """Stable string key representing the requested source scope."""
        if not source_ids:
            return "__default__"
        return ",".join(sorted({str(s).strip() for s in source_ids if str(s).strip()}))

    @staticmethod
    def _positive_int(value: Any, default: int) -> int:
        try:
            parsed = int(value)
        except (TypeError, ValueError):
            return default
        return parsed if parsed > 0 else default

    # ------------------------------------------------------------------
    # Bounded terminal-session retention
    # ------------------------------------------------------------------

    @staticmethod
    def _estimate_payload_bytes(value: Any) -> int:
        """Cheap size estimate for nested result payloads.

        Walks the structure and sums text lengths plus a small per-node overhead
        instead of serializing it, so eviction never costs more than the memory
        it is trying to reclaim.
        """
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
                SearchCoordinator._estimate_payload_bytes(key)
                + SearchCoordinator._estimate_payload_bytes(item)
                for key, item in value.items()
            )
        if isinstance(value, (list, tuple, set, frozenset)):
            return 16 + sum(
                SearchCoordinator._estimate_payload_bytes(item) for item in value
            )
        return len(str(value).encode("utf-8", "ignore")) + 8

    def _estimate_session_bytes(
        self,
        job: SearchJob | None,
        session: SearchSession | None,
    ) -> int:
        total = 0
        if session is not None:
            total += self._estimate_payload_bytes(
                getattr(session, "live_items", None)
            )
            total += self._estimate_payload_bytes(
                getattr(session, "cached_fallback_items", None)
            )
            total += self._estimate_payload_bytes(
                getattr(session, "aggregate_items", None)
            )
            total += self._estimate_payload_bytes(
                getattr(session, "candidate_groups", None)
            )
            total += self._estimate_payload_bytes(getattr(session, "events", None))
            total += self._estimate_payload_bytes(getattr(session, "sources", None))
            total += len(str(getattr(session, "keyword", "")).encode("utf-8", "ignore"))
        if job is not None:
            total += self._estimate_payload_bytes(getattr(job, "events", None))
            total += self._estimate_payload_bytes(getattr(job, "result", None))
            total += self._estimate_payload_bytes(
                getattr(job, "candidate_groups", None)
            )
            total += self._estimate_payload_bytes(getattr(job, "sources", None))
            total += len(str(getattr(job, "keyword", "")).encode("utf-8", "ignore"))
        return max(total, 1)

    def _touch_session(
        self,
        job_id: str,
        now: float | None = None,
        *,
        recompute: bool = True,
    ) -> None:
        """Refresh the recency stamp and size estimate for one job/session."""
        if not job_id:
            return
        job = self._jobs.get(job_id)
        session = self._sessions.get(job_id)
        if job is None and session is None:
            self._session_touched_at.pop(job_id, None)
            self._session_bytes.pop(job_id, None)
            return
        self._session_touched_at[job_id] = float(
            time.monotonic() if now is None else now
        )
        if recompute or job_id not in self._session_bytes:
            self._session_bytes[job_id] = self._estimate_session_bytes(job, session)

    def _session_status(self, job_id: str) -> str:
        job = self._jobs.get(job_id)
        if job is not None:
            return str(getattr(job, "status", "") or "")
        session = self._sessions.get(job_id)
        if session is not None:
            return str(getattr(session, "status", "") or "")
        return ""

    def _is_terminal_session(self, job_id: str) -> bool:
        return self._session_status(job_id) not in self.ACTIVE_STATUSES

    def _evict_session(self, job_id: str) -> None:
        """Drop one job/session from memory only; SQLite rows stay intact."""
        self._jobs.pop(job_id, None)
        self._sessions.pop(job_id, None)
        self._session_touched_at.pop(job_id, None)
        self._session_bytes.pop(job_id, None)
        for key, job in list(self._jobs_by_key.items()):
            if getattr(job, "job_id", "") == job_id:
                self._jobs_by_key.pop(key, None)

    def evict_terminal_sessions(self, now: float | None = None) -> int:
        """Bound in-memory terminal sessions by TTL, count and estimated bytes.

        Active jobs are never evicted, and persistence is never touched: an
        evicted job can be rebuilt from ``search_jobs`` / ``search_results`` on
        the next request.
        """
        current = float(time.monotonic() if now is None else now)
        candidates = {
            job_id
            for job_id in set(self._jobs) | set(self._sessions)
            if self._is_terminal_session(job_id)
        }
        if not candidates:
            return 0

        evicted = 0
        expired = [
            job_id
            for job_id in candidates
            if self._terminal_session_ttl_seconds >= 0
            and current - self._session_touched_at.get(job_id, current)
            > self._terminal_session_ttl_seconds
        ]
        for job_id in expired:
            self._evict_session(job_id)
            candidates.discard(job_id)
            evicted += 1

        def within_budget() -> bool:
            if len(candidates) > self._terminal_session_max_count:
                return False
            return (
                sum(self._session_bytes.get(job_id, 0) for job_id in candidates)
                <= self._terminal_session_max_bytes
            )

        if within_budget():
            return evicted

        for job_id in sorted(
            candidates,
            key=lambda item: self._session_touched_at.get(item, 0.0),
        ):
            if within_budget():
                break
            self._evict_session(job_id)
            candidates.discard(job_id)
            evicted += 1
        return evicted

    def _resolve_job_plugins(
        self,
        source_ids: list[str] | None,
        limit: int | None,
        search_mode: str,
    ) -> list[LoadedPlugin]:
        """Resolve the ordered plugin list a job will actually run.

        This is the single place that decides which sources a job covers; the
        reuse key, creation and lookup all use its result so a search that only
        ran 1 source can never be reused for a request that asks for 4.
        """
        plugins = self.scheduler._enabled_plugins()
        plugins = self.scheduler._search_priority_plugins(plugins)
        if source_ids:
            ids = set(source_ids)
            plugins = [p for p in plugins if p.metadata.id in ids]
        elif search_mode in {"aggregate", "subscription"}:
            # Aggregate/subscription search always includes all sources
            # (official + third-party).
            pass
        else:
            # Normal search: check global config for official source inclusion.
            include_official = self._cfg.official_source_in_normal_search
            if not include_official:
                plugins = [p for p in plugins if not p.metadata.is_official_source()]
        if limit is not None:
            plugins = plugins[: max(1, int(limit))]
        if search_mode == "subscription":
            plugins = sorted(plugins, key=lambda p: 0 if p.metadata.is_official_source() else 1)
        return plugins

    def _job_key(
        self,
        *,
        keyword: str,
        page: int,
        search_mode: str,
        resolved_source_ids: list[str],
        isolation_scope: str = "",
    ) -> tuple[str, int, str, tuple[str, ...], str]:
        """Canonical reuse key: keyword + page + mode + ordered sources + scope."""
        return (
            self._normalize_keyword(keyword),
            int(page),
            str(search_mode or "source"),
            tuple(str(source_id) for source_id in resolved_source_ids if str(source_id)),
            str(isolation_scope or ""),
        )

    def _job_key_for_job(self, job: SearchJob) -> tuple[str, int, str, tuple[str, ...], str]:
        return self._job_key(
            keyword=job.keyword,
            page=job.page,
            search_mode=str(getattr(job, "search_mode", "source") or "source"),
            resolved_source_ids=[
                str(source.get("sourceId", ""))
                for source in job.sources
                if str(source.get("sourceId", ""))
            ],
            isolation_scope=str(getattr(job, "isolation_scope", "") or ""),
        )

    @staticmethod
    def _is_placeholder_author(author: str) -> bool:
        from app.services.reading_search_ranking import is_placeholder_author

        return is_placeholder_author(author)

    def is_reading_item_eligible(
        self,
        item: dict,
        keyword: str,
        *,
        score_threshold: int | None = None,
    ) -> bool:
        """Return whether one item qualifies for the Reading result list.

        The global ``scoreFilter`` is deliberately not lowered: it also guards
        admin source discovery and subscription candidates. Reading instead
        accepts an exact author-name hit, which scores 80 before the cached
        penalty and used to be filtered out even though the user typed that
        exact author.
        """
        if not isinstance(item, dict):
            return False
        from app.services.reading_search_ranking import classify_reading_match

        if classify_reading_match(item, keyword).get("eligible"):
            return True
        threshold = (
            self._score_filter_threshold()
            if score_threshold is None
            else int(score_threshold)
        )
        return int(item.get("score", 0) or 0) >= threshold

    # ------------------------------------------------------------------
    # Schema / persistence helpers
    # ------------------------------------------------------------------

    def _conn(self) -> sqlite3.Connection:
        from app.storage.db import ensure_database_initialized

        ensure_database_initialized(DB_PATH)
        return sqlite3.connect(DB_PATH)

    def _persist_job(self, job: SearchJob) -> None:
        """Persist high-level job summary only.

        Detailed source-level results live in ``search_results``; book-level
        cache lives in ``book_search_cache``. This keeps ``search_jobs`` a
        lightweight task ledger and avoids duplicating heavy payloads.
        """
        completed_at = time.time() if job.status in {"completed", "partial", "timed_out", "failed", "cancelled"} else None
        scope = job.source_scope or self._scope_key(
            [s.get("sourceId") for s in job.sources if s.get("sourceId")]
        )
        with self._conn() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO search_jobs
                (job_id, keyword, normalized_keyword, source_scope, page, status, created_at,
                 completed_at, result_count, source_count, attempted_count,
                 success_count, error_count, timeout_count, elapsed_ms, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))
                """,
                (
                    job.job_id,
                    job.keyword,
                    self._normalize_keyword(job.keyword),
                    scope,
                    job.page,
                    job.status,
                    job.created_at,
                    completed_at,
                    len(job.result.get("items", [])) if job.result else 0,
                    len(job.sources),
                    job.completed_count,
                    job.success_count,
                    job.error_count,
                    job.timeout_count,
                    job.elapsed_ms,
                ),
            )
            conn.commit()

    def _persist_source_results(self, job: SearchJob, items: list[dict]) -> None:
        """Write one row per item so search_results is a factual source of truth."""
        if not items:
            return
        with self._conn() as conn:
            for item in items:
                if not isinstance(item, dict):
                    continue
                source_id = item.get("sourceId", "")
                raw_book_url = item.get("rawBookUrl") or item.get("bookUrl", "")
                conn.execute(
                    """
                    INSERT OR REPLACE INTO search_results
                    (job_id, source_id, source_name, book_url, name, author, cover_url,
                     intro, category, word_count, status, last_chapter, score, raw_payload_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        job.job_id,
                        source_id,
                        item.get("sourceName", ""),
                        raw_book_url,
                        item.get("name", ""),
                        item.get("author", ""),
                        item.get("coverUrl", ""),
                        item.get("intro", ""),
                        item.get("kind", ""),
                        item.get("wordCount", ""),
                        item.get("status", ""),
                        item.get("lastChapter", ""),
                        item.get("score", 0),
                        json.dumps(item, ensure_ascii=False),
                    ),
                )
            conn.commit()

    def _persist_book_cache(self, match_mode: str, items: list[dict]) -> None:
        """Write search results into book_search_cache (TTL 7 days)."""
        if not items:
            return
        fresh_items: list[dict] = []
        expires_at = datetime.now(timezone.utc).isoformat().replace(
            "T", " "
        ).split(".")[0]  # not used directly; use SQL below
        with self._conn() as conn:
            for item in items:
                if not isinstance(item, dict):
                    continue
                if item.get("freshness") == "cached":
                    # Reading a cached fallback is not a fresh site observation.
                    # Re-writing it here used to extend its TTL by another week.
                    continue
                fresh_items.append(dict(item))
                source_id = item.get("sourceId", "")
                raw_book_url = item.get("rawBookUrl") or item.get("bookUrl", "")
                if not source_id or not raw_book_url:
                    continue
                name = item.get("name", "")
                author = item.get("author", "")
                norm_name = normalize_text(name)
                norm_author = normalize_text(author)
                conn.execute(
                    """
                    INSERT INTO book_search_cache
                    (match_mode, normalized_name, normalized_author, source_id, source_name,
                     raw_book_url, payload_json, score, last_seen_at, expires_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, datetime('now'), datetime('now', ?))
                    ON CONFLICT(source_id, raw_book_url)
                    DO UPDATE SET
                        match_mode = excluded.match_mode,
                        normalized_name = excluded.normalized_name,
                        normalized_author = excluded.normalized_author,
                        source_name = excluded.source_name,
                        payload_json = excluded.payload_json,
                        score = excluded.score,
                        last_seen_at = datetime('now'),
                        expires_at = datetime('now', ?)
                    """,
                    (
                        match_mode, norm_name, norm_author,
                        source_id, item.get("sourceName", ""),
                        raw_book_url, json.dumps(item, ensure_ascii=False),
                        item.get("score", 0),
                        f"+{BOOK_CACHE_TTL_DAYS} days",
                        f"+{BOOK_CACHE_TTL_DAYS} days",
                    ),
                )
            conn.commit()
        if fresh_items:
            # Public catalog rows follow the same rule: only a real site
            # observation may refresh a TTL. Failures never break search.
            try:
                official_ids = {
                    str(item.get("sourceId") or "")
                    for item in fresh_items
                    if str(item.get("sourceId") or "")
                    and self._is_official_source_id(str(item.get("sourceId") or ""))
                }
                PublicCatalogIndex(db_path=DB_PATH).upsert_from_search_items(
                    fresh_items,
                    ttl_days=BOOK_CACHE_TTL_DAYS,
                    official_source_ids=official_ids,
                )
            except Exception:
                pass
        # Opportunistic cleanup: remove expired entries on every write.
        self._cleanup_expired_cache()

    def _query_book_cache(
        self, keyword: str, match_mode: str = "mixed", limit: int = 200
    ) -> list[dict]:
        """Recall cached book results.

        Uses the same normalization as _persist_book_cache (normalize_text:
        lowercase + strip all whitespace) so LIKE queries match correctly.

        match_mode="mixed" searches both name and author.
        """
        normalized = normalize_text(keyword)
        if not normalized:
            return []
        if match_mode == "author":
            where_clause = "normalized_author LIKE '%' || ? || '%'"
        elif match_mode == "title":
            where_clause = "normalized_name LIKE '%' || ? || '%'"
        else:  # mixed
            where_clause = "(normalized_name LIKE '%' || ? || '%' OR normalized_author LIKE '%' || ? || '%')"
        try:
            with self._conn() as conn:
                if match_mode == "mixed":
                    rows = conn.execute(
                        f"""
                        SELECT payload_json, source_id, raw_book_url
                        FROM book_search_cache
                        WHERE {where_clause}
                          AND expires_at > datetime('now')
                        ORDER BY score DESC, last_seen_at DESC
                        LIMIT ?
                        """,
                        (normalized, normalized, limit),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        f"""
                        SELECT payload_json, source_id, raw_book_url
                        FROM book_search_cache
                        WHERE {where_clause}
                          AND expires_at > datetime('now')
                        ORDER BY score DESC, last_seen_at DESC
                        LIMIT ?
                        """,
                        (normalized, limit),
                    ).fetchall()
        except Exception:
            return []
        items: list[dict] = []
        seen: set[tuple[str, str]] = set()
        for (payload_json, source_id, raw_book_url) in rows:
            if not payload_json:
                continue
            dedupe_key = (source_id, raw_book_url)
            if dedupe_key in seen:
                continue
            seen.add(dedupe_key)
            try:
                item = json.loads(payload_json)
            except Exception:
                continue
            if isinstance(item, dict):
                items.append(dict(item))
        return items

    def query_fresh_cached_third_party_books(
        self,
        keyword: str,
        *,
        allowed_source_ids: set[str] | list[str],
        base_api: str = "",
        limit: int = 20,
    ) -> list[dict]:
        """Return unexpired cached third-party hits re-scored for this keyword.

        Read-only: never rewrites ``book_search_cache`` and never extends its
        TTL. Historical rows are re-judged against the current keyword because
        the stored ``score`` may come from a different one.
        """
        normalized = normalize_text(keyword)
        catalog_keyword = normalize_catalog_key(keyword)
        simplified_keyword = simplified_catalog_key(keyword)
        allowed = {
            str(source_id).strip()
            for source_id in (allowed_source_ids or [])
            if str(source_id).strip()
        }
        if not (normalized or catalog_keyword or simplified_keyword):
            return []
        if not allowed:
            return []
        allowed = {
            source_id for source_id in allowed if not self._is_official_source_id(source_id)
        }
        if not allowed:
            return []
        fetch_limit = max(int(limit or 20) * 4, 80)
        rows: list[Any] = []
        if normalized:
            placeholders = ",".join("?" for _ in allowed)
            try:
                with self._conn() as conn:
                    rows = conn.execute(
                        f"""
                        SELECT payload_json, source_id
                        FROM book_search_cache
                        WHERE (normalized_name LIKE '%' || ? || '%'
                               OR normalized_author LIKE '%' || ? || '%')
                          AND expires_at > datetime('now')
                          AND last_seen_at IS NOT NULL
                          AND last_seen_at <> ''
                          AND source_id IN ({placeholders})
                        ORDER BY last_seen_at DESC
                        LIMIT ?
                        """,
                        (normalized, normalized, *sorted(allowed), fetch_limit),
                    ).fetchall()
            except Exception:
                rows = []

        score_threshold = self._score_filter_threshold()
        items: list[dict] = []
        seen: set[str] = set()

        def _accept(candidate: dict, *, source_id: str = "") -> None:
            item = dict(candidate)
            item.pop("score", None)
            item.pop("scoreReasons", None)
            item["sourceId"] = str(item.get("sourceId") or source_id or "")
            score, reasons = score_candidate(item, keyword)
            item["score"] = score
            item["scoreReasons"] = reasons
            item["freshness"] = "cached"
            if not self.is_reading_item_eligible(
                item, keyword, score_threshold=score_threshold
            ):
                return
            reading_item = self._reading_item(dict(item), base_api=base_api or None)
            book_id = str(reading_item.get("bookId") or "")
            if not book_id or book_id in seen:
                return
            seen.add(book_id)
            items.append(reading_item)

        for row in rows:
            payload_json, source_id = row[0], row[1]
            if not payload_json:
                continue
            try:
                raw_item = json.loads(payload_json)
            except Exception:
                continue
            if not isinstance(raw_item, dict):
                continue
            _accept(raw_item, source_id=str(source_id or ""))

        # The public catalog is read-only: it never renews an expired row and
        # never falls back to a stale TTL. A failure must not break search.
        try:
            catalog_items = PublicCatalogIndex(db_path=DB_PATH).search(
                keyword,
                base_api=base_api,
                allowed_source_ids=allowed,
                limit=fetch_limit,
            )
        except Exception:
            catalog_items = []
        for catalog_item in catalog_items:
            _accept(catalog_item)

        items.sort(
            key=lambda entry: (
                -int(entry.get("score", 0) or 0),
                1 if entry.get("catalogMatchBasis") == "simplified" else 0,
                str(entry.get("name", "") or ""),
            )
        )
        return items[: max(1, min(int(limit or 20), 100))]

    def _is_official_source_id(self, source_id: str) -> bool:
        plugin = self._plugin_for(source_id)
        return bool(plugin and plugin.metadata.is_official_source())

    def _query_source_cache(
        self, keyword: str, source_id: str, limit: int = 5
    ) -> list[dict]:
        """Site-level cache fallback: query book_search_cache for a specific source."""
        normalized = normalize_text(keyword)
        if not normalized or not source_id:
            return []
        try:
            with self._conn() as conn:
                rows = conn.execute(
                    """
                    SELECT payload_json
                    FROM book_search_cache
                    WHERE source_id = ?
                      AND (normalized_name LIKE '%' || ? || '%'
                           OR normalized_author LIKE '%' || ? || '%')
                      AND expires_at > datetime('now')
                    ORDER BY score DESC, last_seen_at DESC
                    LIMIT ?
                    """,
                    (source_id, normalized, normalized, limit),
                ).fetchall()
        except Exception:
            return []
        items: list[dict] = []
        seen: set[tuple[str, str]] = set()
        for (payload_json,) in rows:
            if not payload_json:
                continue
            try:
                item = json.loads(payload_json)
            except Exception:
                continue
            if isinstance(item, dict):
                dedupe_key = (
                    str(item.get("sourceId", source_id) or source_id),
                    str(item.get("rawBookUrl") or item.get("bookUrl", "")),
                )
                if dedupe_key in seen:
                    continue
                seen.add(dedupe_key)
                items.append(dict(item))
        return items

    def _cleanup_expired_cache(self) -> None:
        """Remove expired entries from book_search_cache."""
        try:
            with self._conn() as conn:
                conn.execute(
                    "DELETE FROM book_search_cache WHERE expires_at < datetime('now')"
                )
                conn.commit()
        except Exception:
            pass

    def _reconstruct_job_result(self, job: SearchJob) -> None:
        """Rebuild a job's full result view from its own result rows.

        Historical job truth is ``search_results`` keyed by ``job_id``.
        """
        # Rebuild from this job's own search_results rows.
        try:
            with self._conn() as conn:
                rows = conn.execute(
                    """
                    SELECT raw_payload_json FROM search_results
                    WHERE job_id = ?
                    """,
                    (job.job_id,),
                ).fetchall()
        except Exception:
            rows = []

        items: list[dict] = []
        errors: list[dict] = []
        for (raw,) in rows:
            if not raw:
                continue
            try:
                item = json.loads(raw)
            except Exception:
                continue
            if not isinstance(item, dict):
                continue
            if item.get("error"):
                errors.append(item["error"])
            else:
                items.append(item)

        if items:
            candidate_groups = group_candidates(items, job.keyword)
            job.candidate_groups = candidate_groups
            job.result = {
                "items": items,
                "candidateGroups": candidate_groups,
                "debug": {
                    "sourceCount": len(job.sources),
                    "attemptedCount": job.completed_count,
                    "successCount": job.success_count,
                    "errorCount": len(errors),
                    "timeoutCount": job.timeout_count,
                    "elapsedMs": job.elapsed_ms,
                    "errors": errors,
                    "partialSuccess": job.success_count > 0 and len(errors) > 0,
                },
            }
            return

        job.result = None
        job.candidate_groups = []

    def _load_job(self, job_id: str) -> SearchJob | None:
        """Load a job from persistence into the in-memory cache.

        Full result data is rebuilt from ``search_results``.
        """
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT job_id, keyword, page, source_scope, status, created_at, completed_at,
                       result_count, source_count, attempted_count, success_count,
                       error_count, timeout_count, elapsed_ms
                FROM search_jobs
                WHERE job_id = ?
                """,
                (job_id,),
            ).fetchone()
        if not row:
            return None
        scope = row[3] or "__default__"
        job = SearchJob(
            job_id=row[0],
            keyword=row[1],
            page=int(row[2] or 1),
            status=row[4],
            created_at=float(row[5] or time.time()),
            sources=[],
            result=None,
            candidate_groups=[],
            completed_count=int(row[9] or 0),
            success_count=int(row[10] or 0),
            error_count=int(row[11] or 0),
            timeout_count=int(row[12] or 0),
            elapsed_ms=int(row[13] or 0),
            source_scope=scope,
        )
        self._reconstruct_job_result(job)
        self._jobs[job.job_id] = job
        if job.status in {"pending", "running"} and job.sources:
            self._jobs_by_key[self._job_key_for_job(job)] = job
        self._touch_session(job.job_id)
        self.evict_terminal_sessions()
        return job


    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def submit(
        self,
        keyword: str,
        page: int = 1,
        source_ids: list[str] | None = None,
        limit: int | None = None,
        search_mode: str = "source",
        isolation_scope: str = "",
    ) -> SearchJob:
        """Create a search job.  Always starts a live search.

        ``search_mode``:
        - "source" for normal source search
        - "aggregate" for AI aggregate mode (runs source search first, then aggregates)
        - "subscription" for book-card subscription search (includes official sources, no aggregate result mode)

        ``isolation_scope`` keeps per-user Reading sessions apart even when the
        keyword and source set are identical.
        """
        resolved_plugins = self._resolve_job_plugins(source_ids, limit, search_mode)
        resolved_ids = [plugin.metadata.id for plugin in resolved_plugins]
        key = self._job_key(
            keyword=keyword,
            page=page,
            search_mode=search_mode,
            resolved_source_ids=resolved_ids,
            isolation_scope=isolation_scope,
        )

        existing = self._jobs_by_key.get(key)
        if existing and existing.status in {"pending", "running"}:
            refreshed = self.get_job(existing.job_id)
            if refreshed and refreshed.status in {"pending", "running"}:
                return refreshed

        # A session may outlive its key entry; reuse it only when the complete
        # key (mode, ordered sources and that session's own isolation scope)
        # matches. Using the incoming scope here would leak across users.
        for session in self._sessions.values():
            if session.status not in {"running", "pending"}:
                continue
            if (
                self._job_key(
                    keyword=session.keyword,
                    page=session.page,
                    search_mode=session.search_mode,
                    resolved_source_ids=[
                        str(source.get("sourceId", ""))
                        for source in session.sources
                        if str(source.get("sourceId", ""))
                    ],
                    isolation_scope=session.isolation_scope,
                )
                != key
            ):
                continue
            job = self._jobs.get(session.job_id)
            if job:
                return job

        # Create fresh job.
        job = self._create_job(
            keyword,
            page,
            source_ids,
            limit,
            search_mode,
            isolation_scope=isolation_scope,
            resolved_plugins=resolved_plugins,
        )
        self._jobs[job.job_id] = job
        self._jobs_by_key[key] = job
        self._persist_job(job)

        # Create in-memory search session.
        overall_timeout = self._cfg.overall_timeout_seconds
        session = SearchSession(
            job_id=job.job_id,
            keyword=keyword,
            page=page,
            status="running",
            created_at=time.time(),
            deadline_at=time.time() + overall_timeout,
            sources=list(job.sources),
            source_scope=self._scope_key(resolved_ids),
            search_mode=search_mode,
            isolation_scope=isolation_scope,
        )
        self._sessions[job.job_id] = session
        self._touch_session(job.job_id)
        self.evict_terminal_sessions()

        # Always start live search in the background.
        self._emit_event(
            job,
            {
                "type": "queued",
                "sourceCount": len(session.sources),
            },
        )
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is not None:
            if search_mode == "aggregate":
                loop.call_soon(asyncio.create_task, self._run_aggregate_job(job))
            else:
                loop.call_soon(asyncio.create_task, self._run_job(job))
        return job

    def get_job(self, job_id: str) -> SearchJob | None:
        job = self._jobs.get(job_id)
        if job is not None:
            self._touch_session(job_id, recompute=False)
            return job
        return self._load_job(job_id)

    def get_session(self, job_id: str) -> SearchSession | None:
        """Return the in-memory search session for a job."""
        return self._sessions.get(job_id)

    def session_snapshot(
        self,
        job_id: str,
        base_api: str | None = None,
        include_official_sources: bool = True,
        reading_author_match: bool = False,
        include_library_injection: bool = True,
    ) -> dict | None:
        """Render a session into the API response shape.

        For source mode: returns live_items + cached_fallback_items.
        For aggregate mode: returns aggregate_items only.

        ``reading_author_match`` selects the Reading admission rule (an exact
        author-name hit qualifies even below the global score filter). Admin
        callers keep the strict score threshold.

        ``include_library_injection`` lets the Reading search path skip the
        second library merge when the caller already produced those rows.
        """
        session = self._sessions.get(job_id)
        if not session:
            return self._reconstruct_session_snapshot(
                job_id,
                base_api=base_api,
                reading_author_match=reading_author_match,
            )
        self._touch_session(job_id, recompute=False)
        score_threshold = self._score_filter_threshold()

        is_aggregate = session.search_mode == "aggregate"

        if is_aggregate:
            # Aggregate mode: only return aggregate items in result.
            items = [
                self._reading_item(dict(i), base_api=base_api)
                for i in session.aggregate_items
                if isinstance(i, dict) and i.get("score", 0) >= score_threshold
            ]
            candidate_groups = session.candidate_groups or []
        else:
            items = self._visible_source_items(
                session,
                base_api=base_api,
                include_official_sources=include_official_sources,
                reading_author_match=reading_author_match,
            )
            candidate_groups = session.candidate_groups or group_candidates(items, session.keyword)
            if include_library_injection:
                injected_items = library_books_service.build_search_injected_items_for_groups(
                    candidate_groups,
                    base_api=base_api,
                    score_bonus=self._cfg.official_source_bonus,
                )
                if not injected_items:
                    injected_items = library_books_service.build_search_injected_items_for_keyword(
                        session.keyword,
                        base_api=base_api,
                        score_bonus=self._cfg.official_source_bonus,
                    )
                items.extend([self._reading_item(dict(item), base_api=base_api) for item in injected_items])
            items.sort(key=lambda x: (-x.get("score", 0), x.get("name", ""), x.get("sourceName", "") or x.get("sourceId", "")))

        debug = {
            "sourceCount": len(session.sources),
            "attemptedCount": session.completed_sources,
            "successCount": session.success_count,
            "errorCount": session.error_count,
            "timeoutCount": session.timeout_count,
            "liveSearchCompleted": session.status not in {"running", "pending"},
            "timeoutSeconds": self._cfg.overall_timeout_seconds,
            "scoreFilter": score_threshold,
            "searchMode": session.search_mode,
            "readingAuthorMatch": reading_author_match,
            "aggregatePhaseStarted": session.aggregate_phase_started,
            "aggregatePhaseCompleted": session.aggregate_phase_completed,
        }

        return {
            "implemented": True,
            "keyword": session.keyword,
            "page": session.page,
            "jobId": session.job_id,
            "status": session.status,
            "liveSearchPending": session.status in {"running", "pending"},
            "sourceCount": len(session.sources),
            "completedCount": session.completed_sources,
            "successCount": session.success_count,
            "errorCount": session.error_count,
            "timeoutCount": session.timeout_count,
            "elapsedMs": 0,
            "result": {
                "items": items,
                "candidateGroups": candidate_groups,
                "debug": debug,
            },
            "items": items,
            "candidateGroups": candidate_groups,
            "debug": debug,
        }

    def _reconstruct_session_snapshot(
        self,
        job_id: str,
        *,
        base_api: str | None = None,
        reading_author_match: bool = False,
    ) -> dict | None:
        """Rebuild a read-only snapshot for a job evicted from memory.

        Terminal jobs stay in SQLite forever; only the in-memory copy is
        bounded. Rebuilding keeps the API response shape identical, with an
        explicit ``reconstructedFromPersistence`` marker so the UI can tell a
        rebuilt snapshot from a live one.
        """
        job = self._load_job(job_id)
        if job is None:
            return None
        raw_result = job.result if isinstance(job.result, dict) else {}
        items = [
            self._reading_item(dict(item), base_api=base_api)
            for item in (raw_result.get("items") or [])
            if isinstance(item, dict)
        ]
        candidate_groups = list(
            raw_result.get("candidateGroups") or job.candidate_groups or []
        )
        debug = dict(raw_result.get("debug") or {})
        debug["liveSearchCompleted"] = job.status not in {"running", "pending"}
        debug["reconstructedFromPersistence"] = True
        debug.setdefault("sourceCount", len(job.sources))
        debug.setdefault("attemptedCount", job.completed_count)
        debug.setdefault("successCount", job.success_count)
        debug.setdefault("errorCount", job.error_count)
        debug.setdefault("timeoutCount", job.timeout_count)
        debug.setdefault("readingAuthorMatch", reading_author_match)
        return {
            "implemented": True,
            "keyword": job.keyword,
            "page": job.page,
            "jobId": job.job_id,
            "status": job.status,
            "liveSearchPending": False,
            "sourceCount": debug.get("sourceCount", len(job.sources)),
            "completedCount": job.completed_count,
            "successCount": job.success_count,
            "errorCount": job.error_count,
            "timeoutCount": job.timeout_count,
            "elapsedMs": job.elapsed_ms,
            "result": {
                "items": items,
                "candidateGroups": candidate_groups,
                "debug": debug,
            },
            "items": items,
            "candidateGroups": candidate_groups,
            "debug": debug,
        }

    def _visible_source_items(
        self,
        session: SearchSession,
        *,
        base_api: str | None = None,
        include_official_sources: bool = True,
        reading_author_match: bool = False,
    ) -> list[dict]:
        """Return the display-ready third-party items for one session.

        Live and cached fallback rows go through the same admission rule, the
        same ``bookId`` construction and the same de-duplication. A fresh live
        row wins over a cached row for the same ``bookId``.
        """
        score_threshold = self._score_filter_threshold()
        live_items = [item for item in session.live_items if isinstance(item, dict)]
        cached_items = [
            item for item in session.cached_fallback_items if isinstance(item, dict)
        ]
        live_items.sort(key=lambda x: (-x.get("score", 0), x.get("name", "")))
        cached_items.sort(key=lambda x: (-x.get("score", 0), x.get("name", "")))

        items: list[dict] = []
        seen_book_ids: set[str] = set()
        for bucket in (live_items, cached_items):
            from_cache = bucket is cached_items
            for item in bucket:
                if reading_author_match:
                    if not self.is_reading_item_eligible(
                        item, session.keyword, score_threshold=score_threshold
                    ):
                        continue
                elif int(item.get("score", 0) or 0) < score_threshold:
                    continue
                source_id = str(item.get("sourceId", "") or "")
                plugin = self._plugin_for(source_id)
                if (
                    not include_official_sources
                    and plugin
                    and plugin.metadata.is_official_source()
                ):
                    continue
                reading_item = self._reading_item(dict(item), base_api=base_api)
                if from_cache:
                    # Ordering only: stripped again before the list is returned.
                    reading_item["_fromCache"] = True
                book_id = str(reading_item.get("bookId", "") or "")
                if book_id:
                    if book_id in seen_book_ids:
                        continue
                    seen_book_ids.add(book_id)
                items.append(reading_item)
        if not reading_author_match:
            return items
        from app.services.reading_search_ranking import (
            MAX_TIER4_AUTHOR_PARTIAL_ITEMS,
            rank_reading_items,
        )

        ranked = rank_reading_items(
            items,
            session.keyword,
            max_tier4=MAX_TIER4_AUTHOR_PARTIAL_ITEMS,
            fallback_score_threshold=score_threshold,
            drop_unmatched=True,
        )
        return [
            {key: value for key, value in item.items() if not str(key).startswith("_")}
            for item in ranked
        ]

    def reading_visible_items(
        self,
        job_id: str,
        *,
        base_api: str | None = None,
        include_official_sources: bool = False,
    ) -> list[dict]:
        """Reading-only view used by the wait loop and page snapshots."""
        session = self._sessions.get(job_id)
        if not session:
            return []
        return self._visible_source_items(
            session,
            base_api=base_api,
            include_official_sources=include_official_sources,
            reading_author_match=True,
        )

    def list_jobs(self, limit: int = 20) -> list[dict]:
        limit = max(1, min(int(limit or 20), 100))
        try:
            with self._conn() as conn:
                rows = conn.execute(
                    """
                    SELECT job_id, keyword, page, status, created_at,
                           source_count, attempted_count, success_count, error_count,
                           timeout_count, elapsed_ms, updated_at
                    FROM search_jobs
                    ORDER BY created_at DESC
                    LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
        except Exception:
            return []
        return [
            {
                "jobId": row[0],
                "keyword": row[1],
                "page": row[2],
                "status": row[3],
                "createdAt": row[4],
                "sourceCount": row[5],
                "completedCount": row[6],
                "successCount": row[7],
                "errorCount": row[8],
                "timeoutCount": row[9],
                "elapsedMs": row[10],
                "updatedAt": row[11],
            }
            for row in rows
        ]

    def get_events(self, job_id: str, after_index: int = 0) -> list[dict]:
        job = self.get_job(job_id)
        if not job:
            return []
        if job.events:
            return job.events[after_index:]
        if job.status not in self.ACTIVE_STATUSES and job.result is not None:
            if after_index <= 0:
                return [
                    {
                        "type": "snapshot_fallback",
                        "jobId": job.job_id,
                        "status": job.status,
                        "result": job.result,
                    }
                ]
        return []

    def _candidate_sources(self, job: SearchJob):
        """Yield candidate groups from live results and final result."""
        if job.candidate_groups:
            yield job.candidate_groups
        if job.result:
            result_items = job.result.get("candidateGroups") or []
            if result_items:
                yield result_items

    def get_candidates(self, job_id: str) -> list[dict]:
        job = self.get_job(job_id)
        if not job:
            return []
        # Merge candidate groups from all available sources so verification and
        # detail views keep working while a cached job is being refreshed.
        seen_ids: set[str] = set()
        merged: list[dict] = []
        for groups in self._candidate_sources(job):
            for group in groups:
                cid = group.get("candidateId")
                if cid and cid not in seen_ids:
                    seen_ids.add(cid)
                    merged.append(group)
        return merged

    def find_candidate(self, job_id: str, candidate_id: str) -> dict | None:
        job = self.get_job(job_id)
        if not job:
            return None
        for groups in self._candidate_sources(job):
            for group in groups:
                if group.get("candidateId") == candidate_id:
                    items = group.get("items", [])
                    return dict(items[0]) if items else None
                for item in group.get("items", []):
                    if item.get("candidateId") == candidate_id:
                        return dict(item)
        return None

    def find_candidate_group(self, job_id: str, candidate_id: str) -> dict | None:
        job = self.get_job(job_id)
        if not job:
            return None
        for groups in self._candidate_sources(job):
            for group in groups:
                if group.get("candidateId") == candidate_id:
                    return dict(group)
        return None

    def cancel_job(self, job_id: str) -> bool:
        job = self.get_job(job_id)
        if not job or job.status not in {"pending", "running"}:
            return False
        job.cancel_requested = True
        job.status = "cancelled"
        self._emit_event(job, {"type": "cancelled", "reason": "user_request"})
        self._persist_job(job)
        session = self._sessions.get(job_id)
        if session:
            session.cancel_requested = True
            session.status = "cancelled"
        key = self._job_key_for_job(job)
        if self._jobs_by_key.get(key) is job:
            self._jobs_by_key.pop(key, None)
        self._touch_session(job_id)
        self.evict_terminal_sessions()
        return True

    def find_active_job(
        self,
        keyword: str,
        page: int = 1,
        source_ids: list[str] | None = None,
        *,
        limit: int | None = None,
        search_mode: str = "source",
        isolation_scope: str = "",
    ) -> SearchJob | None:
        resolved_ids = [
            plugin.metadata.id
            for plugin in self._resolve_job_plugins(source_ids, limit, search_mode)
        ]
        key = self._job_key(
            keyword=keyword,
            page=page,
            search_mode=search_mode,
            resolved_source_ids=resolved_ids,
            isolation_scope=isolation_scope,
        )
        job = self._jobs_by_key.get(key)
        if job and job.status in {"pending", "running"}:
            # Refresh from DB in case a background worker completed it.
            refreshed = self.get_job(job.job_id)
            if refreshed and refreshed.status in {"pending", "running"}:
                if (
                    refreshed.status == "running"
                    and time.time() - refreshed.created_at > self.STALE_RUNNING_SECONDS
                ):
                    refreshed.status = "cancelled"
                    refreshed.cancel_requested = True
                    self._emit_event(
                        refreshed,
                        {
                            "type": "cancelled",
                            "reason": "stale_running_job",
                            "message": "后台任务超时未更新，已自动取消",
                        },
                    )
                    self._persist_job(refreshed)
                    return None
                return refreshed
        return None

    def ensure_running(self, job_id: str) -> None:
        """Start the job task if it exists in memory and is not already running."""
        job = self.get_job(job_id)
        if not job or job.status not in {"pending"}:
            return
        asyncio.create_task(self._run_job(job))

    def run_job(self, job_id: str) -> asyncio.Future[Any] | asyncio.Task[Any]:
        """Explicit entry point used by process-based workers."""
        job = self.get_job(job_id)
        if not job:
            future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
            future.set_result(None)
            return future
        return asyncio.create_task(self._run_job(job))

    # ------------------------------------------------------------------
    # Source selection and classification
    # ------------------------------------------------------------------

    def _plugin_for(self, source_id: str) -> LoadedPlugin | None:
        return self.scheduler._plugins.get(source_id)

    def _create_job(
        self,
        keyword: str,
        page: int,
        source_ids: list[str] | None,
        limit: int | None,
        search_mode: str = "source",
        *,
        isolation_scope: str = "",
        resolved_plugins: list[LoadedPlugin] | None = None,
    ) -> SearchJob:
        plugins = (
            resolved_plugins
            if resolved_plugins is not None
            else self._resolve_job_plugins(source_ids, limit, search_mode)
        )
        sources = [
            {"sourceId": p.metadata.id, "bookSourceName": p.metadata.name, "proxyMode": "auto"}
            for p in plugins
        ]
        scope = self._scope_key([p.metadata.id for p in plugins])
        return SearchJob(
            job_id=str(uuid.uuid4()),
            keyword=self._normalize_keyword(keyword),
            page=page,
            status="pending",
            created_at=time.time(),
            sources=sources,
            source_scope=scope,
            search_mode=search_mode,
            isolation_scope=isolation_scope,
        )

    def resolve_sources(
        self,
        source_ids: list[str] | None = None,
        limit: int | None = None,
        search_mode: str = "source",
    ) -> list[dict]:
        """Return the source list that would be used for a fresh search.

        Mirrors the filtering logic in ``_create_job()``:
        - ``search_mode in {"aggregate", "subscription"}``: includes all sources.
        - ``search_mode="source"``: respects ``officialSourceInNormalSearch`` config.

        Currently unused — kept for potential future use.  Do NOT re-add
        callers without passing ``search_mode``.
        """
        plugins = self.scheduler._enabled_plugins()
        plugins = self.scheduler._search_priority_plugins(plugins)
        if source_ids:
            ids = set(source_ids)
            plugins = [p for p in plugins if p.metadata.id in ids]
        elif search_mode in {"aggregate", "subscription"}:
            pass  # Aggregate/subscription: include all sources.
        else:
            include_official = self._cfg.official_source_in_normal_search
            if not include_official:
                plugins = [p for p in plugins if not p.metadata.is_official_source()]
        if limit is not None:
            plugins = plugins[: max(1, int(limit))]
        if search_mode == "subscription":
            plugins = sorted(plugins, key=lambda p: 0 if p.metadata.is_official_source() else 1)
        return [
            {"sourceId": p.metadata.id, "bookSourceName": p.metadata.name, "proxyMode": "auto"}
            for p in plugins
        ]

    def resolve_third_party_source_ids(self, limit: int | None = None) -> list[str]:
        plugins = self.scheduler._enabled_plugins()
        plugins = self.scheduler._search_priority_plugins(plugins)
        plugins = [plugin for plugin in plugins if not plugin.metadata.is_official_source()]
        try:
            preferred = AppConfig.get().aggregate.content_workflow.get("candidateSourcePriority") or []
        except Exception:
            preferred = []
        preferred = [str(source_id).strip() for source_id in preferred if str(source_id).strip()]
        if preferred:
            order = {source_id: index for index, source_id in enumerate(preferred)}
            plugins = [plugin for plugin in plugins if plugin.metadata.id in order]
            plugins.sort(key=lambda plugin: order.get(plugin.metadata.id, 9999))
        if limit is not None:
            plugins = plugins[: max(1, int(limit))]
        return [plugin.metadata.id for plugin in plugins]

    async def search_source_map_candidates(
        self,
        keyword: str,
        *,
        source_ids: list[str] | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        job = self.submit(
            keyword=keyword,
            page=1,
            source_ids=source_ids,
            limit=limit,
            search_mode="source",
        )
        deadline_at = time.perf_counter() + self._cfg.overall_timeout_seconds + 1.0
        while job.status in {"pending", "running"} and time.perf_counter() < deadline_at:
            await asyncio.sleep(0.05)
        result = job.result if isinstance(job.result, dict) else {}
        items = result.get("items")
        if not isinstance(items, list):
            return []
        return [dict(item) for item in items if isinstance(item, dict)]

    def _classify_sources(self, sources: list[dict]) -> tuple[list[dict], list[dict], list[dict]]:
        fast: list[dict] = []
        normal: list[dict] = []
        browser: list[dict] = []
        for src in sources:
            plugin = self._plugin_for(src.get("sourceId", ""))
            if plugin is None:
                fast.append(src)
                continue
            meta = plugin.metadata
            is_browser = (meta.browser or {}).get("mode") in {"required", "optional"}
            is_search_provider = meta.uses_search_provider("search")
            proxy_required = bool((meta.proxy or {}).get("required"))
            if is_browser or is_search_provider:
                browser.append(src)
            elif proxy_required:
                normal.append(src)
            else:
                fast.append(src)
        return fast, normal, browser

    # ------------------------------------------------------------------
    # Concurrency helpers
    # ------------------------------------------------------------------

    def _site_key(self, plugin: LoadedPlugin | None) -> str:
        if plugin and plugin.metadata.domains:
            return plugin.metadata.domains[0]
        return plugin.metadata.id if plugin else ""

    async def _acquire_site_sem(self, plugin: LoadedPlugin | None) -> asyncio.Semaphore:
        key = self._site_key(plugin)
        sem = self._site_sems.get(key)
        if sem is None:
            async with self._site_sems_lock:
                sem = self._site_sems.get(key)
                if sem is None:
                    sem = asyncio.Semaphore(self._site_concurrency)
                    self._site_sems[key] = sem
        return sem

    # ------------------------------------------------------------------
    # Execution core
    # ------------------------------------------------------------------

    def _schedule_aggregate_preprocessing(self, aggregate_items: list[dict]) -> None:
        """Best-effort: enqueue top aggregate items for background chapter processing.

        Processes the first 3 chapters of the top 3 aggregate items.
        Fire-and-forget — does not block the search return.
        """
        PREPROCESS_ITEMS = 3
        PREPROCESS_CHAPTERS = 3

        async def _preprocess():
            from app.services.catalog import Catalog
            from app.services.aggregate_processor import AggregateProcessor
            processor = AggregateProcessor()
            catalog = Catalog()
            for agg_item in aggregate_items[:PREPROCESS_ITEMS]:
                try:
                    book_id = agg_item.get("bookId", "")
                    if not book_id:
                        continue
                    payload_str = agg_item.get("rawBookUrl", "")
                    if not payload_str:
                        continue
                    from app.services.aggregate_virtual_source import unpack_aggregate_book_url
                    payload = unpack_aggregate_book_url(payload_str)
                    enqueue_result = processor.enqueue_book(book_id, payload)
                    if not enqueue_result.get("queued"):
                        continue
                    # Fetch TOC and register chapters.
                    toc_result = await catalog.toc(book_id)
                    chapters = toc_result.get("chapters", [])
                    if chapters:
                        processor.register_toc(book_id, payload, chapters)
                    # Process first N chapters.
                    for ch in chapters[:PREPROCESS_CHAPTERS]:
                        try:
                            await processor._process_chapter(catalog, ch)
                        except Exception:
                            continue
                except Exception:
                    continue

        try:
            loop = asyncio.get_running_loop()
            loop.create_task(_preprocess())
        except RuntimeError:
            pass

    async def _run_aggregate_job(self, job: SearchJob) -> None:
        """Run aggregate mode: source search first, then AI aggregation.

        Phase 1: normal source search (same as _run_job).
        Phase 2: aggregate the source results into AI aggregate items.
        """
        session = self._sessions.get(job.job_id)
        if session:
            session.aggregate_phase_started = False
            session.aggregate_phase_completed = False

        # Phase 1: run the normal source search.
        async with self._task_sem:
            await self._run_job_inner(job)

        # Phase 2: aggregate the source results.
        session = self._sessions.get(job.job_id)
        if not session or job.cancel_requested:
            return

        session.aggregate_phase_started = True
        self._emit_event(
            job,
            {
                "type": "aggregate_start",
                "message": "开始 AI 聚合阶段",
                "sourceItemCount": len(session.live_items) + len(session.cached_fallback_items),
            },
        )

        try:
            all_source_items = session.live_items + session.cached_fallback_items
            candidate_groups = group_candidates(all_source_items, job.keyword)
            base_api = f"http://{HOST}:{PORT}"
            aggregate_items = aggregate_items_for_groups(
                candidate_groups,
                base_api=base_api,
                plugins=getattr(self.scheduler, "_plugins", None),
            )
            # Tag aggregate items.
            for item in aggregate_items:
                if isinstance(item, dict):
                    item["displayType"] = "aggregate"
                    item["resultKind"] = "aggregate"
                    item.pop("freshness", None)
                    item.pop("resultSource", None)
                    item.pop("cacheHit", None)

            session.aggregate_items = aggregate_items
            session.aggregate_phase_completed = True

            self._emit_event(
                job,
                {
                    "type": "aggregate_done",
                    "message": f"AI 聚合完成，生成 {len(aggregate_items)} 条聚合结果",
                    "aggregateItemCount": len(aggregate_items),
                },
            )

            # Best-effort preprocessing: enqueue top aggregate items for
            # background chapter processing so users see fewer PLACEHOLDERs.
            try:
                self._schedule_aggregate_preprocessing(aggregate_items)
            except Exception:
                pass  # preprocessing failure should never block the search
        except Exception as exc:
            session.aggregate_phase_completed = True
            self._emit_event(
                job,
                {
                    "type": "aggregate_error",
                    "message": f"AI 聚合失败: {exc}",
                    "error": str(exc),
                },
            )

    async def _run_job(self, job: SearchJob) -> None:
        async with self._task_sem:
            await self._run_job_inner(job)

    @staticmethod
    def _dedupe_stage_sources(
        *stages: list[dict],
    ) -> tuple[list[dict], ...]:
        """Assign each ``sourceId`` to exactly one stage, highest priority first.

        A source can be classified as fast in one run and browser in another; a
        job must still issue exactly one request per source.
        """
        seen: set[str] = set()
        deduped: list[list[dict]] = []
        for stage in stages:
            kept: list[dict] = []
            for source in stage:
                source_id = str(source.get("sourceId", ""))
                if source_id and source_id in seen:
                    continue
                if source_id:
                    seen.add(source_id)
                kept.append(source)
            deduped.append(kept)
        return tuple(deduped)

    @staticmethod
    async def _cancel_in_flight(
        in_flight: dict[str, tuple[asyncio.Task, dict]],
    ) -> None:
        tasks = [task for task, _source in in_flight.values() if not task.done()]
        in_flight.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def _harvest_task(
        self,
        job: SearchJob,
        task: asyncio.Task,
        src_info: dict,
        items: list[dict],
        errors: list[dict],
    ) -> None:
        """Collect one finished source task without failing the whole stage."""
        if task.cancelled():
            return
        exception = task.exception()
        if exception is not None:
            source_id = str(src_info.get("sourceId", ""))
            errors.append(
                {
                    "sourceId": source_id,
                    "code": "PLUGIN_RUNTIME_ERROR",
                    "message": str(exception),
                    "error": str(exception),
                }
            )
            job.completed_count += 1
            job.error_count += 1
            return
        result = task.result()
        if isinstance(result, dict):
            self._process_source_result(job, result, items, errors)

    async def _run_job_inner(self, job: SearchJob) -> None:
        if job.status == "cancelled":
            self._persist_job(job)
            return

        job.status = "running"
        start_time = time.perf_counter()
        job._start_time = start_time  # type: ignore[attr-defined]

        # Update session status.
        session = self._sessions.get(job.job_id)
        if session:
            session.status = "running"

        all_items: list[dict] = []
        errors: list[dict] = []
        last_persist = start_time

        sources = job.sources
        fast_sources, normal_sources, browser_sources = self._classify_sources(sources)
        fast_sources, normal_sources, browser_sources = self._dedupe_stage_sources(
            fast_sources,
            normal_sources,
            browser_sources,
        )

        # Sources still running when a stage boundary lands stay registered here
        # and are observed by the next stage instead of being cancelled and
        # restarted (a restart would double every upstream request).
        in_flight: dict[str, tuple[asyncio.Task, dict]] = {}
        completed_source_ids: set[str] = set()

        self._emit_event(
            job,
            {
                "type": "stage_start",
                "stage": "fast",
                "sourceCount": len(fast_sources),
            },
        )

        try:
            # Fast stage: bounded by first_result_timeout_seconds.
            fast_deadline = start_time + self._cfg.first_result_timeout_seconds
            fast_items, fast_errors, fast_remaining = await self._run_stage(
                job,
                fast_sources,
                stage_name="fast",
                timeout=self._cfg.fast_source_timeout_seconds,
                deadline=min(
                    fast_deadline,
                    start_time + self._cfg.overall_timeout_seconds,
                ),
                browser=False,
                in_flight=in_flight,
                completed_source_ids=completed_source_ids,
            )
            all_items.extend(fast_items)
            errors.extend(fast_errors)
            last_persist = await self._maybe_persist(
                job, all_items, errors, start_time, last_persist
            )
            if job.overall_timeout or job.cancel_requested:
                await self._finalize_job(job, all_items, errors, start_time)
                return

            # Normal stage: non-browser sources plus fast sources that were never
            # started before the fast boundary.
            normal_sources = normal_sources + [
                source
                for source in fast_remaining
                if str(source.get("sourceId", "")) not in completed_source_ids
                and str(source.get("sourceId", "")) not in in_flight
            ]
            self._emit_event(
                job,
                {
                    "type": "stage_start",
                    "stage": "normal",
                    "sourceCount": len(normal_sources),
                },
            )
            overall_deadline = start_time + self._cfg.overall_timeout_seconds
            normal_items, normal_errors, normal_remaining = await self._run_stage(
                job,
                normal_sources,
                stage_name="normal",
                timeout=self._cfg.source_timeout_seconds,
                deadline=overall_deadline,
                browser=False,
                in_flight=in_flight,
                completed_source_ids=completed_source_ids,
            )
            all_items.extend(normal_items)
            errors.extend(normal_errors)
            last_persist = await self._maybe_persist(
                job, all_items, errors, start_time, last_persist
            )
            if job.overall_timeout or job.cancel_requested:
                await self._finalize_job(job, all_items, errors, start_time)
                return

            # Browser / search-provider stage, plus any normal sources that were
            # never started before the normal boundary.
            browser_sources = browser_sources + [
                source
                for source in normal_remaining
                if str(source.get("sourceId", "")) not in completed_source_ids
                and str(source.get("sourceId", "")) not in in_flight
            ]
            self._emit_event(
                job,
                {
                    "type": "stage_start",
                    "stage": "browser",
                    "sourceCount": len(browser_sources),
                },
            )
            browser_items, browser_errors, _browser_remaining = await self._run_stage(
                job,
                browser_sources,
                stage_name="browser",
                timeout=self._cfg.browser_search_timeout_seconds,
                deadline=overall_deadline,
                browser=True,
                in_flight=in_flight,
                completed_source_ids=completed_source_ids,
                is_final_stage=True,
            )
            all_items.extend(browser_items)
            errors.extend(browser_errors)

            await self._finalize_job(job, all_items, errors, start_time)
        finally:
            await self._cancel_in_flight(in_flight)

    def _stage_boundary_event_type(
        self, job: SearchJob, deadline: float, stage_name: str
    ) -> tuple[str, str]:
        """Return (event_type, stop_reason) for a deadline reached in _run_stage.

        A stage_boundary event means this individual stage's time budget was
        reached; the job continues with the remaining sources in later stages.
        An overall_timeout event means the whole job's overall timeout was
        reached and the job will stop.
        """
        overall_deadline = job._start_time + self._cfg.overall_timeout_seconds
        if abs(deadline - overall_deadline) < 0.001:
            return "overall_timeout", "overall_deadline"
        return "stage_boundary", f"{stage_name}_boundary"

    def _emit_stage_boundary_event(
        self,
        job: SearchJob,
        stage_name: str,
        deadline: float,
    ) -> None:
        event_type, reason = self._stage_boundary_event_type(job, deadline, stage_name)
        if event_type == "overall_timeout":
            job.overall_timeout = True
        else:
            job.stage_boundary = stage_name
        self._emit_event(
            job,
            {
                "type": event_type,
                "stage": stage_name,
                "reason": reason,
                "elapsedMs": int((time.perf_counter() - job._start_time) * 1000),
            },
        )

    def _settle_stage_deadline(
        self,
        job: SearchJob,
        stage_name: str,
        deadline: float,
        *,
        is_final_stage: bool,
    ) -> bool:
        """Emit the boundary event and report whether pending work must stop.

        Returns True when the caller must cancel whatever is still running. A
        non-final stage keeps its running tasks for the next stage; the overall
        deadline, a final stage, and a cancel request all stop the job.
        """
        event_type, _reason = self._stage_boundary_event_type(
            job, deadline, stage_name
        )
        self._emit_stage_boundary_event(job, stage_name, deadline)
        return event_type == "overall_timeout" or is_final_stage

    async def _run_stage(
        self,
        job: SearchJob,
        sources: list[dict],
        stage_name: str,
        timeout: float,
        deadline: float,
        browser: bool,
        *,
        in_flight: dict[str, tuple[asyncio.Task, dict]] | None = None,
        completed_source_ids: set[str] | None = None,
        is_final_stage: bool = False,
    ) -> tuple[list[dict], list[dict], list[dict]]:
        """Run one stage.  Returns (items, errors, remaining_sources).

        Sources that were already running when a stage boundary landed stay in
        ``in_flight``: the next stage observes the same task instead of
        cancelling and restarting it, so every source is requested exactly once.
        Only the overall deadline, the final stage or a cancel request stops
        running work.
        """
        items: list[dict] = []
        errors: list[dict] = []
        in_flight = in_flight if in_flight is not None else {}
        completed = (
            completed_source_ids if completed_source_ids is not None else set()
        )

        if job.cancel_requested:
            return items, errors, []

        # Harvest anything that finished between stages before starting new
        # work, so a carried task can never be left unobserved.
        for source_id, (task, src_info) in list(in_flight.items()):
            if not task.done():
                continue
            in_flight.pop(source_id, None)
            if source_id:
                completed.add(source_id)
            self._harvest_task(job, task, src_info, items, errors)

        carried = {
            source_id: (task, src_info)
            for source_id, (task, src_info) in in_flight.items()
            if not task.done()
        }

        if not sources and not carried:
            if time.perf_counter() >= deadline:
                self._emit_stage_boundary_event(job, stage_name, deadline)
            return items, errors, []

        if time.perf_counter() >= deadline and not carried:
            self._emit_stage_boundary_event(job, stage_name, deadline)
            return items, errors, list(sources)

        remaining = [
            source
            for source in sources
            if str(source.get("sourceId", "")) not in completed
            and str(source.get("sourceId", "")) not in in_flight
        ]
        pending: set[asyncio.Task] = set()
        task_to_source: dict[asyncio.Task, dict] = {}
        task_source_id: dict[asyncio.Task, str] = {}
        for source_id, (task, src_info) in carried.items():
            pending.add(task)
            task_to_source[task] = src_info
            task_source_id[task] = source_id

        async def run_one(src_info: dict) -> dict:
            plugin = self._plugin_for(src_info.get("sourceId", ""))
            async with self._global_source_sem:
                site_sem = await self._acquire_site_sem(plugin)
                async with site_sem:
                    if browser:
                        async with self._browser_sem:
                            return await self._search_one(
                                src_info, job.keyword, job.page, timeout
                            )
                    return await self._search_one(
                        src_info, job.keyword, job.page, timeout
                    )

        def start_next() -> None:
            while remaining and len(pending) < self._cfg.global_source_concurrency:
                src_info = remaining.pop(0)
                source_id = str(src_info.get("sourceId", ""))
                if source_id and (
                    source_id in completed or source_id in in_flight
                ):
                    continue
                task = asyncio.create_task(run_one(src_info))
                pending.add(task)
                task_to_source[task] = src_info
                task_source_id[task] = source_id
                if source_id:
                    in_flight[source_id] = (task, src_info)

        start_next()
        while pending:
            if job.cancel_requested:
                for task in pending:
                    in_flight.pop(task_source_id.get(task, ""), None)
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
                pending = set()
                break

            now = time.perf_counter()
            if now >= deadline:
                stop = self._settle_stage_deadline(
                    job,
                    stage_name,
                    deadline,
                    is_final_stage=is_final_stage,
                )
                if stop:
                    for task in pending:
                        in_flight.pop(task_source_id.get(task, ""), None)
                        task.cancel()
                    await asyncio.gather(*pending, return_exceptions=True)
                    pending = set()
                # Otherwise the running tasks stay in ``in_flight`` and the next
                # stage keeps observing the same requests.
                break

            remaining_timeout = deadline - now
            done, pending = await asyncio.wait(
                pending,
                return_when=asyncio.FIRST_COMPLETED,
                timeout=max(0.0, remaining_timeout),
            )
            if not done:
                stop = self._settle_stage_deadline(
                    job,
                    stage_name,
                    deadline,
                    is_final_stage=is_final_stage,
                )
                if stop:
                    for task in pending:
                        in_flight.pop(task_source_id.get(task, ""), None)
                        task.cancel()
                    await asyncio.gather(*pending, return_exceptions=True)
                    pending = set()
                break

            for task in done:
                src_info = task_to_source.pop(task, {})
                source_id = task_source_id.pop(task, "") or str(
                    src_info.get("sourceId", "")
                )
                in_flight.pop(source_id, None)
                if source_id:
                    completed.add(source_id)
                self._harvest_task(job, task, src_info, items, errors)
            start_next()

        # Unstarted sources are returned so later stages can still attempt them.
        return items, errors, remaining

    async def _search_one(
        self, src_info: dict, keyword: str, page: int, timeout: float
    ) -> dict:
        """Run a single source search with dual timeout (single-request model).

        Uses asyncio.shield so the original network request is NOT cancelled
        at soft timeout — it continues running in the background.  Only one
        actual request is made per source.

        t=0:       start task
        t=soft:    if no result yet → cache fallback, but task keeps running
        t=hard:    if still no result → cancel task, keep cache fallback
        t<hard:    if real result arrives → override cache, freshness=live
        """
        source_id = src_info.get("sourceId", "")
        soft = self._cfg.source_soft_timeout_seconds
        hard = min(timeout, self._cfg.source_hard_timeout_seconds)

        task = asyncio.create_task(
            self.scheduler.search_one(source_id, keyword, page)
        )

        def cache_fallback() -> dict | None:
            cache_items = self._query_source_cache(keyword, source_id)
            if not cache_items:
                return None
            for item in cache_items:
                item.setdefault("sourceId", source_id)
                item.setdefault("sourceName", src_info.get("bookSourceName", ""))
                item["displayType"] = "source"
                item["freshness"] = "cached"
                self._score_search_item(item, keyword)
            return {"source": src_info, "items": cache_items, "_cache_fallback": True}

        # Phase 1: wait up to soft timeout.
        try:
            result = await asyncio.wait_for(asyncio.shield(task), timeout=soft)
            result["source"] = src_info
            if not result.get("items"):
                return cache_fallback() or result
            return result
        except asyncio.TimeoutError:
            pass  # soft timeout, continue — task is NOT cancelled
        except asyncio.CancelledError:
            # The caller cancelled the whole search job. The shielded inner task
            # keeps running unless it is explicitly cancelled and awaited, which
            # would leak a live request per cancelled job.
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            raise
        except Exception as exc:
            return cache_fallback() or self._error_result(src_info, exc)

        # Soft timeout reached: try cache fallback.
        cached_result = cache_fallback()

        # Phase 2: wait remaining time for the SAME task.
        remaining = max(0, hard - soft)
        if remaining <= 0:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            return cached_result or self._timeout_result(src_info, hard)

        try:
            result = await asyncio.wait_for(asyncio.shield(task), timeout=remaining)
            # Real result arrived: override cache fallback.
            result["source"] = src_info
            if not result.get("items"):
                return cached_result or result
            return result
        except asyncio.TimeoutError:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            return cached_result or self._timeout_result(src_info, hard)
        except asyncio.CancelledError:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            raise
        except Exception as exc:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            return cached_result or self._error_result(src_info, exc)

    def _timeout_result(self, src_info: dict, timeout: float) -> dict:
        source_id = src_info.get("sourceId", "")
        return {
            "source": src_info,
            "items": [],
            "error": {
                "sourceId": source_id,
                "stage": "search",
                "code": "PLUGIN_TIMEOUT",
                "message": "timeout",
                "url": "",
                "proxyUsed": False,
            },
            "latencyMs": int(timeout * 1000),
            "proxyUsed": False,
        }

    def _error_result(self, src_info: dict, exc: Exception) -> dict:
        source_id = src_info.get("sourceId", "")
        return {
            "source": src_info,
            "items": [],
            "error": {
                "sourceId": source_id,
                "stage": "search",
                "code": getattr(exc, "code", "PLUGIN_RUNTIME_ERROR"),
                "message": str(exc),
                "url": getattr(exc, "url", "") or "",
                "proxyUsed": False,
            },
            "latencyMs": 0,
            "proxyUsed": False,
        }

    def _process_source_result(
        self,
        job: SearchJob,
        result: dict,
        all_items: list[dict],
        errors: list[dict],
    ) -> None:
        src_info = result.get("source") or {"sourceId": result.get("error", {}).get("sourceId", "")}
        source_id = src_info.get("sourceId", "") if isinstance(src_info, dict) else ""
        source_name = src_info.get("bookSourceName", "") if isinstance(src_info, dict) else ""
        items = [dict(item) for item in result.get("items", []) if isinstance(item, dict)]
        err = result.get("error")
        is_cache_fallback = result.get("_cache_fallback", False)

        job.completed_count += 1
        # A timeout can surface as ``PLUGIN_TIMEOUT`` without the word "timeout"
        # in the message, or as an ``asyncio.TimeoutError`` whose message does
        # contain it without the code. Both the counter and the UI label must
        # agree, otherwise a run can report ``timeoutCount: 0`` next to a
        # "超时" label (or the reverse) for the same source.
        is_timeout_err = bool(
            err
            and (
                err.get("code") == "PLUGIN_TIMEOUT"
                or "timeout" in str(err.get("error", "") or "").lower()
                or "timeout" in str(err.get("message", "") or "").lower()
            )
        )
        if err:
            errors.append(err)
            if is_timeout_err:
                job.timeout_count += 1

        if items:
            job.success_count += 1
            for item in items:
                item.setdefault("sourceId", source_id)
                item.setdefault("sourceName", source_name)
                # If items came from _search_one cache fallback, they already
                # have displayType/freshness set. Otherwise tag as live.
                if not is_cache_fallback:
                    item.setdefault("displayType", "source")
                    item.setdefault("freshness", "live")
                self._score_search_item(item, job.keyword)
                self._emit_event(
                    job,
                    {
                        "type": "result",
                        "sourceId": source_id,
                        "sourceName": source_name,
                        "item": item,
                    },
                )
            all_items.extend(items)
            job.candidate_groups = group_candidates(all_items, job.keyword)

            # Push items into session.
            session = self._sessions.get(job.job_id)
            if session:
                live_only = [i for i in items if i.get("freshness") == "live"]
                cached_only = [i for i in items if i.get("freshness") == "cached"]
                session.live_items.extend(live_only)
                session.cached_fallback_items.extend(cached_only)
                session.candidate_groups = job.candidate_groups

        status_label = "成功"
        if err:
            status_label = "超时" if is_timeout_err else "失败"
        elif not items:
            status_label = "无结果"
        if is_cache_fallback and items:
            status_label = "缓存补位"

        self._emit_event(
            job,
            {
                "type": "source_complete",
                "sourceId": source_id,
                "sourceName": source_name,
                "status": "error" if err else ("cache_fallback" if is_cache_fallback else "success"),
                "statusLabel": status_label,
                "resultCount": len(items),
                "latencyMs": result.get("latencyMs", 0),
                "proxyUsed": result.get("proxyUsed", False),
                "error": err,
                "completedCount": job.completed_count,
                "sourceCount": len(job.sources),
                "message": (
                    f"{source_name or source_id} {status_label}"
                    f"，返回 {len(items)} 条结果，耗时 {result.get('latencyMs', 0)}ms"
                    f"（{job.completed_count}/{len(job.sources)}）"
                ),
            },
        )

    async def _maybe_persist(
        self,
        job: SearchJob,
        all_items: list[dict],
        errors: list[dict],
        start_time: float,
        last_persist: float,
    ) -> float:
        now = time.perf_counter()
        if now - last_persist >= self.PERSIST_INTERVAL_SECONDS:
            self._update_partial_result(job, all_items, errors, start_time)
            self._persist_job(job)
            # Sync session counters.
            session = self._sessions.get(job.job_id)
            if session:
                session.completed_sources = job.completed_count
                session.success_count = job.success_count
                session.error_count = job.error_count
                session.timeout_count = job.timeout_count
            return now
        return last_persist

    def _update_partial_result(
        self,
        job: SearchJob,
        all_items: list[dict],
        errors: list[dict],
        start_time: float,
    ) -> None:
        elapsed_ms = int((time.perf_counter() - start_time) * 1000)
        source_items = self._source_result_items(list(all_items))
        job.result = {
            "implemented": True,
            "keyword": job.keyword,
            "page": job.page,
            "items": source_items,
            "candidateGroups": job.candidate_groups,
            "debug": {
                "sourceCount": len(job.sources),
                "attemptedCount": job.completed_count,
                "successCount": job.success_count,
                "errorCount": len(errors),
                "timeoutCount": job.timeout_count,
                "elapsedMs": elapsed_ms,
                "runningSnapshot": True,
            },
        }

    async def _finalize_job(
        self,
        job: SearchJob,
        all_items: list[dict],
        errors: list[dict],
        start_time: float,
    ) -> None:
        elapsed_ms = int((time.perf_counter() - start_time) * 1000)
        job.elapsed_ms = elapsed_ms
        job.error_count = len(errors)

        source_items = self._source_result_items(all_items)
        record_bookshelf_items(source_items)

        stop_reason = "all_done"
        if job.cancel_requested or job.status == "cancelled":
            stop_reason = "cancelled"
        elif job.completed_count >= len(job.sources):
            stop_reason = "all_done"
        elif job.overall_timeout:
            stop_reason = "overall_deadline"
        elif job.success_count > 0:
            # Should not normally be reached: leftover sources are carried forward
            # until completed or overall_timeout.  Keep as a safe fallback with a
            # clear reason rather than inventing a new terminal status.
            stop_reason = "early_stop_with_results"
        elif job.timeout_count > 0:
            stop_reason = "source_timeout"
        elif len(errors) > 0:
            stop_reason = "source_error"

        response = {
            "implemented": True,
            "keyword": job.keyword,
            "page": job.page,
            "items": source_items,
            "candidateGroups": job.candidate_groups,
            "debug": {
                "sourceCount": len(job.sources),
                "attemptedCount": job.completed_count,
                "successCount": job.success_count,
                "errorCount": len(errors),
                "timeoutCount": job.timeout_count,
                "elapsedMs": elapsed_ms,
                "errors": errors,
                "stopReason": stop_reason,
                "stageBoundary": job.stage_boundary,
                "overallTimeout": job.overall_timeout,
            },
        }
        job.result = response

        if job.cancel_requested or job.status == "cancelled":
            job.status = "cancelled"
        elif job.completed_count >= len(job.sources):
            job.status = "completed"
        elif job.overall_timeout:
            job.status = "timed_out"
        elif job.success_count > 0:
            # Defensive fallback: the job produced valid results but stopped
            # before every source reached a terminal state for an unexpected
            # reason.  Treat it as completed since it is not a failure.
            job.status = "completed"
        elif len(errors) > 0 or job.timeout_count > 0:
            job.status = "failed"
        else:
            job.status = "failed"

        # Once the job is terminal, clear transient state.
        # (cached_snapshot field removed in this refactor)

        self._emit_event(
            job,
            {
                "type": "done",
                "status": job.status,
                "stopReason": stop_reason,
                "elapsedMs": elapsed_ms,
                "debug": response["debug"],
            },
        )
        self._persist_job(job)
        self._persist_source_results(job, source_items)
        # Cached fallbacks are reads, not fresh site observations: they must not
        # refresh ``last_seen_at`` / ``expires_at`` of the shared book cache.
        fresh_items = [
            item
            for item in source_items
            if isinstance(item, dict) and item.get("freshness") != "cached"
        ]
        self._persist_book_cache("mixed", fresh_items)

        # Finalize the in-memory session.
        session = self._sessions.get(job.job_id)
        if session:
            session.status = job.status
            session.completed_sources = job.completed_count
            session.success_count = job.success_count
            session.error_count = job.error_count
            session.timeout_count = job.timeout_count

        key = self._job_key_for_job(job)
        # Only remove the key while it still points at this job: a newer job for
        # the same keyword may have claimed it in the meantime.
        if self._jobs_by_key.get(key) is job:
            self._jobs_by_key.pop(key, None)
        self._touch_session(job.job_id)
        self.evict_terminal_sessions()

    # ------------------------------------------------------------------
    # Events
    # ------------------------------------------------------------------

    def _emit_event(self, job: SearchJob, event: dict) -> None:
        job.events.append(event)
        if len(job.events) > self.MAX_EVENTS_PER_JOB:
            job.events = job.events[-self.MAX_EVENTS_PER_JOB :]

    # ------------------------------------------------------------------
    # Scoring and item normalization
    # ------------------------------------------------------------------

    def _score_search_item(self, item: dict, keyword: str) -> dict:
        """Score a search result with mixed name+author matching.

        Weights (per document):
        - exact title match: +200
        - title contains: +100
        - exact author match: +80
        - author contains: +40
        - both title+author hit: +50 bonus
        - cached fallback penalty: -30
        """
        item.setdefault("candidateId", candidate_id_for(item))
        item.setdefault("fetchedAt", datetime.now(timezone.utc).isoformat())
        score = 0
        name = normalize_text(item.get("name", ""))
        author = normalize_text(item.get("author", ""))
        kw = normalize_text(keyword)

        title_hit = False
        author_hit = False

        if kw:
            if kw == name:
                score += 200
                title_hit = True
            elif kw in name:
                score += 100
                title_hit = True
            if author:
                if kw == author:
                    score += 80
                    author_hit = True
                elif kw in author:
                    score += 40
                    author_hit = True

        # Both title and author hit: extra bonus
        if title_hit and author_hit:
            score += 50

        if item.get("author"):
            score += 10
        if item.get("lastChapter"):
            score += 5
        if item.get("intro"):
            score += 3
        if item.get("coverUrl"):
            score += 3
        if item.get("kind"):
            score += 2
        if item.get("wordCount"):
            score += 2
        if item.get("updateTime"):
            score += 1

        # Cached fallback items get a penalty so they sort below live results.
        if item.get("freshness") == "cached":
            score = max(0, score - 30)

        # Official source bonus.
        if self._is_official_source_id(item.get("sourceId", "")):
            score += self._cfg.official_source_bonus
            item.setdefault("extra", {})
            if isinstance(item["extra"], dict):
                item["extra"].setdefault("officialSourcePriority", True)
        item["score"] = score
        return item

    def _source_result_items(self, items: list[dict]) -> list[dict]:
        base_api = f"http://{HOST}:{PORT}"
        source_items = [dict(item) for item in items if isinstance(item, dict)]
        source_items.sort(
            key=lambda item: (
                -item.get("score", 0),
                item.get("name", ""),
                item.get("sourceName", "") or item.get("sourceId", ""),
            )
        )
        now = datetime.now(timezone.utc).isoformat()
        for item in source_items:
            item.setdefault("fetchedAt", now)
            source_id = item.get("sourceId", "")
            raw_book_url = item.get("rawBookUrl") or item.get("bookUrl", "")
            if raw_book_url and "/api/legado/book/" not in raw_book_url:
                book_id = encode_book_id(source_id, raw_book_url)
                item["bookId"] = book_id
                item["rawBookUrl"] = raw_book_url
                item["bookUrl"] = f"{base_api}/api/legado/book/{book_id}"
        return source_items

    # ------------------------------------------------------------------
    # Snapshot rendering (used by console/legado APIs)
    # ------------------------------------------------------------------

    def _score_filter_threshold(self) -> int:
        try:
            val = AppConfig.get().search.score_filter
            if isinstance(val, int) and val >= 0:
                return val
        except Exception:
            pass
        return 100

    def _filter_items_by_score(self, items: list[dict]) -> list[dict]:
        threshold = self._score_filter_threshold()
        return [item for item in items if item.get("score", 0) >= threshold]

    def _filter_candidate_groups(self, groups: list[dict]) -> list[dict]:
        threshold = self._score_filter_threshold()
        filtered: list[dict] = []
        for group in groups:
            if not isinstance(group, dict):
                continue
            items = [
                item for item in group.get("items", [])
                if isinstance(item, dict) and item.get("score", 0) >= threshold
            ]
            if not items:
                continue
            filtered.append({**group, "items": items})
        return filtered

    # ------------------------------------------------------------------
    # Snapshot rendering (used by snapshot() below)
    # ------------------------------------------------------------------

    def snapshot(
        self,
        job: SearchJob,
        base_api: str | None = None,
        include_official_sources: bool = True,
    ) -> dict:
        score_threshold = self._score_filter_threshold()
        library_discovery_threshold = library_books_service.discovery_min_readable_chapters()
        candidate_groups = self._filter_candidate_groups(job.candidate_groups)
        raw_items: list[dict] = []
        if job.result and job.result.get("items"):
            raw_items = [
                dict(item) for item in job.result.get("items", [])
                if isinstance(item, dict) and item.get("score", 0) >= score_threshold
            ]
        if not raw_items and candidate_groups:
            for group in candidate_groups:
                for item in group.get("items", []):
                    if isinstance(item, dict):
                        raw_items.append(dict(item))

        items: list[dict] = []
        for item in raw_items:
            source_id = item.get("sourceId", "")
            plugin = self._plugin_for(source_id)
            if not include_official_sources and plugin and plugin.metadata.is_official_source():
                continue
            reading_item = self._reading_item(item, base_api=base_api)
            reading_item["resultSource"] = "live"
            reading_item["cacheHit"] = False
            items.append(reading_item)

        injected_items = library_books_service.build_search_injected_items_for_groups(
            candidate_groups,
            base_api=base_api,
            score_bonus=self._cfg.official_source_bonus,
            min_readable_chapters=library_discovery_threshold,
        )
        if not injected_items:
            injected_items = library_books_service.build_search_injected_items_for_keyword(
                job.keyword,
                base_api=base_api,
                score_bonus=self._cfg.official_source_bonus,
                min_readable_chapters=library_discovery_threshold,
            )
        for item in injected_items:
            reading_item = self._reading_item(dict(item), base_api=base_api)
            reading_item["resultSource"] = "library"
            reading_item["cacheHit"] = False
            items.append(reading_item)

        official_debug = self._official_source_debug_info(raw_items, include_official_sources)
        debug = {
            "sourceCount": len(job.sources),
            "attemptedCount": job.completed_count,
            "successCount": job.success_count,
            "errorCount": job.error_count,
            "timeoutCount": job.timeout_count,
            "elapsedMs": job.elapsed_ms,
            "partial": job.status in {"pending", "running"},
            "scoreFilter": score_threshold,
            "libraryDiscoveryThreshold": library_discovery_threshold,
        }
        debug.update(official_debug)
        return {
            "implemented": True,
            "keyword": job.keyword,
            "page": job.page,
            "jobId": job.job_id,
            "status": job.status,
            "items": items,
            "candidateGroups": candidate_groups,
            "debug": debug,
        }

    def _reading_item(self, item: dict, base_api: str | None = None) -> dict:
        base_api = base_api or f"http://{HOST}:{PORT}"
        raw_book_url = item.get("rawBookUrl") or item.get("bookUrl", "")
        if raw_book_url and "/api/legado/book/" in raw_book_url:
            book_id = raw_book_url.rsplit("/", 1)[-1]
            item["bookId"] = item.get("bookId") or book_id
            item["bookUrl"] = f"{base_api}/api/legado/book/{book_id}"
        elif raw_book_url:
            book_id = encode_book_id(item.get("sourceId", ""), raw_book_url)
            item["bookId"] = book_id
            item["rawBookUrl"] = raw_book_url
            item["bookUrl"] = f"{base_api}/api/legado/book/{book_id}"
        self._apply_reading_display_fields(item)
        return item

    def _apply_reading_display_fields(self, item: dict) -> None:
        source_name = str(
            item.get("sourceName")
            or item.get("bookSourceName")
            or item.get("sourceId")
            or ""
        ).strip()
        item["readingSourceName"] = source_name

        raw_kind = str(item.get("kind") or "").strip()
        if raw_kind in {"搜索提供器", "搜索", "search"}:
            item.setdefault("extra", {})
            if isinstance(item["extra"], dict):
                item["extra"].setdefault("sourceKind", raw_kind)
            raw_kind = ""
        item["kind"] = self._normalize_kind(raw_kind) if raw_kind else ""

        latest = str(item.get("lastChapter") or "").strip()
        display_parts = [source_name]
        if latest:
            display_parts.append(latest)
        item["readingLastChapter"] = " · ".join(part for part in display_parts if part)

    @staticmethod
    def _normalize_kind(kind: str) -> str:
        parts: list[str] = []
        for chunk in kind.replace("｜", "/").replace("|", "/").replace("，", ",").split(","):
            parts.extend(part.strip() for part in chunk.split("/") if part.strip())
        seen: set[str] = set()
        unique: list[str] = []
        for part in parts:
            if part in seen:
                continue
            seen.add(part)
            unique.append(part)
        return ",".join(unique)

    def _is_official_source_id(self, source_id: str) -> bool:
        plugin = self._plugin_for(source_id)
        return bool(plugin and plugin.metadata.is_official_source())

    def _official_source_debug_info(
        self,
        raw_items: list[dict],
        include_official_sources: bool,
    ) -> dict[str, Any]:
        matched: list[str] = []
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            source_id = item.get("sourceId", "")
            plugin = self._plugin_for(source_id)
            if plugin and plugin.metadata.is_official_source():
                matched.append(source_id)
        matched = sorted(set(matched))
        return {
            "officialSourcesHidden": not include_official_sources,
            "officialSourcesMatched": matched,
            "officialSourcesMatchCount": len(matched),
        }
