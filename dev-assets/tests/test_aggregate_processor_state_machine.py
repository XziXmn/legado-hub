"""Tests for AggregateProcessor state machine: preview / third-party / fallback paths."""

import asyncio
import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.services.aggregate_processor import AggregateProcessor
from app.services.aggregate_alignment import align_candidate_chapter
from app.services.aggregate_line_consensus import purify_by_line_consensus
from app.services.aggregate_settings import PROCESSING_PLACEHOLDER
from app.services.catalog import Catalog
from app.services.novel_file_cache import NovelFileCache
from app.services.shared_book_runtime import SharedBookRuntimeStore
from app.services.shared_book_storage import SharedBookStorage
from app.source_plugins.id_codec import decode_chapter_id, encode_chapter_id
from app.storage.db import initialize_database
from app.services.aggregate_virtual_source import make_aggregate_chapter_url
from app.services.library_books import LibraryBooksService


# ── helpers ──────────────────────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def _disable_real_candidate_discovery(monkeypatch):
    scheduler = SimpleNamespace(_enabled_plugins=lambda: [])
    monkeypatch.setattr(
        "app.source_plugins.scheduler.get_plugin_scheduler",
        lambda: scheduler,
    )


def _setup_db(tmp_path, *, ai_enabled=True, purify="conservative", ai_provider=None):
    db_path = tmp_path / "test.db"
    initialize_database(db_path)

    # The product code now reads workflow settings from backend/config/app_config.json
    # instead of the legacy admin_settings table. Write an isolated config per test.
    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    config_path = config_dir / "app_config.json"
    workflow = {
        "autoAggregate": True,
        "processAggregateOnRead": True,
        "aggregateCheckIntervalMinutes": 10,
        "purifyMode": purify,
        "aiEnabled": ai_enabled,
        "useSharedBookStorage": True,
        "sharedBookStorageDualWrite": False,
    }
    config_data: dict[str, Any] = {"aggregate": {"contentWorkflow": workflow}}
    if ai_provider is not None:
        config_data["ai"] = {"provider": ai_provider}
    config_path.write_text(json.dumps(config_data, ensure_ascii=False), encoding="utf-8")

    import app.core.app_config as _app_config_module

    _app_config_module.APP_CONFIG_PATH = config_path
    _app_config_module.AppConfig.reset()
    return db_path


def _insert_book(db_path, book_id, *, primary_source_id="official_src",
                 aggregate_payload=None):
    payload = aggregate_payload or {
        "name": "测试书", "author": "作者",
        "sources": [
            {"bookId": f"official_src:{book_id}", "sourceId": "official_src",
             "score": 100, "bookUrl": f"https://official.example/book/{book_id}"},
            {"bookId": f"candidate_src:{book_id}", "sourceId": "candidate_src",
             "score": 80, "bookUrl": f"https://candidate.example/book/{book_id}"},
        ],
    }
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """INSERT OR REPLACE INTO aggregate_book_tasks
               (aggregate_book_id, name, author, primary_book_id, primary_source_id,
                aggregate_payload_json, status, ai_enabled, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, 'active', 1, datetime('now'), datetime('now'))""",
            (book_id, payload.get("name", ""), payload.get("author", ""),
             f"{primary_source_id}:{book_id}", primary_source_id,
             json.dumps(payload, ensure_ascii=False)),
        )
        conn.commit()


def _insert_chapter(db_path, book_id, index=1, *, status="pending"):
    ch_id = f"{book_id}:ch{index}"
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """INSERT OR REPLACE INTO aggregate_chapter_tasks
               (chapter_id, aggregate_book_id, source_chapter_id, chapter_index, title, status,
                created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, datetime('now'), datetime('now'))""",
            (ch_id, book_id, f"official_src:ch{index}", index, f"第{index}章", status),
        )
        conn.commit()
    return ch_id


def test_read_chapter_content_skips_garbled_local_file(tmp_path):
    processor = AggregateProcessor(db_path=tmp_path / "test.db")
    normal = tmp_path / "normal.md"
    garbled = tmp_path / "garbled.md"
    normal.write_text("# 第一章\n\n这是正常中文正文。\n", encoding="utf-8")
    garbled.write_text("# 第一章\n\njF9@\ufffd\ufffd\ufffd\u0011\u0000\ufffd" * 20, encoding="utf-8")

    assert processor._read_chapter_content_from_file(str(normal)) == "这是正常中文正文。"
    assert processor._read_chapter_content_from_file(str(garbled)) == ""


def test_processor_library_service_uses_its_shared_storage_root(tmp_path):
    processor = AggregateProcessor(db_path=tmp_path / "data" / "app.db")

    assert processor._library_books().shared_book_storage.root == tmp_path / "data" / "library"


@pytest.mark.asyncio
async def test_book_catalog_forwards_chapter_reviews(monkeypatch):
    from app.services.book_catalog import BookCatalog

    expected = {"authorReviews": [{"content": "作家说"}]}

    async def fake_chapter_reviews(_catalog, chapter_id: str, user_agent: str = ""):
        assert chapter_id == "official:chapter"
        return expected

    monkeypatch.setattr(Catalog, "chapter_reviews", fake_chapter_reviews)
    catalog = object.__new__(BookCatalog)
    catalog.repo = None
    catalog.cache = None

    assert await catalog.chapter_reviews("official:chapter") == expected


@pytest.mark.asyncio
async def test_aggregate_reading_keeps_cross_source_selected_prose(monkeypatch):
    import app.api.legado as legado_api

    content = "他打开百度搜索，查询起点评论。"
    strip_author_say = AsyncMock(return_value=content)
    monkeypatch.setattr(legado_api, "_strip_author_say_from_chapter_content", strip_author_say)

    result = await legado_api._apply_reading_content_gates(
        chapter_id="legadohub_ai_aggregate:test",
        content=content,
        source_id="legadohub_ai_aggregate",
        apply_purify=False,
    )

    assert result == content
    assert strip_author_say.await_args.kwargs["content"] == content


def test_garbled_content_is_not_persisted_or_reused(tmp_path):
    db_path = _setup_db(tmp_path)
    processor = AggregateProcessor(db_path=db_path)
    garbled = "jF9@\ufffd\ufffd\ufffd\u0011\u0000\ufffd" * 20

    with pytest.raises(ValueError, match="garbled"):
        processor._save_source_snapshot(
            aggregate_book_id="book-1",
            chapter_index=1,
            source_id="official_src",
            source_book_id="source-book-1",
            source_chapter_id="source-chapter-1",
            title="第一章",
            clean_content=garbled,
            classification="unknown",
        )

    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """INSERT INTO aggregate_source_snapshots
               (aggregate_book_id, chapter_index, source_id, clean_content, content_hash)
               VALUES (?, ?, ?, ?, ?)""",
            ("book-1", 1, "official_src", garbled, "legacy-bad-hash"),
        )
        conn.commit()

    assert processor._load_source_snapshot_content(
        aggregate_book_id="book-1",
        chapter_index=1,
        source_id="official_src",
    ) == ""

    with pytest.raises(ValueError, match="garbled"):
        processor._write_chapter_result(
            chapter_id="book-1:ch1",
            aggregate_book_id="book-1",
            title="第一章",
            chapter_index=1,
            status="processed",
            content=garbled,
            alignment_json={},
        )

    with sqlite3.connect(db_path) as conn, pytest.raises(ValueError, match="garbled"):
        NovelFileCache(root=tmp_path / "cache").write_chapter(
            conn=conn,
            chapter_id="official_src:chapter-1",
            source_id="official_src",
            chapter_url="https://example.com/chapter/1",
            title="第一章",
            content=garbled,
        )


def test_catalog_rejects_garbled_plugin_chapter():
    garbled = "jF9@\ufffd\ufffd\ufffd\u0011\u0000\ufffd" * 20

    class FakeScheduler:
        async def chapter(self, source_id, chapter_url):
            return {"title": "第一章", "content": garbled, "debug": {}}

    class FakeCache:
        def get_chapter(self, chapter_id):
            return None

        def set_chapter(self, *args, **kwargs):
            raise AssertionError("garbled content must not enter chapter_cache")

    catalog = object.__new__(Catalog)
    catalog.scheduler = FakeScheduler()
    catalog.cache = FakeCache()
    chapter_id = encode_chapter_id("official_src", "https://example.com/chapter/1")

    result = asyncio.run(catalog.chapter(chapter_id))

    assert result["content"] == ""
    assert result["debug"]["error"] == "garbled chapter content"


def test_catalog_preserves_paid_chapter_flags():
    cached: list[dict] = []

    class FakeScheduler:
        async def chapter(self, source_id, chapter_url):
            return {
                "title": "付费章节",
                "content": "付费章节预览",
                "authRequired": True,
                "isPaid": True,
                "extra": {"previewOnly": True},
                "debug": {},
            }

    class FakeCache:
        def get_chapter(self, chapter_id):
            return None

        def set_chapter(self, chapter_id, source_id, chapter_url, data):
            cached.append(data)

    catalog = object.__new__(Catalog)
    catalog.scheduler = FakeScheduler()
    catalog.cache = FakeCache()
    chapter_id = encode_chapter_id("official_src", "https://example.com/chapter/paid")

    result = asyncio.run(catalog.chapter(chapter_id))

    assert result["authRequired"] is True
    assert result["isPaid"] is True
    assert cached[0]["authRequired"] is True
    assert cached[0]["isPaid"] is True


def test_candidate_sources_respect_source_candidate_limit(tmp_path, monkeypatch):
    db_path = _setup_db(tmp_path)
    processor = AggregateProcessor(db_path=db_path)
    monkeypatch.setattr(
        processor,
        "_book_workflow_settings",
        lambda _book_id: {"sourceCandidateLimit": 2},
    )

    class FakeSourceMapService:
        def __init__(self, *args, **kwargs):
            pass

        def load_current_source_map_refs(self, *args, **kwargs):
            return [
                {"sourceId": "s1", "bookId": "s1:b", "score": 100},
                {"sourceId": "s2", "bookId": "s2:b", "score": 90},
                {"sourceId": "s3", "bookId": "s3:b", "score": 80},
            ]

    monkeypatch.setattr(
        "app.services.shared_book_source_map.SharedBookSourceMapService",
        FakeSourceMapService,
    )

    candidates = processor._candidate_sources_from_payload({}, "official", "book-1")

    assert [item["sourceId"] for item in candidates] == ["s1", "s2"]


def test_candidate_sources_default_to_three_sources(tmp_path, monkeypatch):
    db_path = _setup_db(tmp_path)
    processor = AggregateProcessor(db_path=db_path)
    monkeypatch.setattr(processor, "_book_workflow_settings", lambda _book_id: {})

    class FakeSourceMapService:
        def __init__(self, *args, **kwargs):
            pass

        def load_current_source_map_refs(self, *args, **kwargs):
            return [
                {"sourceId": f"s{index}", "bookId": f"s{index}:b", "score": 100 - index}
                for index in range(1, 5)
            ]

    monkeypatch.setattr(
        "app.services.shared_book_source_map.SharedBookSourceMapService",
        FakeSourceMapService,
    )

    candidates = processor._candidate_sources_from_payload({}, "official", "book-1")

    assert [item["sourceId"] for item in candidates] == ["s1", "s2", "s3"]


def test_candidate_sources_expand_to_eight_only_for_consensus_retry(tmp_path, monkeypatch):
    db_path = _setup_db(tmp_path)
    processor = AggregateProcessor(db_path=db_path)
    monkeypatch.setattr(processor, "_book_workflow_settings", lambda _book_id: {})

    class FakeSourceMapService:
        def __init__(self, *args, **kwargs):
            pass

        def load_current_source_map_refs(self, *args, **kwargs):
            return [
                {"sourceId": f"s{index}", "bookId": f"s{index}:b", "score": 100 - index}
                for index in range(1, 10)
            ]

    monkeypatch.setattr(
        "app.services.shared_book_source_map.SharedBookSourceMapService",
        FakeSourceMapService,
    )

    candidates = processor._candidate_sources_from_payload(
        {}, "official", "book-1", include_expansion=True
    )

    assert [item["sourceId"] for item in candidates] == [f"s{index}" for index in range(1, 9)]


def test_candidate_sources_exclude_all_official_plugins(tmp_path, monkeypatch):
    db_path = _setup_db(tmp_path)
    processor = AggregateProcessor(db_path=db_path)
    monkeypatch.setattr(processor, "_book_workflow_settings", lambda _book_id: {})
    monkeypatch.setattr(
        processor,
        "_is_official_source",
        lambda source_id: source_id in {"qidian_com_app", "qidian_com_web"},
    )

    class FakeSourceMapService:
        def __init__(self, *args, **kwargs):
            pass

        def load_current_source_map_refs(self, *args, **kwargs):
            return [
                {"sourceId": "qidian_com_web", "bookId": "web:b", "score": 100},
                {"sourceId": "mirror_a", "bookId": "a:b", "score": 90},
                {"sourceId": "mirror_b", "bookId": "b:b", "score": 80},
            ]

    monkeypatch.setattr(
        "app.services.shared_book_source_map.SharedBookSourceMapService",
        FakeSourceMapService,
    )

    candidates = processor._candidate_sources_from_payload({}, "qidian_com_app", "book-1")

    assert [item["sourceId"] for item in candidates] == ["mirror_a", "mirror_b"]


def test_candidate_sources_respect_candidate_source_priority(tmp_path, monkeypatch):
    db_path = _setup_db(tmp_path)
    processor = AggregateProcessor(db_path=db_path)
    monkeypatch.setattr(
        processor,
        "_book_workflow_settings",
        lambda _book_id: {
            "sourceCandidateLimit": 10,
            "candidateSourcePriority": ["s3", "s1"],
        },
    )

    class FakeSourceMapService:
        def __init__(self, *args, **kwargs):
            pass

        def load_current_source_map_refs(self, *args, **kwargs):
            return [
                {"sourceId": "s1", "bookId": "s1:b", "score": 100},
                {"sourceId": "s2", "bookId": "s2:b", "score": 90},
                {"sourceId": "s3", "bookId": "s3:b", "score": 80},
            ]

    monkeypatch.setattr(
        "app.services.shared_book_source_map.SharedBookSourceMapService",
        FakeSourceMapService,
    )

    candidates = processor._candidate_sources_from_payload({}, "official", "book-1")

    assert [item["sourceId"] for item in candidates] == ["s3", "s1"]


def test_candidate_sources_try_browser_sources_after_http_sources(tmp_path, monkeypatch):
    db_path = _setup_db(tmp_path)
    processor = AggregateProcessor(db_path=db_path)
    processor._browser_source_ids = {"slow_browser"}
    monkeypatch.setattr(processor, "_book_workflow_settings", lambda _book_id: {})

    class FakeSourceMapService:
        def __init__(self, *args, **kwargs):
            pass

        def load_current_source_map_refs(self, *args, **kwargs):
            return [
                {"sourceId": "slow_browser", "bookId": "browser:b", "score": 100},
                {"sourceId": "http_source", "bookId": "http:b", "score": 90},
            ]

    monkeypatch.setattr(
        "app.services.shared_book_source_map.SharedBookSourceMapService",
        FakeSourceMapService,
    )

    candidates = processor._candidate_sources_from_payload({}, "official", "book-1")

    assert [item["sourceId"] for item in candidates] == ["http_source", "slow_browser"]


class _FakeCatalog:
    """Returns different content depending on source_chapter_id prefix."""

    def __init__(self, *, official_content="", candidate_content="",
                 official_fail=False, candidate_fail=False,
                 official_extra=None, candidate_extra=None):
        self._official = official_content
        self._candidate = candidate_content
        self._official_fail = official_fail
        self._candidate_fail = candidate_fail
        self._official_extra = official_extra
        self._candidate_extra = candidate_extra

    async def chapter(self, chapter_id: str) -> dict:
        if chapter_id.startswith("official_src"):
            if self._official_fail:
                raise RuntimeError("official source failed")
            result = {"content": self._official, "title": "第1章"}
            if self._official_extra is not None:
                result["extra"] = self._official_extra
            return result
        if chapter_id.startswith("candidate_src"):
            if self._candidate_fail:
                raise RuntimeError("candidate source failed")
            result = {"content": self._candidate, "title": "第1章"}
            if self._candidate_extra is not None:
                result["extra"] = self._candidate_extra
            return result
        # Fallback: try official
        if self._official_fail:
            raise RuntimeError("source fetch failed")
        result = {"content": self._official, "title": "第1章"}
        if self._official_extra is not None:
            result["extra"] = self._official_extra
        return result

    async def toc(self, book_id: str) -> dict:
        """Return a fake TOC with one chapter per book."""
        source_id = book_id.split(":")[0] if ":" in book_id else book_id
        from app.source_plugins.id_codec import encode_chapter_id as enc
        ch_url = f"https://{source_id}.example/ch1.html"
        return {"chapters": [
            {"chapterId": enc(source_id, ch_url), "title": "第1章",
             "chapterUrl": ch_url, "index": 1}
        ]}


class _FakeAIService:
    """Records calls and returns canned results."""

    def __init__(self, *, content="AI 聚合正文", fail=False, error=None, self_score=1.0):
        self._content = content
        self._fail = fail
        self._error = error
        self._self_score = self_score
        self.calls: list[dict] = []

    async def process_official_full(self, **kwargs):
        self.calls.append({"method": "official_full", **kwargs})
        if self._fail:
            raise self._error or RuntimeError("AI aggregation failed")
        return {"status": "processed", "content": self._content,
                "selfScore": self._self_score,
                "aiModel": "official-fake-model", "promptTokens": 120, "completionTokens": 60,
                "totalTokens": 180, "latencyMs": 250, "plannedAnalysis": True}

    async def process_with_candidates(self, **kwargs):
        self.calls.append({"method": "with_candidates", **kwargs})
        if self._fail:
            raise self._error or RuntimeError("AI aggregation failed")
        return {"status": "processed", "content": self._content,
                "selfScore": self._self_score,
                "aiModel": "fake-model", "promptTokens": 100, "completionTokens": 50,
                "totalTokens": 150, "latencyMs": 200, "plannedAnalysis": False}

    async def process_third_party_primary(self, **kwargs):
        self.calls.append({"method": "third_party_primary", **kwargs})
        if self._fail:
            return {"status": "fallback", "content": kwargs.get("content", ""),
                    "selfScore": 0.0,
                    "aiModel": "", "error": str(self._error or "AI failed"),
                    "promptTokens": 0, "completionTokens": 0,
                    "totalTokens": 0, "latencyMs": 0, "plannedAnalysis": False}
        return {"status": "processed", "content": self._content,
                "selfScore": self._self_score,
                "aiModel": "fake-model", "promptTokens": 100, "completionTokens": 50,
                "totalTokens": 150, "latencyMs": 200, "plannedAnalysis": False}


def _chapter_dict(ch_id, book_id, index=1):
    return {"chapterId": ch_id, "sourceChapterId": f"official_src:ch{index}",
            "title": f"第{index}章", "chapterIndex": index, "aggregateBookId": book_id}


def _get_chapter_row(db_path, ch_id):
    with sqlite3.connect(db_path) as conn:
        row = conn.execute(
            "SELECT status, content_file_path, source_alignment_json, fallback_source_id, last_error_code, preview_only "
            "FROM aggregate_chapter_tasks WHERE chapter_id = ?", (ch_id,),
        ).fetchone()
    if not row:
        return None
    alignment = {}
    try:
        alignment = json.loads(row[2] or "{}")
    except Exception:
        pass
    content = ""
    if row[1]:
        try:
            content = Path(row[1]).read_text(encoding="utf-8")
            TRACE_RE = re.compile(
                r"(?:\n|^)(?:<!--\s*)?LEGADOHUB_TRACE_BEGIN\s*(?:```yaml\s*)?\n.*?\n(?:\s*```\s*)?LEGADOHUB_TRACE_END(?:\s*-->)?\s*$",
                re.DOTALL,
            )
            content = TRACE_RE.sub("", content).strip()
            if content.startswith("# "):
                lines = content.split("\n", 1)
                content = lines[1] if len(lines) > 1 else ""
            content = content.strip()
        except Exception:
            pass
    return {"status": row[0], "content": content, "alignment": alignment,
            "fallbackSourceId": row[3] or "", "lastErrorCode": row[4] or "",
            "previewOnly": bool(row[5]), "contentFilePath": row[1] or ""}


def _get_policy_snapshot(db_path, ch_id):
    with sqlite3.connect(db_path) as conn:
        row = conn.execute(
            "SELECT policy_snapshot_json FROM aggregate_chapter_tasks WHERE chapter_id = ?",
            (ch_id,),
        ).fetchone()
    if not row or not row[0]:
        return {}
    return json.loads(row[0])


# ── background candidate discovery ───────────────────────────────────────────


def test_ensure_candidate_sources_discovers_and_persists_third_party_matches(tmp_path, monkeypatch):
    """A newly subscribed official-only book should get third-party candidates during aggregation."""
    db_path = _setup_db(tmp_path, ai_enabled=False)
    book_id = "book:auto_candidates"
    payload = {
        "name": "测试书",
        "author": "作者",
        "sources": [
            {
                "bookId": "official_src:1",
                "sourceId": "official_src",
                "sourceName": "官方源",
                "bookUrl": "https://official.example/book/1",
                "score": 100,
            }
        ],
    }
    _insert_book(db_path, book_id, primary_source_id="official_src", aggregate_payload=payload)

    class Metadata:
        id = "candidate_src"
        name = "候选源"
        priority = 50

        def is_official_source(self):
            return False

    plugin = SimpleNamespace(metadata=Metadata(), capabilities=["search"])

    discovery_limits: list[int] = []

    class Scheduler:
        config = {"max_concurrency": 2}

        def _enabled_plugins(self):
            return [plugin]

        def _search_priority_plugins(self, plugins):
            return plugins

        async def search_one(self, source_id, keyword, page):
            assert source_id == "candidate_src"
            assert keyword == "测试书"
            return {
                "items": [
                    {
                        "sourceId": "candidate_src",
                        "sourceName": "候选源",
                        "name": "测试书",
                        "author": "作者",
                        "bookUrl": "https://candidate.example/book/1",
                        "lastChapter": "第十章",
                        "score": 80,
                    },
                    {
                        "sourceId": "candidate_src",
                        "sourceName": "候选源",
                        "name": "别的书",
                        "author": "作者",
                        "bookUrl": "https://candidate.example/book/2",
                    },
                ],
                "error": None,
            }

    monkeypatch.setattr(
        "app.source_plugins.scheduler.get_plugin_scheduler",
        lambda: Scheduler(),
    )

    processor = AggregateProcessor(db_path)
    monkeypatch.setattr(processor, "_is_official_source", lambda sid: sid == "official_src")
    original_discover = processor._discover_third_party_candidates

    async def _capture_discovery_limit(**kwargs):
        discovery_limits.append(kwargs["max_candidates"])
        return await original_discover(**kwargs)

    monkeypatch.setattr(processor, "_discover_third_party_candidates", _capture_discovery_limit)
    updated = asyncio.run(processor._ensure_candidate_sources_for_book(book_id, payload))

    assert [src["sourceId"] for src in updated["sources"]] == ["official_src", "candidate_src"]
    assert discovery_limits == [0]
    candidate = updated["sources"][1]
    assert candidate["bookId"].startswith("candidate_src:")
    assert candidate["bookUrl"] == "https://candidate.example/book/1"

    with sqlite3.connect(db_path) as conn:
        source_row = conn.execute(
            """
            SELECT source_id, source_book_id, role, enabled, last_chapter_title
            FROM aggregate_book_sources
            WHERE aggregate_book_id = ? AND source_id = ?
            """,
            (book_id, "candidate_src"),
        ).fetchone()
        payload_row = conn.execute(
            "SELECT aggregate_payload_json FROM aggregate_book_tasks WHERE aggregate_book_id = ?",
            (book_id,),
        ).fetchone()

    assert source_row is not None
    assert source_row[2] == "candidate"
    assert source_row[3] == 1
    assert source_row[4] == "第十章"
    persisted = json.loads(payload_row[0])
    assert [src["sourceId"] for src in persisted["sources"]] == ["official_src", "candidate_src"]


def test_candidate_discovery_includes_browser_sources_without_losing_http_results(tmp_path, monkeypatch):
    processor = AggregateProcessor(tmp_path / "test.db")

    class Metadata:
        def __init__(self, source_id, browser):
            self.id = source_id
            self.name = source_id
            self.priority = 50
            self.browser = browser

        def is_official_source(self):
            return False

    browser = SimpleNamespace(metadata=Metadata("browser_source", {"mode": "required"}), capabilities=["search"])
    optional = SimpleNamespace(metadata=Metadata("optional_source", {"mode": "optional"}), capabilities=["search"])
    http = SimpleNamespace(metadata=Metadata("http_source", {}), capabilities=["search"])

    class Scheduler:
        config = {"max_concurrency": 2}

        def __init__(self):
            self.calls = []

        def _enabled_plugins(self):
            return [browser, optional, http]

        def _search_priority_plugins(self, plugins):
            return plugins

        async def search_one(self, source_id, keyword, page):
            self.calls.append(source_id)
            if source_id == "browser_source":
                raise RuntimeError("browser unavailable")
            return {
                "items": [{
                    "sourceId": source_id,
                    "name": "测试书",
                    "author": "作者",
                    "bookUrl": f"https://{source_id}.test/book",
                }],
                "error": None,
            }

    scheduler = Scheduler()
    monkeypatch.setattr("app.source_plugins.scheduler.get_plugin_scheduler", lambda: scheduler)

    discovered = asyncio.run(processor._discover_third_party_candidates(
        keyword="测试书",
        author="作者",
        existing_sources=[],
        max_candidates=0,
        max_sources=8,
    ))

    assert {item["sourceId"] for item in discovered} == {"http_source", "optional_source"}
    assert set(scheduler.calls) == {"browser_source", "optional_source", "http_source"}


def test_processing_enabled_does_not_use_process_aggregate_on_read_for_background_subscription(tmp_path):
    """Disabling reading-triggered aggregation must not disable shared-subscription background jobs."""
    db_path = _setup_db(tmp_path, ai_enabled=False)

    config_dir = tmp_path / "config"
    config_path = config_dir / "app_config.json"
    config_data = json.loads(config_path.read_text(encoding="utf-8"))
    config_data["aggregate"]["contentWorkflow"]["processAggregateOnRead"] = False
    config_path.write_text(json.dumps(config_data, ensure_ascii=False), encoding="utf-8")

    import app.core.app_config as _app_config_module

    _app_config_module.AppConfig.reset()

    processor = AggregateProcessor(db_path)
    assert processor.processing_enabled() is True
    assert processor.processing_enabled("book:any") is True


def test_processing_enabled_respects_auto_aggregate_for_background_subscription(tmp_path):
    """The real background subscription kill switch remains autoAggregate."""
    db_path = _setup_db(tmp_path, ai_enabled=False)

    config_dir = tmp_path / "config"
    config_path = config_dir / "app_config.json"
    config_data = json.loads(config_path.read_text(encoding="utf-8"))
    config_data["aggregate"]["contentWorkflow"]["autoAggregate"] = False
    config_path.write_text(json.dumps(config_data, ensure_ascii=False), encoding="utf-8")

    import app.core.app_config as _app_config_module

    _app_config_module.AppConfig.reset()

    processor = AggregateProcessor(db_path)
    assert processor.processing_enabled() is False
    assert processor.processing_enabled("book:any") is False


def test_run_due_once_still_runs_when_process_aggregate_on_read_disabled(tmp_path, monkeypatch):
    """Background subscription scheduler must still run when only reading-trigger aggregation is disabled."""
    db_path = _setup_db(tmp_path, ai_enabled=False)
    book_id = "book:due_processes"
    _insert_book(db_path, book_id)

    config_dir = tmp_path / "config"
    config_path = config_dir / "app_config.json"
    config_data = json.loads(config_path.read_text(encoding="utf-8"))
    config_data["aggregate"]["contentWorkflow"]["processAggregateOnRead"] = False
    config_path.write_text(json.dumps(config_data, ensure_ascii=False), encoding="utf-8")

    import app.core.app_config as _app_config_module

    _app_config_module.AppConfig.reset()

    processor = AggregateProcessor(db_path)

    async def _fake_run_book_task(aggregate_book_id: str):
        return {"bookId": aggregate_book_id, "success": True}

    monkeypatch.setattr(processor, "run_book_task", _fake_run_book_task)

    result = asyncio.run(processor.run_due_once(limit=5))

    assert result["enabled"] is True
    assert result["dueBooks"] == 1
    assert result["processedBooks"] == 1


# ── Test A: preview must NOT be marked processed ─────────────────────────────


def test_preview_content_is_not_marked_processed_without_candidate(tmp_path):
    """VIP preview (~30 chars) without aligned candidate → must NOT be 'processed'."""
    db_path = _setup_db(tmp_path, ai_enabled=False)
    book_id = "book:preview_no_cand"
    _insert_book(db_path, book_id)
    ch_id = _insert_chapter(db_path, book_id)

    preview = "少年站在山巅望着远方，他知道这一切才刚刚开始。"  # < 200 chars
    catalog = _FakeCatalog(official_content=preview)
    # No AI service needed — preview without candidate should not reach AI.
    processor = AggregateProcessor(db_path)

    result = asyncio.run(processor._process_chapter(catalog, _chapter_dict(ch_id, book_id)))

    row = _get_chapter_row(db_path, ch_id)
    assert row["status"] != "processed", \
        f"Preview content must NOT be 'processed', got '{row['status']}'"
    assert row["alignment"]["selectedContentSource"] != "official", \
        "Preview-only must not claim selectedContentSource='official'"


