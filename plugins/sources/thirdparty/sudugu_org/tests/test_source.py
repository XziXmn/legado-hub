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


def _root(value):
    if isinstance(value, str):
        return lh.fromstring(value)
    return value


class FakeContext:
    """Minimal PluginContext stand-in backed by lxml, matching production parsing."""

    def __init__(self, pages: dict):
        self.pages = dict(pages)
        self.calls: list[tuple[str, dict]] = []
        self.access = SimpleNamespace(http=SimpleNamespace(fetch_text=self._fetch_text))

    async def _fetch_text(self, url: str, **kwargs):
        self.calls.append((url, dict(kwargs.get("params") or {})))
        if url not in self.pages:
            raise AssertionError(f"unexpected fetch: {url}")
        return self.pages[url]

    def select(self, value, selector):
        return _root(value).cssselect(selector)

    def text(self, value, selector=None):
        if selector is None:
            return self.clean_text(_root(value).text_content())
        nodes = self.select(value, selector)
        return self.clean_text(nodes[0].text_content()) if nodes else ""

    def html(self, value, selector=None):
        if selector is None:
            return lh.tostring(_root(value), encoding="unicode")
        nodes = self.select(value, selector)
        return lh.tostring(nodes[0], encoding="unicode") if nodes else ""

    def attr(self, value, selector, name):
        nodes = self.select(value, selector)
        return nodes[0].get(name, "") if nodes else ""

    @staticmethod
    def clean_text(text):
        return " ".join(str(text or "").split())

    @staticmethod
    def to_simplified(value):
        return {"龍族": "龙族"}.get(value, value)

    @staticmethod
    def trace(*args, **kwargs):
        return None


PRIMARY_SEARCH_HTML = """
<html><body><div class="container">
  <div class="item clear">
    <a href="/104/"><img src="/files/cover/104.jpg"/></a>
    <div class="itemtxt">
      <h3><a href="/104/">凡人修仙传</a></h3>
      <p><span>已完结</span> <span>仙侠</span></p>
      <p>作者：<a href="/zuozhe/?tag=忘语">忘语</a></p>
      <ul><li><i>10-09</i><a href="/104/131406.html">第一章 山边小村</a></li></ul>
    </div>
  </div>
</div></body></html>
"""

PRIMARY_DETAIL_HTML = """
<html><body>
  <div class="item clear">
    <a href="/104/"><img src="/files/cover/104.jpg"/></a>
    <div class="itemtxt">
      <h1><i>724.9万字</i><a href="/104/#dir">凡人修仙传</a></h1>
      <p><span>已完结</span> <span>仙侠小说</span></p>
      <p>作者：<a href="/zuozhe/?tag=忘语">忘语</a></p>
      <ul><li><a href="/104/206517.html">忘语新书《玄界之门》</a></li></ul>
      <div class="des">一个普通的山村穷小子。</div>
    </div>
  </div>
</body></html>
"""

EMPTY_SEARCH_HTML = "<html><body><div class='container'></div></body></html>"

MIRROR_SEARCH_HTML = """
<html><body><div class="container">
  <div class="item clear">
    <a href="/128/"><img src="/files/cover/128.jpg"/></a>
    <div class="itemtxt">
      <h3><a href="/128/">凡人修仙传</a></h3>
      <p><span>已完结</span> <span>仙侠</span></p>
      <p>作者：<a href="/zuozhe/?tag=忘语">忘语</a></p>
      <ul><li><i>10-09</i><a href="/128/1.html">第一章 山边小村</a></li></ul>
      <p>简介：镜像站简介。</p>
    </div>
  </div>
</div></body></html>
"""

CC_SEARCH_HTML = """
<html><body><div class="container">
  <div class="item clear">
    <div class="itemtxt">
      <h3><a href="https://www.sudugu.cc/191/">凡人修仙传</a></h3>
      <ul>
        <li>作者：忘语</li>
        <li>阅读量：93</li>
        <li>更新：<a href="https://www.sudugu.cc/191/176597.html">第2487章 新书</a></li>
      </ul>
      <p>简介：一个普通山村小子。</p>
    </div>
  </div>
</div></body></html>
"""

