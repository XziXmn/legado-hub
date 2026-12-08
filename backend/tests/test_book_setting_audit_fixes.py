"""Regression tests for the defects found while auditing 《我的设定在你之上！》.

Each case pins one behaviour that was reproduced against live traffic on
2026-12-07 so a later refactor cannot quietly reintroduce it:

1. ``xs63b_com`` chapter pagination stems are base64, so ``+`` ``-`` ``_`` ``=``
   are legal; path separators are not.
2. ``ixdzs8_com`` answers HTTP 404 for an empty search result set, which is a
   miss rather than a broken source.
3. ``sudugu_org`` mirrors wrap the body in stray quote paragraphs, repeat the
   chapter title, and inject obfuscated-domain promo lines.
4. ``lingdiankanshu_com`` reports the real chapter total and fetches its 27
   catalog pages concurrently without losing page order.
5. A long serial accumulates announcements, so a mirror row may sit far from the
   official TOC index while its ordinal and descriptive title still agree.
"""

from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path

import pytest

from app.services.aggregate_processor import AggregateProcessor
from app.source_plugins.context import PluginContext
from app.source_plugins.errors import FetchHttp4xx


PLUGIN_ROOT = Path(__file__).resolve().parents[2] / "plugins" / "sources" / "thirdparty"


