"""Tests for realtime search job API."""

import pytest
import asyncio
import sqlite3
import json
from types import SimpleNamespace
from fastapi.testclient import TestClient
from app.main import app
from app.storage.db import initialize_database
from app.services.search_jobs import SearchJobService
from app.services.search_coordinator import (
    SearchCoordinator,
    SearchJob,
    SearchSession,
)
from app.source_plugins.errors import BrowserRequired
from app.source_plugins.models import LoadedPlugin, PluginMetadata
from app.source_plugins.scheduler import PluginScheduler
import app.source_plugins.scheduler as scheduler_module
from app.core.app_config import AppConfig
import app.core.app_config as app_config_module

client = TestClient(app)

@pytest.fixture(autouse=True)
def setup_db(tmp_path, monkeypatch):
    app_config_path = tmp_path / "app_config.json"
    # Reset the global AppConfig singleton so tests in this file are not
    # affected by config changes made by other test modules.
    monkeypatch.setattr(app_config_module, "APP_CONFIG_PATH", app_config_path)
    AppConfig.reset()

    db = tmp_path / "test.db"
    monkeypatch.setattr("app.config.DB_PATH", db)
    monkeypatch.setattr("app.services.search_coordinator.DB_PATH", db)
    monkeypatch.setattr("app.services.cache.DB_PATH", db)
    initialize_database(db)

    login = client.post(
        "/api/auth/login",
        json={"username": "admin", "password": "admin123"},
    )
    assert login.status_code == 200

    # Isolate tests from the global console service singleton so that
    # background sessions created in one test are not reused by the next.
    from app.api.console import _search_service
    from app.services.library_books import library_books_service
    from app.source_plugins.scheduler import PluginScheduler

    search_service = SearchJobService()
    search_service._coordinator.scheduler = PluginScheduler()
    monkeypatch.setattr("app.api.console._search_service", search_service)
    monkeypatch.setattr(library_books_service, "db_path", db)
    yield
    AppConfig.reset()


def test_realtime_app_config_uses_per_test_path(tmp_path):
    assert AppConfig.get().path == tmp_path / "app_config.json"


class FakeSchedulerBase:
    """Minimal scheduler double that satisfies SearchCoordinator's runtime contract."""

    def _search_priority_plugins(self, plugins):
        return sorted(
            plugins,
            key=lambda p: (
                0 if p.metadata.is_official_source() else 1,
                getattr(p.metadata, "priority", 50) or 50,
                p.metadata.name or "",
                p.metadata.id,
            ),
        )

    async def search_one(self, source_id, keyword, page):
        plugin = self._plugins.get(source_id)
        if plugin is None:
            return {"items": [], "error": None, "latencyMs": 0, "proxyUsed": False}
        ctx = self._make_ctx(source_id)
        try:
            raw_items = await plugin.source.search(ctx, keyword, page)
            items = []
            for item in raw_items or []:
                if isinstance(item, dict):
                    item.setdefault("sourceId", plugin.metadata.id)
                    item.setdefault("sourceName", plugin.metadata.name)
                    items.append(item)
            return {"items": items, "error": None, "latencyMs": 0, "proxyUsed": False}
        except Exception as exc:
            code = getattr(exc, "code", "PLUGIN_RUNTIME_ERROR")
            url = getattr(exc, "url", "") or ""
            extra = {}
            if code in {"BROWSER_REQUIRED", "CLOUDFLARE_REQUIRED"}:
                extra["bypassRequired"] = True
            error = {
                "sourceId": plugin.metadata.id,
                "stage": "search",
                "code": code,
                "message": str(exc),
                "url": url,
                "extra": extra,
            }
            return {"items": [], "error": error, "latencyMs": 0, "proxyUsed": False}
        finally:
            await ctx._fetcher.close()


def _plugin_from_metadata(metadata_dict, source):
    return type("Plugin", (), {
        "metadata": PluginMetadata.from_dict(metadata_dict),
        "source": source,
        "capabilities": ["search"],
    })()


def test_create_search_job():
    response = client.post("/api/console/search-jobs", json={"keyword": "凡人修仙传", "page": 1, "limit": 3})
    assert response.status_code == 200
    data = response.json()
    assert "jobId" in data
    assert data["status"] == "running"
    assert data["sourceCount"] == 3
    assert data["completedCount"] == 0
    assert data["events"][0]["type"] == "queued"


def test_create_search_job_exposes_immediate_progress_event():
    response = client.post("/api/console/search-jobs", json={"keyword": "凡人修仙传", "page": 1, "limit": 2})
    job_id = response.json()["jobId"]

    events_response = client.get(f"/api/console/search-jobs/{job_id}/events")

    assert events_response.status_code == 200
    events = events_response.json()["events"]
    assert events
    assert events[0]["type"] == "queued"
    assert events[0]["sourceCount"] == 2


def test_get_search_job():
    create = client.post("/api/console/search-jobs", json={"keyword": "test", "page": 1, "limit": 2})
    job_id = create.json()["jobId"]
    response = client.get(f"/api/console/search-jobs/{job_id}")
    assert response.status_code == 200
    data = response.json()
    assert data["jobId"] == job_id


def test_get_missing_search_job_returns_404():
    response = client.get("/api/console/search-jobs/missing")

    assert response.status_code == 404
    assert response.json()["detail"] == "任务不存在"


def test_cancel_search_job():
    create = client.post("/api/console/search-jobs", json={"keyword": "test", "page": 1, "limit": 2})
    job_id = create.json()["jobId"]
    response = client.post(f"/api/console/search-jobs/{job_id}/cancel")
    assert response.status_code == 200
    data = response.json()
    assert data["cancelled"] is True


def test_cancel_completed_search_job_is_noop():
    service = SearchJobService()
    job = service.create_job("test", page=1, limit=0)
    job.status = "completed"

    assert service.cancel_job(job.job_id) is False
    assert job.status == "completed"


@pytest.mark.asyncio
async def test_search_job_exposes_first_source_result_before_all_sources_finish(monkeypatch):
    service = SearchJobService()
    slow_started = asyncio.Event()
    slow_can_finish = asyncio.Event()

    class FastSource:
        async def search(self, ctx, keyword, page):
            return [{"name": keyword, "author": "作者甲", "bookUrl": "https://fast.example/book/1"}]

    class SlowSource:
        async def search(self, ctx, keyword, page):
            slow_started.set()
            await slow_can_finish.wait()
            return [{"name": f"{keyword} 慢源", "author": "作者乙", "bookUrl": "https://slow.example/book/1"}]

    class FakeContext:
        class Fetcher:
            async def close(self):
                return None

        _fetcher = Fetcher()

    class FakeScheduler(FakeSchedulerBase):
        def __init__(self):
            self.plugins = [
                _plugin_from_metadata({
                    "contractVersion": "1.0",
                    "id": "fast_source",
                    "name": "Fast Source",
                    "version": "0.1.0",
                    "type": "source",
                    "domains": ["fast.example"],
                    "baseUrls": ["https://fast.example"],
                    "capabilities": ["search"],
                    "auth": {"mode": "none"},
                    "content": {"access": "free"},
                    "tags": [],
                }, FastSource()),
                _plugin_from_metadata({
                    "contractVersion": "1.0",
                    "id": "slow_source",
                    "name": "Slow Source",
                    "version": "0.1.0",
                    "type": "source",
                    "domains": ["slow.example"],
                    "baseUrls": ["https://slow.example"],
                    "capabilities": ["search"],
                    "auth": {"mode": "none"},
                    "content": {"access": "free"},
                    "tags": [],
                }, SlowSource()),
            ]
            self._plugins = {p.metadata.id: p for p in self.plugins}

        def _enabled_plugins(self):
            return self.plugins

        def _make_ctx(self, source_id):
            return FakeContext()

        def search_timeout_for_plugin(self, plugin):
            return 30

    service._coordinator.scheduler = FakeScheduler()
    job = service._coordinator._create_job("剑宗外门", page=1, source_ids=None, limit=2, search_mode="source")
    service._coordinator._jobs[job.job_id] = job

    runner = asyncio.create_task(service.run_job(job.job_id))
    await asyncio.wait_for(slow_started.wait(), timeout=1)

    for _ in range(20):
        if job.candidate_groups:
            break
        await asyncio.sleep(0.05)

    assert job.status == "running"
    assert job.candidate_groups
    assert job.candidate_groups[0]["items"][0]["sourceId"] == "fast_source"
    assert "done" not in [event["type"] for event in job.events]

    slow_can_finish.set()
    await runner