# ── Test B: fallback chapter response returns content ────────────────────────


def test_fallback_chapter_response_returns_fallback_content(tmp_path):
    """A chapter with status='fallback' and content_file_path must return file content."""
    from app.services.aggregate_virtual_source import (
        make_aggregate_chapter_url, VIRTUAL_SOURCE_ID,
    )
    from app.source_plugins.id_codec import encode_chapter_id

    db_path = _setup_db(tmp_path, ai_enabled=False)
    book_id = "book:fallback_resp"
    _insert_book(db_path, book_id)
    ch_id = _insert_chapter(db_path, book_id)

    storage = SharedBookStorage(root=db_path.parent / "library")
    md_path = storage.chapter_markdown_path(
        book_name="测试书", author="作者", chapter_index=1, title="第1章",
    )
    md_path.parent.mkdir(parents=True, exist_ok=True)
    trace_block = storage.render_trace_block({"chapterId": ch_id, "status": "fallback"})
    md_content = storage.render_chapter_markdown(
        title="第1章", body="这是 fallback 正文内容", trace_payload={"chapterId": ch_id, "status": "fallback"},
    )
    md_path.write_text(md_content, encoding="utf-8")

    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "UPDATE aggregate_chapter_tasks SET status='fallback', "
            "content_file_path=? WHERE chapter_id=?",
            (str(md_path), ch_id),
        )
        conn.commit()

    chapter_url = make_aggregate_chapter_url(book_id, f"official_src:ch1", title="第1章", index=1)
    processor = AggregateProcessor(db_path)
    resp = processor.aggregate_chapter_response(chapter_url, chapter_id=ch_id)

    assert resp["content"] == "这是 fallback 正文内容"
    assert resp["debug"]["status"] == "fallback"


# ── Test C: third-party primary not marked as official ───────────────────────


def test_third_party_primary_not_marked_as_official(tmp_path):
    """When primary_source_id is NOT an official source, selectedContentSource ≠ 'official'."""
    db_path = _setup_db(tmp_path, ai_enabled=False)
    book_id = "book:tp_primary"
    _insert_book(db_path, book_id, primary_source_id="candidate_src")
    ch_id = _insert_chapter(db_path, book_id)

    full_content = "这是一段第三方源的完整正文，超过两百个字的阈值。" * 15
    catalog = _FakeCatalog(official_content=full_content)
    ai_service = _FakeAIService(content="AI 整理后的第三方正文")
    processor = AggregateProcessor(db_path, ai_service=ai_service)

    result = asyncio.run(processor._process_chapter(catalog, _chapter_dict(ch_id, book_id)))

    row = _get_chapter_row(db_path, ch_id)
    assert row["alignment"]["selectedContentSource"] != "official", \
        "Third-party primary must NOT get selectedContentSource='official'"
    assert "official" not in row["alignment"]["selectedContentSource"] or \
           "third_party" in row["alignment"]["selectedContentSource"]


# ── Test D: preview + aligned candidate calls AI service ─────────────────────


def test_is_official_source_returns_false_for_unknown(tmp_path, monkeypatch):
    """Unknown source_id → not official."""
    db_path = _setup_db(tmp_path, ai_enabled=False)
    processor = AggregateProcessor(db_path)
    monkeypatch.setattr(
        "app.source_plugins.loader.PluginLoader.load_all",
        lambda self: {},
    )
    assert processor._is_official_source("nonexistent_src") is False


def test_is_official_source_returns_true_for_official(tmp_path, monkeypatch):
    """Source marked as official → True."""
    db_path = _setup_db(tmp_path, ai_enabled=False)
    processor = AggregateProcessor(db_path)
    load_calls = 0

    class FakePlugin:
        def __init__(self, official: bool):
            self.metadata = type("M", (), {"is_official_source": lambda self: official})()

    def load_plugins(_self):
        nonlocal load_calls
        load_calls += 1
        return {"qidian_com": FakePlugin(True), "example_com": FakePlugin(False)}

    monkeypatch.setattr(
        "app.source_plugins.loader.PluginLoader.load_all",
        load_plugins,
    )
    assert processor._is_official_source("qidian_com") is True
    assert processor._is_official_source("example_com") is False
    assert processor._is_official_source("missing_com") is False
    assert load_calls == 1


# ── TOC cache ────────────────────────────────────────────────────────────────


def test_toc_cache_avoids_repeated_calls(tmp_path):
    """_cached_toc should return cached result on second call without hitting catalog."""
    db_path = _setup_db(tmp_path, ai_enabled=False)
    processor = AggregateProcessor(db_path)

    call_count = 0
    class CountingCatalog:
        async def toc(self, book_id):
            nonlocal call_count
            call_count += 1
            return {"chapters": [{"chapterId": "x:1", "title": "ch1", "index": 1}]}

    catalog = CountingCatalog()
    asyncio.run(processor._cached_toc(catalog, "book_a"))
    asyncio.run(processor._cached_toc(catalog, "book_a"))
    asyncio.run(processor._cached_toc(catalog, "book_b"))

    assert call_count == 2  # book_a once, book_b once


def test_candidate_toc_cache_is_invalidated_for_scheduled_refresh(tmp_path):
    db_path = _setup_db(tmp_path, ai_enabled=False)
    _insert_book(db_path, "book")
    processor = AggregateProcessor(db_path)
    processor._toc_cache["candidate_src:book"] = {"chapters": []}
    processor._toc_cache["another-book"] = {"chapters": []}

    processor.invalidate_candidate_toc_cache("book")

    assert "candidate_src:book" not in processor._toc_cache
    assert "another-book" in processor._toc_cache


# ── previous chapter context ─────────────────────────────────────────────────


def test_ai_output_deviation_error_code():
    from app.ai.client import AIProviderHTTPError
    from app.services.aggregate_processor import classify_error
    # After the shared-subscription refactor, classify_error maps Stage 1 fetch failures.
    # A generic ValueError (including the legacy AI_OUTPUT_DEVIATION message) is no longer
    # a dedicated error code and falls back to S1_SOURCE_FETCH_FAILED.
    assert classify_error(ValueError("AI_OUTPUT_DEVIATION: score 0.3 < threshold 0.9")) == "S1_SOURCE_FETCH_FAILED"


# ── production default AI service ────────────────────────────────────────────


def _patch_ai_provider_config(monkeypatch, config: dict | None):
    """Monkeypatch AggregateSettingsRepository.ai_provider_config for tests."""
    from app.services.aggregate_settings import AggregateSettingsRepository

    def _fake(self):
        from app.services.aggregate_settings import _merge_defaults, DEFAULT_AI_PROVIDER_CONFIG
        if config is None:
            return _merge_defaults(DEFAULT_AI_PROVIDER_CONFIG, {})
        return _merge_defaults(DEFAULT_AI_PROVIDER_CONFIG, config)

    monkeypatch.setattr(AggregateSettingsRepository, "ai_provider_config", _fake)


def test_default_processor_does_not_build_ai_service_while_runtime_disabled(tmp_path, monkeypatch):
    db_path = _setup_db(tmp_path)
    _patch_ai_provider_config(monkeypatch, {
        "baseUrl": "https://api.example.com/v1",
        "apiKey": "sk-test",
        "model": "mimo-v2.5",
    })
    processor = AggregateProcessor(db_path)

    service = processor._get_ai_service()

    assert service is None


def test_candidate_chapter_uses_candidate_toc_url_not_guessed_book_url(tmp_path, monkeypatch):
    """Preview candidate must fetch chapter via toc's chapterId/chapterUrl, not bookUrl/{index}.html."""
    db_path = _setup_db(tmp_path, ai_enabled=False)
    _patch_ai_provider_config(monkeypatch, None)
    book_id = "book:toc_url"
    _insert_book(db_path, book_id, aggregate_payload={
        "name": "测试书", "author": "作者",
        "sources": [
            {"bookId": "official_src:1", "sourceId": "official_src", "score": 100, "bookUrl": "https://official.example/book/1"},
            {"bookId": "candidate_src:1", "sourceId": "candidate_src", "score": 80, "bookUrl": "https://candidate.example/book/1"},
        ],
    })
    ch_id = _insert_chapter(db_path, book_id, index=3)

    preview = "少年站在山巅，望着远方的云海。" * 10
    real_candidate_url = "https://candidate.example/read/3.html"
    real_candidate_id = encode_chapter_id("candidate_src", real_candidate_url)
    candidate = ("【小说网】" + preview + "后续正文内容扩充了很多。" * 30)

    class TOCOnlyCatalog(_FakeCatalog):
        async def toc(self, book_id: str) -> dict:
            source_id = book_id.split(":")[0]
            if source_id == "candidate_src":
                return {"chapters": [
                    {"chapterId": encode_chapter_id("candidate_src", "https://candidate.example/read/1.html"), "title": "第1章", "index": 1},
                    {"chapterId": encode_chapter_id("candidate_src", "https://candidate.example/read/2.html"), "title": "第2章", "index": 2},
                    {"chapterId": real_candidate_id, "title": "第3章", "index": 3, "chapterUrl": real_candidate_url},
                ]}
            return await super().toc(book_id)

        async def chapter(self, chapter_id: str) -> dict:
            if chapter_id == real_candidate_id:
                return {"content": candidate, "title": "第3章"}
            return await super().chapter(chapter_id)

    catalog = TOCOnlyCatalog(official_content=preview, candidate_content=candidate,
                             official_extra={"previewOnly": True})
    processor = AggregateProcessor(db_path)
    monkeypatch.setattr(processor, "_is_official_source", lambda sid: sid == "official_src")

    result = asyncio.run(processor._process_chapter(catalog, _chapter_dict(ch_id, book_id, index=3)))

    row = _get_chapter_row(db_path, ch_id)
    assert row["status"] == "fallback"


def test_candidate_toc_search_uses_index_window(tmp_path, monkeypatch):
    """For target index=N, only N-2..N+2 window chapters should be fetched and aligned."""
    db_path = _setup_db(tmp_path, ai_enabled=False)
    _patch_ai_provider_config(monkeypatch, None)
    book_id = "book:window"
    _insert_book(db_path, book_id, aggregate_payload={
        "name": "测试书", "author": "作者",
        "sources": [
            {"bookId": "official_src:1", "sourceId": "official_src", "score": 100},
            {"bookId": "candidate_src:1", "sourceId": "candidate_src", "score": 80},
        ],
    })
    ch_id = _insert_chapter(db_path, book_id, index=5)

    preview = "少年站在山巅，望着远方的云海。" * 10

    fetched_chapter_ids: list[str] = []

    class WindowCatalog(_FakeCatalog):
        async def toc(self, book_id: str) -> dict:
            source_id = book_id.split(":")[0]
            if source_id == "candidate_src":
                return {"chapters": [
                    {"chapterId": encode_chapter_id("candidate_src", f"https://c.example/{i}.html"), "title": f"第{i}章", "index": i}
                    for i in range(1, 21)
                ]}
            return await super().toc(book_id)

        async def chapter(self, chapter_id: str) -> dict:
            # Only intercept candidate chapters; let official fall through to _FakeCatalog.
            if not chapter_id.startswith("candidate_src"):
                return await super().chapter(chapter_id)
            _, url = decode_chapter_id(chapter_id)
            fetched_chapter_ids.append(chapter_id)
            # Make chapter 5 align, others mismatch.
            if "5.html" in url:
                return {"content": "【小说网】" + preview + "后续正文内容扩充了很多。" * 30, "title": "第5章"}
            return {"content": "错误的章节内容，与预览完全不同。" * 50, "title": "其他章"}

    catalog = WindowCatalog(official_content=preview, official_extra={"previewOnly": True})
    processor = AggregateProcessor(db_path)
    monkeypatch.setattr(processor, "_is_official_source", lambda sid: sid == "official_src")

    result = asyncio.run(processor._snapshot_one_candidate_source(
        catalog=catalog,
        aggregate_book_id=book_id,
        source={"sourceId": "candidate_src", "bookId": "candidate_src:1"},
        official_chapters=[{"index": 5, "title": "第5章"}],
    ))

    decoded_urls = [decode_chapter_id(cid)[1] for cid in fetched_chapter_ids]
    assert result["captured"] == 1
    # Only window chapters 3..7 should be fetched (target index 5 -> 3,4,5,6,7).
    assert len(fetched_chapter_ids) <= 5, f"Expected <=5 fetches, got {len(fetched_chapter_ids)}: {fetched_chapter_ids}"
    assert any("5.html" in url for url in decoded_urls)
    assert not any(f"{i}.html" in url for url in decoded_urls for i in [1, 2, 8, 9, 10, 20])


def test_stage2_stops_after_three_valid_sources_reach_unanimous_consensus(tmp_path, monkeypatch):
    """Stage 2 should not fetch a fourth source after three validated bodies agree."""
    db_path = _setup_db(tmp_path, ai_enabled=False)
    book_id = "book:stage2_first_source"
    _insert_book(db_path, book_id, aggregate_payload={
        "name": "测试书", "author": "作者",
        "sources": [
            {"bookId": "official_src:1", "sourceId": "official_src", "score": 100, "bookUrl": "https://official.example/book/1"},
            {"bookId": "candidate_a:1", "sourceId": "candidate_a", "score": 95, "bookUrl": "https://candidate-a.example/book/1"},
            {"bookId": "candidate_b:1", "sourceId": "candidate_b", "score": 80, "bookUrl": "https://candidate-b.example/book/1"},
            {"bookId": "candidate_c:1", "sourceId": "candidate_c", "score": 70, "bookUrl": "https://candidate-c.example/book/1"},
            {"bookId": "candidate_d:1", "sourceId": "candidate_d", "score": 60, "bookUrl": "https://candidate-d.example/book/1"},
            {"bookId": "candidate_e:1", "sourceId": "candidate_e", "score": 50, "bookUrl": "https://candidate-e.example/book/1"},
        ],
    })
    ch_id = _insert_chapter(db_path, book_id, index=1)

    preview = "少年站在山巅，望着远方的云海，心中涌起一股莫名的悸动。他知道这一切才刚刚开始，未来路还很长。"
    shared_content = (
        "少年站在山巅，望着远方的云海，心中涌起一股莫名的悸动。"
        "\n\n他知道这一切才刚刚开始，未来路还很长。后续正文内容扩充了很多。" * 10
    ) + "\n\n他打开百度搜索，查询起点评论。"
    selected_content = shared_content.replace(
        "他知道这一切才刚刚开始",
        "GOOGLE搜索TWKAN\n\n他知道这一切才刚刚开始",
        1,
    )
    fetched_candidate_ids: list[str] = []

    class MultiSourceCatalog(_FakeCatalog):
        async def toc(self, book_id: str) -> dict:
            source_id = book_id.split(":")[0]
            return {"chapters": [
                {"chapterId": encode_chapter_id(source_id, f"https://{source_id}.example/ch1.html"), "title": "第1章", "index": 1}
            ]}

        async def chapter(self, chapter_id: str) -> dict:
            if chapter_id.startswith("official_src"):
                return {"content": preview, "title": "第1章", "extra": {"previewOnly": True}}
            fetched_candidate_ids.append(chapter_id)
            if chapter_id.startswith("candidate_a"):
                return {"content": selected_content, "title": "第1章"}
            if chapter_id.startswith(("candidate_b", "candidate_c")):
                return {"content": shared_content, "title": "第1章"}
            if chapter_id.startswith(("candidate_d", "candidate_e")):
                raise AssertionError("extra candidate should not be fetched")
            return await super().chapter(chapter_id)

    processor = AggregateProcessor(db_path)
    monkeypatch.setattr(processor, "_is_official_source", lambda sid: sid == "official_src")
    monkeypatch.setattr(
        "app.services.aggregate_alignment.cross_source_content_similarity",
        lambda left, right: 0.95,
    )

    processor._save_source_snapshot(
        aggregate_book_id=book_id, chapter_index=1, source_id="official_src",
        source_book_id="official_src:1", source_chapter_id="official_src:ch1",
        title="第1章", raw_content=preview, classification="preview",
    )
    candidate = asyncio.run(processor._try_candidate_content(
        MultiSourceCatalog(), _chapter_dict(ch_id, book_id),
        processor._load_aggregate_payload(book_id), "official_src",
    ))

    assert candidate is not None
    assert candidate["source_id"] == "candidate_b"
    assert any(chapter_id.startswith("candidate_a") for chapter_id in fetched_candidate_ids)
    assert any(chapter_id.startswith("candidate_b") for chapter_id in fetched_candidate_ids)
    assert any(chapter_id.startswith("candidate_c") for chapter_id in fetched_candidate_ids)
    assert not any(chapter_id.startswith("candidate_d") for chapter_id in fetched_candidate_ids)
    assert not any(chapter_id.startswith("candidate_e") for chapter_id in fetched_candidate_ids)
    assert candidate["alignment_json"]["crossSourceConsensusMode"] == "three_source"
    assert candidate["alignment_json"]["crossSourceAcceptedCount"] == 3
    assert candidate["alignment_json"]["crossSourceExpanded"] is False
    assert candidate["alignment_json"]["lineConsensus"]["removedCount"] == 0


def test_stage2_expands_after_initial_three_sources_disagree(tmp_path, monkeypatch):
    db_path = _setup_db(tmp_path, ai_enabled=False)
    book_id = "book:stage2_expand_sources"
    sources = [
        {"bookId": "official_src:1", "sourceId": "official_src", "score": 100},
        *[
            {"bookId": f"candidate_{name}:1", "sourceId": f"candidate_{name}", "score": score}
            for name, score in zip(("a", "b", "c", "d", "e"), (95, 90, 85, 80, 75))
        ],
    ]
    _insert_book(db_path, book_id, aggregate_payload={
        "name": "测试书", "author": "作者", "sources": sources,
    })
    ch_id = _insert_chapter(db_path, book_id, index=1)
    preview = "少年站在山巅，望着远方的云海，心中涌起一股莫名的悸动。他知道这一切才刚刚开始，未来路还很长。"
    majority = preview + "后续正文沿着山路展开，众人继续向前。" * 30
    divergent = preview + "另一条完全不同的叙事线从城中展开。" * 30
    fetched_candidate_ids: list[str] = []

    class ExpandingCatalog(_FakeCatalog):
        async def toc(self, book_id: str) -> dict:
            source_id = book_id.split(":")[0]
            return {"chapters": [{
                "chapterId": encode_chapter_id(source_id, f"https://{source_id}.example/ch1.html"),
                "title": "第1章",
                "index": 1,
            }]}

        async def chapter(self, chapter_id: str) -> dict:
            if chapter_id.startswith("official_src"):
                return {"content": preview, "title": "第1章", "extra": {"previewOnly": True}}
            fetched_candidate_ids.append(chapter_id)
            if chapter_id.startswith(("candidate_a", "candidate_b", "candidate_d")):
                return {"content": majority, "title": "第1章"}
            if chapter_id.startswith("candidate_c"):
                return {"content": divergent, "title": "第1章"}
            if chapter_id.startswith("candidate_e"):
                raise AssertionError("fifth candidate should not be fetched after a 3/4 majority")
            return await super().chapter(chapter_id)

    processor = AggregateProcessor(db_path)
    monkeypatch.setattr(processor, "_is_official_source", lambda sid: sid == "official_src")

    processor._save_source_snapshot(
        aggregate_book_id=book_id, chapter_index=1, source_id="official_src",
        source_book_id="official_src:1", source_chapter_id="official_src:ch1",
        title="第1章", raw_content=preview, classification="preview",
    )
    candidate = asyncio.run(processor._try_candidate_content(
        ExpandingCatalog(), _chapter_dict(ch_id, book_id),
        processor._load_aggregate_payload(book_id), "official_src",
    ))

    assert candidate is not None
    assert candidate["source_id"] == "candidate_a"
    assert any(chapter_id.startswith("candidate_d") for chapter_id in fetched_candidate_ids)
    assert not any(chapter_id.startswith("candidate_e") for chapter_id in fetched_candidate_ids)
    assert candidate["alignment_json"]["crossSourceConsensusMode"] == "expanded"
    assert candidate["alignment_json"]["crossSourceAcceptedCount"] == 4
    assert candidate["alignment_json"]["crossSourceExpanded"] is True


def test_stage2_keeps_preview_when_expanded_sources_end_in_tie(tmp_path, monkeypatch):
    db_path = _setup_db(tmp_path, ai_enabled=False)
    book_id = "book:stage2_expanded_tie"
    _insert_book(db_path, book_id, aggregate_payload={
        "name": "测试书",
        "author": "作者",
        "sources": [
            {"bookId": "official_src:1", "sourceId": "official_src", "score": 100},
            *[
                {"bookId": f"candidate_{name}:1", "sourceId": f"candidate_{name}", "score": score}
                for name, score in zip(("a", "b", "c", "d"), (95, 90, 85, 80))
            ],
        ],
    })
    ch_id = _insert_chapter(db_path, book_id, index=1)
    preview = "少年站在山巅，望着远方的云海，心中涌起一股莫名的悸动。他知道这一切才刚刚开始，未来路还很长。"
    branch_a = preview + "众人沿着山路继续向前，直到晨光照亮群峰。" * 30
    branch_b = preview + "城中骤然响起钟声，另一队人转身奔向北门。" * 30

    class TiedCatalog(_FakeCatalog):
        async def toc(self, book_id: str) -> dict:
            source_id = book_id.split(":")[0]
            return {"chapters": [{
                "chapterId": encode_chapter_id(source_id, f"https://{source_id}.example/ch1.html"),
                "title": "第1章",
                "index": 1,
            }]}

        async def chapter(self, chapter_id: str) -> dict:
            if chapter_id.startswith("official_src"):
                return {"content": preview, "title": "第1章", "extra": {"previewOnly": True}}
            if chapter_id.startswith(("candidate_a", "candidate_b")):
                return {"content": branch_a, "title": "第1章"}
            if chapter_id.startswith(("candidate_c", "candidate_d")):
                return {"content": branch_b, "title": "第1章"}
            return await super().chapter(chapter_id)

    processor = AggregateProcessor(db_path)
    monkeypatch.setattr(processor, "_is_official_source", lambda sid: sid == "official_src")

    asyncio.run(processor._process_chapter(TiedCatalog(), _chapter_dict(ch_id, book_id)))

    row = _get_chapter_row(db_path, ch_id)
    assert row["previewOnly"] is True
    assert row["fallbackSourceId"] == "official_src"
    assert row["alignment"]["candidateSourceId"] == ""
    assert row["content"] == preview


def test_stage2_does_not_publish_unvalidated_snapshot_after_fetch_error(tmp_path, monkeypatch):
    db_path = _setup_db(tmp_path, ai_enabled=False)
    book_id = "book:stage2_snapshot_bypass"
    _insert_book(db_path, book_id, aggregate_payload={
        "name": "测试书",
        "author": "作者",
        "sources": [
            {"bookId": "official_src:1", "sourceId": "official_src", "score": 100},
            {"bookId": "candidate_src:1", "sourceId": "candidate_src", "score": 90},
        ],
    })
    ch_id = _insert_chapter(db_path, book_id, index=1)
    snapshot = "这份快照没有经过本次单源校验，因此不能直接发布。" * 30

    class FailingCatalog(_FakeCatalog):
        async def chapter(self, chapter_id: str) -> dict:
            if chapter_id.startswith("official_src"):
                return {"content": "", "title": "第1章"}
            raise RuntimeError("candidate fetch failed")

    processor = AggregateProcessor(db_path)
    monkeypatch.setattr(processor, "_is_official_source", lambda sid: sid == "official_src")
    processor._save_source_snapshot(
        aggregate_book_id=book_id,
        chapter_index=1,
        source_id="candidate_src",
        source_book_id="candidate_src:1",
        source_chapter_id="candidate_src:ch1",
        title="第1章",
        clean_content=snapshot,
        classification="unknown",
    )

    asyncio.run(processor._process_chapter(FailingCatalog(), _chapter_dict(ch_id, book_id)))

    row = _get_chapter_row(db_path, ch_id)
    assert row["content"] == ""
    assert row["fallbackSourceId"] != "candidate_src"


def test_candidate_snapshot_retains_raw_clean_audit_and_resume_state(tmp_path, monkeypatch):
    db_path = _setup_db(tmp_path, ai_enabled=False)
    book_id = "book:snapshot_audit"
    _insert_book(db_path, book_id)

    class CountingCatalog(_FakeCatalog):
        calls = 0

        async def chapter(self, chapter_id: str) -> dict:
            type(self).calls += 1
            return {
                "content": "第1章\n\n" + ("这是可保留的正文内容。" * 20) + "\n\n请收藏本站。",
                "title": "第1章",
            }

    processor = AggregateProcessor(db_path)
    monkeypatch.setattr(processor, "_is_official_source", lambda sid: sid == "official_src")
    catalog = CountingCatalog()
    source = {"sourceId": "candidate_src", "bookId": "candidate_src:1"}
    official_chapters = [{"index": 1, "title": "第1章"}]

    first = asyncio.run(processor._snapshot_one_candidate_source(
        catalog=catalog,
        aggregate_book_id=book_id,
        source=source,
        official_chapters=official_chapters,
    ))
    second = asyncio.run(processor._snapshot_one_candidate_source(
        catalog=catalog,
        aggregate_book_id=book_id,
        source=source,
        official_chapters=official_chapters,
    ))

    assert first == {"sourceId": "candidate_src", "success": True, "captured": 1, "failed": 0, "matched": 1}
    assert second["captured"] == 0
    assert CountingCatalog.calls == 1
    with sqlite3.connect(db_path) as conn:
        row = conn.execute(
            """SELECT raw_content, clean_content, purify_audit_json
               FROM aggregate_source_snapshots
               WHERE aggregate_book_id = ? AND chapter_index = 1 AND source_id = 'candidate_src'""",
            (book_id,),
        ).fetchone()
        run = conn.execute(
            """SELECT status, fetched_chapters, failed_chapters
               FROM aggregate_source_snapshot_runs
               WHERE aggregate_book_id = ? AND source_id = 'candidate_src'""",
            (book_id,),
        ).fetchone()
    assert row is not None
    assert "请收藏本站" in row[0]
    assert "第1章" not in row[1]
    assert "请收藏本站" not in row[1]
    assert json.loads(row[2])
    assert run == ("complete", 1, 0)
    snapshot_file = tmp_path / "library" / "测试书_作者" / "sources" / "candidate_src" / "chapters" / "000001.json"
    assert json.loads(snapshot_file.read_text(encoding="utf-8"))["rawContent"] == row[0]


def test_candidate_snapshot_reports_live_progress_and_sanitized_summary(tmp_path, monkeypatch):
    db_path = _setup_db(tmp_path, ai_enabled=False)
    book_id = "book:snapshot_progress"
    _insert_book(db_path, book_id, aggregate_payload={
        "name": "测试书",
        "author": "作者",
        "sources": [
            {"bookId": "official_src:1", "sourceId": "official_src", "sourceName": "官方源"},
            {"bookId": "candidate_src:1", "sourceId": "candidate_src", "sourceName": "候补书源"},
        ],
    })

    class ProgressCatalog(_FakeCatalog):
        async def toc(self, book_id: str) -> dict:
            return {"chapters": [
                {"chapterId": f"candidate_src:ch{i}", "title": f"第{i}章", "index": i}
                for i in range(1, 13)
            ]}

        async def chapter(self, chapter_id: str) -> dict:
            return {"content": f"{chapter_id} 正文内容。" * 20, "title": chapter_id}

    processor = AggregateProcessor(db_path)
    monkeypatch.setattr(processor, "_is_official_source", lambda sid: sid == "official_src")
    events: list[str] = []
    original_log = processor._log_chapter_step

    def capture_log(**kwargs):
        events.append(str(kwargs.get("event", "")))
        original_log(**kwargs)

    monkeypatch.setattr(processor, "_log_chapter_step", capture_log)
    result = asyncio.run(processor._snapshot_one_candidate_source(
        catalog=ProgressCatalog(),
        aggregate_book_id=book_id,
        source={"sourceId": "candidate_src", "sourceName": "候补书源", "bookId": "candidate_src:1"},
        official_chapters=[{"index": i, "title": f"第{i}章"} for i in range(1, 13)],
    ))

    assert result["captured"] == 12
    assert "source_snapshot_start" in events
    assert "source_snapshot_toc_complete" in events
    assert events.count("source_snapshot_progress") == 2
    assert events[-1] == "source_snapshot_complete"

    summary = LibraryBooksService(db_path).source_snapshot_progress(book_id)
    assert summary is not None
    assert summary["status"] == "complete"
    assert summary["percent"] == 100
    assert summary["sources"][0]["sourceName"] == "候补书源"
    assert summary["sources"][0]["fetchedChapters"] == 12
    assert "sourceBookId" not in summary["sources"][0]
    assert not any("Url" in key for key in summary["sources"][0])

    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """UPDATE aggregate_source_snapshot_runs
               SET status = 'error', failed_chapters = 1
               WHERE aggregate_book_id = ? AND source_id = 'candidate_src'""",
            (book_id,),
        )
        conn.commit()
    ended_with_error = LibraryBooksService(db_path).source_snapshot_progress(book_id)
    assert ended_with_error is not None
    assert ended_with_error["status"] == "error"
    assert ended_with_error["percent"] == 100

    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """INSERT INTO aggregate_source_snapshot_runs
               (aggregate_book_id, source_id, source_book_id, status,
                total_chapters, fetched_chapters, updated_at)
               VALUES (?, 'candidate_src', 'candidate_src:obsolete', 'partial',
                       100, 1, '2000-01-01T00:00:00+00:00')""",
            (book_id,),
        )
        conn.commit()
    latest_only = LibraryBooksService(db_path).source_snapshot_progress(book_id)
    assert latest_only is not None
    assert latest_only["sourceCount"] == 1
    assert latest_only["sources"][0]["totalChapters"] == 12


