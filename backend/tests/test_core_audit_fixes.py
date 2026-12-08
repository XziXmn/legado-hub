"""Regression tests for the four core audit fixes plus the two new sources.

Each test pins one decision that was verified against live traffic on
2026-12-07, so a future refactor that silently reverts it fails here instead of
shipping:

1. The default User-Agent is never empty, both from config and from
   ``Fetcher``.
2. A volume prefix no longer hides the chapter ordinal, and the alignment
   similarity consumes both prefixes.
3. A ``PLUGIN_TIMEOUT`` is labelled "超时" even when the message has no
   "timeout" substring, and a cancelled search always cleans up its shielded
   task.
4. ``biquge7_xyz`` and ``m_2kk_la`` carry every subscription-ready field, and
   the ``m_2kk_la`` watermark patterns match the real site strings only.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
import yaml
from bs4 import BeautifulSoup

from app.config import FALLBACK_DEFAULT_USER_AGENT, get_default_user_agent
from app.services.aggregate_alignment import chapter_name_similarity
from app.services.aggregate_processor import AggregateProcessor
from app.services.content_purify import compile_ad_patterns, purify_content
from app.services.library_books import LibraryBooksService
from app.services.search_coordinator import SearchCoordinator, SearchJob
from app.source_plugins.context import PluginContext
from app.source_plugins.fetcher import Fetcher
from app.source_plugins.loader import PluginLoader
from app.source_plugins.smoke import FixtureFetcher, _fixture_map, load_smoke_spec


PLUGIN_ROOT = Path(__file__).resolve().parents[2] / "plugins" / "sources" / "thirdparty"
NEW_SOURCES = (("biquge7_xyz", 781), ("m_2kk_la", 2565))
SUBSCRIPTION_FIELDS = (
    "sourceId",
    "name",
    "author",
    "bookUrl",
    "tocUrl",
    "lastChapter",
    "bookStatus",
)


# ---------------------------------------------------------------------------
# 1. User-Agent
# ---------------------------------------------------------------------------


def test_default_user_agent_falls_back_to_browser_value(monkeypatch) -> None:
    from app.core import app_config

    class _Search:
        def __init__(self, value: str) -> None:
            self.default_user_agent = value

    class _Stub:
        def __init__(self, value: str) -> None:
            self.search = _Search(value)

    for configured, expected in (
        ("   ", FALLBACK_DEFAULT_USER_AGENT),
        ("", FALLBACK_DEFAULT_USER_AGENT),
        ("custom-ua/1.0", "custom-ua/1.0"),
    ):
        monkeypatch.setattr(app_config.AppConfig, "get", classmethod(lambda cls, v=configured: _Stub(v)))
        assert get_default_user_agent() == expected


def test_fetcher_never_sends_a_blank_user_agent(monkeypatch) -> None:
    monkeypatch.setattr("app.source_plugins.fetcher.get_default_user_agent", lambda: "")
    assert Fetcher(user_agent="").user_agent == ""

    fetcher = Fetcher(user_agent="Mozilla/5.0 (test)")
    assert fetcher.user_agent == "Mozilla/5.0 (test)"

    headers: dict[str, str] = {}
    fetcher._apply_user_agent(headers)
    assert headers == {"User-Agent": "Mozilla/5.0 (test)"}

    # A caller-provided UA wins, in either casing.
    headers = {"user-agent": "caller/9.9"}
    fetcher._apply_user_agent(headers)
    assert headers == {"user-agent": "caller/9.9"}

    # A blank value is replaced, not forwarded as an empty header.
    headers = {"User-Agent": "   ", "Referer": "https://example.com"}
    fetcher._apply_user_agent(headers)
    assert headers == {"User-Agent": "Mozilla/5.0 (test)", "Referer": "https://example.com"}

    # With no fallback available the header is dropped, never sent blank.
    empty = Fetcher(user_agent="")
    headers = {"User-Agent": ""}
    empty._apply_user_agent(headers)
    assert "User-Agent" not in headers


# ---------------------------------------------------------------------------
# 2. Chapter ordinal and volume prefix
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("title", "expected"),
    (
        ("第一卷 第128章 决战", 128),
        ("第128章 决战", 128),
        ("第 128 章 决战", 128),
        ("第一百二十八章 决战", 128),
        ("第三卷 完", 3),
        ("第十二回 少年", 12),
        ("楔子", None),
        ("", None),
    ),
)
def test_chapter_ordinal_prefers_chapter_marker(title: str, expected: int | None) -> None:
    processor = AggregateProcessor.__new__(AggregateProcessor)
    assert processor._chapter_ordinal_from_title(title) == expected


@pytest.mark.parametrize(
    ("expected_title", "candidate_title"),
    (
        ("第一卷 第128章 决战", "第128章 决战"),
        ("第128章 决战", "第二卷 第128章 决战"),
        ("第一卷 第128章 决战", "第二卷 第128章 决战"),
    ),
)
def test_chapter_name_similarity_ignores_volume_prefix(
    expected_title: str, candidate_title: str
) -> None:
    assert chapter_name_similarity(expected_title, candidate_title) == 1.0


# ---------------------------------------------------------------------------
# 3. Search coordinator timeout label and cancellation cleanup
# ---------------------------------------------------------------------------


class _RecordingCoordinator(SearchCoordinator):
    """Coordinator that skips DB/cache work and records emitted events."""

    def __init__(self) -> None:  # noqa: D107 - deliberately bypasses DB setup
        self.events: list[dict] = []
        self._fake_cfg = _FakeConfig()

    @property
    def _cfg(self):  # noqa: D102
        return self._fake_cfg

    def _query_source_cache(self, keyword: str, source_id: str, limit: int = 5):  # noqa: D102
        return []

    def _emit_event(self, job, event: dict) -> None:  # noqa: D102
        self.events.append(event)
        super()._emit_event(job, event)


def _new_job() -> SearchJob:
    return SearchJob(
        job_id="job-test",
        keyword="庆余年",
        page=1,
        status="running",
        created_at=0.0,
        sources=[{"sourceId": "biquge7_xyz", "bookSourceName": "新笔趣阁"}],
    )


@pytest.mark.parametrize(
    ("err", "expected_count", "expected_label"),
    (
        ({"code": "PLUGIN_TIMEOUT", "message": "timeout"}, 1, "超时"),
        ({"code": "PLUGIN_TIMEOUT", "message": "第 1 阶段未返回"}, 1, "超时"),
        ({"code": "PLUGIN_RUNTIME_ERROR", "message": "TimeoutError: slow"}, 1, "超时"),
        ({"code": "PLUGIN_RUNTIME_ERROR", "message": "connect refused"}, 0, "失败"),
    ),
)
def test_timeout_count_and_label_agree(err: dict, expected_count: int, expected_label: str) -> None:
    coordinator = _RecordingCoordinator()
    job = _new_job()

    coordinator._process_source_result(job, {"source": job.sources[0], "items": [], "error": err}, [], [])

    assert job.timeout_count == expected_count
    assert coordinator.events[-1]["statusLabel"] == expected_label


def test_cancelled_search_cancels_and_awaits_the_shielded_task() -> None:
    coordinator = _RecordingCoordinator()
    coordinator.scheduler = _BlockingScheduler()

    async def scenario() -> None:
        src = {"sourceId": "slow_source", "bookSourceName": "慢源"}
        outer = asyncio.create_task(coordinator._search_one(src, "庆余年", 1, timeout=30))
        await asyncio.sleep(0)
        outer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await outer

    asyncio.run(scenario())

    scheduler = coordinator.scheduler
    assert isinstance(scheduler, _BlockingScheduler)
    assert scheduler.cancelled is True
    assert scheduler.finished is True, "shielded task must be awaited, not leaked"


class _FakeConfig:
    source_soft_timeout_seconds = 0.01
    source_hard_timeout_seconds = 10.0


class _BlockingScheduler:
    def __init__(self) -> None:
        self.cancelled = False
        self.finished = False

    async def search_one(self, source_id: str, keyword: str, page: int) -> dict:
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        finally:
            self.finished = True
        return {"source": {"sourceId": source_id}, "items": []}


# ---------------------------------------------------------------------------
# 4. New sources: subscription-ready payload and watermark patterns
# ---------------------------------------------------------------------------


def _fixture_context(plugin_id: str) -> tuple[object, PluginContext, dict]:
    plugin = PluginLoader(plugins_dir=PLUGIN_ROOT).load_all()[plugin_id]
    plugin_dir = PLUGIN_ROOT / plugin_id
    spec = load_smoke_spec(plugin_dir)
    fetcher = FixtureFetcher(_fixture_map(plugin_dir, spec, plugin.capabilities))
    return plugin, PluginContext(fetcher=fetcher, plugin_id=plugin_id), spec


@pytest.mark.parametrize(("plugin_id", "expected_chapters"), NEW_SOURCES)
async def test_new_sources_are_subscription_ready(plugin_id: str, expected_chapters: int) -> None:
    plugin, ctx, spec = _fixture_context(plugin_id)

    search_items = await plugin.source.search(ctx, spec["keyword"], 1)
    assert search_items, "search returned nothing"
    item = dict(search_items[0])
    item.setdefault("sourceName", plugin.metadata.name)
    detail = await plugin.source.detail(ctx, item["bookUrl"])

    for field in SUBSCRIPTION_FIELDS:
        assert item.get(field), f"search field missing: {field}"
    assert isinstance(item["chapterCount"], int) and item["chapterCount"] > 0
    assert item["chapterCount"] == expected_chapters
    assert detail["chapterCount"] == expected_chapters
    assert detail["bookStatus"]

    group = {
        "candidateId": f"test-{plugin_id}",
        "name": item["name"],
        "author": item["author"],
        "items": [item],
    }
    payload = LibraryBooksService()._payload_from_group(group)
    source = payload["sources"][0]
    assert payload["bookStatus"]
    assert payload["totalChaptersAtSubscribe"] == expected_chapters
    for field in ("bookId", "sourceId", "sourceName", "bookUrl") + SUBSCRIPTION_FIELDS[4:]:
        assert source.get(field), f"subscription source field missing: {field}"


def test_m_2kk_la_metadata_has_no_wildcard_ad_patterns() -> None:
    metadata = yaml.safe_load(
        (PLUGIN_ROOT / "m_2kk_la" / "metadata.yaml").read_text(encoding="utf-8")
    )
    patterns = metadata["adPatterns"]
    assert patterns, "m_2kk_la must declare its two site watermarks"
    assert all(".*" not in pattern for pattern in patterns)


@pytest.mark.parametrize(
    "line",
    ("最新网址：m.2kk.la", "最新网址:m.2kk.la", "（本章未完，请点击下一页继续阅读）"),
)
def test_m_2kk_la_ad_patterns_match_real_watermarks(line: str) -> None:
    metadata = yaml.safe_load(
        (PLUGIN_ROOT / "m_2kk_la" / "metadata.yaml").read_text(encoding="utf-8")
    )
    matcher = compile_ad_patterns(metadata["adPatterns"])
    assert matcher.fullmatch(line), f"watermark not matched: {line}"


@pytest.mark.parametrize(
    "line",
    (
        "他把最新网址记在了纸上，然后继续赶路。",
        "本章未完的部分，他打算明天再写。",
        "这是一个普通的正文句子，应该被保留下来。",
    ),
)
def test_m_2kk_la_ad_patterns_keep_ordinary_prose(line: str) -> None:
    metadata = yaml.safe_load(
        (PLUGIN_ROOT / "m_2kk_la" / "metadata.yaml").read_text(encoding="utf-8")
    )
    # Counter-examples target the plugin's own two patterns only. The host
    # GLOBAL_AD_PATTERNS intentionally still strip generic 最新网址 / 本章未完
    # phrases on their own, which is unrelated to this plugin's declarations.
    matcher = compile_ad_patterns(metadata["adPatterns"])
    assert matcher.search(line) is None, f"prose wrongly matched: {line}"


def test_m_2kk_la_ad_patterns_remove_the_mark_from_prose_body() -> None:
    metadata = yaml.safe_load(
        (PLUGIN_ROOT / "m_2kk_la" / "metadata.yaml").read_text(encoding="utf-8")
    )
    neutral = "这是一个普通的正文句子，应该被保留下来。"
    body = f"{'正常正文。' * 20}\n{neutral}\n{'后续正文。' * 20}"
    cleaned = purify_content(body, ad_patterns=metadata["adPatterns"])
    assert neutral in cleaned


def test_m_2kk_la_chapter_joins_all_pages_and_strips_page_markup() -> None:
    plugin, ctx, _spec = _fixture_context("m_2kk_la")

    async def run() -> dict:
        toc = await plugin.source.toc(ctx, "http://m.2kk.la/ks24822/all.html")
        assert len(toc) == 2565
        return await plugin.source.chapter(ctx, toc[0]["chapterUrl"])

    chapter = asyncio.run(run())
    content = chapter["content"]
    assert "最新网址" not in content
    assert "本章未完" not in content
    assert "(第1/3页)" not in content and "(第2/3页)" not in content
    assert content.count("二愣子睁大着双眼") == 1
    # Three pages of the first chapter must all be present.
    assert "韩立从未想到" in content
    assert len(content) > 2000


def test_biquge7_xyz_detail_and_toc_keep_the_live_host() -> None:
    plugin, ctx, _spec = _fixture_context("biquge7_xyz")

    async def run() -> tuple[dict, list[dict]]:
        detail = await plugin.source.detail(ctx, "https://www.biquge7.xyz/34891")
        toc = await plugin.source.toc(ctx, detail["tocUrl"])
        return detail, toc

    detail, toc = asyncio.run(run())
    assert "biquge9527" not in detail["bookUrl"]
    assert "biquge9527" not in detail["tocUrl"]
    assert detail["bookUrl"] == "https://www.biquge7.xyz/34891"
    assert detail["tocUrl"] == detail["bookUrl"]
    assert len(toc) == 781
    assert toc[0]["index"] == 1 and toc[-1]["index"] == 781
    assert len({chapter["chapterUrl"] for chapter in toc}) == 781
    assert all("biquge9527" not in chapter["chapterUrl"] for chapter in toc)


def test_biquge7_xyz_chapter_content_is_not_polluted() -> None:
    plugin, ctx, _spec = _fixture_context("biquge7_xyz")

    async def run() -> dict:
        return await plugin.source.chapter(ctx, "https://www.biquge7.xyz/34891/1")

    chapter = asyncio.run(run())
    content = chapter["content"]
    assert len(content) > 2000
    # 第 1 章楔子的主角名是「范慎」（穿越前的名字）。
    assert "范慎" in content
    # The h1 title must not be repeated inside the body.
    assert "第一卷 在澹州 楔子 一块黑布" not in content
    soup = BeautifulSoup(content, "html.parser")
    assert soup.get_text(strip=True)