@pytest.mark.asyncio
async def test_search_job_honors_max_concurrency(monkeypatch):
    cfg = AppConfig.get()
    monkeypatch.setitem(cfg._data.setdefault("search", {}), "globalSourceConcurrency", 2)

    service = SearchJobService()
    active_count = 0
    max_active_count = 0

    class CountingSource:
        async def search(self, ctx, keyword, page):
            nonlocal active_count, max_active_count
            active_count += 1
            max_active_count = max(max_active_count, active_count)
            await asyncio.sleep(0.02)
            active_count -= 1
            return [{"name": keyword, "author": "作者", "bookUrl": f"https://{ctx.source_id}.example/book/1"}]

    class FakeContext:
        def __init__(self, source_id):
            self.source_id = source_id
            self._fetcher = self.Fetcher()

        class Fetcher:
            async def close(self):
                return None

    def make_plugin(index):
        source_id = f"source_{index}"
        return _plugin_from_metadata({
            "contractVersion": "1.0",
            "id": source_id,
            "name": f"Source {index}",
            "version": "0.1.0",
            "type": "source",
            "domains": [f"{source_id}.example"],
            "baseUrls": [f"https://{source_id}.example"],
            "capabilities": ["search"],
            "auth": {"mode": "none"},
            "content": {"access": "free"},
            "tags": [],
        }, CountingSource())

    class FakeScheduler(FakeSchedulerBase):
        plugins = [make_plugin(index) for index in range(5)]

        def __init__(self):
            self._plugins = {p.metadata.id: p for p in self.plugins}

        def _enabled_plugins(self):
            return self.plugins

        def _make_ctx(self, source_id):
            return FakeContext(source_id)

        def search_timeout_for_plugin(self, plugin):
            return 30

    service._coordinator.scheduler = FakeScheduler()
    job = service._coordinator._create_job("并发样例", page=1, source_ids=None, limit=5, search_mode="source")
    service._coordinator._jobs[job.job_id] = job

    await service.run_job(job.job_id)

    assert job.status == "completed"
    assert job.success_count == 5
    assert max_active_count == 2


@pytest.mark.asyncio
async def test_cancel_search_job_stops_pending_sources(monkeypatch):
    service = SearchJobService()
    source_started = asyncio.Event()

    class BlockingSource:
        async def search(self, ctx, keyword, page):
            source_started.set()
            await asyncio.sleep(30)
            return []

    class FakeContext:
        class Fetcher:
            async def close(self):
                return None

        _fetcher = Fetcher()

    class FakeScheduler(FakeSchedulerBase):
        plugin = _plugin_from_metadata({
            "contractVersion": "1.0",
            "id": "blocking_source",
            "name": "Blocking Source",
            "version": "0.1.0",
            "type": "source",
            "domains": ["blocking.example"],
            "baseUrls": ["https://blocking.example"],
            "capabilities": ["search"],
            "auth": {"mode": "none"},
            "content": {"access": "free"},
            "tags": [],
        }, BlockingSource())

        def __init__(self):
            self._plugins = {self.plugin.metadata.id: self.plugin}

        def _enabled_plugins(self):
            return [self.plugin]

        def _make_ctx(self, source_id):
            return FakeContext()

        def search_timeout_for_plugin(self, plugin):
            return 30

    cfg = AppConfig.get()
    monkeypatch.setitem(cfg._data.setdefault("search", {}), "firstResultTimeoutSeconds", 0.3)

    service._coordinator.scheduler = FakeScheduler()
    job = service._coordinator._create_job("剑宗外门", page=1, source_ids=None, limit=1, search_mode="source")
    service._coordinator._jobs[job.job_id] = job

    runner = asyncio.create_task(service.run_job(job.job_id))
    await asyncio.wait_for(source_started.wait(), timeout=1)

    assert service.cancel_job(job.job_id) is True
    # The coordinator shields the actual network task so it may keep running in
    # the background, but the job runner itself should return promptly.
    await asyncio.wait_for(runner, timeout=2)

    assert job.status == "cancelled"
    assert "cancelled" in [event["type"] for event in job.events]


def test_search_stream():
    response = client.get("/api/console/search/stream?keyword=test&limit=2")
    assert response.status_code == 200
    assert response.headers["content-type"] == "text/event-stream; charset=utf-8"


def test_search_job_candidates_endpoint():
    create = client.post("/api/console/search-jobs", json={"keyword": "test", "page": 1, "limit": 2})
    job_id = create.json()["jobId"]
    response = client.get(f"/api/console/search-jobs/{job_id}/candidates")
    assert response.status_code == 200
    data = response.json()
    assert data["jobId"] == job_id
    assert "items" in data


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "live_result",
    [
        {"items": [], "error": None, "latencyMs": 3, "proxyUsed": False},
        {
            "items": [],
            "error": {"sourceId": "fixture_cached", "code": "PLUGIN_RUNTIME_ERROR", "message": "network error"},
            "latencyMs": 3,
            "proxyUsed": False,
        },
    ],
)
async def test_search_one_uses_cache_for_fast_empty_or_error(monkeypatch, live_result):
    service = SearchJobService()
    coordinator = service._coordinator

    class FakeScheduler:
        _plugins = {}

        async def search_one(self, source_id, keyword, page):
            return dict(live_result)

    coordinator.scheduler = FakeScheduler()
    monkeypatch.setattr(
        coordinator,
        "_query_source_cache",
        lambda keyword, source_id: [{"name": "剑宗外门", "bookUrl": "https://cached.example/book/1"}],
    )

    result = await coordinator._search_one(
        {"sourceId": "fixture_cached", "bookSourceName": "缓存源"},
        "剑宗外门",
        1,
        timeout=1,
    )

    assert result["_cache_fallback"] is True
    assert result["items"][0]["freshness"] == "cached"
    assert result["items"][0]["sourceId"] == "fixture_cached"