def test_snapshot_progress_reports_partial_completion_ratio(tmp_path):
    db_path = _setup_db(tmp_path, ai_enabled=False)
    book_id = "book:partial_snapshot_progress"
    _insert_book(db_path, book_id)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """INSERT INTO aggregate_source_snapshot_runs
               (aggregate_book_id, source_id, source_book_id, status,
                total_chapters, fetched_chapters, updated_at)
               VALUES (?, 'candidate_src', 'candidate_src:1', 'partial',
                       10, 2, datetime('now'))""",
            (book_id,),
        )
        conn.commit()

    progress = LibraryBooksService(db_path).source_snapshot_progress(book_id)

    assert progress is not None
    assert progress["status"] == "partial"
    assert progress["percent"] == 20


def test_run_book_task_timeout_closes_running_snapshots(tmp_path, monkeypatch):
    db_path = _setup_db(tmp_path, ai_enabled=False)
    book_id = "book:task_timeout"
    _insert_book(db_path, book_id)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """INSERT INTO aggregate_source_snapshot_runs
               (aggregate_book_id, source_id, source_book_id, status, updated_at)
               VALUES (?, 'candidate_src', 'candidate_src:1', 'running', datetime('now'))""",
            (book_id,),
        )
        conn.commit()

    processor = AggregateProcessor(db_path)
    monkeypatch.setattr(processor, "_job_timeout_seconds", lambda: 0.01)

    async def block_forever(*args, **kwargs):
        await asyncio.Event().wait()

    monkeypatch.setattr(processor, "_run_book_task", block_forever)
    with pytest.raises(TimeoutError, match="已中断并等待重试"):
        asyncio.run(processor.run_book_task(book_id))

    with sqlite3.connect(db_path) as conn:
        row = conn.execute(
            """SELECT status, last_error FROM aggregate_source_snapshot_runs
               WHERE aggregate_book_id = ? AND source_id = 'candidate_src'""",
            (book_id,),
        ).fetchone()
    assert row == ("partial", "job_timeout")


@pytest.mark.asyncio
async def test_run_book_task_scales_timeout_with_chapter_batch(tmp_path, monkeypatch):
    processor = AggregateProcessor(_setup_db(tmp_path, ai_enabled=False))
    monkeypatch.setattr(processor, "_job_timeout_seconds", lambda: 0.05)

    async def finish_within_scaled_budget(*_args, **_kwargs):
        await asyncio.sleep(0.06)
        return {"success": True}

    monkeypatch.setattr(processor, "_run_book_task", finish_within_scaled_budget)

    assert await processor.run_book_task("book", chapter_limit=10) == {"success": True}


@pytest.mark.asyncio
async def test_source_slots_apply_per_book_and_conservative_limits(tmp_path):
    processor = AggregateProcessor(tmp_path / "test.db")

    async def peak_for(work: list[tuple[str, str]]) -> int:
        active = 0
        peak = 0

        async def run(book_id: str, source_id: str) -> None:
            nonlocal active, peak
            async with processor._source_slot(
                aggregate_book_id=book_id,
                source_id=source_id,
            ):
                active += 1
                peak = max(peak, active)
                await asyncio.sleep(0.01)
                active -= 1

        await asyncio.gather(*(run(book_id, source_id) for book_id, source_id in work))
        return peak

    assert await peak_for([("book", "source_a")] * 4) == 3
    assert await peak_for([("book", "source_a"), ("book", "source_b")]) == 2

    processor._conservative_source_ids = {"limited_source"}
    assert await peak_for([("book", "limited_source")] * 3) == 1

    processor._browser_source_ids = {"browser_a", "browser_b", "browser_c", "browser_d"}
    processor._conservative_source_ids.update(processor._browser_source_ids)
    assert await peak_for([
        ("book_a", "browser_a"),
        ("book_b", "browser_b"),
        ("book_c", "browser_c"),
        ("book_d", "browser_d"),
    ]) == 3


def test_candidate_toc_matching_prefers_title_over_wrong_index(tmp_path):
    processor = AggregateProcessor(tmp_path / "test.db")
    matches = processor._match_candidate_toc_entries(
        cand_chapters=[
            {"index": 363, "title": "第六百六十九章 工作不够 兼职来凑"},
            {"index": 350, "title": "第356章 小心没用，白天也滑"},
            {"index": 362, "title": "第361章 道左相逢"},
        ],
        target_index=363,
        target_title="第三百五十四章 小心没用，白天也滑",
    )

    assert [item["title"] for item in matches] == ["第356章 小心没用，白天也滑"]


@pytest.mark.parametrize(
    ("target_index", "candidate_index"),
    [(245, 244), (502, 501), (678, 677)],
)
def test_candidate_toc_matches_renumbered_volume_opening(
    tmp_path, target_index, candidate_index,
):
    processor = AggregateProcessor(tmp_path / "test.db")
    chapters = [
        {"index": 1, "title": "第1章 卷首", "chapterId": "first-volume"},
        {"index": candidate_index, "title": f"第{candidate_index}章 卷首", "chapterId": "right-volume"},
        {"index": target_index, "title": f"第{target_index}章 另一件事", "chapterId": "wrong-name"},
    ]

    matches = processor._match_candidate_toc_entries(
        cand_chapters=chapters,
        target_index=target_index,
        target_title="第1章 卷首",
    )

    assert matches[0]["chapterId"] == "right-volume"
    assert processor._match_snapshot_candidate_chapter(
        source_chapters=chapters,
        chapter_index=target_index,
        title="第1章 卷首",
    )["chapterId"] == "right-volume"


def test_candidate_toc_rejects_distant_duplicate_without_nearby_match(tmp_path):
    processor = AggregateProcessor(tmp_path / "test.db")

    assert processor._match_candidate_toc_entries(
        cand_chapters=[{"index": 1, "title": "第1章 卷首"}],
        target_index=245,
        target_title="第1章 卷首",
    ) == []


def test_candidate_alignment_accepts_same_name_after_volume_renumbering():
    preview = "天地玄黄宇宙洪荒" * 25
    content = preview[:150] + "山" * 50 + "后续正文" * 60

    result = align_candidate_chapter(
        official_preview=preview,
        candidate_title="第244章 卷首",
        candidate_content=content,
        expected_title="第1章 卷首",
    )

    assert result["alignmentPassed"] is True
    assert result["titleSimilarity"] == 1.0
    assert result["alignmentReason"] == "title_and_preview_matched"
    assert result["previewSimilarity"] < 0.88


def test_candidate_snapshot_rejects_mismatched_saved_title(tmp_path):
    db_path = _setup_db(tmp_path)
    processor = AggregateProcessor(db_path)
    processor._save_source_snapshot(
        aggregate_book_id="book-1",
        chapter_index=363,
        source_id="candidate_src",
        source_book_id="candidate-book",
        source_chapter_id="candidate-chapter",
        title="第六百六十九章 工作不够 兼职来凑",
        raw_content="错误候选正文。" * 40,
    )

    assert processor._load_source_snapshot_content(
        aggregate_book_id="book-1",
        chapter_index=363,
        source_id="candidate_src",
        expected_title="第三百五十四章 小心没用，白天也滑",
    ) == ""


@pytest.mark.asyncio
async def test_initial_prefetch_is_bounded_and_timeout_does_not_block_processing(tmp_path, monkeypatch):
    import app.services.aggregate_processor as processor_module

    processor = AggregateProcessor(tmp_path / "test.db")
    monkeypatch.setattr(processor, "_published_chapter_count", lambda _book_id: 0)
    monkeypatch.setattr(
        processor,
        "_library_books",
        lambda: SimpleNamespace(
            source_map_refresh_state=lambda _book_id: {
                "completed": True,
                "lastVerifiedAt": datetime.now().astimezone().isoformat(),
            }
        ),
    )
    captured: dict[str, Any] = {}

    async def capture_prefetch(**kwargs):
        captured.update(kwargs)
        return {"sourceCount": 2, "captured": 40, "failed": 0}

    monkeypatch.setattr(processor, "_snapshot_candidate_sources", capture_prefetch)
    result = await processor._run_initial_candidate_prefetch(
        catalog=object(),
        aggregate_book_id="book",
        payload={},
        official_chapters=[{"index": index, "title": f"第{index}章"} for index in range(1, 31)],
        chapters_to_process=[{"chapterIndex": 3}],
    )

    assert result["mode"] == "initial_prefetch"
    assert [item["index"] for item in captured["official_chapters"]] == list(range(3, 23))
    assert captured["historical_complete"] is False

    interrupted: list[tuple[str, str]] = []

    async def block_prefetch(**_kwargs):
        await asyncio.Event().wait()

    monkeypatch.setattr(processor_module, "INITIAL_PREFETCH_GRACE_SECONDS", 0.01)
    monkeypatch.setattr(processor, "_snapshot_candidate_sources", block_prefetch)
    monkeypatch.setattr(
        processor,
        "mark_running_snapshots_interrupted",
        lambda book_id, reason: interrupted.append((book_id, reason)),
    )
    timed_out = await processor._run_initial_candidate_prefetch(
        catalog=object(),
        aggregate_book_id="book",
        payload={},
        official_chapters=[{"index": 1, "title": "第1章"}],
        chapters_to_process=[{"chapterIndex": 1}],
    )

    assert timed_out["mode"] == "initial_prefetch_timeout"
    assert interrupted == [("book", "prefetch_grace_expired")]


def test_snapshot_progress_distinguishes_toc_loading_from_chapter_download(tmp_path):
    db_path = _setup_db(tmp_path, ai_enabled=False)
    book_id = "book:toc_loading"
    _insert_book(db_path, book_id)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """INSERT INTO aggregate_source_snapshot_runs
               (aggregate_book_id, source_id, source_book_id, status,
                total_chapters, fetched_chapters, started_at, updated_at)
               VALUES (?, 'candidate_src', 'candidate_src:1', 'loading_toc',
                       1700, 600, datetime('now'), datetime('now'))""",
            (book_id,),
        )
        conn.commit()

    progress = LibraryBooksService(db_path).source_snapshot_progress(book_id)

    assert progress is not None
    assert progress["status"] == "running"
    assert progress["runningSourceCount"] == 1
    assert progress["sources"][0]["status"] == "loading_toc"
    assert progress["sources"][0]["percent"] == 0


def test_partial_snapshot_run_defers_history_without_downgrading_completed_source(tmp_path, monkeypatch):
    db_path = _setup_db(tmp_path, ai_enabled=False)
    book_id = "book:snapshot_incremental"
    _insert_book(db_path, book_id)

    class TwoChapterCatalog(_FakeCatalog):
        async def toc(self, book_id: str) -> dict:
            return {"chapters": [
                {"chapterId": "candidate_src:ch1", "title": "第1章", "index": 1},
                {"chapterId": "candidate_src:ch2", "title": "第2章", "index": 2},
            ]}

        async def chapter(self, chapter_id: str) -> dict:
            return {"content": f"{chapter_id} 正文内容。" * 20, "title": chapter_id}

    processor = AggregateProcessor(db_path)
    monkeypatch.setattr(processor, "_is_official_source", lambda sid: sid == "official_src")
    source = {"sourceId": "candidate_src", "bookId": "candidate_src:1"}
    catalog = TwoChapterCatalog()

    partial = asyncio.run(processor._snapshot_one_candidate_source(
        catalog=catalog,
        aggregate_book_id=book_id,
        source=source,
        official_chapters=[{"index": 2, "title": "第2章"}],
        historical_complete=False,
    ))
    with sqlite3.connect(db_path) as conn:
        partial_status = conn.execute(
            """
            SELECT status, fetched_chapters FROM aggregate_source_snapshot_runs
            WHERE aggregate_book_id = ? AND source_id = 'candidate_src'
            """,
            (book_id,),
        ).fetchone()
    complete = asyncio.run(processor._snapshot_one_candidate_source(
        catalog=catalog,
        aggregate_book_id=book_id,
        source=source,
        official_chapters=[{"index": 1, "title": "第1章"}, {"index": 2, "title": "第2章"}],
    ))
    incremental = asyncio.run(processor._snapshot_one_candidate_source(
        catalog=catalog,
        aggregate_book_id=book_id,
        source=source,
        official_chapters=[{"index": 2, "title": "第2章"}],
        historical_complete=False,
    ))

    assert partial["success"] is True
    assert partial_status == ("partial", 1)
    assert complete["success"] is True
    assert incremental["success"] is True
    with sqlite3.connect(db_path) as conn:
        status = conn.execute(
            """
            SELECT status, fetched_chapters FROM aggregate_source_snapshot_runs
            WHERE aggregate_book_id = ? AND source_id = 'candidate_src'
            """,
            (book_id,),
        ).fetchone()
    assert status == ("complete", 2)


def test_local_rebuild_uses_snapshots_without_catalog_access(tmp_path, monkeypatch):
    db_path = _setup_db(tmp_path, ai_enabled=False)
    book_id = "book:local_rebuild"
    _insert_book(db_path, book_id)
    chapter_id = _insert_chapter(db_path, book_id)
    processor = AggregateProcessor(db_path)
    monkeypatch.setattr(processor, "_is_official_source", lambda sid: sid == "official_src")
    raw = "第1章\n\n" + ("这是保存在本地快照中的正文。" * 15) + "\n\n请收藏本站。"
    processor._save_source_snapshot(
        aggregate_book_id=book_id,
        chapter_index=1,
        source_id="official_src",
        source_book_id="official_src:1",
        source_chapter_id="official_src:ch1",
        title="第1章",
        raw_content=raw,
        classification="full",
    )
    processor._write_chapter_result(
        chapter_id=chapter_id,
        aggregate_book_id=book_id,
        title="第1章",
        chapter_index=1,
        status="processed",
        content=processor._load_source_snapshot_content(
            aggregate_book_id=book_id,
            chapter_index=1,
            source_id="official_src",
        ),
        alignment_json={"selectedContentSource": "official", "primarySourceId": "official_src"},
        fallback_source_id="official_src",
    )

    result = processor.rebuild_book_from_snapshots(book_id)

    assert result["networkAccessed"] is False
    assert result["rewrittenChapters"] == 1
    row = _get_chapter_row(db_path, chapter_id)
    assert row["content"] and "请收藏本站" not in row["content"]


