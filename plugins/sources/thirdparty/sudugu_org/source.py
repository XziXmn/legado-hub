"""Sudugu (速读谷) source plugin.

站点族：`suduguu.com`（当前主域）与 `sudugu520.com`（同模板镜像，书籍 ID 独立）。
历史域名 `sudugu.org` 已 301 到 `sudugu520.com`、`sudugu.co` 已 301 到 `sudugu.cc`
（不同模板、不同书号），两者都不再作为基址使用。

站点模板特征：搜索/分类/详情共用 `.item > .itemtxt` 结构，目录为 `#list ul li a`
且按 999 章分页（`p-2.html`、`p-3.html`…），正文为 `.con p` 且长章节继续分页。
"""

from __future__ import annotations

import re
from urllib.parse import urldefrag, urljoin

from bs4 import BeautifulSoup

from app.source_plugins.search_enrichment import enrich_search_items_from_detail

_AUTHOR_PREFIX_RE = re.compile(r"^作者[：:]\s*")
_TITLE_PAGE_SUFFIX_RE = re.compile(r"[（(]\s*\d+\s*[）)]\s*$")
_JUNK_LINE_KEYWORDS = (
    "速读谷",
    "sudugu",
    "最新网址",
    "请记住本站",
    "加入书签",
    "返回目录",
    "手机阅读",
    "txt下载",
)
_MAX_CONTENT_PAGES = 20
_CHAPTER_END_MARKER_RE = re.compile(r"^[（(]\s*本章完\s*[）)]$")