CC_DETAIL_HTML = """
<html><body>
  <div class="item clear">
    <div class="itemtxt">
      <h1><i>万字</i><a href="/191/#dir">凡人修仙传</a></h1>
      <p><span>已完结</span> <span>仙侠小说</span></p>
      <p>作者：<a href="/zuozhe/?tag=忘语">忘语</a></p>
      <ul><li><a href="/191/176597.html">第2487章 新书</a></li></ul>
      <div class="des">一个普通山村小子。</div>
    </div>
  </div>
</body></html>
"""

TOC_PAGE_1 = """
<html><body>
<div id="list"><ul>
  <li><a href="/104/131406.html">第一章 山边小村</a></li>
  <li><a href="/104/131407.html">第二章 青牛镇</a></li>
  <li><a href="/104/131406.html">第一章 山边小村</a></li>
  <li><a href="/104/#dir">开始阅读</a></li>
</ul></div>
<div class="pages bb" id="pages">
  <span class="gl">上一页</span>
  <a class="gr" href="p-2.html#dir">下一页</a>
</div>
</body></html>
"""

TOC_PAGE_2 = """
<html><body>
<div id="list"><ul>
  <li><a href="/104/131408.html">第三章 七玄门</a></li>
</ul></div>
<div class="pages bb" id="pages">
  <a class="gl" href="/104/#dir">上一页</a>
  <span class="gr">下一页</span>
</div>
</body></html>
"""

CHAPTER_PAGE_1 = """
<html><body>
<div class="submenu"><h1>凡人修仙传&gt; 第一章 山边小村</h1></div>
<div class="con">
  <p>“</p>
  <p>第一章 山边小村</p>
  <p>二愣子睁着双眼，直直望着茅草和烂泥糊成的黑屋顶，身上盖着的旧棉被已呈深黄色。</p>
  <p>??????5?? 5??.??????最快的</p>
  <p>（本章完）</p>
  <p>速读谷 www.sudugu520.com 最快更新</p>
</div>
<div class="prenext">
  <a href="/104/131405.html">上一章</a>
  <a href="/104/#dir">目录</a>
  <a href="/104/131406-2.html">下一页</a>
</div>
</body></html>
"""

CHAPTER_PAGE_2 = """
<html><body>
<div class="con"><p>第二页正文，含“引号”的正常段落。</p></div>
<div class="prenext">
  <a href="/104/131406.html">上一页</a>
  <a href="/104/#dir">目录</a>
  <a href="/104/131407.html">下一章</a>
</div>
</body></html>
"""

EMPTY_CHAPTER_PAGE = "<html><body><div class='con'></div></body></html>"

BUMPED_PAGE_1 = """
<html><body>
<div class="submenu"><h1>凡人修仙传&gt; 第二章 青牛镇</h1></div>
<div class="con"><p>回退页正文一。</p></div>
<div class="prenext"><a href="/104/131408-2.html">下一页</a></div>
</body></html>
"""

BUMPED_PAGE_2 = """
<html><body><div class="con"><p>回退页正文二。</p></div></body></html>
"""


def test_normalize_url_rewrites_legacy_hosts_without_cross_mapping_cc():
    source = Source()

    assert source._normalize_url("https://www.sudugu.org/697/") == "https://www.sudugu520.com/697/"
    assert (
        source._normalize_url("https://sudugu.co/191/131406.html")
        == "https://www.sudugu.cc/191/131406.html"
    )
    assert (
        source._normalize_url("https://www.sudugu.co/i/sor.aspx?key=凡人")
        == "https://www.sudugu.cc/i/sor.aspx?key=凡人"
    )
    # Independent book-id spaces must survive untouched.
    assert source._normalize_url("https://www.sudugu.cc/191/") == "https://www.sudugu.cc/191/"
    assert source._normalize_url("https://www.suduguu.com/128/") == "https://www.suduguu.com/128/"
    assert source._normalize_url("https://www.sudugu520.com/104/#dir") == "https://www.sudugu520.com/104/"
    assert (
        source._normalize_url("https://www.sudugu520.com/104", trailing_slash=True)
        == "https://www.sudugu520.com/104/"
    )
    assert (
        source._normalize_url("https://www.sudugu520.com/104/131406.html", trailing_slash=True)
        == "https://www.sudugu520.com/104/131406.html"
    )