@pytest.mark.asyncio
async def test_search_job_marks_browser_required_as_bypass_error(monkeypatch):
    service = SearchJobService()

    class FakeSource:
        async def search(self, ctx, keyword, page):
            raise BrowserRequired("browser verification required", url="https://example.com/search")

    class FakeContext:
        class Fetcher:
            async def close(self):
                return None

        _fetcher = Fetcher()

    class FakeScheduler(FakeSchedulerBase):
        def __init__(self):
            self.plugin = _plugin_from_metadata({
                "contractVersion": "1.0",
                "id": "fixture_browser",
                "name": "Fixture Browser",
                "version": "0.1.0",
                "type": "source",
                "domains": ["example.com"],
                "baseUrls": ["https://example.com"],
                "capabilities": ["search"],
                "auth": {"mode": "none"},
                "content": {"access": "free"},
                "browser": {"mode": "required"},
                "tags": [],
            }, FakeSource())
            self._plugins = {self.plugin.metadata.id: self.plugin}

        def _enabled_plugins(self):
            return [self.plugin]

        def _make_ctx(self, source_id):
            return FakeContext()

        def search_timeout_for_plugin(self, plugin):
            return 30

    service._coordinator.scheduler = FakeScheduler()
    job = service._coordinator._create_job("剑宗外门", page=1, source_ids=None, limit=1, search_mode="source")
    service._coordinator._jobs[job.job_id] = job

    await service.run_job(job.job_id)

    event_types = [event["type"] for event in job.events]
    assert "source_complete" in event_types
    assert "source_timeout" not in event_types
    error_event = next(
        (event for event in job.events if event["type"] == "source_complete" and event.get("error")),
        None,
    )
    assert error_event is not None
    assert error_event["error"]["code"] == "BROWSER_REQUIRED"
    assert error_event["error"]["extra"]["bypassRequired"] is True


@pytest.mark.asyncio
async def test_search_job_does_not_preflight_cloudflare_browser_source(monkeypatch):
    service = SearchJobService()

    class FakeSource:
        async def search(self, ctx, keyword, page):
            raise BrowserRequired("browser bypass required", url="https://example.com/rank")

    class FakeContext:
        class Fetcher:
            async def close(self):
                return None

        _fetcher = Fetcher()

    class FakeScheduler(FakeSchedulerBase):
        def __init__(self):
            self.plugin = _plugin_from_metadata({
                "contractVersion": "1.0",
                "id": "fixture_cf",
                "name": "Fixture CF",
                "version": "0.1.0",
                "type": "source",
                "domains": ["example.com"],
                "baseUrls": ["https://example.com"],
                "capabilities": ["search"],
                "auth": {"mode": "none"},
                "content": {"access": "free"},
                "browser": {
                    "mode": "required",
                    "reason": "cloudflare_verification",
                },
                "tags": [],
            }, FakeSource())
            self._plugins = {self.plugin.metadata.id: self.plugin}

        def _enabled_plugins(self):
            return [self.plugin]

        def _make_ctx(self, source_id):
            return FakeContext()

        def search_timeout_for_plugin(self, plugin):
            return 30

    service._coordinator.scheduler = FakeScheduler()
    job = service._coordinator._create_job("剑宗外门", page=1, source_ids=None, limit=1, search_mode="source")
    service._coordinator._jobs[job.job_id] = job

    await service.run_job(job.job_id)

    event_types = [event["type"] for event in job.events]
    assert "source_complete" in event_types
    assert job.completed_count == 1
    error_event = next(
        (event for event in job.events if event["type"] == "source_complete" and event.get("error")),
        None,
    )
    assert error_event is not None
    assert error_event["error"]["extra"]["bypassRequired"] is True


@pytest.mark.asyncio
async def test_search_job_skips_cloudflare_preflight_when_search_provider_fallback_declared(monkeypatch):
    service = SearchJobService()

    class FakeSource:
        async def search(self, ctx, keyword, page):
            return [{
                "sourceId": "fixture_cf_fallback",
                "name": keyword,
                "author": "作者",
                "bookUrl": "https://www.69shuba.com/book/1.htm",
            }]

    class FakeContext:
        class Fetcher:
            async def close(self):
                return None

        _fetcher = Fetcher()

    class FakeScheduler(FakeSchedulerBase):
        def __init__(self):
            self.plugin = _plugin_from_metadata({
                "contractVersion": "1.0",
                "id": "fixture_cf_fallback",
                "name": "Fixture CF Fallback",
                "version": "0.1.0",
                "type": "source",
                "domains": ["69shuba.com"],
                "baseUrls": ["https://www.69shuba.com"],
                "capabilities": ["search"],
                "auth": {"mode": "none"},
                "content": {"access": "free"},
                "browser": {
                    "mode": "required",
                    "reason": "cloudflare_verification",
                },
                "accessStrategy": {"search": "search_provider"},
                "tags": [],
            }, FakeSource())
            self._plugins = {self.plugin.metadata.id: self.plugin}

        def _enabled_plugins(self):
            return [self.plugin]

        def _make_ctx(self, source_id):
            return FakeContext()

        def search_timeout_for_plugin(self, plugin):
            return 30

    service._coordinator.scheduler = FakeScheduler()
    job = service._coordinator._create_job("剑宗外门", page=1, source_ids=None, limit=1, search_mode="source")
    service._coordinator._jobs[job.job_id] = job

    await service.run_job(job.job_id)

    event_types = [event["type"] for event in job.events]
    assert "source_verification_required" not in event_types
    assert job.completed_count == 1
    assert job.success_count == 1
    assert job.candidate_groups[0]["name"] == "剑宗外门"


@pytest.mark.asyncio
async def test_search_job_records_candidate_books_for_bookshelf(monkeypatch):
    import app.config as config

    service = SearchJobService()

    class FakeSource:
        async def search(self, ctx, keyword, page):
            return [{
                "sourceId": "fixture_bookshelf",
                "sourceName": "Fixture Bookshelf",
                "name": keyword,
                "author": "作者甲",
                "bookUrl": "https://bookshelf.example/book/1",
                "lastChapter": "第一章 起点",
            }]

    class FakeContext:
        class Fetcher:
            async def close(self):
                return None

        _fetcher = Fetcher()

    class FakeScheduler(FakeSchedulerBase):
        plugin = _plugin_from_metadata({
            "contractVersion": "1.0",
            "id": "fixture_bookshelf",
            "name": "Fixture Bookshelf",
            "version": "0.1.0",
            "type": "source",
            "domains": ["bookshelf.example"],
            "baseUrls": ["https://bookshelf.example"],
            "capabilities": ["search"],
            "auth": {"mode": "none"},
            "content": {"access": "free"},
            "tags": [],
        }, FakeSource())

        def __init__(self):
            self._plugins = {self.plugin.metadata.id: self.plugin}

        def _enabled_plugins(self):
            return [self.plugin]

        def _make_ctx(self, source_id):
            return FakeContext()

        def search_timeout_for_plugin(self, plugin):
            return 30

    service._coordinator.scheduler = FakeScheduler()
    job = service._coordinator._create_job("书架样例", page=1, source_ids=None, limit=1, search_mode="source")
    service._coordinator._jobs[job.job_id] = job

    await service.run_job(job.job_id)

    assert job.status == "completed"
    book_id = job.result["items"][0]["bookId"]
    with sqlite3.connect(config.DB_PATH) as conn:
        row = conn.execute(
            "SELECT book_id, name, author, selected_source_id, last_chapter FROM book_records WHERE book_id = ?",
            (book_id,),
        ).fetchone()

    assert row == (book_id, "书架样例", "作者甲", "fixture_bookshelf", "第一章 起点")