def test_local_rebuild_reselects_candidate_from_local_snapshots(tmp_path, monkeypatch):
    db_path = _setup_db(tmp_path, ai_enabled=False)
    book_id = "book:local_rebuild_candidate"
    _insert_book(db_path, book_id)
    chapter_id = _insert_chapter(db_path, book_id, status="fallback")
    processor = AggregateProcessor(db_path)
    monkeypatch.setattr(processor, "_is_official_source", lambda sid: sid == "official_src")
    processor._save_source_snapshot(
        aggregate_book_id=book_id,
        chapter_index=1,
        source_id="official_src",
        source_book_id="official_src:1",
        source_chapter_id="official_src:ch1",
        title="第1章",
        raw_content="官方预览正文。",
        classification="preview",
    )
    processor._save_source_snapshot(
        aggregate_book_id=book_id,
        chapter_index=1,
        source_id="candidate_src",
        source_book_id="candidate_src:1",
        source_chapter_id="candidate_src:ch1",
        title="第1章",
        raw_content="候补源完整正文。" * 30,
        classification="captured",
    )
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            UPDATE aggregate_chapter_tasks
            SET preview_only = 1, source_alignment_json = ?, source_word_count = 100
            WHERE chapter_id = ?
            """,
            (json.dumps({"selectedContentSource": "preview_fallback"}), chapter_id),
        )
        conn.commit()

    calls = []

    def select_from_snapshots(**kwargs):
        calls.append(kwargs)
        return {
            "source_id": "candidate_src",
            "content": processor._load_source_snapshot_content(
                aggregate_book_id=book_id, chapter_index=1, source_id="candidate_src"
            ),
            "alignment_json": {
                "selectedContentSource": "candidate",
                "primarySourceId": "official_src",
                "candidateSourceId": "candidate_src",
                "alignmentPassed": True,
            },
        }

    monkeypatch.setattr(processor, "_try_snapshot_candidate_content", select_from_snapshots)

    result = processor.rebuild_book_from_snapshots(book_id)

    assert result["networkAccessed"] is False
    assert calls and calls[0]["official_word_count"] == 100
    row = _get_chapter_row(db_path, chapter_id)
    assert row["status"] == "fallback"
    assert row["previewOnly"] is False
    assert row["fallbackSourceId"] == "candidate_src"
    assert "候补源完整正文" in row["content"]


def test_local_rebuild_downgrades_stale_candidate_to_official_preview(tmp_path, monkeypatch):
    db_path = _setup_db(tmp_path, ai_enabled=False)
    book_id = "book:local_rebuild_preview"
    _insert_book(db_path, book_id)
    chapter_id = _insert_chapter(db_path, book_id, status="fallback")
    processor = AggregateProcessor(db_path)
    monkeypatch.setattr(processor, "_is_official_source", lambda sid: sid == "official_src")
    processor._save_source_snapshot(
        aggregate_book_id=book_id,
        chapter_index=1,
        source_id="official_src",
        source_book_id="official_src:1",
        source_chapter_id="official_src:ch1",
        title="第1章",
        raw_content="官方预览正文。" * 20,
        classification="preview",
    )
    processor._write_chapter_result(
        chapter_id=chapter_id,
        aggregate_book_id=book_id,
        title="第1章",
        chapter_index=1,
        status="fallback",
        content="旧候补全文。" * 60,
        alignment_json={"selectedContentSource": "candidate", "alignmentPassed": True},
        fallback_source_id="removed_candidate",
    )

    result = processor.rebuild_book_from_snapshots(book_id)

    assert result["invalidatedChapters"] == 0
    row = _get_chapter_row(db_path, chapter_id)
    assert row["previewOnly"] is True
    assert row["fallbackSourceId"] == "official_src"
    assert row["alignment"]["selectedContentSource"] == "preview_fallback"
    assert row["alignment"]["alignmentReason"] == "official_preview_saved"
    assert "官方预览正文" in row["content"]
    assert "旧候补全文" not in row["content"]


def test_local_rebuild_withdraws_unanchored_stale_candidate(tmp_path, monkeypatch):
    db_path = _setup_db(tmp_path, ai_enabled=False)
    book_id = "book:local_rebuild_unanchored"
    payload = {
        "name": "测试书",
        "author": "作者",
        "primarySourceId": "official_src",
        "sources": [
            {"sourceId": "official_src", "bookId": "official_src:1"},
            {"sourceId": "candidate_src", "bookId": "candidate_src:1"},
        ],
    }
    _insert_book(db_path, book_id, aggregate_payload=payload)
    chapter_id = _insert_chapter(db_path, book_id, status="fallback")
    processor = AggregateProcessor(db_path)
    monkeypatch.setattr(processor, "_is_official_source", lambda sid: sid == "official_src")
    processor._save_source_snapshot(
        aggregate_book_id=book_id,
        chapter_index=1,
        source_id="candidate_src",
        source_book_id="candidate_src:1",
        source_chapter_id="candidate_src:ch1",
        title="第1章",
        raw_content="没有官方锚点的旧候补全文。" * 40,
        classification="captured",
    )
    processor._write_chapter_result(
        chapter_id=chapter_id,
        aggregate_book_id=book_id,
        title="第1章",
        chapter_index=1,
        status="fallback",
        content="没有官方锚点的旧候补全文。" * 40,
        alignment_json={"selectedContentSource": "candidate", "alignmentPassed": False},
        fallback_source_id="candidate_src",
    )

    result = processor.rebuild_book_from_snapshots(book_id)

    assert result["invalidatedChapters"] == 1
    row = _get_chapter_row(db_path, chapter_id)
    assert row["status"] == "error"
    assert row["contentFilePath"] == ""
    assert row["fallbackSourceId"] == ""
    assert row["lastErrorCode"] == "rebuild_missing_official_anchor"
    assert row["alignment"]["selectedContentSource"] == "none"
    chapter_index = json.loads(
        (db_path.parent / "library" / "测试书_作者" / "chapter_index.json").read_text(encoding="utf-8")
    )
    assert chapter_index["chapters"][0]["status"] == "failed"
    assert chapter_index["chapters"][0]["file"] is None


def test_official_snapshot_records_content_classification(tmp_path, monkeypatch):
    db_path = _setup_db(tmp_path, ai_enabled=False)
    book_id = "book:official_snapshot_classification"
    _insert_book(db_path, book_id)
    chapter_id = _insert_chapter(db_path, book_id)
    processor = AggregateProcessor(db_path)
    monkeypatch.setattr(processor, "_is_official_source", lambda sid: sid == "official_src")

    asyncio.run(processor._process_chapter(
        _FakeCatalog(official_content="官方免费正文。" * 40),
        _chapter_dict(chapter_id, book_id),
    ))

    with sqlite3.connect(db_path) as conn:
        classification = conn.execute(
            """
            SELECT classification FROM aggregate_source_snapshots
            WHERE aggregate_book_id = ? AND chapter_index = 1 AND source_id = 'official_src'
            """,
            (book_id,),
        ).fetchone()
    assert classification == ("full",)


def test_candidate_consensus_rejects_out_of_order_body(tmp_path):
    processor = AggregateProcessor(db_path=tmp_path / "test.db")
    opening = "冬日阴云，寒风阵阵。季觉站在寥落破败的厂区前面，鼓起勇气发问。"
    paragraphs = [
        opening,
        "中年人即答，告诉他欢迎进厂。",
        "而季觉的神情顿时一言难尽起来。",
        "延建带着大家召开了第一次重组会议。",
        "所有人开始讨论生产线的具体问题。",
    ]
    ordered = "\n\n".join(paragraphs * 12)
    disordered = "\n\n".join([
        paragraphs[0], paragraphs[3], paragraphs[1], paragraphs[4], paragraphs[2],
    ] * 12)

    selected, consensus = processor._select_consistent_candidate([
        {"source_id": "scrambled", "content": disordered, "alignment_json": {}},
        {"source_id": "normal_a", "content": ordered, "alignment_json": {}},
        {"source_id": "normal_b", "content": ordered, "alignment_json": {}},
    ])

    assert selected and selected["source_id"] == "normal_a"
    assert next(item for item in consensus if item["sourceId"] == "scrambled")["supportCount"] == 0


def _sentence_order_bodies():
    sentences = [
        f"第{index}道工序完成后，记录员把编号{index}写进当天的生产日志。"
        for index in range(1, 25)
    ]
    ordered = "".join(sentences)
    disordered = "".join(
        sentences[:4] + sentences[12:18] + sentences[4:12] + sentences[18:]
    )
    return sentences, ordered, disordered


def test_sentence_order_consensus_rejects_only_supported_outlier(tmp_path, monkeypatch):
    import app.services.aggregate_alignment as alignment

    _sentences, ordered, disordered = _sentence_order_bodies()
    monkeypatch.setattr(alignment, "cross_source_content_similarity", lambda left, right: 0.99)
    candidates = [
        {"source_id": "scrambled", "content": disordered, "alignment_json": {}},
        {"source_id": "normal_a", "content": ordered, "alignment_json": {}},
        {"source_id": "normal_b", "content": ordered, "alignment_json": {}},
    ]

    processor = AggregateProcessor(db_path=tmp_path / "test.db")
    selected, consensus = processor._select_consistent_candidate(candidates)

    assert selected and selected["source_id"] == "normal_a"
    rejected = next(item for item in consensus if item["sourceId"] == "scrambled")
    assert rejected["sentenceOrderStatus"] == "rejected_order_mismatch"
    assert rejected["sentenceOrder"]["referenceSourceIds"] == ["normal_a", "normal_b"]
    assert candidates[0]["alignment_json"]["sentenceOrder"]["rejected"] is True
    assert processor._has_stable_candidate_consensus(
        consensus, candidate_count=3, require_unanimous=True
    ) is True


def test_sentence_order_consensus_does_not_assign_blame_with_two_sources(tmp_path, monkeypatch):
    import app.services.aggregate_alignment as alignment

    _sentences, ordered, disordered = _sentence_order_bodies()
    monkeypatch.setattr(alignment, "cross_source_content_similarity", lambda left, right: 0.99)
    candidates = [
        {"source_id": "scrambled", "content": disordered, "alignment_json": {}},
        {"source_id": "normal", "content": ordered, "alignment_json": {}},
    ]

    _selected, consensus = AggregateProcessor(
        db_path=tmp_path / "test.db"
    )._select_consistent_candidate(candidates, allow_degraded=True)

    assert all(item["sentenceOrderStatus"] != "rejected_order_mismatch" for item in consensus)
    assert all(
        not candidate["alignment_json"]["sentenceOrder"]["rejected"]
        for candidate in candidates
    )


def test_sentence_order_consensus_tolerates_insertions_traditional_and_line_wraps(tmp_path):
    from app.services.text_convert import to_traditional

    sentences, ordered, _disordered = _sentence_order_bodies()
    inserted = "".join(sentences[:8] + ["本页内容由镜像站点整理后提供。"] + sentences[8:])
    traditional = str(to_traditional(ordered))
    wrapped_traditional = "\n".join(
        traditional[index : index + 17]
        for index in range(0, len(traditional), 17)
    )
    candidates = [
        {"source_id": "inserted", "content": inserted, "alignment_json": {}},
        {"source_id": "clean", "content": ordered, "alignment_json": {}},
        {"source_id": "traditional", "content": wrapped_traditional, "alignment_json": {}},
    ]

    AggregateProcessor(db_path=tmp_path / "test.db")._select_consistent_candidate(candidates)

    assert all(
        not candidate["alignment_json"]["sentenceOrder"]["rejected"]
        for candidate in candidates
    )
    assert candidates[0]["alignment_json"]["sentenceOrder"]["status"] == "order_consistent"


def test_local_snapshot_rebuild_rejects_sentence_order_outlier(tmp_path, monkeypatch):
    sentences, ordered, disordered = _sentence_order_bodies()
    db_path = _setup_db(tmp_path, ai_enabled=False)
    book_id = "book:sentence_order_rebuild"
    payload = {
        "name": "测试书",
        "author": "作者",
        "primarySourceId": "official_src",
        "sources": [
            {"sourceId": "official_src", "bookId": "official_src:1"},
            {"sourceId": "scrambled", "bookId": "scrambled:1"},
            {"sourceId": "normal_a", "bookId": "normal_a:1"},
            {"sourceId": "normal_b", "bookId": "normal_b:1"},
        ],
    }
    _insert_book(db_path, book_id, aggregate_payload=payload)
    chapter_id = _insert_chapter(db_path, book_id, status="fallback")
    processor = AggregateProcessor(db_path)
    monkeypatch.setattr(processor, "_is_official_source", lambda sid: sid == "official_src")
    for source_id, content, classification in (
        ("official_src", "".join(sentences[:4]), "preview"),
        ("scrambled", disordered, "captured"),
        ("normal_a", ordered, "captured"),
        ("normal_b", ordered, "captured"),
    ):
        processor._save_source_snapshot(
            aggregate_book_id=book_id,
            chapter_index=1,
            source_id=source_id,
            source_book_id=f"{source_id}:1",
            source_chapter_id=f"{source_id}:ch1",
            title="第1章",
            raw_content=content,
            classification=classification,
        )
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "UPDATE aggregate_chapter_tasks SET preview_only = 1 WHERE chapter_id = ?",
            (chapter_id,),
        )
        conn.commit()

    result = processor.rebuild_book_from_snapshots(book_id)

    assert result["networkAccessed"] is False
    row = _get_chapter_row(db_path, chapter_id)
    assert row["fallbackSourceId"] == "normal_a"
    rejected = next(
        item
        for item in row["alignment"]["crossSourceConsensus"]
        if item["sourceId"] == "scrambled"
    )
    assert rejected["sentenceOrderStatus"] == "rejected_order_mismatch"


def test_candidate_consensus_prefers_fewer_direct_paragraph_gaps(tmp_path, monkeypatch):
    import app.services.aggregate_alignment as alignment

    clean = "第一段这是足够长的正文内容。\n\n第二段这是足够长的正文内容。"
    inserted = "第一段这是足够长的正文内容。\n\n未知来源插入的内容。\n\n第二段这是足够长的正文内容。"

    def similarity(left, right):
        return 0.99 if inserted in (left, right) else 0.95

    monkeypatch.setattr(alignment, "cross_source_content_similarity", similarity)
    selected, consensus = AggregateProcessor(db_path=tmp_path / "test.db")._select_consistent_candidate([
        {"source_id": "inserted", "content": inserted, "alignment_json": {}},
        {"source_id": "clean_a", "content": clean, "alignment_json": {}},
        {"source_id": "clean_b", "content": clean, "alignment_json": {}},
    ])

    assert selected and selected["source_id"] == "clean_a"
    gaps = {item["sourceId"]: item["directConsensusGapCount"] for item in consensus}
    assert gaps["inserted"] > gaps["clean_a"]


def test_line_consensus_removes_anchor_bounded_source_unique_content():
    paragraphs = [
        f"第{index}段真实正文内容足够长，人物继续沿着既定方向行动。"
        for index in range(1, 31)
    ]
    clean = "\n\n".join(paragraphs)
    selected = "\n\n".join([*paragraphs[:15], "甲站随机混淆插入段", *paragraphs[15:]])
    peers = [
        {"source_id": "selected", "content": selected},
        {"source_id": "peer_a", "content": clean},
        {"source_id": "peer_b", "content": clean.replace("继续", "繼續")},
    ]

    cleaned, audit = purify_by_line_consensus(
        selected,
        peers,
        selected_source_id="selected",
        chapter_title="第325章",
    )

    assert cleaned == clean
    assert audit["sourceCount"] == 3
    assert audit["majorityCount"] == 2
    assert audit["removalPolicy"] == "strict_three_source_anchor_bounded_unique"
    assert audit["removedCount"] == 1
    assert audit["removedLines"][0]["content"] == "甲站随机混淆插入段"
    assert audit["removedLines"][0]["anchorSourceIds"] == ["peer_a", "peer_b"]
    assert audit["removalRatio"] <= 0.02


def test_processor_line_consensus_revalidates_and_preserves_source_snapshot(tmp_path, monkeypatch):
    db_path = _setup_db(tmp_path, ai_enabled=False)
    processor = AggregateProcessor(db_path)
    monkeypatch.setattr(processor, "_is_official_source", lambda source_id: source_id == "official_src")
    paragraphs = [
        f"第{index}段真实正文内容足够长，人物继续沿着既定方向行动。"
        for index in range(1, 31)
    ]
    clean = "\n\n".join(paragraphs)
    selected = "\n\n".join([*paragraphs[:15], "甲站随机混淆插入段", *paragraphs[15:]])
    official_preview = "\n\n".join(paragraphs[:3])
    consensus = [{
        "sourceId": "selected",
        "supportingSourceIds": ["peer_a", "peer_b"],
        "supportCount": 2,
    }]

    def candidates() -> list[dict[str, Any]]:
        return [
            {"source_id": "selected", "content": selected, "alignment_json": {}},
            {"source_id": "peer_a", "content": clean, "alignment_json": {}},
            {"source_id": "peer_b", "content": clean, "alignment_json": {}},
        ]

    processor._save_source_snapshot(
        aggregate_book_id="book:consensus",
        chapter_index=1,
        source_id="selected",
        source_book_id="selected:book",
        source_chapter_id="selected:chapter",
        title="第一章",
        raw_content=selected,
        classification="captured",
    )
    accepted = candidates()
    result = processor._apply_line_consensus_purification(
        selected_candidate=accepted[0],
        accepted_candidates=accepted,
        consensus=consensus,
        official_preview=official_preview,
        official_word_count=len(clean.replace("\n", "").replace(" ", "")),
        primary_source_id="official_src",
        chapter_title="第一章",
        aggregate_book_id="book:consensus",
        chapter_index=1,
    )

    assert result["content"] == clean
    audit = result["alignment_json"]["lineConsensus"]
    assert audit["applied"] is True
    assert audit["revalidation"]["passed"] is True
    with sqlite3.connect(db_path) as conn:
        raw_content, clean_content = conn.execute(
            """SELECT raw_content, clean_content FROM aggregate_source_snapshots
               WHERE aggregate_book_id = ? AND chapter_index = ? AND source_id = ?""",
            ("book:consensus", 1, "selected"),
        ).fetchone()
    assert "甲站随机混淆插入段" in raw_content
    assert "甲站随机混淆插入段" in clean_content

    accepted = candidates()
    rollback = processor._apply_line_consensus_purification(
        selected_candidate=accepted[0],
        accepted_candidates=accepted,
        consensus=consensus,
        official_preview=official_preview,
        official_word_count=len(selected.replace("\n", "").replace(" ", "")),
        primary_source_id="official_src",
        chapter_title="第一章",
        aggregate_book_id="book:consensus",
        chapter_index=1,
    )
    rollback_audit = rollback["alignment_json"]["lineConsensus"]
    assert rollback["content"] == selected
    assert rollback_audit["applied"] is False
    assert rollback_audit["rollback"] is True
    assert rollback_audit["reason"] == "official_revalidation_failed"
    assert rollback_audit["proposedRemovedLines"][0]["content"] == "甲站随机混淆插入段"

    preview_selected = "\n\n".join([
        paragraphs[0],
        "甲站随机混淆插入段",
        *paragraphs[1:],
    ])
    preview_candidates = [
        {"source_id": "selected", "content": preview_selected, "alignment_json": {}},
        {"source_id": "peer_a", "content": clean, "alignment_json": {}},
        {"source_id": "peer_b", "content": clean, "alignment_json": {}},
    ]
    overlap = processor._apply_line_consensus_purification(
        selected_candidate=preview_candidates[0],
        accepted_candidates=preview_candidates,
        consensus=consensus,
        official_preview="\n\n".join(preview_selected.split("\n\n")[:4]),
        official_word_count=len(clean.replace("\n", "").replace(" ", "")),
        primary_source_id="official_src",
        chapter_title="第一章",
        aggregate_book_id="book:consensus",
        chapter_index=1,
    )
    overlap_audit = overlap["alignment_json"]["lineConsensus"]
    assert overlap["content"] == preview_selected
    assert overlap_audit["rollback"] is True
    assert overlap_audit["revalidation"]["officialPreviewOverlap"] is True

    accepted = candidates()
    untrusted = processor._apply_line_consensus_purification(
        selected_candidate=accepted[0],
        accepted_candidates=accepted,
        consensus=consensus,
        official_preview=official_preview,
        official_word_count=len(clean.replace("\n", "").replace(" ", "")),
        primary_source_id="peer_a",
        chapter_title="第一章",
        aggregate_book_id="book:consensus",
        chapter_index=1,
    )
    untrusted_audit = untrusted["alignment_json"]["lineConsensus"]
    assert untrusted["content"] == selected
    assert untrusted_audit["rollback"] is True
    assert untrusted_audit["revalidation"]["officialAnchorTrusted"] is False


def test_line_consensus_preserves_different_two_source_watermarks():
    paragraphs = [f"第{i}段正文内容足够长，确保段落对齐稳定。" for i in range(1, 13)]
    selected = "\n\n".join([*paragraphs[:6], "甲站未知插入标记", *paragraphs[6:]])
    peer = "\n\n".join([*paragraphs[:6], "乙站完全不同的插入标记", *paragraphs[6:]])

    cleaned, audit = purify_by_line_consensus(
        selected,
        [
            {"source_id": "selected", "content": selected},
            {"source_id": "peer", "content": peer},
        ],
        selected_source_id="selected",
        chapter_title="第一章",
    )

    assert cleaned == selected
    assert audit["sourceCount"] == 2
    assert audit["applied"] is False
    assert audit["reason"] == "insufficient_sources"
    assert audit["removedLines"] == []


def test_line_consensus_requires_two_peers_to_support_both_anchors():
    paragraphs = [f"第{i}段正文内容足够长，确保段落对齐稳定。" for i in range(1, 21)]
    selected = "\n\n".join([*paragraphs[:10], "仅主源存在的额外段", *paragraphs[10:]])
    peer_a = "\n\n".join(paragraphs)
    unrelated = "\n\n".join(f"无关段落{i}完全不能形成正文锚点。" for i in range(1, 21))

    cleaned, audit = purify_by_line_consensus(
        selected,
        [
            {"source_id": "selected", "content": selected},
            {"source_id": "peer_a", "content": peer_a},
            {"source_id": "peer_b", "content": unrelated},
        ],
        selected_source_id="selected",
        chapter_title="第一章",
    )

    assert cleaned == selected
    assert audit["applied"] is False
    assert audit["reason"] == "no_removable_segments"


def test_line_consensus_preserves_blocks_longer_than_three_paragraphs():
    paragraphs = [f"第{i}段正文内容足够长，确保段落对齐稳定。" for i in range(1, 21)]
    extras = [f"额外差异段{i}" for i in range(1, 5)]
    selected = "\n\n".join([*paragraphs[:10], *extras, *paragraphs[10:]])
    peer = "\n\n".join(paragraphs)

    cleaned, audit = purify_by_line_consensus(
        selected,
        [
            {"source_id": "selected", "content": selected},
            {"source_id": "peer_a", "content": peer},
            {"source_id": "peer_b", "content": peer},
        ],
        selected_source_id="selected",
        chapter_title="第一章",
    )

    assert cleaned == selected
    assert audit["removedCount"] == 0
    assert audit["reason"] == "no_removable_segments"


def test_line_consensus_preserves_span_merged_unknown_content():
    selected = "第一段这是足够长的正文内容。\n\n6=9+\n\n第二段这是足够长的正文内容。"
    peer = "第一段这是足够长的正文内容。\n\n第二段这是足够长的正文内容。"

    cleaned, audit = purify_by_line_consensus(
        selected,
        [
            {"source_id": "selected", "content": selected},
            {"source_id": "peer_a", "content": peer},
            {"source_id": "peer_b", "content": peer},
        ],
        selected_source_id="selected",
        chapter_title="第一章",
    )

    assert "6=9+" in cleaned
    assert "第二段这是足够长的正文内容。" in cleaned
    assert audit["removedLines"] == []


def test_line_consensus_preserves_unverified_minority_prose():
    selected = "第一段真实正文。\n\n仅此来源存在的叙事补充。\n\n第二段真实正文。"
    peer = "第一段真实正文。\n\n第二段真实正文。"

    cleaned, audit = purify_by_line_consensus(
        selected,
        [
            {"source_id": "selected", "content": selected},
            {"source_id": "peer_a", "content": peer},
            {"source_id": "peer_b", "content": peer},
        ],
        selected_source_id="selected",
        chapter_title="第一章",
    )

    assert cleaned == selected
    assert audit["removedCount"] == 0
    assert audit["reason"] == "no_removable_segments"


def test_line_consensus_rejects_cleanup_over_two_percent():
    paragraphs = [f"第{i}段正文内容足够长，确保段落对齐稳定。" for i in range(1, 21)]
    extra = "这一整段来源独有内容很长，超过正文自动删除比例限制。" * 3
    selected = "\n\n".join([*paragraphs[:10], extra, *paragraphs[10:]])
    peer = "\n\n".join(paragraphs)

    cleaned, audit = purify_by_line_consensus(
        selected,
        [
            {"source_id": "selected", "content": selected},
            {"source_id": "peer_a", "content": peer},
            {"source_id": "peer_b", "content": peer},
        ],
        selected_source_id="selected",
        chapter_title="第一章",
    )

    assert cleaned == selected
    assert audit["applied"] is False
    assert audit["reason"] == "removal_ratio_exceeded"
    assert audit["proposedRemovedCount"] == 1
    assert audit["proposedRemovedLines"][0]["content"] == extra


def test_line_consensus_preserves_all_unverified_content_for_audit():
    watermarks = [
        f"无错版本在读！6=9+书吧首发本小说。{index:02d}-{'x' * 120}"
        for index in range(25)
    ]
    shared_paragraph = "Verified shared body paragraph. " * 300
    selected = "\n\n".join([shared_paragraph, shared_paragraph, *watermarks])
    peer = f"{shared_paragraph}\n\n{shared_paragraph}"

    cleaned, audit = purify_by_line_consensus(
        selected,
        [
            {"source_id": "selected", "content": selected},
            {"source_id": "peer_a", "content": peer},
            {"source_id": "peer_b", "content": peer},
        ],
        selected_source_id="selected",
        chapter_title="第一章",
    )

    assert all(watermark in cleaned for watermark in watermarks)
    assert audit["removedCount"] == 0
    assert audit["suspiciousCount"] == len(watermarks)
    assert audit["removedLines"] == []
    assert len(audit["suspiciousLines"]) == 20


def test_line_consensus_aligns_split_and_merged_paragraphs():
    selected = "第一段正文内容。\n\n第二段正文内容。\n\n第三段正文内容。"
    peers = [
        {"source_id": "selected", "content": selected},
        {"source_id": "merged", "content": "第一段正文内容。第二段正文内容。\n\n第三段正文内容。"},
        {"source_id": "split", "content": selected},
        {
            "source_id": "window_shift",
            "content": "噪声甲\n\n噪声乙\n\n噪声丙\n\n" + selected,
        },
    ]

    cleaned, audit = purify_by_line_consensus(
        selected,
        peers,
        selected_source_id="selected",
        chapter_title="第一章",
    )

    assert cleaned == selected
    assert audit["removedCount"] == 0
    assert audit["suspiciousCount"] == 0


def test_line_consensus_normalizes_traditional_unicode_space_and_punctuation():
    selected = "網際網路　連線正常！\n\n第二段正文。"
    peers = [
        {"source_id": "selected", "content": selected},
        {"source_id": "simplified", "content": "网际网路连线正常\n\n第二段正文"},
        {"source_id": "traditional", "content": "網際網路 連線正常。\n\n第二段正文。"},
    ]

    cleaned, audit = purify_by_line_consensus(
        selected,
        peers,
        selected_source_id="selected",
        chapter_title="第一章",
    )

    assert cleaned == selected
    assert audit["removedCount"] == 0
    assert audit["suspiciousCount"] == 0


def test_line_consensus_keeps_near_identical_mirror_wording():
    selected = "前一段正文内容。\n\n除了西河区边缘的一家开在旧厂房的新型网际网路公司。\n\n后一段正文内容。"
    peer = "前一段正文内容。\n\n除了西河区边缘的一家开在旧厂房的新型互联网公司。\n\n后一段正文内容。"

    cleaned, audit = purify_by_line_consensus(
        selected,
        [
            {"source_id": "selected", "content": selected},
            {"source_id": "peer", "content": peer},
        ],
        selected_source_id="selected",
        chapter_title="第一章",
    )

    assert cleaned == selected
    assert audit["removedCount"] == 0


def test_line_consensus_keeps_short_synonym_mirror_wording():
    selected = "前一段正文内容。\n\n然后，又甩上了一个链接。\n\n后一段正文内容。"
    peer = "前一段正文内容。\n\n然后，又甩上了一个连结。\n\n后一段正文内容。"

    cleaned, audit = purify_by_line_consensus(
        selected,
        [
            {"source_id": "selected", "content": selected},
            {"source_id": "peer", "content": peer},
        ],
        selected_source_id="selected",
        chapter_title="第一章",
    )

    assert cleaned == selected
    assert audit["removedCount"] == 0


@pytest.mark.parametrize("watermark", [
    "记住首发网站域名𝕥𝕨𝕜𝕒𝕟.𝕔𝕠𝕞",
    "本书由𝕥𝕨𝕜𝕒𝕟.𝕔𝕠𝕞全网首发",
    "Wωω ▪TTκan ▪co",
    "wωw ⊙тt kān ⊙￠o",
    "Wωω☢ ttKan☢ CO",
    "☢т tκa n ☢co",
    "щшш ●ttka n ●￠ ○",
    "WWW¤ttKan¤c o",
    "</ins>",
    "</div>",
])
def test_line_consensus_preserves_unknown_obfuscated_content(watermark):
    selected = f"第一段真实正文。\n\n{watermark}\n\n第二段真实正文。"
    peer = "第一段真实正文。\n\n第二段真实正文。"

    cleaned, audit = purify_by_line_consensus(
        selected,
        [
            {"source_id": "selected", "content": selected},
            {"source_id": "peer_a", "content": peer},
            {"source_id": "peer_b", "content": peer},
        ],
        selected_source_id="selected",
        chapter_title="第一章",
    )

    assert watermark in cleaned
    assert audit["removedCount"] == 0
    assert audit["reason"] == "no_removable_segments"


def test_line_consensus_keeps_two_source_difference_without_enough_anchors():
    selected = "第一段真实正文。\n\nGOOGLE搜索TWKAN\n\n第二段真实正文。"

    cleaned, audit = purify_by_line_consensus(
        selected,
        [
            {"source_id": "selected", "content": selected},
            {"source_id": "peer", "content": "第一段真实正文。\n\n第二段真实正文。"},
        ],
        selected_source_id="selected",
        chapter_title="第一章",
    )

    assert cleaned == selected
    assert audit["applied"] is False
    assert audit["reason"] == "insufficient_sources"
    assert audit["removedCount"] == 0


def test_candidate_consensus_can_degrade_to_two_sources_below_ninety_percent(tmp_path, monkeypatch):
    import app.services.aggregate_alignment as alignment

    processor = AggregateProcessor(db_path=tmp_path / "test.db")
    monkeypatch.setattr(alignment, "cross_source_content_similarity", lambda left, right: 0.85)

    selected, consensus = processor._select_consistent_candidate([
        {"source_id": "candidate_a", "content": "正文甲", "alignment_json": {}},
        {"source_id": "candidate_b", "content": "正文乙", "alignment_json": {}},
    ], allow_degraded=True)

    assert selected and selected["source_id"] == "candidate_a"
    assert all(item["supportCount"] == 0 for item in consensus)


def test_stage2_marks_two_valid_sources_as_degraded(tmp_path, monkeypatch):
    import app.services.aggregate_alignment as alignment

    db_path = _setup_db(tmp_path, ai_enabled=False)
    book_id = "book:stage2_two_source_degraded"
    _insert_book(db_path, book_id, aggregate_payload={
        "name": "测试书",
        "author": "作者",
        "sources": [
            {"bookId": "official_src:1", "sourceId": "official_src", "score": 100},
            {"bookId": "candidate_a:1", "sourceId": "candidate_a", "score": 95},
            {"bookId": "candidate_b:1", "sourceId": "candidate_b", "score": 85},
            {"bookId": "slow_browser:1", "sourceId": "slow_browser", "score": 80},
        ],
    })
    ch_id = _insert_chapter(db_path, book_id, index=1)
    preview = "少年站在山巅，望着远方的云海，心中涌起一股莫名的悸动。他知道这一切才刚刚开始，未来路还很长。"
    body_paragraphs = [
        f"第{index}段后续正文内容扩充了很多，确保段落锚点稳定。"
        for index in range(1, 13)
    ]
    candidate_a_content = "\n\n".join([
        preview,
        *body_paragraphs[:6],
        "甲站未知插入标记",
        *body_paragraphs[6:],
    ])
    candidate_b_content = "\n\n".join([
        preview,
        *body_paragraphs[:6],
        "乙站完全不同的插入标记",
        *body_paragraphs[6:],
    ])

    class TwoSourceCatalog(_FakeCatalog):
        async def toc(self, book_id: str) -> dict:
            source_id = book_id.split(":")[0]
            return {"chapters": [{
                "chapterId": encode_chapter_id(source_id, f"https://{source_id}.example/ch1.html"),
                "title": "第1章",
                "index": 1,
            }]}

        async def chapter(self, chapter_id: str) -> dict:
            if chapter_id.startswith("official_src"):
                return {"content": preview, "title": "第1章", "extra": {"previewOnly": True}}
            if chapter_id.startswith("candidate_a"):
                return {"content": candidate_a_content, "title": "第1章"}
            if chapter_id.startswith("candidate_b"):
                return {"content": candidate_b_content, "title": "第1章"}
            if chapter_id.startswith("slow_browser"):
                raise AssertionError("two HTTP candidates must avoid Browser fallback")
            return await super().chapter(chapter_id)

    processor = AggregateProcessor(db_path)
    processor._browser_source_ids = {"slow_browser"}
    monkeypatch.setattr(processor, "_is_official_source", lambda sid: sid == "official_src")
    monkeypatch.setattr(processor, "_discover_third_party_candidates", AsyncMock(return_value=[]))
    monkeypatch.setattr(alignment, "cross_source_content_similarity", lambda left, right: 0.85)
    for source_id, content in (("candidate_a", candidate_a_content), ("candidate_b", candidate_b_content)):
        processor._save_source_snapshot(
            aggregate_book_id=book_id,
            chapter_index=1,
            source_id=source_id,
            source_book_id=f"{source_id}:1",
            source_chapter_id=f"{source_id}:ch1",
            title="第1章",
            raw_content=content,
            classification="captured",
        )

    asyncio.run(processor._process_chapter(TwoSourceCatalog(), _chapter_dict(ch_id, book_id)))

    row = _get_chapter_row(db_path, ch_id)
    assert row["fallbackSourceId"] == "candidate_a"
    assert row["alignment"]["crossSourceConsensusMode"] == "two_source"
    assert row["alignment"]["crossSourceAcceptedCount"] == 2
    assert row["alignment"]["majorityDeletionAllowed"] is False
    assert row["alignment"]["lineConsensus"]["sourceCount"] == 2
    assert row["alignment"]["lineConsensus"]["removedCount"] == 0
    assert "甲站未知插入标记" in row["content"]


def test_stage2_uses_one_valid_candidate_as_explicit_degraded_fallback(tmp_path, monkeypatch):
    """A lone fully validated supplement is usable but cannot enable majority deletion."""
    db_path = _setup_db(tmp_path, ai_enabled=False)
    book_id = "book:stage2_second_source"
    _insert_book(db_path, book_id, aggregate_payload={
        "name": "测试书", "author": "作者",
        "sources": [
            {"bookId": "official_src:1", "sourceId": "official_src", "score": 100, "bookUrl": "https://official.example/book/1"},
            {"bookId": "candidate_a:1", "sourceId": "candidate_a", "score": 95, "bookUrl": "https://candidate-a.example/book/1"},
            {"bookId": "candidate_b:1", "sourceId": "candidate_b", "score": 85, "bookUrl": "https://candidate-b.example/book/1"},
            {"bookId": "slow_browser:1", "sourceId": "slow_browser", "score": 80, "bookUrl": "https://browser.example/book/1"},
        ],
    })
    ch_id = _insert_chapter(db_path, book_id, index=1)

    preview = "少年站在山巅，望着远方的云海，心中涌起一股莫名的悸动。他知道这一切才刚刚开始，未来路还很长。"
    candidate_b_content = ("【B站】少年站在山巅，望着远方的云海，心中涌起一股莫名的悸动。"
                           "他知道这一切才刚刚开始，未来路还很长。后续正文内容扩充了很多。" * 10)
    fetched_candidate_ids: list[str] = []

    class MultiSourceCatalog(_FakeCatalog):
        async def toc(self, book_id: str) -> dict:
            source_id = book_id.split(":")[0]
            return {"chapters": [
                {"chapterId": encode_chapter_id(source_id, f"https://{source_id}.example/ch1.html"), "title": "第1章", "index": 1}
            ]}

        async def chapter(self, chapter_id: str) -> dict:
            if chapter_id.startswith("official_src"):
                return {"content": preview, "title": "第1章", "extra": {"previewOnly": True}}
            fetched_candidate_ids.append(chapter_id)
            if chapter_id.startswith("candidate_a"):
                return {"content": "", "title": "第1章"}
            if chapter_id.startswith("candidate_b"):
                return {"content": candidate_b_content, "title": "第1章"}
            if chapter_id.startswith("slow_browser"):
                raise AssertionError("validated HTTP candidate must avoid Browser fallback")
            return await super().chapter(chapter_id)

    processor = AggregateProcessor(db_path)
    processor._browser_source_ids = {"slow_browser"}
    monkeypatch.setattr(processor, "_is_official_source", lambda sid: sid == "official_src")
    monkeypatch.setattr(processor, "_discover_third_party_candidates", AsyncMock(return_value=[]))
    processor._save_source_snapshot(
        aggregate_book_id=book_id,
        chapter_index=1,
        source_id="candidate_b",
        source_book_id="candidate_b:1",
        source_chapter_id="candidate_b:ch1",
        title="第1章",
        raw_content=candidate_b_content,
        classification="captured",
    )

    asyncio.run(processor._process_chapter(MultiSourceCatalog(), _chapter_dict(ch_id, book_id)))

    row = _get_chapter_row(db_path, ch_id)
    assert row["status"] == "fallback"
    assert row["content"] != ""
    assert row["alignment"]["candidateSourceId"] == "candidate_b"
    assert row["alignment"]["crossSourceConsensusMode"] == "single_source"
    assert row["alignment"]["crossSourceAcceptedCount"] == 1
    assert row["alignment"]["majorityDeletionAllowed"] is False
    assert row["alignment"]["lineConsensus"]["applied"] is False
    assert row["alignment"]["lineConsensus"]["reason"] == "insufficient_sources"
    assert row["previewOnly"] is False
    assert row["fallbackSourceId"] == "candidate_b"
    assert fetched_candidate_ids == []


def test_stage2_uses_precaptured_candidate_after_preview_alignment(tmp_path, monkeypatch):
    """Publishing reads the local candidate snapshot after preview-head validation."""
    db_path = _setup_db(tmp_path, ai_enabled=False)
    book_id = "book:stage2_nearby_index_drift"
    _insert_book(db_path, book_id, aggregate_payload={
        "name": "测试书", "author": "作者",
        "sources": [
            {"bookId": "official_src:1", "sourceId": "official_src", "score": 100, "bookUrl": "https://official.example/book/1"},
            {"bookId": "candidate_src:1", "sourceId": "candidate_src", "score": 80, "bookUrl": "https://candidate.example/book/1"},
        ],
    })
    ch_id = _insert_chapter(db_path, book_id, index=1)

    preview = "少年站在山巅，望着远方的云海，心中涌起一股莫名的悸动。他知道这一切才刚刚开始，未来路还很长。"
    matched_candidate = ("【候选源】" + preview + "后续正文内容扩充了很多。" * 20)

    class DriftCatalog(_FakeCatalog):
        async def toc(self, book_id: str) -> dict:
            source_id = book_id.split(":")[0]
            if source_id == "candidate_src":
                return {"chapters": [
                    {"chapterId": encode_chapter_id("candidate_src", "https://candidate.example/wrong.html"), "title": "山风起时", "index": 1},
                    {"chapterId": encode_chapter_id("candidate_src", "https://candidate.example/right.html"), "title": "云海翻腾", "index": 2},
                    {"chapterId": encode_chapter_id("candidate_src", "https://candidate.example/other.html"), "title": "夜雨将至", "index": 3},
                ]}
            return await super().toc(book_id)

        async def chapter(self, chapter_id: str) -> dict:
            _, chapter_url = decode_chapter_id(chapter_id)
            if chapter_url.endswith("wrong.html"):
                return {"content": "完全不相关的错误正文。" * 30, "title": "山风起时"}
            if chapter_url.endswith("right.html"):
                return {"content": matched_candidate, "title": "云海翻腾"}
            if chapter_url.endswith("other.html"):
                return {"content": "另一段错误正文。" * 30, "title": "夜雨将至"}
            return await super().chapter(chapter_id)

    processor = AggregateProcessor(db_path)
    monkeypatch.setattr(processor, "_is_official_source", lambda sid: sid == "official_src")
    processor._save_source_snapshot(
        aggregate_book_id=book_id,
        chapter_index=1,
        source_id="candidate_src",
        source_book_id="candidate_src:1",
        source_chapter_id=encode_chapter_id("candidate_src", "https://candidate.example/right.html"),
        title="第1章",
        raw_content=matched_candidate,
        classification="captured",
    )

    asyncio.run(processor._process_chapter(DriftCatalog(official_content=preview, official_extra={"previewOnly": True}), _chapter_dict(ch_id, book_id)))

    row = _get_chapter_row(db_path, ch_id)
    assert row["status"] == "fallback"
    assert row["alignment"]["candidateSourceId"] == "candidate_src"
    assert row["alignment"]["crossSourceConsensusMode"] == "single_source"
    assert row["alignment"]["majorityDeletionAllowed"] is False
    assert row["previewOnly"] is False
    assert row["fallbackSourceId"] == "candidate_src"
    assert preview in row["content"]


def test_stage2_rejects_candidate_that_is_not_longer_than_official_preview(tmp_path, monkeypatch):
    """A candidate that is still shorter than the official preview should not replace the official preview."""
    db_path = _setup_db(tmp_path, ai_enabled=False)
    book_id = "book:stage2_shorter_candidate"
    _insert_book(db_path, book_id, aggregate_payload={
        "name": "测试书", "author": "作者",
        "sources": [
            {"bookId": "official_src:1", "sourceId": "official_src", "score": 100, "bookUrl": "https://official.example/book/1"},
            {"bookId": "candidate_src:1", "sourceId": "candidate_src", "score": 80, "bookUrl": "https://candidate.example/book/1"},
        ],
    })
    ch_id = _insert_chapter(db_path, book_id, index=1)

    official_preview = ("少年站在山巅，望着远方的云海，心中涌起一股莫名的悸动。"
                        "他知道这一切才刚刚开始，未来路还很长。") * 3
    shorter_candidate = official_preview[: len(official_preview) - 40]

    class PreviewVsShorterCandidateCatalog(_FakeCatalog):
        async def toc(self, book_id: str) -> dict:
            source_id = book_id.split(":")[0]
            if source_id == "candidate_src":
                return {"chapters": [
                    {"chapterId": encode_chapter_id("candidate_src", "https://candidate.example/ch1.html"), "title": "第1章", "index": 1}
                ]}
            return await super().toc(book_id)

        async def chapter(self, chapter_id: str) -> dict:
            if chapter_id.startswith("official_src"):
                return {
                    "content": official_preview,
                    "title": "第1章",
                    "extra": {"previewOnly": True},
                }
            if chapter_id.startswith("candidate_src"):
                return {"content": shorter_candidate, "title": "第1章"}
            return await super().chapter(chapter_id)

    processor = AggregateProcessor(db_path)
    monkeypatch.setattr(processor, "_is_official_source", lambda sid: sid == "official_src")

    result = asyncio.run(processor._process_chapter(PreviewVsShorterCandidateCatalog(), _chapter_dict(ch_id, book_id)))

    row = _get_chapter_row(db_path, ch_id)
    assert result.get("fallback") is True
    assert row["status"] == "fallback"
    assert row["previewOnly"] == 1
    assert row["fallbackSourceId"] == "official_src"
    assert row["alignment"]["selectedContentSource"] == "preview_fallback"
    assert official_preview[:80] in row["content"]


def test_stage2_falls_back_to_official_preview_when_candidates_fail(tmp_path, monkeypatch):
    """When every candidate source fails, Stage 2 should still keep the official preview as a readable fallback."""
    db_path = _setup_db(tmp_path, ai_enabled=False)
    book_id = "book:stage2_wait"
    _insert_book(db_path, book_id, aggregate_payload={
        "name": "测试书", "author": "作者",
        "sources": [
            {"bookId": "official_src:1", "sourceId": "official_src", "score": 100, "bookUrl": "https://official.example/book/1"},
            {"bookId": "candidate_a:1", "sourceId": "candidate_a", "score": 95, "bookUrl": "https://candidate-a.example/book/1"},
            {"bookId": "candidate_b:1", "sourceId": "candidate_b", "score": 85, "bookUrl": "https://candidate-b.example/book/1"},
        ],
    })
    ch_id = _insert_chapter(db_path, book_id, index=1)

    preview = "少年站在山巅，望着远方的云海，心中涌起一股莫名的悸动。他知道这一切才刚刚开始。"

    class MultiSourceCatalog(_FakeCatalog):
        async def toc(self, book_id: str) -> dict:
            source_id = book_id.split(":")[0]
            return {"chapters": [
                {"chapterId": encode_chapter_id(source_id, f"https://{source_id}.example/ch1.html"), "title": "第1章", "index": 1}
            ]}

        async def chapter(self, chapter_id: str) -> dict:
            if chapter_id.startswith("official_src"):
                return {"content": preview, "title": "第1章"}
            if chapter_id.startswith("candidate_a"):
                return {"content": "", "title": "第1章"}
            if chapter_id.startswith("candidate_b"):
                return {"content": "这是一段很短的无效内容。", "title": "第1章"}
            return await super().chapter(chapter_id)

    processor = AggregateProcessor(db_path)
    monkeypatch.setattr(processor, "_is_official_source", lambda sid: sid == "official_src")

    result = asyncio.run(processor._process_chapter(MultiSourceCatalog(), _chapter_dict(ch_id, book_id)))

    row = _get_chapter_row(db_path, ch_id)
    assert result["success"] is True
    assert result.get("fallback") is True
    assert row["status"] == "fallback"
    assert row["previewOnly"] == 1
    assert preview in row["content"]


def test_refresh_shared_book_state_uses_configured_min_readable_threshold(tmp_path):
    db_path = _setup_db(tmp_path, ai_enabled=False)
    book_id = "book:visibility_threshold"
    _insert_book(db_path, book_id)
    for index in range(1, 71):
        _insert_chapter(db_path, book_id, index=index, status="processed")

    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            UPDATE aggregate_book_tasks
            SET total_chapters = 200,
                start_chapter_index = 1,
                processed_chapters = 70,
                visible_processed_chapters = 0,
                search_visibility_status = 'hidden'
            WHERE aggregate_book_id = ?
            """,
            (book_id,),
        )
        conn.commit()

    config_path = tmp_path / "config" / "app_config.json"
    config_data = json.loads(config_path.read_text(encoding="utf-8"))
    config_data["aggregate"]["contentWorkflow"]["minReadableChaptersForDiscovery"] = 80
    config_path.write_text(json.dumps(config_data, ensure_ascii=False), encoding="utf-8")

    processor = AggregateProcessor(db_path)
    processor._refresh_shared_book_state(book_id)

    with sqlite3.connect(db_path) as conn:
        refreshed = conn.execute(
            """
            SELECT visible_processed_chapters, search_visibility_status
            FROM aggregate_book_tasks
            WHERE aggregate_book_id = ?
            """,
            (book_id,),
        ).fetchone()

    assert refreshed[0] == 70
    assert refreshed[1] == "hidden"