@pytest.mark.asyncio
async def test_search_parses_primary_item_cards_without_mistaking_status_for_intro():
    ctx = FakeContext({
        "https://www.sudugu520.com/i/sor.aspx": PRIMARY_SEARCH_HTML,
        "https://www.sudugu520.com/104/": PRIMARY_DETAIL_HTML,
    })

    items = await Source().search(ctx, "凡人修仙传", 1)

    assert len(items) == 1
    item = items[0]
    assert item["name"] == "凡人修仙传"
    assert item["author"] == "忘语"
    assert item["bookUrl"] == "https://www.sudugu520.com/104/"
    assert item["lastChapter"] == "第一章 山边小村"
    assert item["updateTime"] == "10-09"
    assert item["kind"] == "仙侠小说"
    assert item["coverUrl"] == "https://www.sudugu520.com/files/cover/104.jpg"
    # The status row (``已完结 仙侠``) must never be stored as the intro; the
    # real synopsis comes from detail() enrichment instead.
    assert item["intro"] == "一个普通的山村穷小子。"
    assert item["extra"]["detailEnriched"] is True


@pytest.mark.asyncio
async def test_search_falls_through_to_mirror_and_cc_backup():
    mirror_ctx = FakeContext({
        "https://www.sudugu520.com/i/sor.aspx": EMPTY_SEARCH_HTML,
        "https://www.suduguu.com/i/sor.aspx": MIRROR_SEARCH_HTML,
        "https://www.suduguu.com/128/": PRIMARY_DETAIL_HTML,
    })
    mirror_items = await Source().search(mirror_ctx, "凡人修仙传", 1)
    assert [item["bookUrl"] for item in mirror_items] == ["https://www.suduguu.com/128/"]
    assert mirror_items[0]["intro"] == "镜像站简介。"
    assert [url for url, _ in mirror_ctx.calls] == [
        "https://www.sudugu520.com/i/sor.aspx",
        "https://www.suduguu.com/i/sor.aspx",
        "https://www.suduguu.com/128/",
    ]

    backup_ctx = FakeContext({
        "https://www.sudugu520.com/i/sor.aspx": EMPTY_SEARCH_HTML,
        "https://www.suduguu.com/i/sor.aspx": EMPTY_SEARCH_HTML,
        "https://www.sudugu.cc/modules/article/search.php": CC_SEARCH_HTML,
        "https://www.sudugu.cc/191/": CC_DETAIL_HTML,
    })
    backup_items = await Source().search(backup_ctx, "凡人修仙传", 1)
    assert [item["bookUrl"] for item in backup_items] == ["https://www.sudugu.cc/191/"]
    assert backup_items[0]["author"] == "忘语"
    assert backup_items[0]["intro"] == "一个普通山村小子。"
    assert backup_items[0]["lastChapter"] == "第2487章 新书"
    assert [url for url, _ in backup_ctx.calls][-2:] == [
        "https://www.sudugu.cc/modules/article/search.php",
        "https://www.sudugu.cc/191/",
    ]


@pytest.mark.asyncio
async def test_search_falls_back_to_cc_detail_page_and_keeps_its_book_ids():
    ctx = FakeContext({
        "https://www.sudugu520.com/i/sor.aspx": EMPTY_SEARCH_HTML,
        "https://www.suduguu.com/i/sor.aspx": EMPTY_SEARCH_HTML,
        "https://www.sudugu.cc/modules/article/search.php": CC_DETAIL_HTML,
    })

    items = await Source().search(ctx, "凡人修仙传", 1)

    assert len(items) == 1
    assert items[0]["bookUrl"] == "https://www.sudugu.cc/191/"
    assert items[0]["name"] == "凡人修仙传"


@pytest.mark.asyncio
async def test_search_converts_traditional_keyword_to_simplified():
    ctx = FakeContext({
        "https://www.sudugu520.com/i/sor.aspx": PRIMARY_SEARCH_HTML,
        "https://www.sudugu520.com/104/": PRIMARY_DETAIL_HTML,
    })

    await Source().search(ctx, "龍族", 1)

    assert ctx.calls[0] == ("https://www.sudugu520.com/i/sor.aspx", {"key": "龙族"})

    paged_ctx = FakeContext({})
    assert await Source().search(paged_ctx, "龙族", 2) == []
    assert paged_ctx.calls == []