@pytest.mark.asyncio
async def test_search_snapshot_includes_raw_items_and_candidate_groups(monkeypatch):
    service = SearchJobService()

    class SourceA:
        async def search(self, ctx, keyword, page):
            return [{
                "name": keyword,
                "author": "作者甲",
                "bookUrl": "https://a.example/book/1",
                "lastChapter": "第一章",
            }]

    class SourceB:
        async def search(self, ctx, keyword, page):
            return [{
                "name": keyword,
                "author": "作者甲",
                "bookUrl": "https://b.example/book/1",
                "lastChapter": "第二章",
            }]

    class FakeContext:
        class Fetcher:
            async def close(self):
                return None

        _fetcher = Fetcher()

    def plugin(source_id, name, source):
        return _plugin_from_metadata({
            "contractVersion": "1.0",
            "id": source_id,
            "name": name,
            "version": "0.1.0",
            "type": "source",
            "domains": [f"{source_id}.example"],
            "baseUrls": [f"https://{source_id}.example"],
            "capabilities": ["search"],
            "auth": {"mode": "none"},
            "content": {"access": "free"},
            "tags": [],
        }, source)

    class FakeScheduler(FakeSchedulerBase):
        plugins = [
            plugin("source_a", "Source A", SourceA()),
            plugin("source_b", "Source B", SourceB()),
        ]

        def __init__(self):
            self._plugins = {p.metadata.id: p for p in self.plugins}

        def _enabled_plugins(self):
            return self.plugins

        def _make_ctx(self, source_id):
            return FakeContext()

        def search_timeout_for_plugin(self, plugin):
            return 30

    service._coordinator.scheduler = FakeScheduler()
    job = service._coordinator._create_job("聚合样例", page=1, source_ids=None, limit=2, search_mode="source")
    service._coordinator._jobs[job.job_id] = job

    await service.run_job(job.job_id)

    result_source_ids = [item["sourceId"] for item in job.result["items"]]
    assert result_source_ids.count("source_a") == 1
    assert result_source_ids.count("source_b") == 1
    assert "legadohub_ai_aggregate" not in result_source_ids

    snapshot = service._coordinator.snapshot(job)
    source_ids = [item["sourceId"] for item in snapshot["items"]]
    assert source_ids.count("source_a") == 1
    assert source_ids.count("source_b") == 1
    assert snapshot["candidateGroups"]
    assert snapshot["candidateGroups"][0]["name"] == "聚合样例"


@pytest.mark.skip(
    reason=(
        "当前 snapshot() 只在命中共享书库书籍时注入 AI 聚合源，"
        "不再根据 contentWorkflow.returnOnlyAggregateSource 自动生成虚拟聚合源；"
        "admin_settings 表也已移除，无法通过原方式配置该行为。"
    )
)
@pytest.mark.asyncio
async def test_search_snapshot_can_return_only_virtual_aggregate_source(monkeypatch):
    import app.config as config

    service = SearchJobService()

    class FakeSource:
        async def search(self, ctx, keyword, page):
            return [{
                "name": keyword,
                "author": "作者甲",
                "bookUrl": "https://a.example/book/1",
            }]

    class FakeContext:
        class Fetcher:
            async def close(self):
                return None

        _fetcher = Fetcher()

    class FakeScheduler(FakeSchedulerBase):
        plugin = _plugin_from_metadata({
            "contractVersion": "1.0",
            "id": "source_a",
            "name": "Source A",
            "version": "0.1.0",
            "type": "source",
            "domains": ["a.example"],
            "baseUrls": ["https://a.example"],
            "capabilities": ["search"],
            "auth": {"mode": "none"},
            "content": {"access": "free"},
            "tags": [],
        }, FakeSource())

        def __init__(self):
            self._plugins = {self.plugin.metadata.id: self.plugin}

        def _enabled_plugins(self):
            return [self.plugin]

        def _make_ctx(self, source_id):
            return FakeContext()

        def search_timeout_for_plugin(self, plugin):
            return 30

    with sqlite3.connect(config.DB_PATH) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO admin_settings (key, value_json) VALUES (?, ?)",
            (
                "contentWorkflow",
                json.dumps({"returnOnlyAggregateSource": True}, ensure_ascii=False),
            ),
        )
        conn.commit()

    service._coordinator.scheduler = FakeScheduler()
    job = service.create_job("聚合样例", page=1, limit=1)

    await service.run_job(job.job_id)

    snapshot = service._coordinator.snapshot(job)
    assert [item["sourceId"] for item in snapshot["items"]] == ["legadohub_ai_aggregate"]


@pytest.mark.skip(
    reason=(
        "SearchCoordinator 当前只持久化搜索任务摘要和 search_results，"
        "不再持久化事件流；事件仅保留在内存中，因此从 DB 恢复的作业无法保留原事件。"
    )
)
@pytest.mark.asyncio
async def test_search_job_persists_completed_result_and_events(monkeypatch):
    service = SearchJobService()

    class FakeSource:
        async def search(self, ctx, keyword, page):
            return [{
                "name": keyword,
                "author": "作者甲",
                "bookUrl": "https://persist.example/book/1",
            }]

    class FakeContext:
        class Fetcher:
            async def close(self):
                return None

        _fetcher = Fetcher()

    class FakeScheduler(FakeSchedulerBase):
        plugin = _plugin_from_metadata({
            "contractVersion": "1.0",
            "id": "persist_source",
            "name": "Persist Source",
            "version": "0.1.0",
            "type": "source",
            "domains": ["persist.example"],
            "baseUrls": ["https://persist.example"],
            "capabilities": ["search"],
            "auth": {"mode": "none"},
            "content": {"access": "free"},
            "tags": [],
        }, FakeSource())

        def __init__(self):
            self._plugins = {self.plugin.metadata.id: self.plugin}

        def _enabled_plugins(self):
            return [self.plugin]

        def _make_ctx(self, source_id):
            return FakeContext()

        def search_timeout_for_plugin(self, plugin):
            return 30

    service._coordinator.scheduler = FakeScheduler()
    job = service._coordinator._create_job("持久化样例", page=1, source_ids=None, limit=1, search_mode="source")
    service._coordinator._jobs[job.job_id] = job
    job.events.append({"type": "queued", "keyword": job.keyword, "page": job.page})
    service.persist_job(job)

    await service.run_job(job.job_id)

    restored_service = SearchJobService()
    restored_job = restored_service.get_job(job.job_id)

    assert restored_job is not None
    assert restored_job.status == "completed"
    assert restored_job.result["items"][0]["name"] == "持久化样例"
    assert [event["type"] for event in restored_job.events][0] == "queued"
    assert "done" in [event["type"] for event in restored_job.events]
    assert restored_service.get_events(job.job_id)
    assert restored_service.list_jobs(limit=5)[0]["jobId"] == job.job_id