class TestSharedBookProcessLoggerTailStream:
    """Tail -f style log streaming for the subscription processing panel."""

    @pytest.mark.asyncio
    async def test_tail_stream_yields_appended_records(self, tmp_path):
        from app.services.shared_book_storage import SharedBookStorage
        from app.services.shared_book_runtime import SharedBookProcessLogger

        storage = SharedBookStorage(root=tmp_path / "library")
        logger = SharedBookProcessLogger(storage)
        book_name = "测试日志书"
        author = "测试作者"

        records = []
        tail_task = asyncio.create_task(
            self._collect(logger.tail_stream(book_name=book_name, author=author, poll_interval_seconds=0.05), records)
        )

        await asyncio.sleep(0.02)
        logger.append(book_name=book_name, author=author, event="chapter_write", book_id="b1", chapter_index=1, stage="stage1", payload={"title": "第一章"})
        logger.append(book_name=book_name, author=author, event="chapter_error", book_id="b1", chapter_index=2, stage="stage1", error_code="E1", error_message="boom")

        await asyncio.sleep(0.1)
        tail_task.cancel()
        try:
            await tail_task
        except asyncio.CancelledError:
            pass

        assert len(records) >= 2
        assert records[0]["event"] == "chapter_write"
        assert records[0]["chapterIndex"] == 1
        assert records[1]["event"] == "chapter_error"
        assert records[1]["errorCode"] == "E1"

    async def _collect(self, gen, out):
        async for record in gen:
            out.append(record)


# ── phase 1 (0.4.8): identity guards, rebuild isolation, read-only audit ─────


def _insert_chapter_row(
    db_path,
    book_id,
    *,
    chapter_id,
    chapter_index,
    source_chapter_id,
    title=None,
    status="pending",
    manual_supplement=0,
):
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """INSERT OR REPLACE INTO aggregate_chapter_tasks
               (chapter_id, aggregate_book_id, source_chapter_id, chapter_index, title, status,
                manual_supplement, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, datetime('now'), datetime('now'))""",
            (
                chapter_id,
                book_id,
                source_chapter_id,
                chapter_index,
                title or f"第{chapter_index}章",
                status,
                int(manual_supplement),
            ),
        )
        conn.commit()
    return chapter_id


def _db_and_library_digest(db_path: Path) -> dict[str, str]:
    import hashlib

    digests: dict[str, str] = {}
    candidates = [db_path, db_path.with_name(db_path.name + "-wal")]
    library_root = db_path.parent / "library"
    if library_root.exists():
        candidates.extend(sorted(path for path in library_root.rglob("*") if path.is_file()))
    for path in candidates:
        if not path.is_file():
            continue
        digests[str(path.relative_to(db_path.parent))] = hashlib.sha256(
            path.read_bytes()
        ).hexdigest()
    return digests


def test_position_conflict_is_isolated_from_healthy_siblings(tmp_path):
    db_path = _setup_db(tmp_path, ai_enabled=False)
    book_id = "book:position_conflict"
    _insert_book(db_path, book_id)
    first = _insert_chapter_row(
        db_path,
        book_id,
        chapter_id=f"{book_id}:a",
        chapter_index=1,
        source_chapter_id="official_src:ch1a",
    )
    _insert_chapter_row(
        db_path,
        book_id,
        chapter_id=f"{book_id}:b",
        chapter_index=1,
        source_chapter_id="official_src:ch1b",
    )
    healthy = _insert_chapter_row(
        db_path,
        book_id,
        chapter_id=f"{book_id}:c",
        chapter_index=2,
        source_chapter_id="official_src:ch2",
    )
    processor = AggregateProcessor(db_path)

    precheck = processor._validate_target_chapter_identity(
        aggregate_book_id=book_id,
        chapter_id=first,
        chapter_index=1,
        source_chapter_id="official_src:ch1a",
    )
    assert precheck["ok"] is False
    assert precheck["reason"] == "position_conflict"

    blocked = processor._write_chapter_result(
        chapter_id=first,
        aggregate_book_id=book_id,
        title="第1章",
        chapter_index=1,
        status="processed",
        content="冲突位置不应被写入。" * 40,
        alignment_json={},
        source_chapter_id="official_src:ch1a",
    )
    assert blocked["written"] is False
    assert blocked["reason"] == "identity_conflict"
    assert _get_chapter_row(db_path, first)["status"] == "pending"

    written = processor._write_chapter_result(
        chapter_id=healthy,
        aggregate_book_id=book_id,
        title="第2章",
        chapter_index=2,
        status="processed",
        content="正常兄弟章应当照常写入。" * 40,
        alignment_json={},
        source_chapter_id="official_src:ch2",
    )
    assert written["written"] is True
    assert written["sourceChapterId"] == "official_src:ch2"
    healthy_row = _get_chapter_row(db_path, healthy)
    assert healthy_row["status"] == "processed"
    assert "正常兄弟章" in healthy_row["content"]


def test_same_source_other_book_snapshot_is_never_reused_in_place(tmp_path):
    db_path = _setup_db(tmp_path, ai_enabled=False)
    book_id = "book:source_switch"
    payload = {
        "name": "测试书",
        "author": "作者",
        "primarySourceId": "official_src",
        "sources": [
            {"sourceId": "official_src", "bookId": "official_src:1"},
            {"sourceId": "candidate_src", "bookId": "candidate_src:new", "score": 80},
        ],
    }
    _insert_book(db_path, book_id, aggregate_payload=payload)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """INSERT INTO aggregate_book_sources
               (aggregate_book_id, source_id, source_book_id, role, enabled)
               VALUES (?, 'candidate_src', 'candidate_src:new', 'candidate', 1)""",
            (book_id,),
        )
        conn.commit()
    processor = AggregateProcessor(db_path)
    processor._save_source_snapshot(
        aggregate_book_id=book_id,
        chapter_index=1,
        source_id="candidate_src",
        source_book_id="candidate_src:old",
        source_chapter_id="candidate_src:old:ch1",
        title="第1章",
        raw_content="这是旧来源书的完整正文，不能被新映射复用。" * 40,
        classification="captured",
    )

    selected = processor._try_snapshot_candidate_content(
        chapter={
            "aggregateBookId": book_id,
            "chapterIndex": 1,
            "title": "第1章",
        },
        payload=payload,
        primary_source_id="official_src",
        official_word_count=1200,
    )

    assert selected is not None
    assert not selected.get("content")
    assert selected.get("all_sources_failed") is True
    with sqlite3.connect(db_path) as conn:
        stored = conn.execute(
            """SELECT source_book_id, clean_content FROM aggregate_source_snapshots
               WHERE aggregate_book_id = ? AND source_id = 'candidate_src'""",
            (book_id,),
        ).fetchone()
    assert stored[0] == "candidate_src:old"
    assert "旧来源书" in stored[1]


def test_rebuild_preserves_manual_and_skips_conflicted_positions(tmp_path, monkeypatch):
    db_path = _setup_db(tmp_path, ai_enabled=False)
    book_id = "book:rebuild_guards"
    _insert_book(db_path, book_id)
    manual = _insert_chapter_row(
        db_path,
        book_id,
        chapter_id=f"{book_id}:manual",
        chapter_index=1,
        source_chapter_id="official_src:ch1",
        manual_supplement=1,
    )
    _insert_chapter_row(
        db_path,
        book_id,
        chapter_id=f"{book_id}:conflict-a",
        chapter_index=2,
        source_chapter_id="official_src:ch2a",
    )
    _insert_chapter_row(
        db_path,
        book_id,
        chapter_id=f"{book_id}:conflict-b",
        chapter_index=2,
        source_chapter_id="official_src:ch2b",
    )
    processor = AggregateProcessor(db_path)
    processor._save_source_snapshot(
        aggregate_book_id=book_id,
        chapter_index=1,
        source_id="official_src",
        source_book_id="official_src:1",
        source_chapter_id="official_src:ch1",
        title="第1章",
        raw_content="人工补写的内容不应被本地重建覆盖。" * 40,
        classification="full",
    )
    monkeypatch.setattr(
        processor,
        "_try_snapshot_candidate_content",
        lambda **_kwargs: None,
    )

    result = processor.rebuild_book_from_snapshots(book_id)

    assert result["rebuilt"] is True
    assert result["networkAccessed"] is False
    assert result["preservedManualChapters"] >= 1
    assert result["skippedConflictChapters"] >= 1
    manual_row = _get_chapter_row(db_path, manual)
    assert manual_row["status"] == "pending"
    with sqlite3.connect(db_path) as conn:
        manual_flag = conn.execute(
            "SELECT manual_supplement FROM aggregate_chapter_tasks WHERE chapter_id = ?",
            (manual,),
        ).fetchone()
    assert manual_flag == (1,)


def test_write_after_pause_is_blocked_and_manual_admin_write_still_allowed(tmp_path):
    db_path = _setup_db(tmp_path, ai_enabled=False)
    book_id = "book:late_write"
    _insert_book(db_path, book_id)
    chapter_id = _insert_chapter(db_path, book_id)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "UPDATE aggregate_book_tasks SET status = 'paused' WHERE aggregate_book_id = ?",
            (book_id,),
        )
        conn.commit()
    processor = AggregateProcessor(db_path)

    blocked = processor._write_chapter_result(
        chapter_id=chapter_id,
        aggregate_book_id=book_id,
        title="第1章",
        chapter_index=1,
        status="processed",
        content="暂停后迟到的结果不得写入。" * 40,
        alignment_json={},
        source_chapter_id="official_src:ch1",
    )
    assert blocked["written"] is False
    assert blocked["reason"] == "book_inactive"
    row = _get_chapter_row(db_path, chapter_id)
    assert row["status"] == "pending"
    assert row["contentFilePath"] == ""
    with sqlite3.connect(db_path) as conn:
        status = conn.execute(
            "SELECT status FROM aggregate_book_tasks WHERE aggregate_book_id = ?",
            (book_id,),
        ).fetchone()[0]
    assert status == "paused"

    allowed = processor._write_chapter_result(
        chapter_id=chapter_id,
        aggregate_book_id=book_id,
        title="第1章",
        chapter_index=1,
        status="processed",
        content="管理员人工采纳仍应生效。" * 40,
        alignment_json={},
        source_chapter_id="official_src:ch1",
        allow_overwrite_manual=True,
        enforce_active_book=False,
    )
    assert allowed["written"] is True
    assert "管理员人工采纳" in _get_chapter_row(db_path, chapter_id)["content"]


def test_written_chapter_records_real_source_chapter_identity(tmp_path):
    db_path = _setup_db(tmp_path, ai_enabled=False)
    book_id = "book:identity_index"
    _insert_book(db_path, book_id)
    chapter_id = _insert_chapter(db_path, book_id)
    processor = AggregateProcessor(db_path)

    result = processor._write_chapter_result(
        chapter_id=chapter_id,
        aggregate_book_id=book_id,
        title="第1章",
        chapter_index=1,
        status="processed",
        content="正文身份需要写进索引与追踪。" * 40,
        alignment_json={"selectedContentSource": "official"},
        source_chapter_id="official_src:ch1",
    )

    assert result["written"] is True
    assert result["sourceChapterId"] == "official_src:ch1"
    book_dir = db_path.parent / "library" / "测试书_作者"
    index_payload = json.loads((book_dir / "chapter_index.json").read_text(encoding="utf-8"))
    entry = index_payload["chapters"][0]
    assert entry["sourceChapterId"] == "official_src:ch1"
    chapter_path = book_dir / entry["file"]
    trace = SharedBookStorage().parse_trace_block(chapter_path.read_text(encoding="utf-8"))
    assert trace["primarySource"]["chapterId"] == "official_src:ch1"


def test_audit_aggregate_book_is_repeatable_and_read_only(tmp_path):
    from app.services.aggregation_audit import audit_aggregate_book

    db_path = _setup_db(tmp_path, ai_enabled=False)
    book_id = "book:audit_readonly"
    _insert_book(db_path, book_id)
    _insert_chapter_row(
        db_path,
        book_id,
        chapter_id=f"{book_id}:a",
        chapter_index=1,
        source_chapter_id="official_src:ch1a",
    )
    _insert_chapter_row(
        db_path,
        book_id,
        chapter_id=f"{book_id}:b",
        chapter_index=1,
        source_chapter_id="official_src:ch1b",
    )
    _insert_chapter_row(
        db_path,
        book_id,
        chapter_id=f"{book_id}:synthetic",
        chapter_index=3,
        source_chapter_id=f"{book_id}:3",
    )
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """INSERT INTO aggregate_book_sources
               (aggregate_book_id, source_id, source_book_id, role, enabled)
               VALUES (?, 'candidate_src', 'candidate_src:1', 'candidate', 1)""",
            (book_id,),
        )
        conn.commit()

    before = _db_and_library_digest(db_path)
    first = audit_aggregate_book(
        book_id,
        db_path=db_path,
        storage_root=tmp_path / "library",
    )
    second = audit_aggregate_book(
        book_id,
        db_path=db_path,
        storage_root=tmp_path / "library",
    )
    after = _db_and_library_digest(db_path)

    assert before == after
    assert first["readOnly"] is True
    assert first["found"] is True
    assert {item["chapterIndex"] for item in first["positionConflicts"]} == {1}
    assert [item["chapterId"] for item in first["syntheticSourceChapterIds"]] == [
        f"{book_id}:synthetic"
    ]
    assert {item["sourceId"] for item in first["mappingsWithoutSnapshot"]} == {
        "candidate_src"
    }
    for payload in (first, second):
        payload.pop("checkedAt", None)
    assert first == second

# ── local aggregation (0.5.0 / phase 3.1) ───────────────────────────────────

_PREVIEW_SENTENCES = (
    "雨落在青石板上，像有人在屋檐下轻轻敲着一面旧鼓。",
    "少年提着一盏将熄的灯，沿着巷子往城门的方向走。",
    "他回头看了一眼那扇没有灯的木门，终于没有停下脚步。",
    "城外的风比记忆里更冷，吹得灯芯一阵一阵地发颤。",
    "他把灯举高了些，让那点光落在自己脚下的泥水里。",
)
LOCAL_PREVIEW = "".join(_PREVIEW_SENTENCES)
LOCAL_WORD_COUNT = 600
_VARIANT_BODIES = {
    "a": "他数着脚下的石阶，一级一级，像数着这些年欠下的债。",
    "b": "远处传来更鼓的声音，一下又一下，把夜色敲得更深。",
    "c": "她站在桥头没有说话，只把伞往他那边挪了半寸。",
}


def _repeat_to(text: str, length: int) -> str:
    out = text
    while len(out) < length:
        out += text
    return out[:length]


def _candidate_body(variant: str) -> str:
    """Official preview + a variant tail: passes alignment, gate and length."""
    return LOCAL_PREVIEW + "\n" + _repeat_to(_VARIANT_BODIES[variant], 480)


def _local_candidate(source_id: str, variant: str, *, complete: bool = True):
    import hashlib

    from app.services.local_aggregator import LocalSourceCandidate

    content = _candidate_body(variant)
    return LocalSourceCandidate(
        source_id=source_id,
        source_book_id=f"{source_id}:book",
        source_chapter_id=f"{source_id}:ch1",
        version_id=f"version-{source_id}",
        title="第1章 雨夜",
        content=content,
        content_hash=hashlib.sha256(content.encode("utf-8")).hexdigest(),
        raw_content_hash="",
        is_complete=complete,
        quality_flag="full" if complete else "preview",
        content_length=len(content),
        observed_at="",
        origin="local_version",
    )


def _local_manifest(**overrides):
    from app.services.local_aggregator import LocalChapterManifest

    base: dict[str, Any] = {
        "aggregate_book_id": "book:local",
        "target_chapter_id": "book:local:ch1",
        "chapter_index": 1,
        "target_title": "第1章 雨夜",
        "primary_source_id": "official_src",
        "primary_source_chapter_id": "official_src:ch1",
        "book_name": "测试书",
        "book_author": "作者",
        "official_word_count": LOCAL_WORD_COUNT,
        "official_preview": LOCAL_PREVIEW,
        "input_fingerprint": "fp-local-test",
    }
    base.update(overrides)
    return LocalChapterManifest(**base)


def _local_aggregator(db_path):
    from app.services.local_aggregator import LocalAggregator

    processor = AggregateProcessor(db_path)
    return processor, LocalAggregator(processor)


def _enable_book_sources(db_path, book_id, pairs):
    with sqlite3.connect(db_path) as conn:
        for source_id, source_book_id, role in pairs:
            conn.execute(
                """INSERT INTO aggregate_book_sources
                   (aggregate_book_id, source_id, source_book_id, role, enabled)
                   VALUES (?, ?, ?, ?, 1)""",
                (book_id, source_id, source_book_id, role),
            )
        conn.commit()


def _set_chapter_word_count(db_path, chapter_id, word_count):
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "UPDATE aggregate_chapter_tasks SET source_word_count = ? WHERE chapter_id = ?",
            (int(word_count), chapter_id),
        )
        conn.commit()