def _load_source(plugin_id: str):
    spec = importlib.util.spec_from_file_location(
        f"_test_{plugin_id}_source", PLUGIN_ROOT / plugin_id / "source.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.Source()


class _StubContext:
    """Minimal context for the pure parsing helpers under test."""

    def clean_text(self, value: str) -> str:
        return " ".join(str(value or "").split())


class _AccessBridge:
    def __init__(self, http) -> None:
        self.http = http


# ---------------------------------------------------------------------------
# 1. xs63b_com: base64 continuation stems
# ---------------------------------------------------------------------------


def test_xs63b_continuation_accepts_base64_stems() -> None:
    import re

    # The live site emits ``+`` (page 4) and ``-`` (page 5) stems for the very
    # first chapter, which used to abort every chapter fetch.
    for slug in (
        "TVHabeeM5xbvrUuGp3hecB34",
        "HgfaMLOP5xfvrUuGp3hecB3+",
        "HAHYN7fZtRPvrUuGp3hecB3-",
        "QV9_bC1kZQ==",
    ):
        assert re.fullmatch(r"[A-Za-z0-9+_-]+={0,2}", slug), slug


@pytest.mark.parametrize("slug", ("../escape", "a/b", "bad slug", "hash%20", "dot.dot"))
def test_xs63b_continuation_rejects_path_and_separator_stems(slug: str) -> None:
    import re

    # Mirrors Source._generated_next_page's guard: the stem must never be able
    # to walk out of the book directory.
    assert re.fullmatch(r"[A-Za-z0-9+_-]+={0,2}", slug) is None


def test_xs63b_accepts_generated_page_with_plus_in_stem() -> None:
    source = _load_source("xs63b_com")
    html = (PLUGIN_ROOT / "xs63b_com" / "smoke" / "fixtures" / "chapter.html").read_text(
        encoding="utf-8"
    )
    next_url = source._generated_next_page(html, "https://m.xs63e.com/xuanhuan/demo/1.html")
    assert next_url.endswith(".html")
    assert "/xuanhuan/demo/" in next_url


def test_xs63b_chapter_url_accepts_plus_and_rejects_traversal() -> None:
    source = _load_source("xs63b_com")
    accepted = source._chapter_url(
        "https://m.xs63e.com/xuanhuan/demo/HgfaMLOP5xfvrUuGp3hecB3+.html"
    )
    assert accepted.endswith("HgfaMLOP5xfvrUuGp3hecB3+.html")
    with pytest.raises(ValueError):
        source._chapter_url("https://m.xs63e.com/xuanhuan/demo/../../etc/passwd.html")


# ---------------------------------------------------------------------------
# 2. ixdzs8_com: an empty search result is a miss, not a failure
# ---------------------------------------------------------------------------


class _HttpStatus:
    def __init__(self, status: str) -> None:
        self.status = status

    async def fetch_text(self, *args, **kwargs):
        raise FetchHttp4xx(self.status)


class _HttpAccessBridge:
    def __init__(self, status: str) -> None:
        self.http = _HttpStatus(status)


class _SearchContext(_StubContext):
    def __init__(self, status: str) -> None:
        self.access = _HttpAccessBridge(status)


def test_ixdzs8_search_treats_http_404_as_no_results() -> None:
    source = _load_source("ixdzs8_com")
    assert asyncio.run(source.search(_SearchContext("HTTP 404"), "我的设定在你之上", 1)) == []


def test_ixdzs8_search_still_raises_other_client_errors() -> None:
    source = _load_source("ixdzs8_com")
    with pytest.raises(FetchHttp4xx):
        asyncio.run(source.search(_SearchContext("HTTP 403"), "我的设定在你之上", 1))


# ---------------------------------------------------------------------------
# 3. sudugu_org: quote wrappers, repeated title, obfuscated-domain promo
# ---------------------------------------------------------------------------


SUDUGU_BODY = """<div class="con">
<p>"</p>
<p>第479章 猎杀！前往「余烬神代」；艾琳娜：也许，我也能助你</p>
<p>关注??????????.??????，</p>
<p>完整的【虚境超主】？与【虚境超主】一般的、逆流时光的权能？！</p>
<p>「但按照那个说法来看，这两位【虚境超主】虽然强大，但也绝非强大到那时的我无法应对的地步。」</p>
<p>"</p>
</div>"""


def test_sudugu_strips_quote_wrapper_repeated_title_and_promo() -> None:
    source = _load_source("sudugu_org")
    cleaned = source._clean_chapter_content(
        SUDUGU_BODY,
        drop_first_line="第479章 猎杀！前往「余烬神代」；艾琳娜：也许，我也能助你",
    )

    assert not cleaned.startswith('"') and not cleaned.endswith('"')
    assert "第479章 猎杀！前往「余烬神代」" not in cleaned
    assert "??????" not in cleaned
    # Real prose must survive untouched.
    assert "完整的【虚境超主】？与【虚境超主】一般的、逆流时光的权能？！" in cleaned
    assert "绝非强大到那时的我无法应对的地步" in cleaned


def test_sudugu_strips_a_leading_wrapper_around_the_title() -> None:
    source = _load_source("sudugu_org")
    body = (
        '<div class="con"><p>"</p><p>第479章 猎杀！</p>'
        "<p>正文第一段，应该保留下来。</p></div>"
    )
    cleaned = source._clean_chapter_content(body, drop_first_line="第479章 猎杀！")
    assert cleaned.startswith("正文第一段")


def test_sudugu_keeps_question_mark_dialogue() -> None:
    source = _load_source("sudugu_org")
    body = '<div class="con"><p>？？？？</p><p>他愣在原地，不明白发生了什么。</p></div>'
    cleaned = source._clean_chapter_content(body)
    assert "他愣在原地，不明白发生了什么。" in cleaned


def test_sudugu_keeps_long_paragraph_that_mentions_a_domain() -> None:
    source = _load_source("sudugu_org")
    long_line = "他在信里写下 www.example.com 这个地址，" + "然后仔细核对了很多遍才寄出。" * 4
    cleaned = source._clean_chapter_content(f'<div class="con"><p>{long_line}</p></div>')
    assert "www.example.com" in cleaned


# ---------------------------------------------------------------------------
# 4. lingdiankanshu_com: chapter total and ordered multi-page catalog
# ---------------------------------------------------------------------------


LINGDIAN_DETAIL = """<html><head>
<meta property="og:novel:book_name" content="我的设定在你之上！" />
<meta property="og:novel:author" content="东山余雨" />
<meta property="og:novel:category" content="玄幻奇幻" />
<meta property="og:novel:status" content="连载" />
<meta property="og:novel:latest_chapter_name" content="第486章 令明月高升大日失坠" />
<meta property="og:novel:update_time" content="2026-12-06 23:58" />
</head><body>
<select name="pageselect">
<option value="/ldks/117672/">第1章 - 20章</option>
<option value="/ldks/117672/index_2.html">第21章 - 40章</option>
<option value="/ldks/117672/index_27.html">第521章 - 533章</option>
</select>
</body></html>"""


def _lingdian_page(chapter_ids: list[int]) -> str:
    links = "".join(
        f'<a href="/ldks/117672/{chapter_id}.html">第{chapter_id}章 标题</a>'
        for chapter_id in chapter_ids
    )
    return f'<html><body><h2>正文</h2><div class="section-box">{links}</div></body></html>'


class _LingdianContext(_StubContext):
    def __init__(self, pages: dict[str, str]) -> None:
        self.pages = pages
        self.requested: list[str] = []
        self.access = _AccessBridge(self)

    async def fetch_text(self, url, **kwargs):
        self.requested.append(url)
        return self.pages[url]

    async def fetch_many(self, urls, *, limit, **kwargs):
        return [await self.fetch_text(url, **kwargs) for url in urls]


def test_lingdian_detail_reports_catalog_total() -> None:
    source = _load_source("lingdiankanshu_com")
    root = "http://23.225.143.226/ldks/117672/"
    ctx = _LingdianContext({root: LINGDIAN_DETAIL})
    detail = asyncio.run(source.detail(ctx, root))

    assert detail["chapterCount"] == 533
    assert detail["bookStatus"] == "连载"
    assert detail["name"] == "我的设定在你之上！"


def test_lingdian_toc_keeps_catalog_page_order() -> None:
    source = _load_source("lingdiankanshu_com")
    root = "http://23.225.143.226/ldks/117672/"
    first_page = (
        '<html><body><select name="pageselect">'
        '<option value="/ldks/117672/">第1章 - 20章</option>'
        '<option value="/ldks/117672/index_2.html">第21章 - 40章</option>'
        '<option value="/ldks/117672/index_3.html">第41章 - 60章</option>'
        "</select>"
        '<h2>正文</h2><div class="section-box">'
        '<a href="/ldks/117672/1.html">第1章 起</a>'
        '<a href="/ldks/117672/2.html">第2章 承</a>'
        "</div></body></html>"
    )
    pages = {
        root: first_page,
        root + "index_2.html": _lingdian_page([21, 22]),
        root + "index_3.html": _lingdian_page([41, 42]),
    }
    ctx = _LingdianContext(pages)

    chapters = asyncio.run(source.toc(ctx, root))

    assert [chapter["title"] for chapter in chapters] == [
        "第1章 起",
        "第2章 承",
        "第21章 标题",
        "第22章 标题",
        "第41章 标题",
        "第42章 标题",
    ]
    assert [chapter["index"] for chapter in chapters] == [1, 2, 3, 4, 5, 6]
    assert len({chapter["chapterUrl"] for chapter in chapters}) == 6


@pytest.mark.asyncio
async def test_http_batch_keeps_input_order_with_bounded_concurrency() -> None:
    urls = [f"https://example.test/{page}" for page in range(4)]
    second_finished = asyncio.Event()
    completion_order = []
    active = peak = 0
    headers = {"Referer": "https://example.test/"}

    class PageFetcher:
        async def fetch_text(self, url, **kwargs):
            nonlocal active, peak
            assert kwargs["headers"] == headers
            active += 1
            peak = max(peak, active)
            if url == urls[0]:
                await second_finished.wait()
            await asyncio.sleep(0)
            completion_order.append(url)
            if url == urls[1]:
                second_finished.set()
            active -= 1
            return url

    ctx = PluginContext(PageFetcher(), "test_catalog", cookie_allowed=False)
    result = await asyncio.wait_for(ctx.access.http.fetch_many(urls, limit=2, headers=headers), timeout=2)

    assert completion_order[0] == urls[1]
    assert result == urls
    assert peak == 2


# ---------------------------------------------------------------------------
# 5. AggregateProcessor: long-book index drift
# ---------------------------------------------------------------------------


def test_long_book_announcement_drift_matches_by_ordinal_and_name(tmp_path) -> None:
    processor = AggregateProcessor(tmp_path / "test.db")

    matches = processor._match_candidate_toc_entries(
        cand_chapters=[
            {"index": 459, "title": "第476章 目标，狩猎【永眠之万骸】！", "chapterId": "right"},
            {"index": 460, "title": "第477章 另一件事", "chapterId": "neighbour"},
        ],
        target_index=519,
        target_title="第476章 目标，狩猎【永眠之万骸】！",
    )

    assert matches[0]["chapterId"] == "right"


def test_long_book_renumbered_mirror_still_matches(tmp_path) -> None:
    processor = AggregateProcessor(tmp_path / "test.db")

    matches = processor._match_candidate_toc_entries(
        cand_chapters=[
            {
                "index": 498,
                "title": "第479章 猎杀！前往「余烬神代」；艾琳娜：也许，我也能助你",
                "chapterId": "renumbered",
            }
        ],
        target_index=521,
        target_title="第478章 猎杀！前往「余烬神代」；艾琳娜：也许，我也能助你",
    )

    assert matches[0]["chapterId"] == "renumbered"


def test_distant_volume_restart_is_not_collapsed(tmp_path) -> None:
    processor = AggregateProcessor(tmp_path / "test.db")

    assert (
        processor._match_candidate_toc_entries(
            cand_chapters=[{"index": 1, "title": "第1章 卷首"}],
            target_index=245,
            target_title="第1章 卷首",
        )
        == []
    )


def test_distant_match_requires_ordinal_agreement(tmp_path) -> None:
    processor = AggregateProcessor(tmp_path / "test.db")

    assert (
        processor._match_candidate_toc_entries(
            cand_chapters=[{"index": 300, "title": "第476章 目标，狩猎【永眠之万骸】！"}],
            target_index=519,
            target_title="第480章 目标，狩猎【永眠之万骸】！",
        )
        == []
    )


def test_short_book_distant_row_stays_rejected(tmp_path) -> None:
    processor = AggregateProcessor(tmp_path / "test.db")

    # A new book has no announcement drift, so a 40-row gap must stay rejected.
    assert (
        processor._match_candidate_toc_entries(
            cand_chapters=[{"index": 5, "title": "第5章 起点"}],
            target_index=45,
            target_title="第5章 起点",
        )
        == []
    )