def test_verify_search_job_candidate_returns_reviews(monkeypatch):
    from app.api.console import _live_acceptance_service, _search_service

    async def mock_verify(candidate, keyword="", chapter_index=0, include_reviews=True):
        return {
            "pluginId": candidate.get("sourceId", ""),
            "keyword": keyword,
            "status": "passed",
            "passed": True,
            "search": {"count": 0, "firstName": "", "groups": []},
            "selectedCandidate": {
                "candidateId": "abc123",
                "sourceId": candidate.get("sourceId", ""),
                "sourceName": "起点中文网",
                "name": "凡人修仙传",
                "author": "忘语",
                "bookUrl": candidate.get("bookUrl", ""),
                "lastChapter": "",
            },
            "detail": {"name": "凡人修仙传", "author": "忘语", "coverUrl": "", "intro": "", "kind": "", "lastChapter": "", "wordCount": "", "wordCountText": "", "bookUrl": "", "tocUrl": "", "passed": True},
            "toc": {"chapterCount": 1, "count": 1, "firstTitle": "第一章", "items": [{"title": "第一章", "chapterUrl": "https://m.qidian.com/chapter/1/1/"}], "passed": True},
            "chapter": {"title": "第一章", "chapterUrl": "https://m.qidian.com/chapter/1/1/", "contentLength": 900, "preview": "正文" * 300, "content": "正文" * 300, "passed": True},
            "reviews": {
                "paragraphs": {"0": [{"id": "r1", "content": "段评样例", "userName": "读者甲", "likeNum": 3, "replyCount": 0, "reviewTime": "2026-06-11", "paragraphId": 0}]},
                "chapterEnd": [{"id": "r2", "content": "章末评论样例", "userName": "读者乙", "likeNum": 5, "replyCount": 1, "reviewTime": "2026-06-11"}],
                "summary": {"totalReviews": 2, "totalParagraphs": 1, "chapterEndCount": 1, "authMode": "public"},
                "debug": {"mock": True},
                "passed": True,
            },
            "diagnostics": [],
            "timings": {"elapsedMs": 123},
            "explore": {"groupCount": 0, "itemCount": 0, "groups": [], "selected": {"sourceId": "", "sourceName": "", "name": "", "author": "", "bookUrl": "", "groupId": "", "groupTitle": ""}, "detailPassed": False, "tocCount": 0, "chapterTitle": "", "contentLength": 0, "passed": None},
        }

    monkeypatch.setattr(_live_acceptance_service, "verify_candidate", mock_verify)

    job = _search_service.create_job("凡人修仙传", page=1, limit=1)
    _search_service.cancel_job(job.job_id)
    job.status = "completed"
    job.candidate_groups = [{
        "candidateId": "abc123",
        "name": "凡人修仙传",
        "author": "忘语",
        "items": [{
            "candidateId": "abc123",
            "sourceId": "qidian_com",
            "sourceName": "起点中文网",
            "name": "凡人修仙传",
            "author": "忘语",
            "bookUrl": "https://m.qidian.com/book/1/",
            "score": 1200,
        }],
    }]
    _search_service.persist_job(job)

    response = client.post(f"/api/console/search-jobs/{job.job_id}/candidates/abc123/verify", json={"chapterIndex": 0})
    assert response.status_code == 200
    data = response.json()
    assert data["jobId"] == job.job_id
    assert data["candidateId"] == "abc123"
    result = data["result"]
    assert result["reviews"]["paragraphs"]["0"][0]["content"] == "段评样例"
    assert result["reviews"]["chapterEnd"][0]["content"] == "章末评论样例"
    assert result["reviews"]["summary"]["totalReviews"] == 2
    assert result["reviews"]["passed"] is True


def test_verify_search_job_candidate_can_skip_reviews(monkeypatch):
    from app.api.console import _live_acceptance_service, _search_service

    captured: dict = {}

    async def mock_verify(candidate, keyword="", chapter_index=0, include_reviews=True):
        captured["include_reviews"] = include_reviews
        return {"reviews": {"paragraphs": {}, "chapterEnd": [], "summary": {}}}

    monkeypatch.setattr(_live_acceptance_service, "verify_candidate", mock_verify)

    job = _search_service.create_job("凡人修仙传", page=1, limit=1)
    _search_service.cancel_job(job.job_id)
    job.status = "completed"
    job.candidate_groups = [{
        "candidateId": "abc123",
        "name": "凡人修仙传",
        "author": "忘语",
        "items": [{
            "candidateId": "abc123",
            "sourceId": "qidian_com",
            "sourceName": "起点中文网",
            "name": "凡人修仙传",
            "author": "忘语",
            "bookUrl": "https://m.qidian.com/book/1/",
            "score": 1200,
        }],
    }]
    _search_service.persist_job(job)

    response = client.post(
        f"/api/console/search-jobs/{job.job_id}/candidates/abc123/verify",
        json={"chapterIndex": 0, "includeReviews": False},
    )
    assert response.status_code == 200
    assert captured.get("include_reviews") is False


def test_fetch_search_job_candidate_reviews_endpoint(monkeypatch):
    from app.api.console import _live_acceptance_service, _search_service

    async def mock_fetch_reviews(candidate, chapter_index=0, timeout=None):
        return {
            "ok": True,
            "pluginId": candidate.get("sourceId", ""),
            "candidateId": "abc123",
            "chapterIndex": chapter_index,
            "reviews": {
                "paragraphs": {},
                "chapterEnd": [{"id": "r3", "content": "异步章评", "userName": "读者丙"}],
                "summary": {"totalReviews": 1, "chapterEndCount": 1},
            },
        }

    monkeypatch.setattr(_live_acceptance_service, "fetch_reviews", mock_fetch_reviews)

    job = _search_service.create_job("凡人修仙传", page=1, limit=1)
    _search_service.cancel_job(job.job_id)
    job.status = "completed"
    job.candidate_groups = [{
        "candidateId": "abc123",
        "name": "凡人修仙传",
        "author": "忘语",
        "items": [{
            "candidateId": "abc123",
            "sourceId": "qidian_com",
            "sourceName": "起点中文网",
            "name": "凡人修仙传",
            "author": "忘语",
            "bookUrl": "https://m.qidian.com/book/1/",
            "score": 1200,
        }],
    }]
    _search_service.persist_job(job)

    response = client.post(
        f"/api/console/search-jobs/{job.job_id}/candidates/abc123/reviews",
        json={"chapterIndex": 2, "timeout": 60},
    )
    assert response.status_code == 200
    data = response.json()
    assert data["jobId"] == job.job_id
    assert data["candidateId"] == "abc123"
    assert data["result"]["reviews"]["chapterEnd"][0]["content"] == "异步章评"


@pytest.mark.asyncio
async def test_scheduler_enforces_declared_plugin_rate_limit():
    metadata = PluginMetadata.from_dict({
        "contractVersion": "1.0",
        "id": "rate_limited_source",
        "name": "限流测试源",
        "version": "1.0.0",
        "type": "source",
        "domains": ["example.test"],
        "baseUrls": ["https://example.test"],
        "capabilities": ["chapter"],
        "auth": {"mode": "none"},
        "content": {"access": "free"},
        "tags": [],
        "rateLimit": {"perHostConcurrency": 2, "minIntervalMs": 20},
    })
    plugin = LoadedPlugin(metadata=metadata, module=None, source=object(), capabilities=["chapter"])

    class Loader:
        def load_all(self):
            return {metadata.id: plugin}

    scheduler = PluginScheduler(loader=Loader(), config={"browser_source_concurrency": 1})
    active = 0
    max_active = 0
    started: list[float] = []
    lock = asyncio.Lock()

    async def operation():
        nonlocal active, max_active
        async with lock:
            active += 1
            max_active = max(max_active, active)
            started.append(asyncio.get_running_loop().time())
        await asyncio.sleep(0.06)
        async with lock:
            active -= 1

    await asyncio.gather(*[
        scheduler._call_plugin(plugin, operation, timeout=1.0)
        for _ in range(4)
    ])

    assert max_active == 2
    assert min(b - a for a, b in zip(started, started[1:])) >= 0.015


@pytest.mark.asyncio
async def test_scheduler_rate_limiter_rechecks_after_early_wakeup(monkeypatch):
    now = 0.0
    sleeps = []
    starts = []

    def monotonic():
        return now

    async def early_sleep(seconds):
        nonlocal now
        sleeps.append(seconds)
        now += seconds / 2 if len(sleeps) == 1 else seconds

    monkeypatch.setattr(scheduler_module, "time", SimpleNamespace(monotonic=monotonic))
    monkeypatch.setattr(scheduler_module, "asyncio", SimpleNamespace(
        Semaphore=asyncio.Semaphore,
        Lock=asyncio.Lock,
        sleep=early_sleep,
    ))
    limiter = scheduler_module._PluginRateLimiter(concurrency=2, min_interval_ms=20)

    async def operation():
        starts.append(now)

    await limiter.run(operation)
    await limiter.run(operation)

    assert len(sleeps) == 2
    assert starts[1] - starts[0] >= 0.02