def _seed_source_version(
    tmp_path,
    db_path,
    *,
    book_id,
    source_id,
    source_book_id,
    source_chapter_id,
    content,
    is_complete=True,
):
    import hashlib

    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
    version_id = hashlib.sha256(
        f"{book_id}|{source_id}|{source_book_id}|{source_chapter_id}|{digest}".encode("utf-8")
    ).hexdigest()[:32]
    path = tmp_path / "versions" / f"{source_id}_{version_id}.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """INSERT OR REPLACE INTO source_chapter_versions
               (version_id, aggregate_book_id, source_id, source_book_id, source_chapter_id,
                raw_content_hash, clean_content_hash, content_path, parser_version,
                pagination_end_reason, is_complete, quality_flag, content_length,
                first_seen_at, last_seen_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'local-test', 'complete', ?, ?, ?,
                       datetime('now'), datetime('now'))""",
            (
                version_id,
                book_id,
                source_id,
                source_book_id,
                source_chapter_id,
                digest,
                digest,
                str(path),
                1 if is_complete else 0,
                "ok" if is_complete else "preview",
                len(content),
            ),
        )
        conn.commit()
    return version_id


def _bind_source_chapter(
    db_path,
    *,
    book_id,
    target_chapter_id,
    source_id,
    source_book_id,
    source_chapter_id,
    version_id,
    pending_generation=1,
):
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """INSERT OR REPLACE INTO target_chapter_bindings
               (aggregate_book_id, target_chapter_id, source_id, source_book_id,
                source_chapter_id, source_version_id, anchor_version, match_basis,
                confidence, policy_version, pending_generation, processed_generation,
                status, reject_reason, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, '', 'local_test', 1.0, 'local-aggregation-v1',
                       ?, 0, 'bound', '', datetime('now'))""",
            (
                book_id,
                target_chapter_id,
                source_id,
                source_book_id,
                source_chapter_id,
                version_id,
                int(pending_generation),
            ),
        )
        conn.commit()


def test_local_aggregator_module_has_no_network_or_catalog_imports():
    import ast

    module_path = (
        Path(__file__).resolve().parents[2]
        / "backend"
        / "app"
        / "services"
        / "local_aggregator.py"
    )
    tree = ast.parse(module_path.read_text(encoding="utf-8"))
    imported_modules: set[str] = set()
    imported_names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported_modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                imported_modules.add(node.module)
            imported_names.update(alias.name for alias in node.names)

    forbidden_modules = (
        "httpx",
        "aiohttp",
        "requests",
        "urllib",
        "book_catalog",
        "plugin_scheduler",
    )
    for module in imported_modules:
        lowered = module.lower()
        assert not any(token in lowered for token in forbidden_modules), module
        assert lowered != "app.services.catalog", module
    assert not imported_names & {"BookCatalog", "Catalog", "PluginScheduler"}


@pytest.mark.asyncio
async def test_strip_embedded_author_say_is_local_only_and_reverts_overstrip(
    tmp_path, monkeypatch
):
    from app.services.reading_reviews import chapter_review_cache

    db_path = _setup_db(tmp_path, ai_enabled=False)
    processor = AggregateProcessor(db_path)

    class _FailingCatalog:
        calls = 0

        async def chapter_reviews(self, chapter_id: str):
            type(self).calls += 1
            raise AssertionError("local aggregation must not fetch reviews")

    content = "雨落在青石板上，少年提灯出城。" * 30
    chapter = {"sourceChapterId": "official_src:ch-remote", "title": "第9章"}
    cached_key = chapter["sourceChapterId"]
    chapter_review_cache._items.pop(cached_key, None)
    try:
        local_only = await processor._strip_embedded_author_say(
            catalog=_FailingCatalog(),
            chapter=chapter,
            content=content,
        )
        assert _FailingCatalog.calls == 0
        assert local_only["content"] == content
        assert local_only["stripped"] is False
        assert local_only["reason"] == "no_local_reviews"

        chapter_review_cache.set(
            cached_key,
            {"authorReviews": [{"content": "作家说的话在这里，足够长的一段内容。" * 3}]},
        )
        monkeypatch.setattr(
            "app.services.author_say_strip.strip_overlapping_author_say",
            lambda text, texts: "只剩一点",
        )
        reverted = await processor._strip_embedded_author_say(
            catalog=_FailingCatalog(),
            chapter=chapter,
            content=content,
        )
        assert _FailingCatalog.calls == 0
        assert reverted["content"] == content
        assert reverted["stripped"] is False
        assert reverted["reason"] == "unverified_strip_reverted"
    finally:
        chapter_review_cache._items.pop(cached_key, None)


def test_local_aggregator_decide_skip_gates():
    _processor, aggregator = _local_aggregator(Path("unused.db"))
    manual = aggregator.decide(_local_manifest(manual_protected=True))
    assert (manual.action, manual.reason) == ("skip", "manual_protected")
    conflict = aggregator.decide(_local_manifest(position_conflict=True))
    assert (conflict.action, conflict.reason) == ("skip", "position_conflict")


def test_local_aggregator_decide_requires_official_anchor():
    _processor, aggregator = _local_aggregator(Path("unused.db"))
    cold = aggregator.decide(
        _local_manifest(
            official_preview="",
            official_word_count=0,
            candidates=(_local_candidate("a_src", "a"),),
        )
    )
    assert (cold.action, cold.reason) == ("wait", "official_anchor_missing")
    assert cold.diagnostics["anchorMissing"] is True

    existing = aggregator.decide(
        _local_manifest(
            official_preview="",
            official_word_count=0,
            current_published_hash="published",
            current_preview_only=False,
        )
    )
    assert (existing.action, existing.reason) == ("keep_existing", "preserve_existing_full")


def test_local_aggregator_decide_publishes_official_full_body():
    _processor, aggregator = _local_aggregator(Path("unused.db"))
    decision = aggregator.decide(
        _local_manifest(official_full_content=_candidate_body("a"))
    )
    assert (decision.action, decision.reason) == ("publish_official", "official_full_body")
    assert decision.preview_only is False


def test_local_aggregator_decide_never_publishes_incomplete_versions():
    _processor, aggregator = _local_aggregator(Path("unused.db"))
    preview = aggregator.decide(
        _local_manifest(candidates=(_local_candidate("a_src", "a", complete=False),))
    )
    assert (preview.action, preview.reason) == ("publish_preview", "official_preview_fallback")
    assert preview.diagnostics["acceptedCount"] == 0

    kept = aggregator.decide(
        _local_manifest(
            candidates=(_local_candidate("a_src", "a", complete=False),),
            current_published_hash="published",
            current_preview_only=False,
        )
    )
    assert (kept.action, kept.reason) == ("keep_existing", "preserve_existing_full")


def test_local_aggregator_decide_small_source_sets_publish():
    _processor, aggregator = _local_aggregator(Path("unused.db"))
    single = aggregator.decide(
        _local_manifest(candidates=(_local_candidate("a_src", "a"),))
    )
    assert single.action == "publish_candidate"
    assert single.selected_source_id == "a_src"

    pair = aggregator.decide(
        _local_manifest(
            candidates=(
                _local_candidate("a_src", "a"),
                _local_candidate("b_src", "a"),
            )
        )
    )
    assert pair.action == "publish_candidate"
    assert pair.diagnostics["acceptedCount"] == 2


def test_local_aggregator_decide_three_sources_require_stable_majority():
    _processor, aggregator = _local_aggregator(Path("unused.db"))
    unanimous = aggregator.decide(
        _local_manifest(
            candidates=(
                _local_candidate("a_src", "a"),
                _local_candidate("b_src", "a"),
                _local_candidate("c_src", "a"),
            )
        )
    )
    assert unanimous.action == "publish_candidate"
    assert unanimous.diagnostics["stableConsensus"] is True

    split = aggregator.decide(
        _local_manifest(
            candidates=(
                _local_candidate("a_src", "a"),
                _local_candidate("b_src", "a"),
                _local_candidate("c_src", "b"),
            )
        )
    )
    assert split.action == "publish_preview"
    assert split.reason == "no_supported_candidate"
    assert split.diagnostics["stableConsensus"] is False
    assert split.diagnostics["rejectedReason"] == "no_stable_majority"

    unrelated = aggregator.decide(
        _local_manifest(
            candidates=(
                _local_candidate("a_src", "a"),
                _local_candidate("b_src", "b"),
                _local_candidate("c_src", "c"),
            )
        )
    )
    assert unrelated.action == "publish_preview"
    assert unrelated.reason == "no_supported_candidate"
    assert unrelated.diagnostics.get("stableConsensus") is not True


@pytest.mark.asyncio
async def test_local_aggregation_publishes_candidate_and_noops_on_unchanged_inputs(
    tmp_path, monkeypatch
):
    db_path = _setup_db(tmp_path, ai_enabled=False)
    book_id = "book:local_candidate"
    _insert_book(db_path, book_id)
    _enable_book_sources(
        db_path,
        book_id,
        [
            ("official_src", f"official_src:{book_id}", "primary"),
            ("candidate_src", f"candidate_src:{book_id}", "candidate"),
        ],
    )
    chapter_id = _insert_chapter_row(
        db_path,
        book_id,
        chapter_id=f"{book_id}:ch1",
        chapter_index=1,
        source_chapter_id="official_src:ch1",
    )
    _set_chapter_word_count(db_path, chapter_id, LOCAL_WORD_COUNT)

    official_version = _seed_source_version(
        tmp_path,
        db_path,
        book_id=book_id,
        source_id="official_src",
        source_book_id=f"official_src:{book_id}",
        source_chapter_id="official_src:ch1",
        content=LOCAL_PREVIEW,
        is_complete=False,
    )
    candidate_version = _seed_source_version(
        tmp_path,
        db_path,
        book_id=book_id,
        source_id="candidate_src",
        source_book_id=f"candidate_src:{book_id}",
        source_chapter_id="candidate_src:ch1",
        content=_candidate_body("a"),
        is_complete=True,
    )
    _bind_source_chapter(
        db_path,
        book_id=book_id,
        target_chapter_id=chapter_id,
        source_id="official_src",
        source_book_id=f"official_src:{book_id}",
        source_chapter_id="official_src:ch1",
        version_id=official_version,
    )
    _bind_source_chapter(
        db_path,
        book_id=book_id,
        target_chapter_id=chapter_id,
        source_id="candidate_src",
        source_book_id=f"candidate_src:{book_id}",
        source_chapter_id="candidate_src:ch1",
        version_id=candidate_version,
    )

    processor = AggregateProcessor(db_path)
    monkeypatch.setattr(processor, "_is_official_source", lambda _sid: False)

    first = await processor.aggregate_local_only(book_id)
    assert first["errors"] == []
    detail = first["details"][0]
    assert detail["decision"]["action"] == "publish_candidate"
    assert detail["applied"] is True

    book_dir = db_path.parent / "library" / "测试书_作者"
    index_payload = json.loads((book_dir / "chapter_index.json").read_text(encoding="utf-8"))
    entry = index_payload["chapters"][0]
    assert entry["sourceChapterId"] == "official_src:ch1"
    with sqlite3.connect(db_path) as conn:
        anchors = conn.execute(
            """SELECT source_id, processed_generation, anchor_version
               FROM target_chapter_bindings
               WHERE aggregate_book_id = ? AND target_chapter_id = ?""",
            (book_id, chapter_id),
        ).fetchall()
    assert {row[0] for row in anchors} == {"official_src", "candidate_src"}
    assert {int(row[1]) for row in anchors} == {1}
    assert all(str(row[2]).startswith("fp:") for row in anchors)

    # A newer observation timestamp is not part of the decision fingerprint.
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "UPDATE source_chapter_versions SET last_seen_at = datetime('now', '+1 hour')"
        )
        conn.commit()
    second = await processor.aggregate_local_only(book_id)
    assert second["details"][0]["decision"]["action"] == "noop_unchanged"
    assert second["details"][0]["applied"] is False


@pytest.mark.asyncio
async def test_local_aggregation_anchor_row_makes_snapshot_only_chapter_repeatable(
    tmp_path, monkeypatch
):
    db_path = _setup_db(tmp_path, ai_enabled=False)
    book_id = "book:local_official"
    _insert_book(db_path, book_id)
    _enable_book_sources(
        db_path,
        book_id,
        [("official_src", f"official_src:{book_id}", "primary")],
    )
    chapter_id = _insert_chapter_row(
        db_path,
        book_id,
        chapter_id=f"{book_id}:ch1",
        chapter_index=1,
        source_chapter_id="official_src:ch1",
    )
    _set_chapter_word_count(db_path, chapter_id, LOCAL_WORD_COUNT)

    processor = AggregateProcessor(db_path)
    monkeypatch.setattr(processor, "_is_official_source", lambda _sid: True)
    processor._save_source_snapshot(
        aggregate_book_id=book_id,
        chapter_index=1,
        source_id="official_src",
        source_book_id=f"official_src:{book_id}",
        source_chapter_id="official_src:ch1",
        title="第1章 雨夜",
        raw_content=_candidate_body("a"),
        classification="full",
    )
    with sqlite3.connect(db_path) as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM target_chapter_bindings WHERE aggregate_book_id = ?",
            (book_id,),
        ).fetchone()[0] == 0

    first = await processor.aggregate_local_only(book_id)
    assert first["errors"] == []
    assert first["details"][0]["decision"]["action"] == "publish_official"
    assert first["details"][0]["applied"] is True

    with sqlite3.connect(db_path) as conn:
        rows = conn.execute(
            """SELECT source_id, source_chapter_id, match_basis, processed_generation,
                      pending_generation, anchor_version
               FROM target_chapter_bindings
               WHERE aggregate_book_id = ? AND target_chapter_id = ?""",
            (book_id, chapter_id),
        ).fetchall()
    assert len(rows) == 1
    assert rows[0][0] == "official_src"
    assert rows[0][1] == "official_src:ch1"
    assert rows[0][2] == "local_anchor"
    assert int(rows[0][3]) == int(rows[0][4])
    assert str(rows[0][5]).startswith("fp:")

    second = await processor.aggregate_local_only(book_id)
    assert second["details"][0]["decision"]["action"] == "noop_unchanged"
    assert second["details"][0]["applied"] is False


@pytest.mark.asyncio
async def test_local_aggregation_rejects_stale_generation(tmp_path, monkeypatch):
    from app.services.local_aggregator import LocalAggregator

    db_path = _setup_db(tmp_path, ai_enabled=False)
    book_id = "book:local_stale"
    _insert_book(db_path, book_id)
    _enable_book_sources(
        db_path,
        book_id,
        [
            ("official_src", f"official_src:{book_id}", "primary"),
            ("candidate_src", f"candidate_src:{book_id}", "candidate"),
        ],
    )
    chapter_id = _insert_chapter_row(
        db_path,
        book_id,
        chapter_id=f"{book_id}:ch1",
        chapter_index=1,
        source_chapter_id="official_src:ch1",
    )
    _set_chapter_word_count(db_path, chapter_id, LOCAL_WORD_COUNT)
    official_version = _seed_source_version(
        tmp_path,
        db_path,
        book_id=book_id,
        source_id="official_src",
        source_book_id=f"official_src:{book_id}",
        source_chapter_id="official_src:ch1",
        content=LOCAL_PREVIEW,
        is_complete=False,
    )
    candidate_version = _seed_source_version(
        tmp_path,
        db_path,
        book_id=book_id,
        source_id="candidate_src",
        source_book_id=f"candidate_src:{book_id}",
        source_chapter_id="candidate_src:ch1",
        content=_candidate_body("a"),
        is_complete=True,
    )
    _bind_source_chapter(
        db_path,
        book_id=book_id,
        target_chapter_id=chapter_id,
        source_id="official_src",
        source_book_id=f"official_src:{book_id}",
        source_chapter_id="official_src:ch1",
        version_id=official_version,
    )
    _bind_source_chapter(
        db_path,
        book_id=book_id,
        target_chapter_id=chapter_id,
        source_id="candidate_src",
        source_book_id=f"candidate_src:{book_id}",
        source_chapter_id="candidate_src:ch1",
        version_id=candidate_version,
    )

    processor = AggregateProcessor(db_path)
    monkeypatch.setattr(processor, "_is_official_source", lambda _sid: False)

    original_decide = LocalAggregator.decide

    def _decide_then_bump(self, manifest):
        decision = original_decide(self, manifest)
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                """UPDATE target_chapter_bindings
                   SET pending_generation = pending_generation + 1
                   WHERE aggregate_book_id = ? AND target_chapter_id = ?""",
                (book_id, manifest.target_chapter_id),
            )
            conn.commit()
        return decision

    monkeypatch.setattr(LocalAggregator, "decide", _decide_then_bump)

    result = await processor.aggregate_local_only(book_id)
    assert result["errors"] == []
    detail = result["details"][0]
    assert detail["decision"]["action"] == "stale_generation_rejected"
    assert detail["decision"]["reason"] == "newer_pending_generation"
    assert detail["applied"] is False
    book_dir = db_path.parent / "library" / "测试书_作者"
    assert not (book_dir / "chapter_index.json").exists()


# ── indexed TOC matcher (0.5.0 / phase 3.3) ─────────────────────────────────

def _toc_equivalence_cases() -> list[dict[str, Any]]:
    continuous = [
        {"index": i, "title": f"第{i}章 海上风云{i}"} for i in range(1, 5001)
    ]
    missing_index = [
        {"title": f"第{i}章 海上风云{i}"} for i in range(1, 201)
    ]
    volume_restart = []
    for volume in range(1, 6):
        for chapter in range(1, 61):
            volume_restart.append(
                {"index": (volume - 1) * 60 + chapter,
                 "title": f"第{volume}卷 第{chapter}章 风起云涌"}
            )
    notices = [
        {"index": 1, "title": "第1章 开端"},
        {"index": 2, "title": "请假条"},
        {"index": 3, "title": "第3章 开端"},
        {"index": 4, "title": "第4章 开端"},
        {"index": 5, "title": "上架感言"},
        {"index": 6, "title": "第6章 开端"},
    ]
    far_ordinal = [{"index": 660, "title": "第695章 风起"}]
    return [
        {"name": "continuous-5000", "chapters": continuous, "targets": [(1, "第1章 海上风云1"), (2500, "第2500章 海上风云2500"), (5000, "第5000章 海上风云5000")]},
        {"name": "missing-index", "chapters": missing_index, "targets": [(1, "第1章 海上风云1"), (137, "第137章 海上风云137"), (200, "第200章 海上风云200")]},
        {"name": "volume-restart", "chapters": volume_restart, "targets": [(1, "第1卷 第1章 风起云涌"), (61, "第2卷 第1章 风起云涌"), (300, "第5卷 第60章 风起云涌")]},
        {"name": "notices-and-duplicates", "chapters": notices, "targets": [(1, "第1章 开端"), (3, "第3章 开端"), (6, "第6章 开端")]},
        {"name": "distant-ordinal", "chapters": far_ordinal, "targets": [(700, "第700章 风起")]},
        {"name": "unknown-target-index", "chapters": missing_index[:40], "targets": [(0, "第7章 海上风云7")]},
    ]


def test_indexed_toc_matcher_is_equivalent_to_legacy_everywhere(tmp_path):
    from app.services import toc_matcher
    from app.services.toc_matcher import build_toc_index

    processor = AggregateProcessor(_setup_db(tmp_path, ai_enabled=False))
    for case in _toc_equivalence_cases():
        chapters = case["chapters"]
        toc_index = build_toc_index(
            chapters, ordinal_extractor=processor._chapter_ordinal_from_title
        )
        assert toc_index.entries, case["name"]
        if case["name"] == "continuous-5000":
            selected = toc_matcher._prefilter(
                toc_index,
                target_index=2500,
                target_ordinal=2500,
                max_index_drift=30,
                ordinal_window=5,
            )
            assert len(selected) <= 65
        for target_index, target_title in case["targets"]:
            legacy = processor._match_candidate_toc_entries_legacy(
                cand_chapters=chapters,
                target_index=target_index,
                target_title=target_title,
            )
            indexed = processor._match_candidate_toc_entries(
                cand_chapters=chapters,
                target_index=target_index,
                target_title=target_title,
                toc_index=toc_index,
            )
            assert [id(item) for item in indexed] == [id(item) for item in legacy], (
                case["name"],
                target_index,
                target_title,
            )


def test_indexed_toc_matcher_keeps_missing_indexes_unnumbered(tmp_path):
    from app.services.toc_matcher import build_toc_index

    chapters = [{"title": f"第{i}章 海上风云{i}"} for i in range(1, 6)]
    chapters.insert(2, {"index": 0, "title": "公告"})
    processor = AggregateProcessor(_setup_db(tmp_path, ai_enabled=False))
    index = build_toc_index(
        chapters, ordinal_extractor=processor._chapter_ordinal_from_title
    )
    assert [entry.index for entry in index.entries] == [1, 2, 3, 4, 5, 6]
    assert [entry.raw_order for entry in index.entries] == [1, 2, 3, 4, 5, 6]
    assert index.entries[2].explicit_index is False


def test_shadow_match_reports_offsets_segments_and_review_flags(tmp_path):
    from app.services.toc_matcher import shadow_match_toc_entries

    processor = AggregateProcessor(_setup_db(tmp_path, ai_enabled=False))
    official = [
        {"index": i, "title": f"第{i}章 海上风云{i}"} for i in range(1, 41)
    ]
    candidate: list[dict[str, Any]] = []
    for i in range(1, 21):
        candidate.append({"index": i - 2, "title": f"第{i}章 海上风云{i}"})
    for i in range(21, 41):
        candidate.append({"index": i - 9, "title": f"第{i}章 海上风云{i}"})
    official_before = [dict(item) for item in official]
    candidate_before = [dict(item) for item in candidate]

    report = shadow_match_toc_entries(
        official,
        candidate,
        ordinal_extractor=processor._chapter_ordinal_from_title,
        title_rank_fn=processor._candidate_title_match_rank,
        distant_allowed_fn=processor._distant_ordinal_match_allowed,
        window=10,
    )

    assert report["anchorCount"] == 40
    assert report["medianOffset"] == -5.5
    assert report["segments"], "a shift from -2 to -9 must be reported"
    assert report["segments"][0]["fromOfficialIndex"] == 20
    assert report["segments"][0]["toOfficialIndex"] == 21
    assert report["segments"][0]["offsetJump"] == 7
    assert len(report["segments"]) == 1
    assert official == official_before
    assert candidate == candidate_before

    # A segment shift is explained by the local median, so it is not "review";
    # a single outlier inside a steady segment is.
    outlier_official = [
        {"index": i, "title": f"第{i}章 孤岛{i}"} for i in range(1, 21)
    ]
    outlier_candidate = [
        {
            "index": 2 if i == 10 else i - 1,
            "title": f"第{i}章 孤岛{i}",
        }
        for i in range(1, 21)
    ]
    outlier_report = shadow_match_toc_entries(
        outlier_official,
        outlier_candidate,
        ordinal_extractor=processor._chapter_ordinal_from_title,
        title_rank_fn=processor._candidate_title_match_rank,
        distant_allowed_fn=processor._distant_ordinal_match_allowed,
        window=10,
    )
    assert [item["officialIndex"] for item in outlier_report["needsReview"]] == [10]

    # A steady catalog has a single offset and nothing to review.
    steady = [
        {"index": i - 3, "title": f"第{i}章 海上风云{i}"} for i in range(1, 41)
    ]
    steady_report = shadow_match_toc_entries(
        official,
        steady,
        ordinal_extractor=processor._chapter_ordinal_from_title,
        title_rank_fn=processor._candidate_title_match_rank,
        distant_allowed_fn=processor._distant_ordinal_match_allowed,
        window=10,
    )
    assert steady_report["medianOffset"] == -3
    assert steady_report["segments"] == []
    assert steady_report["needsReview"] == []


# ── cross-position diagnosis (0.5.0 / phase 3.4) ─────────────────────────────


def _cp_preview(index: int) -> str:
    return (
        f"第{index}章 风起云涌开篇"
        + "山间雾气未散" * 4
        + f"独有线索{index}"
        + "云海翻涌" * 16
        + f"收束{index}"
    )


def _cp_candidate(index: int) -> str:
    return _cp_preview(index) + f"后续正文{index}" + "潮起潮落" * 40


def _cp_seed_book(db_path, book_id, *, primary="official_src", third_party=("third_a",)):
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO aggregate_book_tasks
            (aggregate_book_id, name, author, primary_book_id, primary_source_id,
             status, created_at, updated_at)
            VALUES (?, '跨位书', '作者', ?, ?, 'active', datetime('now'), datetime('now'))
            """,
            (book_id, f"{primary}:{book_id}", primary),
        )
        conn.execute(
            """
            INSERT OR REPLACE INTO aggregate_book_sources
            (aggregate_book_id, source_id, source_book_id, role, enabled)
            VALUES (?, ?, ?, 'primary', 1)
            """,
            (book_id, primary, f"{primary}-{book_id}"),
        )
        for source_id in third_party:
            conn.execute(
                """
                INSERT OR REPLACE INTO aggregate_book_sources
                (aggregate_book_id, source_id, source_book_id, role, enabled)
                VALUES (?, ?, ?, 'candidate', 1)
                """,
                (book_id, source_id, f"{source_id}-{book_id}"),
            )
        conn.commit()


def _cp_seed_task(
    db_path,
    book_id,
    index,
    *,
    title=None,
    published=False,
    manual=False,
    source_chapter_id=None,
    word_count=0,
):
    chapter_id = f"{book_id}:ch{index}"
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO aggregate_chapter_tasks
            (chapter_id, aggregate_book_id, source_chapter_id, chapter_index, title,
             status, content_length, preview_only, source_word_count,
             manual_supplement, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, datetime('now'), datetime('now'))
            """,
            (
                chapter_id,
                book_id,
                source_chapter_id or f"official_src:src-{index}",
                index,
                title or f"第{index}章 风起云涌开篇",
                "processed" if published else "pending",
                2000 if published else 0,
                int(word_count or 0),
                int(1 if manual else 0),
            ),
        )
        conn.commit()
    return chapter_id


def _cp_seed_snapshot(
    db_path,
    book_id,
    index,
    source_id,
    *,
    title,
    content,
    source_chapter_id,
    source_book_id,
):
    import hashlib

    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO aggregate_source_snapshots
            (aggregate_book_id, chapter_index, source_id, source_book_id,
             source_chapter_id, title, raw_content, clean_content, content_hash,
             word_count, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))
            """,
            (
                book_id,
                index,
                source_id,
                source_book_id,
                source_chapter_id,
                title,
                content,
                content,
                hashlib.sha256(content.encode("utf-8")).hexdigest(),
                len(content.replace(" ", "")),
            ),
        )
        conn.commit()


def _cp_seed_official(
    db_path,
    book_id,
    index,
    *,
    title=None,
    content=None,
    source_chapter_id=None,
    source_book_id=None,
):
    _cp_seed_snapshot(
        db_path,
        book_id,
        index,
        "official_src",
        title=title or f"第{index}章 风起云涌开篇",
        content=content or _cp_preview(index),
        source_chapter_id=source_chapter_id or f"official_src:src-{index}",
        source_book_id=source_book_id or book_id,
    )


def _cp_seed_third(
    db_path,
    book_id,
    old_index,
    source_id,
    *,
    target_index,
    chapter_suffix="",
    title=None,
    content=None,
    source_book_id=None,
):
    _cp_seed_snapshot(
        db_path,
        book_id,
        old_index,
        source_id,
        title=title or f"第{target_index}章 风起云涌开篇",
        content=content or _cp_candidate(target_index),
        source_chapter_id=f"{source_id}:ch{target_index}{chapter_suffix}",
        source_book_id=source_book_id or f"{source_id}-{book_id}",
    )


def _cp_target(report: dict[str, Any], index: int) -> dict[str, Any]:
    for item in report["targets"]:
        if item["targetIndex"] == index:
            return item
    raise AssertionError(f"target {index} missing: {report['targets']}")


def _cp_candidate_for(target: dict[str, Any], source_id: str) -> dict[str, Any]:
    for item in target["candidates"]:
        if item["sourceId"] == source_id:
            return item
    raise AssertionError(f"source {source_id} missing: {target['candidates']}")


def _db_and_library_digest(db_path: Path) -> dict[str, Any]:
    import hashlib

    def file_hash(path: Path) -> str:
        return hashlib.sha256(path.read_bytes()).hexdigest()

    files: dict[str, Any] = {}
    if db_path.is_file():
        files[str(db_path)] = file_hash(db_path)
    # ``-shm`` is SQLite's shared-memory index; a read-only WAL connection
    # rewrites it without touching the database or any library file. An empty
    # ``-wal`` file is likewise created by a read-only connection and carries
    # no data, so it must not count as a mutation.
    wal = Path(str(db_path) + "-wal")
    if wal.is_file() and wal.stat().st_size > 0:
        files[str(wal)] = file_hash(wal)
    library = db_path.parent / "library"
    tree: list[tuple[str, str]] = []
    if library.is_dir():
        for item in sorted(library.rglob("*")):
            if item.is_file():
                tree.append(
                    (str(item.relative_to(library)), file_hash(item))
                )
    files["library"] = tree
    return files


def test_cross_position_unique_snippet_hit_and_readonly_digest(tmp_path):
    from app.services.cross_position_locator import diagnose_book_cross_position

    db_path = _setup_db(tmp_path, ai_enabled=False)
    _cp_seed_book(db_path, "cp-book")
    _cp_seed_task(db_path, "cp-book", 15, word_count=0)
    _cp_seed_task(db_path, "cp-book", 20, word_count=270)
    _cp_seed_official(db_path, "cp-book", 15)
    _cp_seed_official(db_path, "cp-book", 20)
    # Two different old positions both look like target 20: one (target,
    # source) vote survives.
    _cp_seed_third(db_path, "cp-book", 15, "third_a", target_index=20)
    _cp_seed_third(
        db_path, "cp-book", 16, "third_a", target_index=20, chapter_suffix="dup"
    )
    _cp_seed_task(db_path, "cp-book", 16, word_count=0)

    before = _db_and_library_digest(db_path)
    report = diagnose_book_cross_position(db_path, "cp-book", window=10)
    after = _db_and_library_digest(db_path)

    assert report["readOnly"] is True
    assert report["bookId"] == "cp-book"
    assert report["summary"]["thirdPartySnapshotsEligible"] == 2
    assert report["summary"]["snippetHitSnapshots"] == 2
    target = _cp_target(report, 20)
    assert len(target["candidates"]) == 1
    candidate = target["candidates"][0]
    assert candidate["sourceId"] == "third_a"
    assert candidate["oldIndex"] == 15
    assert candidate["lengthGate"]["passed"] is True
    assert candidate["alignment"]["alignmentPassed"] is True
    assert candidate["neighborSupport"]["passed"] is False
    assert before == after


def test_cross_position_skips_short_preview_and_ambiguous_template_anchors(tmp_path):
    from app.services.cross_position_locator import diagnose_book_cross_position

    db_path = _setup_db(tmp_path, ai_enabled=False)
    _cp_seed_book(db_path, "cp-short")
    _cp_seed_task(db_path, "cp-short", 1, word_count=40)
    _cp_seed_official(db_path, "cp-short", 1, content="第1章 短")
    _cp_seed_third(db_path, "cp-short", 2, "third_a", target_index=1, content="短" * 200)
    _cp_seed_task(db_path, "cp-short", 2, word_count=0)

    short_report = diagnose_book_cross_position(db_path, "cp-short", window=10)
    assert short_report["summary"]["shortPreviewSkipped"] >= 1
    assert short_report["summary"]["targetsWithSnippetHit"] == 0

    # Two official chapters share the same template window: both anchors are
    # dropped instead of pointing at each other.
    template = "全体注意" + "风起云涌" * 30
    _cp_seed_book(db_path, "cp-template")
    _cp_seed_task(db_path, "cp-template", 1, word_count=270)
    _cp_seed_task(db_path, "cp-template", 2, word_count=270)
    _cp_seed_official(db_path, "cp-template", 1, content=template + "第一章的独有收尾")
    _cp_seed_official(db_path, "cp-template", 2, content=template + "第二章的独有收尾")
    _cp_seed_task(db_path, "cp-template", 3, word_count=0)
    _cp_seed_third(
        db_path,
        "cp-template",
        3,
        "third_a",
        target_index=1,
        content=template + "第三方额外正文" + "潮起潮落" * 40,
    )

    template_report = diagnose_book_cross_position(db_path, "cp-template", window=10)
    assert template_report["summary"]["ambiguousTemplateAnchors"] >= 1
    assert template_report["summary"]["ambiguousTemplateAnchorChapters"] >= 2
    assert template_report["summary"]["targetsWithSnippetHit"] == 0


def test_cross_position_bilateral_neighbors_window_and_rejections(tmp_path):
    from app.services.cross_position_locator import diagnose_book_cross_position

    db_path = _setup_db(tmp_path, ai_enabled=False)
    _cp_seed_book(db_path, "cp-window", third_party=("third_a", "third_b"))
    for index in (15, 20, 25, 30):
        _cp_seed_task(db_path, "cp-window", index, word_count=270)
        _cp_seed_official(db_path, "cp-window", index)
    for source_id in ("third_a", "third_b"):
        _cp_seed_third(db_path, "cp-window", 15, source_id, target_index=20)
        _cp_seed_third(db_path, "cp-window", 20, source_id, target_index=25)
        _cp_seed_third(db_path, "cp-window", 25, source_id, target_index=30)

    report = diagnose_book_cross_position(db_path, "cp-window", window=10)

    middle = _cp_candidate_for(_cp_target(report, 25), "third_a")
    assert middle["neighborSupport"]["passed"] is True
    assert middle["neighborSupport"]["left"]["targetIndex"] == 20
    assert middle["neighborSupport"]["right"]["targetIndex"] == 30
    assert middle["neighborSupport"]["left"]["offsetDiff"] == 0
    assert middle["neighborSupport"]["right"]["offsetDiff"] == 0
    assert report["summary"]["bilateralTargets"] == 1
    assert report["summary"]["bilateralTwoSourceTargets"] == 1

    # A right neighbour whose offset differs by 3 must not support the centre.
    _cp_seed_book(db_path, "cp-jump", third_party=("third_c",))
    for index in (15, 20, 22, 25, 30):
        _cp_seed_task(db_path, "cp-jump", index, word_count=270)
        _cp_seed_official(db_path, "cp-jump", index)
    _cp_seed_third(db_path, "cp-jump", 15, "third_c", target_index=20)
    _cp_seed_third(db_path, "cp-jump", 20, "third_c", target_index=25)
    _cp_seed_third(db_path, "cp-jump", 22, "third_c", target_index=30)

    jump_report = diagnose_book_cross_position(db_path, "cp-jump", window=10)
    jump_middle = _cp_candidate_for(_cp_target(jump_report, 25), "third_c")
    assert jump_middle["neighborSupport"]["passed"] is False
    assert jump_middle["neighborSupport"]["reason"] == "offset_jump_exceeded"

    # The right neighbour reuses the centre's source chapter id.
    _cp_seed_book(db_path, "cp-dup", third_party=("third_d",))
    for index in (15, 20, 25, 30):
        _cp_seed_task(db_path, "cp-dup", index, word_count=270)
        _cp_seed_official(db_path, "cp-dup", index)
    _cp_seed_third(db_path, "cp-dup", 15, "third_d", target_index=20)
    _cp_seed_third(db_path, "cp-dup", 20, "third_d", target_index=25)
    _cp_seed_snapshot(
        db_path,
        "cp-dup",
        25,
        "third_d",
        title="第30章 风起云涌开篇",
        content=_cp_candidate(30),
        source_chapter_id="third_d:ch25",
        source_book_id="third_d-cp-dup",
    )

    dup_report = diagnose_book_cross_position(db_path, "cp-dup", window=10)
    dup_middle = _cp_candidate_for(_cp_target(dup_report, 25), "third_d")
    assert dup_middle["neighborSupport"]["passed"] is False
    assert dup_middle["neighborSupport"]["reason"] == "duplicate_source_chapter_id"


def test_cross_position_console_route_calls_locator_and_handles_404(
    tmp_path, monkeypatch
):
    from fastapi import HTTPException

    import app.api.console as console
    import app.config as app_config

    db_path = _setup_db(tmp_path, ai_enabled=False)
    _cp_seed_book(db_path, "cp-route")
    monkeypatch.setattr(app_config, "DB_PATH", db_path)
    monkeypatch.setattr(console.auth_service, "require_admin", lambda request: None)

    report = console.get_library_book_cross_position_diagnosis(
        object(), "cp-route", window=10
    )
    assert report["readOnly"] is True
    assert report["bookId"] == "cp-route"

    with pytest.raises(HTTPException) as excinfo:
        console.get_library_book_cross_position_diagnosis(
            object(), "missing-book", window=10
        )
    assert excinfo.value.status_code == 404


def test_cross_position_flags_old_position_published_warning(tmp_path):
    from app.services.cross_position_locator import diagnose_book_cross_position

    db_path = _setup_db(tmp_path, ai_enabled=False)
    _cp_seed_book(db_path, "cp-published")
    # The old position already holds published prose: moving it is forbidden.
    _cp_seed_task(db_path, "cp-published", 9, published=True, word_count=270)
    _cp_seed_task(db_path, "cp-published", 20, word_count=270)
    _cp_seed_official(db_path, "cp-published", 9)
    _cp_seed_official(db_path, "cp-published", 20)
    _cp_seed_third(db_path, "cp-published", 9, "third_a", target_index=20)

    report = diagnose_book_cross_position(db_path, "cp-published", window=10)

    candidate = _cp_candidate_for(_cp_target(report, 20), "third_a")
    assert candidate["oldPositionPublished"] is True
    assert any(
        warning["code"] == "old_position_published"
        and warning["targetIndex"] == 20
        and warning["oldIndex"] == 9
        for warning in report["warnings"]
    )


