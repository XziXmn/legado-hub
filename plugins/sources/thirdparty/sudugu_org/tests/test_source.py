import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest
from lxml import html as lh


SOURCE_PATH = Path(__file__).parents[1] / "source.py"
SPEC = importlib.util.spec_from_file_location("test_sudugu_org_source", SOURCE_PATH)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)
Source = MODULE.Source


class FakeHttp:
    def __init__(self, pages):
        self.pages = pages
        self.calls = []

    async def fetch_text(self, url, **kwargs):
        self.calls.append(url)
        if url not in self.pages:
            raise AssertionError(f"unexpected url: {url}")
        page = self.pages[url]
        if isinstance(page, Exception):
            raise page
        return page


class FakeContext:
    """Mimic PluginContext parsing helpers with lxml, like the real runtime."""

    def __init__(self, pages):
        self.http = FakeHttp(pages)
        self.access = SimpleNamespace(http=self.http)
        self.traces = []

    @staticmethod
    def _node(value):
        return lh.fromstring(value) if isinstance(value, str) else value

    def select(self, value, selector):
        return self._node(value).cssselect(selector)

    def text(self, value, selector):
        nodes = self.select(value, selector)
        return self.clean_text(nodes[0].text_content()) if nodes else ""

    def html(self, value, selector):
        nodes = self.select(value, selector)
        return lh.tostring(nodes[0], encoding="unicode") if nodes else ""

    def attr(self, value, selector, name):
        nodes = self.select(value, selector)
        return nodes[0].get(name, "") if nodes else ""

    @staticmethod
    def clean_text(value):
        return " ".join(str(value).split())

    def trace(self, *args, **kwargs):
        self.traces.append((args, kwargs))


SEARCH_HTML = """
<div class="container">
  <div class="item">
    <a href="/128/"><img src="https://www.suduguu.com/files/cover/1.jpg"/></a>
    <div class="itemtxt">
      <h3><a href="/128/">凡人修仙传</a></h3>
      <p><span>已完结</span><span>仙侠</span></p>
      <p><a href="/zuozhe/?tag=忘语">作者：忘语</a></p>
      <p><i>更新时间</i>最新三章节</p>
      <ul>
        <li><i>09-16</i><a href="/128/94958.html">新书《玄界之门》</a></li>
        <li><i>09-16</i><a href="/128/94957.html">新书《玄界之门》正式发布了哦！</a></li>
      </ul>
    </div>
  </div>
  <div class="item"><div class="itemtxt"><h3></h3></div></div>
</div>
"""


@pytest.mark.asyncio
async def test_search_parses_item_cards_and_skips_empty_rows():
    ctx = FakeContext(
        {
            "https://www.suduguu.com/i/sor.aspx": SEARCH_HTML,
            "https://www.suduguu.com/128/": "<html><body></body></html>",
        }
    )

    result = await Source().search(ctx, "凡人修仙传", 1)

    assert len(result) == 1
    item = result[0]
    assert item["name"] == "凡人修仙传"
    assert item["author"] == "忘语"
    assert item["kind"] == "仙侠"
    assert item["bookUrl"] == "https://www.suduguu.com/128/"
    assert item["coverUrl"] == "https://www.suduguu.com/files/cover/1.jpg"
    assert item["lastChapter"] == "新书《玄界之门》"
    assert item["updateTime"] == "09-16"


@pytest.mark.asyncio
async def test_search_falls_through_to_mirror_when_primary_fails():
    from app.source_plugins.errors import FetchNetworkError

    ctx = FakeContext(
        {
            "https://www.suduguu.com/i/sor.aspx": FetchNetworkError("blocked"),
            "https://www.sudugu520.com/i/sor.aspx": SEARCH_HTML,
            "https://www.sudugu520.com/128/": "<html><body></body></html>",
        }
    )

    result = await Source().search(ctx, "凡人修仙传", 1)

    assert [item["bookUrl"] for item in result] == ["https://www.sudugu520.com/128/"]
    assert ctx.traces and ctx.traces[0][1].get("url", "").startswith("https://www.suduguu.com")


@pytest.mark.asyncio
async def test_search_converts_traditional_keyword_to_simplified():
    ctx = FakeContext(
        {
            "https://www.suduguu.com/i/sor.aspx": SEARCH_HTML,
            "https://www.suduguu.com/128/": "<html><body></body></html>",
        }
    )
    ctx.to_simplified = lambda value: "凡人修仙传" if value == "凡人修仙傳" else value
    seen_keywords = []
    original_fetch = ctx.http.fetch_text

    async def recording_fetch(url, **kwargs):
        seen_keywords.append(kwargs["params"]["key"])
        return await original_fetch(url, **kwargs)

    ctx.http.fetch_text = recording_fetch

    result = await Source().search(ctx, "凡人修仙傳", 1)

    assert len(result) == 1
    assert seen_keywords == ["凡人修仙传"]