# ── phase 1 (0.4.8): reuse keys, cache TTL and isolation ─────────────────────


class _FakeSchedulerForReuse:
    def __init__(self, plugins):
        self._plugins = {plugin.metadata.id: plugin for plugin in plugins}

    def _enabled_plugins(self):
        return list(self._plugins.values())

    def _search_priority_plugins(self, plugins):
        return list(plugins)


def _fake_plugin(source_id: str, *, official: bool = False):
    metadata = SimpleNamespace(
        id=source_id,
        name=source_id,
        priority=50,
        is_official_source=lambda: official,
    )
    return SimpleNamespace(
        metadata=metadata,
        capabilities=["search"],
        source=SimpleNamespace(),
    )


def _reuse_coordinator(plugin_ids):
    from app.services.search_coordinator import SearchCoordinator

    coordinator = SearchCoordinator()
    coordinator.scheduler = _FakeSchedulerForReuse(
        [_fake_plugin(source_id) for source_id in plugin_ids]
    )
    return coordinator


def test_reuse_key_separates_limit_one_and_limit_four(tmp_path):
    coordinator = _reuse_coordinator([f"fixture_{index}" for index in range(4)])

    one = coordinator.submit("同一查询词", page=1, limit=1)
    four = coordinator.submit("同一查询词", page=1, limit=4)

    assert one.job_id != four.job_id
    assert len(one.sources) == 1
    assert len(four.sources) == 4
    assert coordinator.submit("同一查询词", page=1, limit=1).job_id == one.job_id

    reverse = _reuse_coordinator([f"fixture_{index}" for index in range(4)])
    wide = reverse.submit("同一查询词", page=1, limit=4)
    narrow = reverse.submit("同一查询词", page=1, limit=1)
    assert wide.job_id != narrow.job_id
    assert [source["sourceId"] for source in narrow.sources] == ["fixture_0"]


def test_isolation_scope_keeps_reading_jobs_apart(tmp_path):
    coordinator = _reuse_coordinator(["fixture_one"])

    first = coordinator.submit("同一查询词", page=1, isolation_scope="user:1:lan")
    second = coordinator.submit("同一查询词", page=1, isolation_scope="user:2:lan")
    repeat = coordinator.submit("同一查询词", page=1, isolation_scope="user:1:lan")

    assert first.job_id != second.job_id
    assert repeat.job_id == first.job_id
    assert coordinator._sessions[second.job_id].isolation_scope == "user:2:lan"


@pytest.mark.asyncio
async def test_cached_fallback_does_not_extend_book_cache_ttl(tmp_path):
    import time as _time

    coordinator = _reuse_coordinator(["fixture_cached"])
    cached_item = {
        "sourceId": "fixture_cached",
        "sourceName": "缓存源",
        "name": "缓存回退书",
        "author": "作者",
        "bookUrl": "https://example.com/book/cached",
        "rawBookUrl": "https://example.com/book/cached",
        "score": 180,
        "freshness": "cached",
    }
    coordinator._persist_book_cache("mixed", [{**cached_item, "freshness": "live"}])
    db_path = tmp_path / "test.db"
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """UPDATE book_search_cache
               SET last_seen_at = '2026-01-01 00:00:00',
                   expires_at = '2030-01-01 00:00:00'"""
        )
        conn.commit()
        before = conn.execute(
            "SELECT last_seen_at, expires_at FROM book_search_cache"
        ).fetchone()

    job = coordinator._create_job(
        "缓存回退书",
        1,
        None,
        None,
        "source",
        isolation_scope="user:1:lan",
    )
    coordinator._jobs[job.job_id] = job
    coordinator._sessions[job.job_id] = SimpleNamespace(
        status="running",
        completed_sources=0,
        success_count=0,
        error_count=0,
        timeout_count=0,
    )
    await coordinator._finalize_job(job, [cached_item], [], _time.perf_counter())

    with sqlite3.connect(db_path) as conn:
        after = conn.execute(
            "SELECT last_seen_at, expires_at FROM book_search_cache"
        ).fetchone()
    assert after == before


@pytest.mark.asyncio
async def test_finalizing_old_job_keeps_newer_reuse_key(tmp_path):
    import time as _time

    coordinator = _reuse_coordinator(["fixture_one"])
    old = coordinator.submit("同一查询词", page=1)
    key = coordinator._job_key_for_job(old)
    newer = coordinator._create_job("同一查询词", 1, None, None, "source")
    coordinator._jobs[newer.job_id] = newer
    coordinator._jobs_by_key[key] = newer

    await coordinator._finalize_job(old, [], [], _time.perf_counter())

    assert coordinator._jobs_by_key.get(key) is newer


def test_reading_author_match_does_not_relax_background_score_filter(monkeypatch):
    from app.services.search_coordinator import SearchCoordinator, SearchSession
    from app.source_plugins.id_codec import encode_book_id

    def _item(source_id: str, slug: str, name: str, author: str, score: int) -> dict:
        return {
            "sourceId": source_id,
            "sourceName": source_id,
            "name": name,
            "author": author,
            "score": score,
            "bookId": encode_book_id(source_id, f"https://example.com/book/{slug}"),
            "bookUrl": f"https://example.com/book/{slug}",
        }

    exact_low = _item("fixture_a", "exact-low", "诡秘之主", "爱潜水的乌贼", 40)
    exact_author = _item("fixture_a", "exact-author", "另一部作品", "诡秘之主", 120)
    unrelated_high = _item("fixture_a", "unrelated-high", "毫不相关", "某作者", 250)
    tier4_items = [
        _item(
            "fixture_a",
            f"tier4-{index}",
            f"无关书名{index}",
            f"诡秘之主作者{index}",
            150,
        )
        for index in range(8)
    ]

    coordinator = SearchCoordinator()
    monkeypatch.setattr(coordinator, "_score_filter_threshold", lambda: 100)
    monkeypatch.setattr(coordinator, "_plugin_for", lambda _source_id: None)

    session = SearchSession(
        job_id="background-isolation-job",
        keyword="诡秘之主",
        page=1,
        status="completed",
        created_at=0.0,
        deadline_at=9_999_999_999.0,
        live_items=[
            dict(item)
            for item in [exact_low, exact_author, unrelated_high, *tier4_items]
        ],
        cached_fallback_items=[],
    )
    coordinator._sessions[session.job_id] = session

    background = coordinator._visible_source_items(
        session, base_api="http://testserver", reading_author_match=False
    )
    background_names = [item["name"] for item in background]
    # The console and subscription discovery keep the historical score filter
    # and pure score ordering: the low-score exact title is still dropped.
    assert "诡秘之主" not in background_names
    assert background_names[0] == "毫不相关"
    assert len(background) == 2 + 8

    reading = coordinator._visible_source_items(
        session, base_api="http://testserver", reading_author_match=True
    )
    reading_names = [item["name"] for item in reading]
    # Reading admits the exact title first, then the exact author, then tier 4
    # (capped at five) and finally the score-filtered unrelated row.
    assert reading_names[:2] == ["诡秘之主", "另一部作品"]
    assert reading_names[-1] == "毫不相关"
    assert reading_names.count("毫不相关") == 1
    assert sum(1 for name in reading_names if name.startswith("无关书名")) == 5
    assert all(
        not str(key).startswith("_") for item in reading for key in item
    )

    cached_session = SearchSession(
        job_id="background-cache-job",
        keyword="诡秘之主",
        page=1,
        status="completed",
        created_at=0.0,
        deadline_at=9_999_999_999.0,
        live_items=[],
        cached_fallback_items=[dict(exact_low)],
    )
    assert coordinator._visible_source_items(
        cached_session, base_api="http://testserver", reading_author_match=False
    ) == []

    reading_cached = coordinator._visible_source_items(
        cached_session, base_api="http://testserver", reading_author_match=True
    )
    assert [item["name"] for item in reading_cached] == ["诡秘之主"]
    assert all(
        not str(key).startswith("_")
        for item in reading_cached
        for key in item
    )