# ── phase 4.1 (0.5.1): candidate limit, review budget, completion window ─────


def _seed_official_full_snapshot(db_path, book_id, index):
    """Give one target a full main-source body so a review actually publishes."""
    import hashlib

    body = f"第{index}章正文。" + "雨落在青石板上，少年提灯出城。" * 20
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO aggregate_source_snapshots
                (aggregate_book_id, chapter_index, source_id, source_book_id,
                 source_chapter_id, title, source_chapter_url, raw_content,
                 clean_content, content_hash, word_count, classification,
                 fetched_at, updated_at)
            VALUES (?, ?, 'official_src', ?, ?, ?, '', ?, ?, ?, ?, 'full',
                    datetime('now'), datetime('now'))
            """,
            (
                book_id,
                index,
                f"official_src:{book_id}",
                f"official_src:ch{index}",
                f"第{index}章",
                body,
                body,
                hashlib.sha256(body.encode("utf-8")).hexdigest(),
                len(body),
            ),
        )
        conn.commit()


def test_local_candidate_limit_keeps_full_accepted_set_for_diagnostics():
    _processor, aggregator = _local_aggregator(Path("unused.db"))
    candidates = tuple(
        _local_candidate(f"{name}_src", "a") for name in ("a", "b", "c", "d")
    )

    decision = aggregator.decide(
        _local_manifest(candidates=candidates), candidate_limit=1
    )

    assert decision.action == "publish_candidate"
    assert decision.diagnostics["acceptedCount"] == 4
    assert decision.diagnostics["comparedCount"] == 1
    assert decision.diagnostics["candidateLimit"] == 1
    assert decision.diagnostics["candidateLimitApplied"] is True
    assert decision.diagnostics["singleSourceCap"] is True
    assert decision.diagnostics["multiSourceConsensusClaimed"] is False
    assert decision.alignment_json["crossSourceConsensusMode"] == "single_source"
    assert decision.alignment_json["crossSourceAcceptedCount"] == 4
    assert decision.alignment_json["crossSourceComparedCount"] == 1

    unlimited = aggregator.decide(_local_manifest(candidates=candidates))

    assert unlimited.diagnostics["acceptedCount"] == 4
    assert unlimited.diagnostics["comparedCount"] == 4
    assert unlimited.diagnostics["candidateLimitApplied"] is False
    assert unlimited.diagnostics["singleSourceCap"] is False
    assert unlimited.diagnostics["stableConsensus"] is True


def test_local_candidate_limit_does_not_drop_the_eighth_qualifying_candidate():
    import hashlib

    from app.services.local_aggregator import LocalSourceCandidate

    _processor, aggregator = _local_aggregator(Path("unused.db"))
    junk = _repeat_to(
        "这是完全不同的另一段内容，不含任何官方预览句子。",
        len(_candidate_body("a")),
    )
    noise = tuple(
        LocalSourceCandidate(
            source_id=f"noise_{index}_src",
            source_book_id=f"noise_{index}_src:book",
            source_chapter_id=f"noise_{index}_src:ch1",
            version_id=f"version-noise-{index}",
            title="第1章 雨夜",
            content=junk,
            content_hash=hashlib.sha256(junk.encode("utf-8")).hexdigest(),
            raw_content_hash="",
            is_complete=True,
            quality_flag="full",
            content_length=len(junk),
            observed_at="",
            origin="local_version",
        )
        for index in range(7)
    )
    eighth = _local_candidate("h_src", "a")

    decision = aggregator.decide(
        _local_manifest(candidates=(*noise, eighth)), candidate_limit=1
    )

    assert decision.diagnostics["acceptedCount"] == 1
    assert decision.diagnostics["comparedCount"] == 1
    assert decision.action == "publish_candidate"
    assert decision.selected_source_id == "h_src"


@pytest.mark.asyncio
async def test_historical_review_batch_respects_persisted_budget(tmp_path):
    db_path = _setup_db(tmp_path, ai_enabled=False)
    book_id = "book:review-budget"
    _insert_book(db_path, book_id)
    for index in range(1, 4):
        _insert_chapter(db_path, book_id, index=index)
        _seed_official_full_snapshot(db_path, book_id, index)
    _processor, aggregator = _local_aggregator(db_path)
    now = datetime(2026, 3, 1, 0, 0, 0, tzinfo=timezone.utc)

    first = await aggregator.run_historical_review_batch(
        book_id, now=now, budget_30m=2, budget_daily=24
    )

    assert first["targetCount"] == 3
    assert first["reviewedCount"] == 2
    assert first["budget"]["attempted"] == 2
    assert first["budget"]["remaining"]["review_30m"] == 0
    assert first["stoppedReason"] == "review_budget_exhausted"

    _new_processor, restarted = _local_aggregator(db_path)
    blocked = await restarted.run_historical_review_batch(
        book_id, now=now + timedelta(minutes=1), budget_30m=2, budget_daily=24
    )

    assert blocked["reviewedCount"] == 0
    assert blocked["budget"]["attempted"] == 0
    assert blocked["stoppedReason"] == "review_budget_exhausted"

    next_window = await restarted.run_historical_review_batch(
        book_id, now=now + timedelta(minutes=31), budget_30m=2, budget_daily=24
    )

    assert next_window["reviewedCount"] == 1
    assert next_window["budget"]["attempted"] == 1
    assert next_window["stoppedReason"] == "completed"


@pytest.mark.asyncio
async def test_historical_review_batch_daily_budget_rolls_over(tmp_path):
    db_path = _setup_db(tmp_path, ai_enabled=False)
    book_id = "book:review-daily"
    _insert_book(db_path, book_id)
    for index in range(1, 31):
        _insert_chapter(db_path, book_id, index=index)
        _seed_official_full_snapshot(db_path, book_id, index)
    _processor, aggregator = _local_aggregator(db_path)
    now = datetime(2026, 4, 1, 0, 10, 0, tzinfo=timezone.utc)

    first = await aggregator.run_historical_review_batch(
        book_id, now=now, budget_30m=100, budget_daily=24
    )

    assert first["reviewedCount"] == 24
    assert first["budget"]["remaining"]["review_daily"] == 0
    assert first["stoppedReason"] == "review_budget_exhausted"

    next_day = await aggregator.run_historical_review_batch(
        book_id, now=now + timedelta(days=1), budget_30m=100, budget_daily=24
    )

    assert next_day["reviewedCount"] == 6
    assert next_day["budget"]["remaining"]["review_daily"] == 18
    assert next_day["stoppedReason"] == "completed"


@pytest.mark.asyncio
async def test_historical_review_batch_stops_inactive_book_without_budget(tmp_path):
    db_path = _setup_db(tmp_path, ai_enabled=False)
    book_id = "book:review-paused"
    _insert_book(db_path, book_id)
    _insert_chapter(db_path, book_id, index=1)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "UPDATE aggregate_book_tasks SET status = 'paused' WHERE aggregate_book_id = ?",
            (book_id,),
        )
        conn.commit()
    _processor, aggregator = _local_aggregator(db_path)

    result = await aggregator.run_historical_review_batch(
        book_id, now=datetime(2026, 5, 1, tzinfo=timezone.utc)
    )

    assert result["stoppedReason"] == "book_inactive"
    assert result["reviewedCount"] == 0
    with sqlite3.connect(db_path) as conn:
        usage = conn.execute(
            "SELECT COUNT(*) FROM collector_budget_usage WHERE source_id = '__local_review__'"
        ).fetchone()[0]
    assert usage == 0


@pytest.mark.asyncio
async def test_historical_review_batch_completion_window_scope_and_expiry(tmp_path):
    db_path = _setup_db(tmp_path, ai_enabled=False)
    book_id = "book:review-window"
    _insert_book(db_path, book_id)
    for index in range(1, 4):
        _insert_chapter(db_path, book_id, index=index)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            UPDATE aggregate_book_tasks
            SET book_status = 'completed', settings_json = ?
            WHERE aggregate_book_id = ?
            """,
            (
                json.dumps(
                    {
                        "completionReviewFreezeAt": "2026-07-01 00:00:00",
                        "completionReviewDeadlineAt": "2026-07-08 00:00:00",
                        "completionFrozenChapterIds": [f"{book_id}:ch2"],
                    }
                ),
                book_id,
            ),
        )
        conn.commit()
    _processor, aggregator = _local_aggregator(db_path)

    in_window = await aggregator.run_historical_review_batch(
        book_id,
        now=datetime(2026, 7, 3, tzinfo=timezone.utc),
        budget_30m=10,
        budget_daily=100,
    )

    assert in_window["completionWindow"]["expired"] is False
    assert [detail["chapterId"] for detail in in_window["details"]] == [
        f"{book_id}:ch2"
    ]

    expired = await aggregator.run_historical_review_batch(
        book_id, now=datetime(2026, 7, 9, tzinfo=timezone.utc)
    )

    assert expired["stoppedReason"] == "completion_window_expired"
    assert expired["completionWindow"]["expired"] is True
    assert expired["reviewedCount"] == 0