class Source:
    id = "sudugu_org"
    name = "速读谷"
    contract_version = "1.0"
    last_modified = "2026-12-03"
    base_url = "https://www.suduguu.com"
    mirrors = ("https://www.sudugu520.com",)

    # -- search ---------------------------------------------------------

    async def search(self, ctx, keyword: str, page: int):
        last_error = None
        succeeded = False
        for candidate in self._search_keywords(ctx, keyword):
            for base in (self.base_url, *self.mirrors):
                try:
                    html = await ctx.access.http.fetch_text(
                        f"{base}/i/sor.aspx",
                        params={"key": candidate},
                    )
                except Exception as exc:
                    last_error = exc
                    ctx.trace("search_error", url=f"{base}/i/sor.aspx", message=str(exc))
                    continue
                succeeded = True
                items = self._parse_search_items(ctx, html, base)
                if items:
                    return await enrich_search_items_from_detail(self, ctx, items)
        if not succeeded and last_error is not None:
            raise last_error
        return []

    def _search_keywords(self, ctx, keyword: str) -> list[str]:
        """站点只收简体关键词，繁体输入先转简体再兜底原词。"""
        raw = (keyword or "").strip()
        keywords: list[str] = []
        convert = getattr(ctx, "to_simplified", None)
        simplified = convert(raw) if callable(convert) else raw
        for candidate in (simplified, raw):
            text = str(candidate or "").strip()
            if text and text not in keywords:
                keywords.append(text)
        return keywords

    def _parse_search_items(self, ctx, html: str, base: str) -> list[dict]:
        items = []
        for node in ctx.select(html, ".item"):
            name = ctx.text(node, "h3 a")
            href = ctx.attr(node, "a", "href")
            if not name or not href:
                continue
            items.append(
                {
                    "sourceId": self.id,
                    "name": name,
                    "author": self._author(ctx.text(node, ".itemtxt p:nth-of-type(2) a")),
                    "bookUrl": urldefrag(urljoin(base + "/", href))[0],
                    "coverUrl": urljoin(base + "/", ctx.attr(node, "a img", "src")),
                    "kind": self._kind(ctx, node),
                    "lastChapter": ctx.text(node, ".itemtxt ul li:first-child a"),
                    "updateTime": ctx.text(node, ".itemtxt ul li:first-child i"),
                }
            )
        return items

    # -- detail ---------------------------------------------------------

    async def detail(self, ctx, book_url: str):
        url = self._normalize_book_url(book_url)
        html = await ctx.access.http.fetch_text(url)
        name = ctx.text(html, ".itemtxt h1 a") or ctx.text(html, "h1 a") or ctx.text(html, "h1")
        if not name:
            name = self._name_from_title(ctx, html)
        cover = ctx.attr(html, ".item > a > img", "src") or ctx.attr(html, ".item img", "src")
        return {
            "sourceId": self.id,
            "name": name,
            "author": self._author(ctx.text(html, ".itemtxt p:nth-of-type(2) a")),
            "bookUrl": url,
            "coverUrl": urljoin(url, cover) if cover else "",
            "intro": ctx.text(html, ".des"),
            "kind": self._kind(ctx, html),
            "lastChapter": ctx.text(html, ".itemtxt ul li:first-child a"),
            "updateTime": ctx.text(html, ".itemtxt ul li:first-child i"),
            "wordCount": ctx.text(html, ".itemtxt h1 i"),
            "tocUrl": url,
            "authRequired": False,
            "extra": {},
        }

    # -- toc ------------------------------------------------------------

    async def toc(self, ctx, toc_url: str):
        chapters: list[dict] = []
        seen_urls: set[str] = set()
        seen_pages: set[str] = set()
        page_url = self._normalize_book_url(toc_url)
        while page_url and page_url not in seen_pages:
            seen_pages.add(page_url)
            html = await ctx.access.http.fetch_text(page_url)
            added = 0
            for anchor in ctx.select(html, "#list ul li a"):
                href = (anchor.get("href") or "").strip()
                title = ctx.clean_text(anchor.text_content())
                if not href or not title:
                    continue
                chapter_url = urldefrag(urljoin(page_url, href))[0]
                if chapter_url in seen_urls:
                    continue
                seen_urls.add(chapter_url)
                chapters.append(
                    {
                        "sourceId": self.id,
                        "index": len(chapters) + 1,
                        "title": title,
                        "chapterUrl": chapter_url,
                        "isVip": False,
                        "isLocked": False,
                    }
                )
                added += 1
            next_url = self._next_toc_page_url(ctx, html, page_url)
            if not next_url or added == 0:
                break
            page_url = next_url
        return chapters

    def _next_toc_page_url(self, ctx, html: str, page_url: str) -> str:
        for anchor in ctx.select(html, ".pages a.gr"):
            if ctx.clean_text(anchor.text_content()) != "下一页":
                continue
            href = (anchor.get("href") or "").strip()
            if not href:
                return ""
            return urldefrag(urljoin(page_url, href))[0]
        return ""

    # -- chapter --------------------------------------------------------

    def _chapter_stem(self, url: str) -> str:
        path = url.split("?")[0].split("#")[0]
        stem = path.rsplit(".", 1)[0] if "." in path else path
        return re.sub(r"[-_]\d+$", "", stem)

    def _bump_chapter_id(self, url: str) -> str:
        """Return the page with the chapter id incremented by one."""
        m = re.search(r"(\d+)(\.html)", url.split("?")[0].split("#")[0])
        if not m:
            return ""
        return url[: m.start(1)] + str(int(m.group(1)) + 1) + url[m.end(1):]

    async def chapter(self, ctx, chapter_url: str):
        parts: list[str] = []
        visited: set[str] = set()
        title = ""
        original_stem = self._chapter_stem(chapter_url)
        current_url = urldefrag(chapter_url)[0]
        while current_url and len(visited) < _MAX_CONTENT_PAGES:
            if current_url in visited:
                break
            visited.add(current_url)
            html = await ctx.access.http.fetch_text(current_url)
            if not title:
                title = self._chapter_title(ctx, html)
            content = self._extract_content(ctx, html)
            if not content:
                # Some chapter ids render as empty interstitials; the real body
                # sits on the page with the id bumped by one.
                bumped_url = self._bump_chapter_id(current_url)
                if bumped_url and bumped_url not in visited:
                    visited.add(bumped_url)
                    html = await ctx.access.http.fetch_text(bumped_url)
                    content = self._extract_content(ctx, html)
                    if not title:
                        title = self._chapter_title(ctx, html)
            if content:
                parts.append(content)
            current_url = self._next_content_url(ctx, html, current_url, visited, original_stem)
        return {
            "sourceId": self.id,
            "title": title,
            "content": "\n\n".join(part for part in parts if part),
            "chapterUrl": urldefrag(chapter_url)[0],
            "format": "text",
            "authRequired": False,
            "isPaid": False,
        }

    def _next_content_url(
        self, ctx, html: str, current_url: str, visited: set[str], original_stem: str
    ) -> str:
        for anchor in ctx.select(html, ".prenext a"):
            if ctx.clean_text(anchor.text_content()) != "下一页":
                continue
            href = (anchor.get("href") or "").strip()
            if not href:
                continue
            candidate = urldefrag(urljoin(current_url, href))[0]
            if candidate in visited or self._chapter_stem(candidate) != original_stem:
                continue
            return candidate
        return ""

    def _chapter_title(self, ctx, html: str) -> str:
        raw = ctx.text(html, ".submenu h1") or ctx.text(html, "h1")
        if not raw:
            return ""
        title = raw.rsplit(">", 1)[-1].strip()
        return _TITLE_PAGE_SUFFIX_RE.sub("", title).strip()

    def _extract_content(self, ctx, html: str) -> str:
        container = ctx.html(html, ".con") or ctx.html(html, "#content")
        if not container:
            return ""
        soup = BeautifulSoup(container, "html.parser")
        for tag in soup.find_all(["script", "style", "iframe", "ins", "center"]):
            tag.decompose()
        paragraphs = [p.get_text(" ", strip=True) for p in soup.find_all("p")]
        if not paragraphs:
            text = soup.get_text("\n", strip=True)
            paragraphs = [line.strip() for line in text.splitlines()]
        lines = []
        for line in paragraphs:
            if not line or self._is_junk_line(line):
                continue
            lines.append(line)
        return "\n\n".join(lines)

    def _is_junk_line(self, line: str) -> bool:
        if _CHAPTER_END_MARKER_RE.match(line):
            return True
        if len(line) > 40:
            return False
        return any(keyword in line for keyword in _JUNK_LINE_KEYWORDS)

    # -- helpers --------------------------------------------------------

    def _normalize_book_url(self, url: str) -> str:
        clean = urldefrag(url)[0]
        tail = clean.rsplit("/", 1)[-1]
        if tail and "." not in tail:
            clean = clean + "/"
        return clean

    def _author(self, raw: str) -> str:
        return _AUTHOR_PREFIX_RE.sub("", (raw or "").strip()).strip()

    def _kind(self, ctx, html_or_node) -> str:
        spans = ctx.select(html_or_node, ".itemtxt p:first-of-type span")
        texts = [ctx.clean_text(span.text_content()) for span in spans]
        texts = [text for text in texts if text]
        for text in reversed(texts):
            if "小说" in text:
                return text.replace("小说", "").strip()
        return texts[-1] if texts else ""

    def _name_from_title(self, ctx, html: str) -> str:
        title = ctx.text(html, "title")
        return title.split("-")[0].strip() if title else ""