@pytest.mark.asyncio
async def test_plugin_scheduler_priority_yields_slot_to_interactive_without_exceeding_limit():
    """Interactive work takes the next free slot; background is never starved.

    A background request already running is never cancelled by an arriving
    interactive request, the effective concurrency never exceeds the declared
    capacity, and after ``max_consecutive_interactive`` handoffs the releasing
    slot goes to the queued background waiter.
    """
    from app.source_plugins.scheduler import _PrioritySemaphore

    sem = _PrioritySemaphore(1, max_consecutive_interactive=4)
    order: list[str] = []
    active = 0
    peak = 0

    async def worker(
        name: str,
        priority: str,
        *,
        started: asyncio.Event,
        finished: asyncio.Event,
    ) -> None:
        nonlocal active, peak
        await sem.acquire(priority)
        active += 1
        peak = max(peak, active)
        order.append(name)
        started.set()
        try:
            await finished.wait()
        finally:
            active -= 1
            sem.release()

    # 1) A running background slot is never cancelled by an interactive waiter.
    await sem.acquire("background")
    started = asyncio.Event()
    finished = asyncio.Event()
    interactive_task = asyncio.create_task(
        worker("interactive-1", "interactive", started=started, finished=finished)
    )
    for _ in range(8):
        await asyncio.sleep(0)
    assert sem.stats()["active"] == 1
    assert len(sem._interactive_waiters) == 1
    assert not interactive_task.done()
    assert order == []

    sem.release()
    await asyncio.wait_for(started.wait(), timeout=1.0)
    assert order == ["interactive-1"]
    finished.set()
    await asyncio.wait_for(interactive_task, timeout=1.0)
    assert peak == 1
    assert sem.stats()["active"] == 0

    # 2) interactive wins the released slot ahead of a queued background waiter.
    order.clear()
    await sem.acquire("background")
    interactive_started = asyncio.Event()
    interactive_finished = asyncio.Event()
    interactive_task = asyncio.create_task(
        worker(
            "interactive-2",
            "interactive",
            started=interactive_started,
            finished=interactive_finished,
        )
    )
    for _ in range(4):
        await asyncio.sleep(0)
    background_started = asyncio.Event()
    background_finished = asyncio.Event()
    background_task = asyncio.create_task(
        worker(
            "background-1",
            "background",
            started=background_started,
            finished=background_finished,
        )
    )
    for _ in range(8):
        await asyncio.sleep(0)
    assert len(sem._interactive_waiters) == 1
    assert len(sem._background_waiters) == 1

    sem.release()
    await asyncio.wait_for(interactive_started.wait(), timeout=1.0)
    assert order == ["interactive-2"]
    assert not background_task.done()

    interactive_finished.set()
    await asyncio.wait_for(background_started.wait(), timeout=1.0)
    assert order == ["interactive-2", "background-1"]
    background_finished.set()
    await asyncio.gather(interactive_task, background_task)
    assert peak == 1

    # 3) After four consecutive interactive handoffs the background waiter wins,
    #    so a busy reader cannot starve background aggregation.
    order.clear()
    await sem.acquire("background")
    entries: list[dict] = []
    for index in range(5):
        entry_started = asyncio.Event()
        entry_finished = asyncio.Event()
        name = f"interactive-{index}"
        entries.append(
            {
                "name": name,
                "started": entry_started,
                "finished": entry_finished,
                "task": asyncio.create_task(
                    worker(
                        name,
                        "interactive",
                        started=entry_started,
                        finished=entry_finished,
                    )
                ),
            }
        )
    tail_started = asyncio.Event()
    tail_finished = asyncio.Event()
    tail_task = asyncio.create_task(
        worker(
            "background-2",
            "background",
            started=tail_started,
            finished=tail_finished,
        )
    )
    for _ in range(20):
        await asyncio.sleep(0)
    assert len(sem._interactive_waiters) == 5
    assert len(sem._background_waiters) == 1

    sem.release()
    for entry in entries[:4]:
        await asyncio.wait_for(entry["started"].wait(), timeout=1.0)
        entry["finished"].set()
        for _ in range(6):
            await asyncio.sleep(0)

    # Four interactive grants in a row: the fifth handoff must be the queued
    # background waiter, and the fifth interactive is still parked.
    await asyncio.wait_for(tail_started.wait(), timeout=1.0)
    assert not entries[4]["started"].is_set()

    tail_finished.set()
    await asyncio.wait_for(entries[4]["started"].wait(), timeout=1.0)
    entries[4]["finished"].set()
    await asyncio.gather(tail_task, *[entry["task"] for entry in entries])

    assert order == [
        "interactive-0",
        "interactive-1",
        "interactive-2",
        "interactive-3",
        "background-2",
        "interactive-4",
    ]
    assert peak == 1
    assert sem.stats()["active"] == 0


class _EmptyScheduler:
    """Scheduler stub with no plugins, for pure persistence/retention checks."""

    _plugins: dict = {}

    def _enabled_plugins(self):
        return []

    def _search_priority_plugins(self, plugins):
        return list(plugins)


def _build_coordinator_for_session_retention(coordinator, *, now: float):
    """Populate one coordinator with terminal jobs plus one running job."""

    def make_job(index: int, *, status: str, touched_at: float):
        job = SearchJob(
            job_id=f"retention-job-{index}",
            keyword="关键字",
            page=1,
            status=status,
            created_at=now + index,
            sources=[{"sourceId": "retention_source", "bookSourceName": "Retention"}],
            completed_count=1,
            success_count=1,
            elapsed_ms=10,
            source_scope="retention_source",
            result={
                "items": [
                    {
                        "sourceId": "retention_source",
                        "sourceName": "Retention",
                        "name": f"关键字 {index}",
                        "author": "作者",
                        "bookUrl": f"https://retention.example/book/{index}",
                        "score": 100,
                    }
                ],
                "candidateGroups": [],
                "debug": {},
            },
        )
        coordinator._jobs[job.job_id] = job
        coordinator._sessions[job.job_id] = SearchSession(
            job_id=job.job_id,
            keyword=job.keyword,
            page=1,
            status=status,
            created_at=now + index,
            deadline_at=now + 600,
            sources=list(job.sources),
            source_scope="retention_source",
        )
        coordinator._persist_job(job)
        coordinator._persist_source_results(job, job.result["items"])
        coordinator._touch_session(job.job_id, now=touched_at)
        return job

    terminal_jobs = [
        make_job(index, status="completed", touched_at=1000.0 + index)
        for index in range(5)
    ]
    running_job = make_job(99, status="running", touched_at=900.0)
    return terminal_jobs, running_job