@pytest.mark.asyncio
async def test_toc_follows_next_page_by_label_filters_nav_and_dedupes():
    ctx = FakeContext({
        "https://www.sudugu520.com/104/": TOC_PAGE_1,
        "https://www.sudugu520.com/104/p-2.html": TOC_PAGE_2,
    })

    chapters = await Source().toc(ctx, "https://www.sudugu520.com/104/")

    assert [chapter["title"] for chapter in chapters] == [
        "第一章 山边小村",
        "第二章 青牛镇",
        "第三章 七玄门",
    ]
    assert [chapter["index"] for chapter in chapters] == [1, 2, 3]
    assert [chapter["chapterUrl"] for chapter in chapters] == [
        "https://www.sudugu520.com/104/131406.html",
        "https://www.sudugu520.com/104/131407.html",
        "https://www.sudugu520.com/104/131408.html",
    ]
    assert [url for url, _ in ctx.calls] == [
        "https://www.sudugu520.com/104/",
        "https://www.sudugu520.com/104/p-2.html",
    ]


@pytest.mark.asyncio
async def test_chapter_follows_next_page_and_cleans_noise():
    ctx = FakeContext({
        "https://www.sudugu520.com/104/131406.html": CHAPTER_PAGE_1,
        "https://www.sudugu520.com/104/131406-2.html": CHAPTER_PAGE_2,
    })

    result = await Source().chapter(ctx, "https://www.sudugu520.com/104/131406.html")

    assert result["title"] == "第一章 山边小村"
    assert result["content"] == (
        "二愣子睁着双眼，直直望着茅草和烂泥糊成的黑屋顶，身上盖着的旧棉被已呈深黄色。"
        "\n\n第二页正文，含“引号”的正常段落。"
    )
    assert [url for url, _ in ctx.calls] == [
        "https://www.sudugu520.com/104/131406.html",
        "https://www.sudugu520.com/104/131406-2.html",
    ]


@pytest.mark.asyncio
async def test_chapter_falls_back_to_bumped_id_and_follows_bumped_pages():
    ctx = FakeContext({
        "https://www.sudugu520.com/104/131407.html": EMPTY_CHAPTER_PAGE,
        "https://www.sudugu520.com/104/131408.html": BUMPED_PAGE_1,
        "https://www.sudugu520.com/104/131408-2.html": BUMPED_PAGE_2,
    })

    result = await Source().chapter(ctx, "https://www.sudugu520.com/104/131407.html")

    assert result["title"] == "第二章 青牛镇"
    assert result["content"] == "回退页正文一。\n\n回退页正文二。"
    assert [url for url, _ in ctx.calls] == [
        "https://www.sudugu520.com/104/131407.html",
        "https://www.sudugu520.com/104/131408.html",
        "https://www.sudugu520.com/104/131408-2.html",
    ]


def test_chapter_stem_accepts_hyphen_and_underscore_pagination():
    source = Source()

    assert source._chapter_stem("/65/28357.html") == "/65/28357"
    assert source._chapter_stem("/65/28357-2.html") == "/65/28357"
    assert source._chapter_stem("/65/28357_3.html") == "/65/28357"


@pytest.mark.asyncio
async def test_detail_extracts_metadata_and_strips_word_count_prefix():
    html = """
    <html><body>
      <div class="item clear">
        <a href="/104/"><img src="/files/cover/104.jpg"/></a>
        <div class="itemtxt">
          <h1><i>724.9万字</i>凡人修仙传</h1>
          <p><span>已完结</span> <span>仙侠小说</span></p>
          <p>作者：忘语</p>
          <ul><li><a href="/104/206517.html">忘语新书《玄界之门》</a></li></ul>
          <div class="des">一个普通的山村穷小子。</div>
        </div>
      </div>
    </body></html>
    """

    detail = await Source().detail(
        FakeContext({"https://www.sudugu520.com/104/": html}),
        "https://www.sudugu520.com/104",
    )

    assert detail["name"] == "凡人修仙传"
    assert detail["author"] == "忘语"
    assert detail["kind"] == "仙侠小说"
    assert detail["wordCount"] == "724.9万字"
    assert detail["coverUrl"] == "https://www.sudugu520.com/files/cover/104.jpg"
    assert detail["intro"] == "一个普通的山村穷小子。"
    assert detail["lastChapter"] == "忘语新书《玄界之门》"
    assert detail["tocUrl"] == "https://www.sudugu520.com/104/"