TOC_PAGE_ONE = """
<div id="list"><ul>
  <li><a href="/128/10643.html">第1章 山边小村</a></li>
  <li><a href="/128/10817.html">第2章 青牛镇</a></li>
</ul></div>
<div class="pages bb" id="pages">
  <span class="gl">上一页</span>
  <a class="gr" href="p-2.html#dir">下一页</a>
</div>
"""

TOC_PAGE_TWO = """
<div id="list"><ul>
  <li><a href="/128/10817.html">第2章 青牛镇</a></li>
  <li><a href="/128/11001.html">第3章 七玄门</a></li>
</ul></div>
<div class="pages bb" id="pages">
  <span class="gl">上一页</span>
</div>
"""


@pytest.mark.asyncio
async def test_toc_follows_next_page_once_and_dedupes_chapters():
    ctx = FakeContext(
        {
            "https://www.suduguu.com/128/": TOC_PAGE_ONE,
            "https://www.suduguu.com/128/p-2.html": TOC_PAGE_TWO,
        }
    )

    chapters = await Source().toc(ctx, "https://www.suduguu.com/128/#dir")

    assert [chapter["title"] for chapter in chapters] == ["第1章 山边小村", "第2章 青牛镇", "第3章 七玄门"]
    assert [chapter["index"] for chapter in chapters] == [1, 2, 3]
    assert ctx.http.calls == ["https://www.suduguu.com/128/", "https://www.suduguu.com/128/p-2.html"]


CHAPTER_PAGES = {
    "https://www.suduguu.com/2431/1262356.html": """
        <div class="submenu"><h1><a>某书</a> &gt; 第58章 测试</h1></div>
        <div class="con"><p>第一页正文。</p></div>
        <div class="prenext">
          <a href="/2431/1262355.html">上一章</a>
          <a href="/2431/1262356-2.html">下一页</a>
        </div>
    """,
    "https://www.suduguu.com/2431/1262356-2.html": """
        <div class="submenu"><h1><a>某书</a> &gt; 第58章 测试(2)</h1></div>
        <div class="con"><p>第二页正文。</p></div>
        <div class="prenext">
          <a href="/2431/1262356.html">上一页</a>
          <a href="/2431/1262356-3.html">下一页</a>
        </div>
    """,
    "https://www.suduguu.com/2431/1262356-3.html": """
        <div class="con"><p>第三页正文。</p><p>(本章完)</p></div>
        <div class="prenext">
          <a href="/2431/1262356.html">目录</a>
          <a href="/2431/1262357.html">下一章</a>
        </div>
    """,
}


@pytest.mark.asyncio
async def test_chapter_follows_next_page_and_stops_at_chapter_boundary():
    ctx = FakeContext(dict(CHAPTER_PAGES))

    result = await Source().chapter(ctx, "https://www.suduguu.com/2431/1262356.html")

    assert ctx.http.calls == list(CHAPTER_PAGES)
    assert result["content"] == "第一页正文。\n\n第二页正文。\n\n第三页正文。"
    assert result["title"] == "第58章 测试"
    assert result["chapterUrl"] == "https://www.suduguu.com/2431/1262356.html"


@pytest.mark.asyncio
async def test_chapter_falls_back_to_bumped_id_when_page_is_empty():
    ctx = FakeContext(
        {
            "https://www.suduguu.com/65/28357.html": """
                <div class="con"></div>
                <div class="prenext"><a href="/65/28357.html">目录</a></div>
            """,
            "https://www.suduguu.com/65/28358.html": """
                <div class="con"><p>真实正文在此。</p></div>
                <div class="prenext"><a href="/65/28357.html">上一章</a></div>
            """,
        }
    )

    result = await Source().chapter(ctx, "https://www.suduguu.com/65/28357.html")

    assert result["content"] == "真实正文在此。"


def test_chapter_stem_accepts_hyphen_and_underscore_pagination():
    source = Source()

    assert source._chapter_stem("/65/28357.html") == "/65/28357"
    assert source._chapter_stem("/65/28357-2.html") == "/65/28357"
    assert source._chapter_stem("/65/28357_3.html") == "/65/28357"


def test_normalize_book_url_adds_trailing_slash_and_drops_fragment():
    source = Source()

    assert source._normalize_book_url("https://www.suduguu.com/128/#dir") == "https://www.suduguu.com/128/"
    assert source._normalize_book_url("https://www.suduguu.com/128") == "https://www.suduguu.com/128/"