def test_search_coordinator_terminal_sessions_are_bounded_and_reconstruct_from_db(tmp_path):
    """Terminal sessions are bounded in memory but stay readable from SQLite."""
    db_path = tmp_path / "test.db"
    coordinator = SearchCoordinator(
        terminal_session_ttl_seconds=60.0,
        terminal_session_max_count=3,
        terminal_session_max_bytes=16 * 1024 * 1024,
    )
    coordinator.scheduler = _EmptyScheduler()
    terminal_jobs, running_job = _build_coordinator_for_session_retention(
        coordinator, now=1000.0
    )

    assert len(coordinator._jobs) == 6
    assert len(coordinator._sessions) == 6

    evicted = coordinator.evict_terminal_sessions(now=1005.0)

    assert evicted == 2
    retained = {job.job_id for job in terminal_jobs[2:]}
    evicted_ids = {job.job_id for job in terminal_jobs[:2]}
    assert retained <= set(coordinator._jobs)
    assert retained <= set(coordinator._sessions)
    for job_id in evicted_ids:
        assert job_id not in coordinator._jobs
        assert job_id not in coordinator._sessions
    # A running job is never evicted, even when it is the oldest by recency.
    assert running_job.job_id in coordinator._jobs
    assert running_job.job_id in coordinator._sessions

    with sqlite3.connect(db_path) as conn:
        rows = conn.execute(
            "SELECT job_id, status FROM search_jobs WHERE job_id IN (?, ?)",
            tuple(sorted(evicted_ids)),
        ).fetchall()
        result_rows = conn.execute(
            "SELECT COUNT(*) FROM search_results WHERE job_id IN (?, ?)",
            tuple(sorted(evicted_ids)),
        ).fetchone()[0]
    assert sorted(rows) == [
        (sorted(evicted_ids)[0], "completed"),
        (sorted(evicted_ids)[1], "completed"),
    ]
    assert result_rows == 2

    oldest_id = terminal_jobs[0].job_id
    snapshot = coordinator.session_snapshot(oldest_id)
    assert snapshot is not None
    assert snapshot["status"] == "completed"
    assert snapshot["liveSearchPending"] is False
    assert snapshot["debug"]["reconstructedFromPersistence"] is True
    assert [item["name"] for item in snapshot["items"]] == ["关键字 0"]

    events = coordinator.get_events(oldest_id, after_index=0)
    assert len(events) == 1
    assert events[0]["type"] == "snapshot_fallback"
    assert events[0]["status"] == "completed"
    assert coordinator.get_events(oldest_id, after_index=1) == []

    # TTL expiry drops terminal sessions that were not touched for too long.
    ttl_coordinator = SearchCoordinator(
        terminal_session_ttl_seconds=5.0,
        terminal_session_max_count=100,
        terminal_session_max_bytes=16 * 1024 * 1024,
    )
    ttl_coordinator.scheduler = _EmptyScheduler()
    ttl_jobs, ttl_running = _build_coordinator_for_session_retention(
        ttl_coordinator, now=1000.0
    )
    assert ttl_coordinator.evict_terminal_sessions(now=2000.0) == 5
    assert all(job.job_id not in ttl_coordinator._sessions for job in ttl_jobs)
    assert ttl_running.job_id in ttl_coordinator._sessions

    # The byte budget evicts inactive terminal sessions down to the limit.
    byte_coordinator = SearchCoordinator(
        terminal_session_ttl_seconds=1_000_000.0,
        terminal_session_max_count=100,
        terminal_session_max_bytes=1,
    )
    byte_coordinator.scheduler = _EmptyScheduler()
    byte_jobs, byte_running = _build_coordinator_for_session_retention(
        byte_coordinator, now=1000.0
    )
    assert byte_coordinator.evict_terminal_sessions(now=1005.0) == 5
    assert all(job.job_id not in byte_coordinator._jobs for job in byte_jobs)
    assert byte_running.job_id in byte_coordinator._jobs


@pytest.mark.asyncio
async def test_run_stage_does_not_restart_in_flight_source_across_stage_boundary(monkeypatch):
    """A source still running at a stage boundary is observed, not restarted."""
    cfg = AppConfig.get()
    search_cfg = cfg._data.setdefault("search", {})
    monkeypatch.setitem(search_cfg, "firstResultTimeoutSeconds", 0.05)
    monkeypatch.setitem(search_cfg, "fastSourceTimeoutSeconds", 5.0)
    monkeypatch.setitem(search_cfg, "sourceTimeoutSeconds", 5.0)
    monkeypatch.setitem(search_cfg, "overallTimeoutSeconds", 10.0)

    calls = {"fast": 0, "slow": 0}

    class FastSource:
        async def search(self, ctx, keyword, page):
            calls["fast"] += 1
            await asyncio.sleep(0.01)
            return [
                {
                    "name": keyword,
                    "author": "作者甲",
                    "bookUrl": "https://fast-boundary.example/book/1",
                }
            ]

    class SlowSource:
        async def search(self, ctx, keyword, page):
            calls["slow"] += 1
            await asyncio.sleep(0.3)
            return [
                {
                    "name": f"{keyword} 慢源",
                    "author": "作者乙",
                    "bookUrl": "https://slow-boundary.example/book/1",
                }
            ]

    class FakeContext:
        class Fetcher:
            async def close(self):
                return None

        _fetcher = Fetcher()

    class FakeScheduler(FakeSchedulerBase):
        def __init__(self):
            self.plugins = [
                _plugin_from_metadata(
                    {
                        "contractVersion": "1.0",
                        "id": "fast_boundary_source",
                        "name": "Fast Boundary",
                        "version": "0.1.0",
                        "type": "source",
                        "domains": ["fast-boundary.example"],
                        "baseUrls": ["https://fast-boundary.example"],
                        "capabilities": ["search"],
                        "auth": {"mode": "none"},
                        "content": {"access": "free"},
                        "tags": [],
                    },
                    FastSource(),
                ),
                _plugin_from_metadata(
                    {
                        "contractVersion": "1.0",
                        "id": "slow_boundary_source",
                        "name": "Slow Boundary",
                        "version": "0.1.0",
                        "type": "source",
                        "domains": ["slow-boundary.example"],
                        "baseUrls": ["https://slow-boundary.example"],
                        "capabilities": ["search"],
                        "auth": {"mode": "none"},
                        "content": {"access": "free"},
                        "tags": [],
                    },
                    SlowSource(),
                ),
            ]
            self._plugins = {p.metadata.id: p for p in self.plugins}

        def _enabled_plugins(self):
            return self.plugins

        def _make_ctx(self, source_id):
            return FakeContext()

        def search_timeout_for_plugin(self, plugin):
            return 5.0

    service = SearchJobService()
    service._coordinator.scheduler = FakeScheduler()
    job = service._coordinator._create_job(
        "跨界慢源", page=1, source_ids=None, limit=None, search_mode="source"
    )
    service._coordinator._jobs[job.job_id] = job

    await asyncio.wait_for(service.run_job(job.job_id), timeout=15)

    assert calls == {"fast": 1, "slow": 1}
    event_types = [event["type"] for event in job.events]
    assert "stage_boundary" in event_types
    boundary = next(event for event in job.events if event["type"] == "stage_boundary")
    assert boundary["stage"] == "fast"
    assert boundary["reason"] == "fast_boundary"
    assert job.status == "completed"
    result_names = [item.get("name", "") for item in (job.result or {}).get("items", [])]
    assert any("慢源" in name for name in result_names)