def test_completion_window_expiry_archives_book_but_not_paused_books(tmp_path):
    db_path = _setup_db(tmp_path, ai_enabled=False)
    book_id = "book:completed-window"
    _insert_book(db_path, book_id)
    _insert_chapter(db_path, book_id, index=1)
    _insert_chapter(db_path, book_id, index=2)
    paused_id = "book:completed-paused"
    _insert_book(db_path, paused_id)
    _insert_chapter(db_path, paused_id, index=1)
    deadline = "2026-06-01 00:00:00"
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            UPDATE aggregate_book_tasks
            SET book_status = 'completed', total_chapters = 2, settings_json = ?
            WHERE aggregate_book_id = ?
            """,
            (json.dumps({"completionReviewDeadlineAt": deadline}), book_id),
        )
        conn.execute(
            """
            UPDATE aggregate_book_tasks
            SET status = 'paused', book_status = 'completed', total_chapters = 1,
                settings_json = ?
            WHERE aggregate_book_id = ?
            """,
            (json.dumps({"completionReviewDeadlineAt": deadline}), paused_id),
        )
        conn.commit()

    processor = AggregateProcessor(db_path)
    processor._refresh_shared_book_state(
        book_id, now=datetime(2026, 6, 2, tzinfo=timezone.utc)
    )
    processor._refresh_shared_book_state(
        paused_id, now=datetime(2026, 6, 2, tzinfo=timezone.utc)
    )

    with sqlite3.connect(db_path) as conn:
        archived = conn.execute(
            "SELECT status, archived_at, settings_json FROM aggregate_book_tasks WHERE aggregate_book_id = ?",
            (book_id,),
        ).fetchone()
        paused = conn.execute(
            "SELECT status FROM aggregate_book_tasks WHERE aggregate_book_id = ?",
            (paused_id,),
        ).fetchone()
    assert archived[0] == "archived"
    assert archived[1]
    assert "completionWindowExpiredAt" in json.loads(archived[2])

    processor._refresh_shared_book_state(
        book_id, now=datetime(2026, 6, 3, tzinfo=timezone.utc)
    )
    with sqlite3.connect(db_path) as conn:
        still_archived = conn.execute(
            "SELECT status, archived_at FROM aggregate_book_tasks WHERE aggregate_book_id = ?",
            (book_id,),
        ).fetchone()
    assert still_archived[0] == "archived"
    assert still_archived[1] == archived[1]
    assert paused[0] == "paused"



# ── cross-position recovery (0.5.1 / phase 4.2) ──────────────────────────────


def _cp_recover_fixture(
    tmp_path,
    *,
    third_party=("third_a", "third_b"),
    book_id="cp-recover",
):
    from app.services.aggregate_processor import AggregateProcessor

    db_path = _setup_db(tmp_path, ai_enabled=False)
    _cp_seed_book(db_path, book_id, third_party=third_party)
    for index in range(10, 41):
        _cp_seed_task(db_path, book_id, index, word_count=270)
        _cp_seed_official(db_path, book_id, index)
    for source_id in third_party:
        _cp_seed_third(db_path, book_id, 15, source_id, target_index=20)
        _cp_seed_third(db_path, book_id, 20, source_id, target_index=25)
        _cp_seed_third(db_path, book_id, 25, source_id, target_index=30)
    return db_path, book_id, AggregateProcessor(db_path)


def test_cross_position_recovery_preview_is_read_only_and_requires_two_sources(tmp_path):
    from app.services.cross_position_locator import preview_cross_position_recovery

    db_path, book_id, _processor = _cp_recover_fixture(tmp_path)

    before = _db_and_library_digest(db_path)
    preview = preview_cross_position_recovery(db_path, book_id, window=10)
    after = _db_and_library_digest(db_path)

    assert preview["readOnly"] is True
    assert before == after
    assert preview["summary"]["eligibleCount"] == 1
    assert preview["summary"]["remainingEligibleCount"] == 0
    assert len(preview["eligibleItems"]) == 1
    item = preview["eligibleItems"][0]
    assert item["targetIndex"] == 25
    assert item["supportingSourceCount"] == 2
    assert len(item["beforeHash"]) == 64
    assert len(item["afterHash"]) == 64
    assert "selectedContent" not in item
    assert {entry["targetIndex"] for entry in preview["ineligibleItems"]} == {20, 30}
    reasons = {
        reason
        for entry in preview["ineligibleItems"]
        for reason in entry["reasons"]
    }
    assert "neighbor_support_missing" in reasons


def test_cross_position_recovery_rejects_single_source_and_disagreeing_sources(
    tmp_path,
):
    from app.services.cross_position_locator import preview_cross_position_recovery

    single_dir = tmp_path / "single"
    single_dir.mkdir()
    db_path, book_id, _processor = _cp_recover_fixture(
        single_dir, third_party=("third_a",), book_id="cp-single"
    )

    single = preview_cross_position_recovery(db_path, book_id, window=10)

    assert single["summary"]["eligibleCount"] == 0
    single_reasons = {
        reason
        for entry in single["ineligibleItems"]
        for reason in entry["reasons"]
    }
    assert "single_source_only" in single_reasons

    disagree_dir = tmp_path / "disagree"
    disagree_dir.mkdir()
    db_path2, book_id2, _processor2 = _cp_recover_fixture(
        disagree_dir, book_id="cp-disagree"
    )
    different = _repeat_to(
        _cp_preview(25) + "截然不同的另一段情节" * 40,
        len(_cp_candidate(25)),
    )
    _cp_seed_third(
        db_path2, book_id2, 20, "third_b", target_index=25, content=different
    )

    disagree = preview_cross_position_recovery(db_path2, book_id2, window=10)

    assert disagree["summary"]["eligibleCount"] == 0
    disagree_reasons = {
        reason
        for entry in disagree["ineligibleItems"]
        for reason in entry["reasons"]
    }
    assert "no_cross_source_pair" in disagree_reasons


def test_cross_position_recovery_preview_caps_batch_at_ten(tmp_path):
    from app.services.cross_position_locator import preview_cross_position_recovery

    db_path = _setup_db(tmp_path, ai_enabled=False)
    book_id = "cp-batch"
    _cp_seed_book(db_path, book_id, third_party=("third_a", "third_b"))
    for index in range(10, 41):
        _cp_seed_task(db_path, book_id, index, word_count=270)
        _cp_seed_official(db_path, book_id, index)
    for target in range(15, 37):
        for source_id in ("third_a", "third_b"):
            _cp_seed_third(
                db_path, book_id, target - 5, source_id, target_index=target
            )

    preview = preview_cross_position_recovery(db_path, book_id, window=10)

    assert preview["summary"]["eligibleCount"] >= 12
    assert len(preview["eligibleItems"]) == 10
    assert preview["summary"]["remainingEligibleCount"] == (
        preview["summary"]["eligibleCount"] - 10
    )
    assert any(
        warning["code"] == "batch_truncated" for warning in preview["warnings"]
    )


def test_cross_position_recovery_apply_and_rollback_roundtrip(tmp_path):
    import json

    from app.services.cross_position_locator import (
        OP_TYPE_RECOVERY,
        OP_TYPE_RECOVERY_ROLLBACK,
        apply_cross_position_recovery,
        rollback_cross_position_batch,
    )

    db_path, book_id, processor = _cp_recover_fixture(tmp_path)
    target_chapter = f"{book_id}:ch25"
    old_chapter = f"{book_id}:ch20"

    result = apply_cross_position_recovery(
        processor, book_id, target_indexes=[25]
    )

    assert result["appliedCount"] == 1
    assert result["skippedCount"] == 0
    batch_id = result["batchId"]
    assert batch_id.startswith("cpr-")
    applied = result["applied"][0]
    assert applied["targetIndex"] == 25
    assert applied["contentFilePath"]
    target_file = Path(applied["contentFilePath"])
    assert target_file.is_file()

    with sqlite3.connect(db_path) as conn:
        target_row = conn.execute(
            """
            SELECT status, preview_only, content_length, manual_supplement,
                   fallback_source_id, content_file_path, source_chapter_id
            FROM aggregate_chapter_tasks WHERE chapter_id = ?
            """,
            (target_chapter,),
        ).fetchone()
        old_row = conn.execute(
            """
            SELECT status, content_length, content_file_path
            FROM aggregate_chapter_tasks WHERE chapter_id = ?
            """,
            (old_chapter,),
        ).fetchone()
        logs = conn.execute(
            """
            SELECT operation_type FROM aggregate_operation_logs
            WHERE aggregate_book_id = ? ORDER BY id
            """,
            (book_id,),
        ).fetchall()
    assert target_row[0] == "fallback"
    assert target_row[1] == 0
    assert target_row[2] > 0
    assert target_row[3] == 0
    assert target_row[4]
    assert target_row[5] == applied["contentFilePath"]
    assert target_row[6] == "official_src:src-25"
    assert old_row == ("pending", 0, "")
    assert [row[0] for row in logs] == [OP_TYPE_RECOVERY]
    index_path = processor._shared_book_storage().chapter_index_path(
        book_name="跨位书", author="作者"
    )
    index_payload = json.loads(index_path.read_text(encoding="utf-8"))
    assert any(
        int(item.get("index") or 0) == 25 for item in index_payload["chapters"]
    )

    rollback = rollback_cross_position_batch(processor, book_id, batch_id)

    assert rollback["restoredCount"] == 1
    assert rollback["alreadyRolledBack"] is False
    with sqlite3.connect(db_path) as conn:
        restored = conn.execute(
            """
            SELECT status, preview_only, content_length, content_file_path,
                   fallback_source_id
            FROM aggregate_chapter_tasks WHERE chapter_id = ?
            """,
            (target_chapter,),
        ).fetchone()
        logs = conn.execute(
            """
            SELECT operation_type FROM aggregate_operation_logs
            WHERE aggregate_book_id = ? ORDER BY id
            """,
            (book_id,),
        ).fetchall()
    assert restored == ("pending", 0, 0, "", "")
    assert target_file.exists() is False
    assert [row[0] for row in logs] == [OP_TYPE_RECOVERY, OP_TYPE_RECOVERY_ROLLBACK]
    index_payload = json.loads(index_path.read_text(encoding="utf-8"))
    assert not any(
        int(item.get("index") or 0) == 25 for item in index_payload["chapters"]
    )

    again = rollback_cross_position_batch(processor, book_id, batch_id)

    assert again["alreadyRolledBack"] is True
    assert again["restoredCount"] == 0

    with pytest.raises(LookupError) as missing:
        rollback_cross_position_batch(processor, book_id, "missing-batch")
    assert str(missing.value) == "batch_not_found"


def test_cross_position_recovery_apply_rejects_hash_mismatch_and_limits(tmp_path):
    from app.services.cross_position_locator import (
        MAX_RECOVERY_BATCH_SIZE,
        apply_cross_position_recovery,
        preview_cross_position_recovery,
    )

    db_path, book_id, processor = _cp_recover_fixture(tmp_path)
    preview = preview_cross_position_recovery(db_path, book_id, window=10)
    item = preview["eligibleItems"][0]

    with pytest.raises(ValueError) as empty_exc:
        apply_cross_position_recovery(processor, book_id, target_indexes=[])
    assert str(empty_exc.value) == "empty_target_indexes"

    with pytest.raises(ValueError) as limit_exc:
        apply_cross_position_recovery(
            processor,
            book_id,
            target_indexes=list(range(1, MAX_RECOVERY_BATCH_SIZE + 2)),
        )
    assert str(limit_exc.value) == "batch_size_exceeds_limit"

    mismatch = apply_cross_position_recovery(
        processor,
        book_id,
        target_indexes=[25],
        expected_hashes={
            str(item["targetIndex"]): {
                "beforeHash": "0" * 64,
                "afterHash": item["afterHash"],
            }
        },
    )

    assert mismatch["appliedCount"] == 0
    assert mismatch["batchId"] == ""
    assert mismatch["skipped"][0]["reason"] == "hash_mismatch"
    with sqlite3.connect(db_path) as conn:
        log_count = conn.execute(
            "SELECT COUNT(*) FROM aggregate_operation_logs WHERE aggregate_book_id = ?",
            (book_id,),
        ).fetchone()[0]
    assert log_count == 0


@pytest.mark.asyncio
async def test_cross_position_recovery_routes(tmp_path, monkeypatch):
    from fastapi import HTTPException

    import app.api.console as console
    import app.config as app_config

    db_path, book_id, _processor = _cp_recover_fixture(tmp_path)
    monkeypatch.setattr(app_config, "DB_PATH", db_path)
    monkeypatch.setattr(
        console.auth_service,
        "require_admin",
        lambda request: SimpleNamespace(user_id="admin-1", role="admin"),
    )
    recorded: list[dict[str, Any]] = []
    monkeypatch.setattr(
        console.audit_service, "record", lambda **kwargs: recorded.append(kwargs)
    )

    class _Request:
        def __init__(self, payload):
            self._payload = payload

        async def json(self):
            return self._payload

    preview = console.preview_library_book_cross_position_recovery(
        object(), book_id, window=10, maxBatchSize=10
    )
    assert preview["summary"]["eligibleCount"] == 1

    applied = await console.apply_library_book_cross_position_recovery(
        _Request({"targetIndexes": [25], "window": 10}), book_id
    )
    assert applied["appliedCount"] == 1
    assert recorded[-1]["action"] == "library_book.cross_position_recovery.apply"

    rolled = await console.rollback_library_book_cross_position_recovery(
        _Request({"batchId": applied["batchId"]}), book_id
    )
    assert rolled["restoredCount"] == 1
    assert (
        recorded[-1]["action"]
        == "library_book.cross_position_recovery.rollback"
    )

    with pytest.raises(HTTPException) as missing:
        console.preview_library_book_cross_position_recovery(
            object(), "missing-book", window=10, maxBatchSize=10
        )
    assert missing.value.status_code == 404

    with pytest.raises(HTTPException) as empty:
        await console.apply_library_book_cross_position_recovery(
            _Request({"targetIndexes": []}), book_id
        )
    assert empty.value.status_code == 400

    with pytest.raises(HTTPException) as over:
        await console.apply_library_book_cross_position_recovery(
            _Request({"targetIndexes": list(range(1, 12))}), book_id
        )
    assert over.value.status_code == 400

    with pytest.raises(HTTPException) as missing_batch:
        await console.rollback_library_book_cross_position_recovery(
            _Request({"batchId": "missing-batch"}), book_id
        )
    assert missing_batch.value.status_code == 404


# ---------------------------------------------------------------------------
# Phase 5 · source families, clique consensus, word-count diagnostics, caches
# ---------------------------------------------------------------------------


def test_source_family_deduplicates_assets_and_keeps_complete_version():
    from app.services.source_family import deduplicate_candidate_assets

    base = "第一段正文内容。\n\n第二段正文内容。\n\n第三段正文内容。"
    repeated = [
        {
            "source_id": "src_a",
            "source_book_id": "a:1",
            "source_chapter_id": "a:ch1",
            "content": base,
            "capturedAt": "2026-01-01T00:00:00+00:00",
        },
        {
            "source_id": "src_a",
            "source_book_id": "a:1",
            "source_chapter_id": "a:ch1",
            "content": base,
            "capturedAt": "2026-01-03T00:00:00+00:00",
        },
    ]

    assets, meta = deduplicate_candidate_assets(repeated)

    assert len(assets) == 1
    assert meta["duplicateRemoved"] == 1
    assert meta["versionConflicts"] == []

    truncated = [
        {
            "source_id": "src_a",
            "source_book_id": "a:1",
            "source_chapter_id": "a:ch1",
            "content": base,
            "capturedAt": "2026-01-01T00:00:00+00:00",
        },
        {
            "source_id": "src_a",
            "source_book_id": "a:1",
            "source_chapter_id": "a:ch1",
            "content": base[:12],
            "capturedAt": "2026-01-05T00:00:00+00:00",
        },
    ]

    kept, conflict_meta = deduplicate_candidate_assets(truncated)

    assert len(kept) == 1
    assert kept[0]["content"] == base
    assert conflict_meta["versionConflicts"]


def test_family_policy_rejects_mirror_pair_with_one_outlier():
    from app.services.source_family import evaluate_clique_consensus

    base = "冬日阴云，寒风阵阵。\n\n中年人即答，告诉他欢迎进厂。\n\n而季觉的神情顿时一言难尽起来。"
    different = "完全不同的另一段情节。\n\n与前面正文毫无重合。\n\n也与后面正文毫无重合。"
    result = evaluate_clique_consensus(
        [
            {"source_id": "mirror_a", "content": base},
            {"source_id": "mirror_b", "content": base},
            {"source_id": "peer_c", "content": base},
            {"source_id": "peer_d", "content": different},
        ],
        require_unanimous=True,
        family_overrides={"mirror_a": "mirror", "mirror_b": "mirror"},
        similarity_fn=lambda left, right: 1.0 if left == right else 0.2,
    )

    assert result["independentFamilyCount"] == 3
    assert result["collapsedMirrorCount"] == 1
    assert result["cliqueStatus"] == "unique"
    assert result["cliqueSize"] == 2
    assert result["stable"] is False
    assert result["selected"] is None
    assert result["rejectedReason"] == "no_unanimous_clique"


def test_family_policy_rejects_chain_similarity():
    from app.services.source_family import evaluate_clique_consensus

    bodies = {"chain_a": "AAA", "chain_b": "BBB", "chain_c": "CCC"}
    close = {
        frozenset(("chain_a", "chain_b")),
        frozenset(("chain_b", "chain_c")),
    }

    def similarity(left: str, right: str) -> float:
        pair = frozenset(
            (
                next(key for key, value in bodies.items() if value == left),
                next(key for key, value in bodies.items() if value == right),
            )
        )
        return 0.95 if pair in close else 0.2

    result = evaluate_clique_consensus(
        [{"source_id": key, "content": value} for key, value in bodies.items()],
        require_unanimous=False,
        similarity_fn=similarity,
    )

    assert result["cliqueStatus"] == "tied_max_cliques"
    assert result["stable"] is False
    assert result["selected"] is None
    assert result["conservativeReviewRecommended"] is True


def test_family_policy_rejects_two_vs_two_split():
    from app.services.source_family import evaluate_clique_consensus

    result = evaluate_clique_consensus(
        [
            {"source_id": "split_a", "content": "AA"},
            {"source_id": "split_b", "content": "AA"},
            {"source_id": "split_c", "content": "CC"},
            {"source_id": "split_d", "content": "CC"},
        ],
        require_unanimous=False,
        similarity_fn=lambda left, right: 0.9 if left == right else 0.2,
    )

    assert result["cliqueStatus"] == "tied_max_cliques"
    assert result["stable"] is False
    assert result["selected"] is None
    assert len(result["maxCliques"]) == 2


def test_family_policy_rejects_more_than_twelve_families():
    from app.services.source_family import (
        MAX_EXACT_CLIQUE_FAMILIES,
        evaluate_clique_consensus,
    )

    candidates = [
        {"source_id": f"family_{index:02d}", "content": "同一段完整正文内容。" * 6}
        for index in range(MAX_EXACT_CLIQUE_FAMILIES + 1)
    ]

    result = evaluate_clique_consensus(
        candidates,
        require_unanimous=False,
        similarity_fn=lambda left, right: 0.95,
    )

    assert result["cliqueStatus"] == "exceeds_clique_search_limit"
    assert result["stable"] is False
    assert result["selected"] is None
    assert result["conservativeReviewRecommended"] is True


def test_line_consensus_excludes_suspected_correlated_sources():
    paragraphs = [
        "季觉站在厂区门前，抬头看着斑驳的招牌。",
        "中年人从门内走出来，热情地招呼他进厂。",
        "两人并肩走上楼梯，讨论着生产线的改造方案。",
        "窗外寒风阵阵，屋内的讨论却越来越热烈。",
    ]
    selected = "\n\n".join(paragraphs)
    mirror = selected
    peer = "\n\n".join(
        [
            paragraphs[0],
            paragraphs[1],
            paragraphs[2],
            paragraphs[3],
        ]
    )

    cleaned, audit = purify_by_line_consensus(
        selected,
        [
            {"source_id": "peer_a", "content": mirror},
            {"source_id": "peer_b", "content": peer},
        ],
        selected_source_id="peer_a",
        suspected_correlated_sources={"peer_b"},
    )

    assert cleaned == selected
    assert audit["excludedCorrelatedSourceIds"] == ["peer_b"]
    assert audit["removalPolicy"] == "strict_three_source_anchor_bounded_unique"
    assert audit["removedCount"] == 0
    assert audit["reason"] == "insufficient_sources"


def test_cross_position_recovery_requires_independent_families(tmp_path):
    from app.services.cross_position_locator import preview_cross_position_recovery

    db_path, book_id, _processor = _cp_recover_fixture(tmp_path)

    preview = preview_cross_position_recovery(
        db_path,
        book_id,
        window=10,
        family_overrides={"third_a": "mirror", "third_b": "mirror"},
    )

    assert preview["summary"]["eligibleCount"] == 0
    reasons = {
        reason
        for entry in preview["ineligibleItems"]
        for reason in entry["reasons"]
    }
    assert "insufficient_independent_families" in reasons


def test_cross_position_recovery_reports_family_diagnostics(tmp_path):
    from app.services.cross_position_locator import preview_cross_position_recovery

    db_path, book_id, _processor = _cp_recover_fixture(tmp_path)

    preview = preview_cross_position_recovery(db_path, book_id, window=10)

    assert preview["summary"]["eligibleCount"] == 1
    item = preview["eligibleItems"][0]
    assert item["independentFamilyCount"] == 2
    assert item["selectedFamilyId"]
    assert all(peer["familyId"] for peer in item["supportingSources"])
    assert all(
        peer["reverseSimilarity"] > 0 for peer in item["supportingSources"]
    )


def test_diff_legacy_vs_family_policy_lists_hold_items():
    from app.services.source_family import diff_legacy_vs_family_policy

    base = "同一段完整正文内容。" * 8
    diff = diff_legacy_vs_family_policy(
        [
            {"source_id": "mirror_a", "content": base},
            {"source_id": "mirror_b", "content": base},
        ],
        legacy_selected_source_id="mirror_a",
        family_overrides={"mirror_a": "mirror", "mirror_b": "mirror"},
    )

    assert diff["legacyAcceptedSourceId"] == "mirror_a"
    assert diff["familyStable"] is False
    assert diff["verdict"] == "legacy_accepted_family_holds"
    assert diff["changed"] is True


def test_local_decide_requires_official_preview_when_only_word_count_exists():
    from app.services.local_aggregator import LocalAggregator, LocalChapterManifest

    aggregator = LocalAggregator(processor=SimpleNamespace())
    official = LocalChapterManifest(
        aggregate_book_id="local-book",
        target_chapter_id="local-chapter",
        chapter_index=1,
        target_title="第1章",
        primary_source_id="official_src",
        official_word_count=1000,
    )

    cold = aggregator.decide(official, primary_is_official=True)
    assert (cold.action, cold.reason) == ("wait", "official_preview_missing")

    published = LocalChapterManifest(
        aggregate_book_id="local-book",
        target_chapter_id="local-chapter",
        chapter_index=1,
        target_title="第1章",
        primary_source_id="official_src",
        official_word_count=1000,
        current_published_hash="a" * 64,
        current_preview_only=False,
    )
    keep = aggregator.decide(published, primary_is_official=True)
    assert (keep.action, keep.reason) == ("keep_existing", "preserve_existing_full")

    third_party = LocalChapterManifest(
        aggregate_book_id="local-book",
        target_chapter_id="local-chapter",
        chapter_index=1,
        target_title="第1章",
        primary_source_id="third_party",
        official_word_count=1000,
    )
    fallback = aggregator.decide(third_party, primary_is_official=False)
    assert fallback.reason != "official_preview_missing"


def test_classify_source_content_word_count_boundary_and_diagnostics():
    from app.services.aggregate_alignment import classify_source_content

    official = 4150
    shorter = "字" * 4069
    boundary = "字" * 4070

    preview = classify_source_content(
        shorter, source_id="candidate", source_word_count=official
    )
    full = classify_source_content(
        boundary, source_id="candidate", source_word_count=official
    )

    assert preview["classification"] == "preview"
    assert preview["reason"] == "visible_content_shorter_than_source_word_count"
    diagnostics = preview["wordCountDiagnostics"]
    assert diagnostics["rawLength"] == 4069
    assert diagnostics["cleanLength"] == 4069
    assert diagnostics["officialWordCount"] == official
    assert diagnostics["ratioToOfficial"] == round(4069 / official, 4)
    assert full["classification"] == "full"
    assert full["wordCountDiagnostics"]["cleanLength"] == 4070


def test_classify_source_content_blocks_pagination_truncation_and_paid():
    from app.services.aggregate_alignment import classify_source_content

    body = "字" * 5000

    cases = [
        ({"repeatPageLoop": True}, "repeat_page_loop"),
        ({"explicitTruncated": True}, "explicit_truncation"),
        ({"paginationClosed": False}, "incomplete_pagination"),
    ]
    for extra, reason in cases:
        result = classify_source_content(
            body, source_id="candidate", source_word_count=5000, extra=extra
        )
        assert result["classification"] == "preview"
        assert result["reason"] == reason
        assert result["wordCountDiagnostics"]["rejectGate"] == reason

    paid = classify_source_content(
        body,
        source_id="candidate",
        source_word_count=5000,
        is_paid=True,
    )
    assert paid["classification"] == "preview"
    assert paid["reason"] == "explicit_preview_signal"
    assert paid["wordCountDiagnostics"]["isPaidOrVip"] is True


def test_alignment_results_are_deterministic_for_locked_samples():
    from app.services import aggregate_alignment as alignment

    sentences = [f"第{index}道工序完成后，记录员把编号{index}写进当天的生产日志。" for index in range(1, 13)]
    ordered = "".join(sentences)
    scrambled = "".join(sentences[:4] + sentences[8:12] + sentences[4:8])
    split = "\n\n".join(sentences)
    samples = [
        ("normal", ordered, ordered),
        ("scrambled", ordered, scrambled),
        ("same_head", ordered, ordered[: len(ordered) // 2] + "另一段结尾。" * 20),
        ("split", ordered, split),
        ("repeat", ordered, ordered + ordered),
    ]

    for name, left, right in samples:
        first_score = alignment.cross_source_content_similarity(left, right)
        second_score = alignment.cross_source_content_similarity(left, right)
        assert first_score == second_score, name

        first_audit = alignment.analyze_sentence_order_consensus(
            [
                {"source_id": "left", "content": left},
                {"source_id": "right", "content": right},
            ]
        )
        second_audit = alignment.analyze_sentence_order_consensus(
            [
                {"source_id": "left", "content": left},
                {"source_id": "right", "content": right},
            ]
        )
        assert first_audit == second_audit, name


def test_alignment_cache_is_directional_and_bounded():
    from app.services import aggregate_alignment as alignment

    alignment.clear_alignment_caches()
    left = "季觉站在厂区门前，抬头看着斑驳的招牌。" * 20
    right = "季觉站在厂区门前，抬头看着斑驳的招牌。" * 18 + "另一段结尾。" * 10

    before = alignment.alignment_cache_stats()
    assert before["similarityEntries"] == 0

    forward = alignment.cross_source_content_similarity(left, right)
    after_forward = alignment.alignment_cache_stats()
    assert after_forward["similarityEntries"] >= 1

    ignored = alignment.cross_source_content_similarity(left, right)
    after_hit = alignment.alignment_cache_stats()
    assert ignored == forward
    assert after_hit["similarityEntries"] == after_forward["similarityEntries"]

    backward = alignment.cross_source_content_similarity(right, left)
    after_backward = alignment.alignment_cache_stats()
    # The cache is keyed directionally: swapping the arguments is a miss even
    # when a symmetric input happens to produce the same score.
    assert after_backward["similarityEntries"] > after_hit["similarityEntries"]
    assert backward >= 0.0

    for index in range(alignment.ALIGNMENT_CACHE_LIMIT + 40):
        alignment.cross_source_content_similarity(
            f"{index}-{left}", f"{index}-{right}"
        )
    bounded = alignment.alignment_cache_stats()
    assert bounded["similarityEntries"] <= alignment.ALIGNMENT_CACHE_LIMIT


def test_eight_candidates_reuse_pair_cache(monkeypatch):
    from app.services import aggregate_alignment as alignment
    from app.services.source_family import evaluate_clique_consensus

    bodies = [
        f"第{index}章候选正文，内容足够长以避免被当作片段。"
        for index in range(8)
    ]
    calls = {"count": 0}
    original = alignment._compare_sentence_order

    def counting_compare(left, right):
        calls["count"] += 1
        return original(left, right)

    monkeypatch.setattr(alignment, "_compare_sentence_order", counting_compare)

    pair_cache: dict = {}
    order_cache: dict = {}
    evaluate_clique_consensus(
        [{"source_id": f"cand_{index}", "content": body} for index, body in enumerate(bodies)],
        require_unanimous=False,
        similarity_fn=lambda left, right: 0.95,
        pair_cache=pair_cache,
        order_cache=order_cache,
    )
    first_round = calls["count"]
    assert first_round <= 28

    evaluate_clique_consensus(
        [{"source_id": f"cand_{index}", "content": body} for index, body in enumerate(bodies)],
        require_unanimous=False,
        similarity_fn=lambda left, right: 0.95,
        pair_cache=pair_cache,
        order_cache=order_cache,
    )
    assert calls["count"] == first_round


def test_sentence_pruning_keeps_identical_verdict_and_saves_time(monkeypatch):
    import random
    import time
    from difflib import SequenceMatcher

    from app.services import aggregate_alignment as alignment

    rng = random.Random(42)

    def _sentence(length: int = 25) -> str:
        return "".join(chr(rng.randrange(19968, 20500)) for _ in range(length))

    left = [_sentence() for _ in range(200)]
    right: list[str] = []
    for index, sentence in enumerate(left):
        if index % 10:
            right.append(_sentence())
            continue
        # Every tenth sentence is a one-character variant of a reference
        # sentence, so the exact-match path cannot hide it and the pruning
        # bound stays above the threshold.
        replacement = _sentence(1)
        while replacement == sentence[12]:
            replacement = _sentence(1)
        right.append(sentence[:12] + replacement + sentence[13:])

    original = alignment._sentence_similarity

    def _unpruned(left_text: str, right_text: str, *, min_threshold: float = 0.0) -> float:
        if not left_text or not right_text:
            return 0.0
        shorter, longer = sorted((len(left_text), len(right_text)))
        if shorter * 3 < longer * 2:
            return 0.0
        return SequenceMatcher(None, left_text, right_text, autojunk=False).ratio()

    def _timed() -> tuple[dict, float]:
        fastest = float("inf")
        result: dict = {}
        for _ in range(3):
            started = time.perf_counter()
            result = alignment._compare_sentence_order(left, right)
            fastest = min(fastest, time.perf_counter() - started)
        return result, fastest

    monkeypatch.setattr(alignment, "_sentence_similarity", _unpruned)
    baseline_result, baseline_time = _timed()
    monkeypatch.setattr(alignment, "_sentence_similarity", original)
    pruned_result, pruned_time = _timed()

    assert pruned_result == baseline_result
    assert pruned_time <= baseline_time * 0.80, (
        f"pruned={pruned_time:.6f}s unpruned={baseline_time:.6f}s"
    )


def test_detect_suspected_correlations_flags_shared_insertion():
    from app.services.source_family import detect_suspected_correlations

    baseline = "第一段正常正文内容。\n\n第二段正常正文内容。\n\n第三段正常正文内容。"
    insertion_one = "请记住本站域名 www.mirror-one.com，最新章节这里最快更新！"
    insertion_two = "记住本站域名 www.mirror-one.com，无弹窗手机阅读体验最好！"
    snapshots = {
        "site_a": {
            "ch1": baseline + "\n\n" + insertion_one,
            "ch2": baseline + "\n\n" + insertion_two,
        },
        "site_b": {
            "ch1": baseline + "\n\n" + insertion_one,
            "ch2": baseline + "\n\n" + insertion_two,
        },
        "site_c": {"ch1": baseline, "ch2": baseline},
        "site_d": {"ch1": baseline, "ch2": baseline},
    }

    report = detect_suspected_correlations(snapshots)

    assert report["suspectedPairs"] == [
        {"sources": ["site_a", "site_b"], "chapterCount": 2}
    ]
    assert report["suspectedSourceIds"] == ["site_a", "site_b"]
    assert report["minSharedChapters"] == 2
    assert report["evidence"]
    assert all(item["signal"] == "shared_insertion" for item in report["evidence"])



def test_detect_suspected_correlations_flags_shared_rare_typo(tmp_path):
    from app.services.cross_position_locator import preview_cross_position_recovery
    from app.services.source_family import detect_suspected_correlations

    baseline = "第一段正常正文内容。\n\n第二段正常正文内容。\n\n第三段正常正文内容。"
    typo = "他把手里的包放在桌角，顺手拧开了那盏旧台灯。"
    snapshots = {
        "third_a": {
            "ch1": baseline + "\n\n" + typo,
            "ch2": baseline + "\n\n" + typo,
        },
        "third_b": {
            "ch1": baseline + "\n\n" + typo,
            "ch2": baseline + "\n\n" + typo,
        },
        "third_c": {"ch1": baseline, "ch2": baseline},
        "third_d": {"ch1": baseline, "ch2": baseline},
    }

    report = detect_suspected_correlations(snapshots)

    assert report["suspectedPairs"] == [
        {"sources": ["third_a", "third_b"], "chapterCount": 2}
    ]
    assert report["suspectedSourceIds"] == ["third_a", "third_b"]
    assert report["evidence"]
    assert all(item["signal"] == "shared_rare_fragment" for item in report["evidence"])

    # Ordinary prose that merely repeats across a paragraph boundary must not
    # be reported: every candidate n-gram has to survive the paragraph-level
    # control check.
    clean = {
        source_id: {
            "ch1": baseline + "\n\n第四段正常正文内容。\n\n第五段正常正文内容。",
            "ch2": baseline + "\n\n第六段正常正文内容。\n\n第七段正常正文内容。",
        }
        for source_id in ("third_a", "third_b", "third_c", "third_d")
    }
    assert detect_suspected_correlations(clean)["suspectedPairs"] == []

    db_path, book_id, _processor = _cp_recover_fixture(tmp_path)
    baseline_preview = preview_cross_position_recovery(db_path, book_id, window=10)
    assert baseline_preview["summary"]["eligibleCount"] == 1

    blocked = preview_cross_position_recovery(
        db_path,
        book_id,
        window=10,
        suspected_correlated_sources={"third_b"},
    )
    assert blocked["summary"]["eligibleCount"] == 0
    blocked_reasons = {
        reason for entry in blocked["ineligibleItems"] for reason in entry["reasons"]
    }
    assert "suspected_correlated_source" in blocked_reasons
    assert "single_source_only" in blocked_reasons

    all_blocked = preview_cross_position_recovery(
        db_path,
        book_id,
        window=10,
        suspected_correlated_sources=set(report["suspectedSourceIds"]),
    )
    assert all_blocked["summary"]["eligibleCount"] == 0
    assert all_blocked["ineligibleItems"]
    assert all(
        "suspected_correlated_source" in entry["reasons"]
        for entry in all_blocked["ineligibleItems"]
        if entry.get("targetIndex") in {20, 25, 30}
    )



# ── phase 5 (0.5.1): official TOC position reconcile ─────────────────────────


def test_reconcile_toc_positions_resolves_deleted_notice_and_shifted_chapters_without_losing_content(
    tmp_path,
):
    from app.services.aggregate_virtual_source import VIRTUAL_SOURCE_ID

    db_path = _setup_db(tmp_path, ai_enabled=False)
    book_id = "book:reconcile"
    _insert_book(db_path, book_id)
    processor = AggregateProcessor(db_path)
    storage = SharedBookStorage(root=db_path.parent / "library")
    book_dir = storage.shared_book_dir(book_name="测试书", author="作者")
    chapters_dir = book_dir / "chapters"
    chapters_dir.mkdir(parents=True, exist_ok=True)

    # Reproduces the live 天命之上 collision: a deleted zero-word leave notice
    # still occupies the position the official catalog now gives to a real
    # chapter, and a later insert put two full chapters on one index.
    rows = [
        # chapter_id suffix, index, source_chapter_id, title, status,
        # preview_only, content_length, source_word_count, manual, body
        ("ch1", 1, "official_src:ch1", "第一章 起风", "processed", 0, 3200, 3200, 0,
         "第一章正文。" * 60),
        ("notice2", 2, "official_src:notice2", "请个假", "fallback", 1, 0, 0, 0, ""),
        ("ch3", 3, "official_src:ch3", "第二章 大帝之资", "fallback", 1, 3100, 3208, 0,
         "第二章正文。" * 60),
        ("ch4", 4, "official_src:ch4", "第三章 有病", "fallback", 1, 3000, 3084, 0,
         "第三章正文。" * 60),
        ("ch5", 4, "official_src:ch5", "第四章 有狗", "fallback", 1, 3000, 3010, 0,
         "第四章正文。" * 60),
    ]
    files: dict[str, Path] = {}
    with sqlite3.connect(db_path) as conn:
        for suffix, index, source_id, title, status, preview, length, words, manual, body in rows:
            chapter_id = f"{book_id}:{suffix}"
            file_name = f"chapters/idx{index}-{suffix}.md"
            path = book_dir / file_name
            path.write_text(
                f"# {title}\n\n{body}\n", encoding="utf-8"
            )
            files[suffix] = path
            conn.execute(
                """
                INSERT INTO aggregate_chapter_tasks
                    (chapter_id, aggregate_book_id, source_chapter_id,
                     chapter_index, title, status, preview_only, content_length,
                     source_word_count, manual_supplement, content_file_path,
                     created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'), datetime('now'))
                """,
                (
                    chapter_id,
                    book_id,
                    source_id,
                    index,
                    title,
                    status,
                    preview,
                    length,
                    words,
                    manual,
                    str(path),
                ),
            )
        conn.commit()

    # The legacy per-index upsert could only keep one of two rows on index 4,
    # so chapter ch4 is missing from the index while its body sits on disk.
    legacy_index = {
        "schemaVersion": 2,
        "bookId": book_id,
        "chapters": [
            {
                "index": 1,
                "title": "第一章 起风",
                "file": "chapters/idx1-ch1.md",
                "sourceChapterId": "official_src:ch1",
                "status": "proofread_complete",
            },
            {
                "index": 3,
                "title": "第二章 大帝之资",
                "file": "chapters/idx3-ch3.md",
                "sourceChapterId": "official_src:ch3",
                "status": "preview",
            },
            {
                "index": 4,
                "title": "第四章 有狗",
                "file": "chapters/idx4-ch5.md",
                "sourceChapterId": "official_src:ch5",
                "status": "preview",
            },
        ],
    }
    storage.atomic_write_json(
        storage.chapter_index_path(book_name="测试书", author="作者"), legacy_index
    )

    official = [
        {"chapterId": "official_src:ch1", "title": "第一章 起风"},
        {"chapterId": "official_src:ch3", "title": "第二章 大帝之资"},
        {"chapterId": "official_src:ch4", "title": "第三章 有病"},
        {"chapterId": "official_src:ch5", "title": "第四章 有狗"},
        {"chapterId": "official_src:ch6", "title": "第五章 畜生们"},
    ]

    # A truncated catalog must never look like "the author deleted everything".
    short = processor.reconcile_toc_positions(book_id, official[:2], apply=True)
    assert short["ok"] is False
    assert short["reason"] == "toc_too_short_for_reconcile"
    with sqlite3.connect(db_path) as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM aggregate_chapter_tasks WHERE aggregate_book_id = ?",
            (book_id,),
        ).fetchone()[0] == 5

    dry = processor.reconcile_toc_positions(book_id, official, apply=False)
    assert dry["ok"] is True
    assert dry["applied"] is False
    assert dry["reason"] == "dry_run"
    assert dry["blockedConflicts"] == []
    assert [item["chapterId"] for item in dry["removedNotices"]] == [
        f"{book_id}:notice2"
    ]
    assert dry["removedUnprocessed"] == []
    assert dry["orphanKept"] == []
    assert {(item["fromIndex"], item["toIndex"]) for item in dry["moves"]} == {
        (3, 2),
        (4, 3),
    }
    with sqlite3.connect(db_path) as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM aggregate_chapter_tasks WHERE aggregate_book_id = ?",
            (book_id,),
        ).fetchone()[0] == 5
    assert len(
        storage._read_json(
            storage.chapter_index_path(book_name="测试书", author="作者")
        )["chapters"]
    ) == 3

    applied = processor.reconcile_toc_positions(book_id, official, apply=True)
    assert applied["ok"] is True
    assert applied["applied"] is True
    assert applied["movedCount"] == 2
    assert applied["removedNoticeCount"] == 1
    assert applied["removedUnprocessedCount"] == 0
    assert applied["orphanKeptCount"] == 0
    assert applied["chapterIndexSync"]["restored"] == 1

    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        layout = [
            dict(row)
            for row in conn.execute(
                """
                SELECT chapter_id, source_chapter_id, chapter_index, title
                FROM aggregate_chapter_tasks
                WHERE aggregate_book_id = ?
                ORDER BY chapter_index ASC
                """,
                (book_id,),
            )
        ]
        logs = conn.execute(
            """
            SELECT COUNT(*) FROM aggregate_operation_logs
            WHERE aggregate_book_id = ? AND operation_type = 'toc_position_reconcile'
            """,
            (book_id,),
        ).fetchone()[0]
        snapshots = conn.execute(
            "SELECT COUNT(*) FROM aggregate_source_snapshots WHERE aggregate_book_id = ?",
            (book_id,),
        ).fetchone()[0]

    # The deleted notice is gone, both real chapters keep their own position and
    # no positive-word chapter was dropped.
    assert [(row["source_chapter_id"], row["chapter_index"]) for row in layout] == [
        ("official_src:ch1", 1),
        ("official_src:ch3", 2),
        ("official_src:ch4", 3),
        ("official_src:ch5", 4),
    ]
    assert logs == 1
    assert snapshots == 0

    index_payload = storage._read_json(
        storage.chapter_index_path(book_name="测试书", author="作者")
    )
    index_entries = index_payload["chapters"]
    assert [entry["index"] for entry in index_entries] == [1, 2, 3, 4]
    assert len({entry["index"] for entry in index_entries}) == len(index_entries)
    by_source = {
        entry["sourceChapterId"]: entry for entry in index_entries
    }
    assert set(by_source) == {
        "official_src:ch1",
        "official_src:ch3",
        "official_src:ch4",
        "official_src:ch5",
    }
    # The previously overwritten chapter is back with its original file name.
    assert by_source["official_src:ch4"]["file"].endswith("idx4-ch4.md")
    assert by_source["official_src:ch5"]["file"].endswith("idx4-ch5.md")

    # Every body is still on disk and still readable.
    for suffix in ("ch3", "ch4", "ch5"):
        text = files[suffix].read_text(encoding="utf-8")
        assert "正文。" in text

    library = LibraryBooksService(
        db_path=db_path, shared_book_storage=storage
    )
    for suffix, expected in (
        ("ch4", "第三章正文。"),
        ("ch5", "第四章正文。"),
    ):
        chapter_id = None
        for entry in index_entries:
            if entry["sourceChapterId"] == f"official_src:{suffix}":
                aggregate_url = make_aggregate_chapter_url(
                    aggregate_book_id=book_id,
                    source_chapter_id=entry["sourceChapterId"],
                    title=entry["title"],
                    index=entry["index"],
                )
                chapter_id = encode_chapter_id(VIRTUAL_SOURCE_ID, aggregate_url)
                break
        assert chapter_id
        payload = library.read_shared_chapter(chapter_id, published_only=False)
        assert payload is not None
        assert expected in str(payload.get("content") or "")

    # A second run is a no-op: the plan is empty and nothing moves.
    stable = processor.reconcile_toc_positions(book_id, official, apply=True)
    assert stable["ok"] is True
    assert stable["applied"] is False
    assert stable["reason"] == "already_aligned"


def test_read_shared_chapter_resolves_moved_virtual_chapter_id_without_hitting_neighbor(
    tmp_path,
):
    """A reconciled position must not break the reader's own chapter id.

    ``chapter_id`` embeds the index it was created with, and
    ``reconcile_toc_positions`` only rewrites ``chapter_index`` (the primary key
    stays stable so bindings do not cascade). Reading therefore has to match the
    exact ``readChapterId`` first; matching on the embedded index picked up the
    chapter that had just moved into the old slot.
    """
    from app.services.aggregate_virtual_source import VIRTUAL_SOURCE_ID

    db_path = _setup_db(tmp_path, ai_enabled=False)
    book_id = "book:reconcile-read"
    _insert_book(db_path, book_id)
    processor = AggregateProcessor(db_path)
    storage = SharedBookStorage(root=db_path.parent / "library")
    book_dir = storage.shared_book_dir(book_name="测试书", author="作者")
    (book_dir / "chapters").mkdir(parents=True, exist_ok=True)

    rows = [
        ("ch1", 1, "official_src:ch1", "第一章 起风", "第一章独有正文。" * 40),
        ("notice2", 2, "official_src:notice2", "请个假", ""),
        ("ch3", 3, "official_src:ch3", "第二章 大帝之资", "第二章独有正文。" * 40),
        ("ch4", 4, "official_src:ch4", "第三章 有病", "第三章独有正文。" * 40),
        ("ch5", 4, "official_src:ch5", "第四章 有狗", "第四章独有正文。" * 40),
    ]
    virtual_ids: dict[str, str] = {}
    with sqlite3.connect(db_path) as conn:
        for suffix, index, source_chapter_id, title, body in rows:
            chapter_id = encode_chapter_id(
                VIRTUAL_SOURCE_ID,
                make_aggregate_chapter_url(
                    book_id, source_chapter_id, title=title, index=index
                ),
            )
            virtual_ids[suffix] = chapter_id
            file_name = f"chapters/idx{index}-{suffix}.md"
            path = book_dir / file_name
            path.write_text(f"# {title}\n\n{body}\n", encoding="utf-8")
            conn.execute(
                """
                INSERT INTO aggregate_chapter_tasks
                    (chapter_id, aggregate_book_id, source_chapter_id,
                     chapter_index, title, status, preview_only, content_length,
                     source_word_count, manual_supplement, content_file_path,
                     created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, 'fallback', 1, ?, ?, 0, ?,
                        datetime('now'), datetime('now'))
                """,
                (
                    chapter_id,
                    book_id,
                    source_chapter_id,
                    index,
                    title,
                    len(body),
                    3200 if body else 0,
                    str(path),
                ),
            )
        conn.commit()

    storage.atomic_write_json(
        storage.chapter_index_path(book_name="测试书", author="作者"),
        {
            "schemaVersion": 2,
            "bookId": book_id,
            "chapters": [
                {
                    "index": 1,
                    "title": "第一章 起风",
                    "file": "chapters/idx1-ch1.md",
                    "sourceChapterId": "official_src:ch1",
                    "status": "preview",
                },
                {
                    "index": 3,
                    "title": "第二章 大帝之资",
                    "file": "chapters/idx3-ch3.md",
                    "sourceChapterId": "official_src:ch3",
                    "status": "preview",
                },
                {
                    "index": 4,
                    "title": "第四章 有狗",
                    "file": "chapters/idx4-ch5.md",
                    "sourceChapterId": "official_src:ch5",
                    "status": "preview",
                },
            ],
        },
    )

    official = [
        {"chapterId": "official_src:ch1", "title": "第一章 起风"},
        {"chapterId": "official_src:ch3", "title": "第二章 大帝之资"},
        {"chapterId": "official_src:ch4", "title": "第三章 有病"},
        {"chapterId": "official_src:ch5", "title": "第四章 有狗"},
        {"chapterId": "official_src:ch6", "title": "第五章 畜生们"},
    ]
    applied = processor.reconcile_toc_positions(book_id, official, apply=True)
    assert applied["ok"] is True
    assert applied["applied"] is True
    assert {(item["fromIndex"], item["toIndex"]) for item in applied["moves"]} == {
        (3, 2),
        (4, 3),
    }

    library = LibraryBooksService(db_path=db_path, shared_book_storage=storage)
    _book, _book_dir, records = library._shared_chapter_catalog(book_id)
    by_title = {str(item.get("title") or ""): item for item in records}

    moved = {
        # title -> (chapter_id suffix, new index, unique body marker)
        "第二章 大帝之资": ("ch3", 2, "第二章独有正文。"),
        "第三章 有病": ("ch4", 3, "第三章独有正文。"),
        "第四章 有狗": ("ch5", 4, "第四章独有正文。"),
    }
    for title, (suffix, expected_index, marker) in moved.items():
        record = by_title[title]
        assert int(record["chapterIndex"]) == expected_index
        read_id = str(record["readChapterId"])
        # The id still embeds the pre-reconcile index on purpose.
        assert read_id == virtual_ids[suffix]
        chapter = library.read_shared_chapter(read_id, published_only=False)
        assert chapter is not None, f"{title} became unreadable after reconcile"
        assert chapter["title"] == title
        assert marker in str(chapter.get("content") or "")

    # The deleted notice is gone and no positive-word chapter was dropped.
    assert "请个假" not in by_title
    assert int(by_title["第一章 起风"]["chapterIndex"]) == 1

    # A forged id that only matches by position must still be rejected.
    forged = encode_chapter_id(
        VIRTUAL_SOURCE_ID,
        make_aggregate_chapter_url(
            book_id, "official_src:forged", title="伪造章节", index=2
        ),
    )
    assert library.read_shared_chapter(forged, published_only=False) is None
