"""Plugin for 抖音小说-笔趣阁手机站 (m.douxsw.com).

Live structure (verified 2026-12-05):

* search  → ``POST /search/`` with ``searchkey`` (a ``Referer`` is required;
  back-to-back searches get a ~60 byte stub, so the first attempt retries once)
* detail  → ``GET /bqg/{bookId}/``  (``og:novel:*`` meta block)
* toc     → ``GET /bqg/{bookId}/`` plus ``/bqg/{bookId}_2/`` … ``_N/`` pages
* chapter → ``GET /bqg/{bookId}/{chapterId}.html``

Two traps:

1. The book page renders two ``div.recommend`` blocks. The first one
   (``div#chapterlist.directoryArea``) is the *latest chapters* teaser in
   reverse order; only the block whose ``h2`` contains ``正文`` is the ascending
   catalog.
2. Same-chapter pagination is not discoverable by guessing ``_2.html``: read
   ``a#pt_next`` and continue only while its stem (the ``_N`` suffix removed)
   still equals the first page's stem. On the last page ``pt_next`` points at
   the *next chapter*, which has a different stem.
"""

import asyncio
import re
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from app.source_plugins.search_enrichment import enrich_search_items_from_detail


class Source:
    id = "douxsw_com"
    name = "抖音小说笔趣阁"
    contract_version = "1.0"
    last_modified = "2026-12-05"
    base_url = "https://m.douxsw.com"

    _BOOK_URL_RE = re.compile(r"/bqg/(\d+)/?$")
    _CHAPTER_URL_RE = re.compile(r"/bqg/(\d+)/(\d+)(?:_\d+)?\.html")
    _RANGE_RE = re.compile(r"(\d+)\s*-\s*(\d+)\s*章")
    _PAGE_INFO_RE = re.compile(r"[（(]\s*\d+\s*/\s*\d+\s*[）)]")
    _MAX_CHAPTER_PAGES = 10

    # -- helpers --

    def _meta(self, ctx, html: str, key: str) -> str:
        return (
            ctx.attr(html, f'meta[property="{key}"]', "content")
            or ctx.attr(html, f'meta[name="{key}"]', "content")
            or ""
        ).strip()

    def _book_id(self, url: str) -> str:
        match = self._BOOK_URL_RE.search((url or "").split("?")[0].rstrip("/") + "/")
        if match:
            return match.group(1)
        match = self._CHAPTER_URL_RE.search(url or "")
        return match.group(1) if match else ""

    def _book_url(self, book_id: str) -> str:
        return f"{self.base_url}/bqg/{book_id}/" if book_id else ""

    def _chapter_stem(self, url: str) -> str:
        path = (url or "").split("?")[0].split("#")[0]
        if not path.endswith(".html"):
            return ""
        stem = path[: -len(".html")]
        head, _, tail = stem.rpartition("_")
        if head and tail.isdigit():
            return head
        return stem

    def _catalog_block(self, html: str) -> str:
        """Return the HTML of the ascending catalog block only."""
        soup = BeautifulSoup(html or "", "html.parser")
        for block in soup.select("div.recommend"):
            heading = block.find("h2")
            if heading is None or "正文" not in heading.get_text(" ", strip=True):
                continue
            body = block.select_one("div.directoryArea")
            if body is not None:
                return str(body)
        return ""

    def _catalog_links(self, ctx, html: str) -> list[tuple[str, str]]:
        block = self._catalog_block(html)
        if not block:
            return []
        links: list[tuple[str, str]] = []
        for anchor in ctx.select(block, "a[href]"):
            href = str(anchor.get("href", "") or "").strip()
            title = ctx.clean_text(anchor.text_content())
            if href and title:
                links.append((href, title))
        return links

    def _page_urls(self, ctx, html: str) -> list[str]:
        urls: list[str] = []
        for option in ctx.select(html, "select#indexselect option[value]"):
            value = str(option.get("value", "") or "").strip()
            if not value:
                continue
            url = urljoin(self.base_url, value)
            if url not in urls:
                urls.append(url)
        return urls

    def _chapter_count_from_pages(self, ctx, html: str) -> int:
        """Read the catalog size straight off the page select, no extra fetch.

        The last ``<option>`` label carries the inclusive upper bound, e.g.
        ``541 - 544章`` for a 28-page book. Verified against a full 28-page walk
        of 《是谁让他重生的？！》 (544 chapters, exact match).
        """
        options = ctx.select(html, "select#indexselect option[value]")
        if options:
            label = ctx.clean_text(options[-1].text_content())
            match = self._RANGE_RE.search(label)
            if match:
                return int(match.group(2))
        return len(self._catalog_links(ctx, html))

    def _search_rows(self, ctx, html: str) -> list[dict]:
        items: list[dict] = []
        seen: set[str] = set()
        for row in ctx.select(html, "div.bookbox"):
            anchor = None
            for candidate in ctx.select(row, "h4.bookname a[href]"):
                if ctx.clean_text(candidate.text_content()):
                    anchor = candidate
                    break
            if anchor is None:
                continue
            name = ctx.clean_text(anchor.text_content())
            book_url = urljoin(self.base_url, anchor.get("href", ""))
            book_id = self._book_id(book_url)
            if not name or not book_id or book_url in seen:
                continue
            seen.add(book_url)

            author = ""
            kind = ""
            for label in ctx.select(row, "div.author"):
                text = ctx.clean_text(label.text_content())
                if text.startswith("作者："):
                    author = text[len("作者："):].strip()
                elif text.startswith("类型："):
                    kind = text[len("类型："):].strip()
            latest = ""
            latest_node = ctx.select(row, "div.update a[href]")
            if latest_node:
                latest = ctx.clean_text(latest_node[0].text_content())
            cover = ctx.attr(row, "div.bookimg img", "src")
            items.append({
                "sourceId": self.id,
                "name": name,
                "author": author,
                "bookUrl": self._book_url(book_id),
                "coverUrl": urljoin(self.base_url, cover) if cover else "",
                "intro": "",
                "kind": kind,
                "bookStatus": "",
                "lastChapter": latest,
                "tocUrl": self._book_url(book_id),
                "chapterCount": 0,
            })
        return items

    def _clean_chapter_content(self, html: str, title: str) -> str:
        soup = BeautifulSoup(html or "", "html.parser")
        for tag in soup.find_all(["script", "style", "ins", "iframe"]):
            tag.decompose()
        for br in soup.find_all("br"):
            br.replace_with("\n")
        paragraphs = [
            paragraph.get_text(" ", strip=True)
            for paragraph in soup.find_all("p")
        ]
        if not paragraphs:
            text = soup.get_text("\n", strip=True)
            paragraphs = [line.strip() for line in text.splitlines() if line.strip()]

        normalized_title = re.sub(r"\s+", "", title or "")
        cleaned: list[str] = []
        for line in paragraphs:
            stripped = line.strip()
            if not stripped:
                continue
            if normalized_title and re.sub(r"\s+", "", stripped) == normalized_title:
                continue
            if stripped.startswith("『加入书签") or stripped.startswith("加入书签，方便阅读"):
                continue
            if "点击下一页继续阅读" in stripped:
                continue
            cleaned.append(stripped)
        return "\n\n".join(cleaned)

    def _chapter_title(self, ctx, html: str) -> str:
        # <title>第一章 …_书名(N / M)_站点</title> — the first segment is clean.
        title_text = ctx.text(html, "title")
        if "_" in title_text:
            candidate = title_text.split("_", 1)[0].strip()
            if candidate:
                return candidate
        header = ctx.text(html, "header#top span.title")
        return self._PAGE_INFO_RE.sub("", header).strip()

    # -- capabilities --

    async def search(self, ctx, keyword: str, page: int):
        if page > 1:
            return []
        url = f"{self.base_url}/search/"
        html = await ctx.access.http.fetch_text(
            url,
            method="POST",
            data={"searchkey": keyword},
            headers={"Referer": f"{self.base_url}/"},
        )
        items = self._search_rows(ctx, html)
        if not items:
            # The site answers throttled search with a tiny alert stub. Retrying
            # there would only restart the per-IP cooldown, so bail out instead.
            if "搜索间隔" in (html or "") or "window.history.go(-1)" in (html or ""):
                return []
            # A genuinely blank result page gets one retry.
            await asyncio.sleep(1.5)
            html = await ctx.access.http.fetch_text(
                url,
                method="POST",
                data={"searchkey": keyword},
                headers={"Referer": f"{self.base_url}/"},
            )
            items = self._search_rows(ctx, html)
        if not items:
            return []

        normalized_keyword = re.sub(r"\s+", "", keyword or "")
        exact = [item for item in items if re.sub(r"\s+", "", item.get("name", "")) == normalized_keyword]
        fuzzy = [
            item for item in items
            if keyword and keyword in item.get("name", "") and item not in exact
        ]
        ranked = exact + fuzzy + [item for item in items if item not in exact and item not in fuzzy]
        return await enrich_search_items_from_detail(
            self,
            ctx,
            ranked,
            limit=1,
            timeout=8.0,
            fields=("author", "bookStatus", "chapterCount", "intro"),
        )

    async def detail(self, ctx, book_url: str):
        book_id = self._book_id(book_url)
        book_url = self._book_url(book_id) or book_url
        html = await ctx.access.http.fetch_text(book_url)

        name = self._meta(ctx, html, "og:novel:book_name") or ctx.text(html, "header span.title")
        author = self._meta(ctx, html, "og:novel:author")
        kind = self._meta(ctx, html, "og:novel:category")
        status = self._meta(ctx, html, "og:novel:status")
        last = self._meta(ctx, html, "og:novel:latest_chapter_name")
        update_time = self._meta(ctx, html, "og:novel:update_time")
        cover = self._meta(ctx, html, "og:image")
        intro = self._meta(ctx, html, "og:description").lstrip("> \u3000").strip()
        chapter_count = self._chapter_count_from_pages(ctx, html)
        if not last:
            links = self._catalog_links(ctx, html)
            if links:
                last = links[-1][1]

        return {
            "sourceId": self.id,
            "name": name,
            "author": author,
            "bookUrl": book_url,
            "coverUrl": cover,
            "intro": intro,
            "kind": kind,
            "bookStatus": status,
            "lastChapter": last,
            "wordCount": "",
            "updateTime": update_time,
            "tocUrl": book_url,
            "chapterCount": chapter_count,
            "authRequired": False,
        }

    async def toc(self, ctx, toc_url: str):
        book_id = self._book_id(toc_url)
        if not book_id:
            return []
        first_url = self._book_url(book_id)
        first_html = await ctx.access.http.fetch_text(first_url)
        page_urls = self._page_urls(ctx, first_html) or [first_url]

        chapters: list[dict] = []
        seen: set[str] = set()
        for index, page_url in enumerate(page_urls):
            html = first_html if index == 0 else await ctx.access.http.fetch_text(
                page_url,
                headers={"Referer": first_url},
            )
            for href, title in self._catalog_links(ctx, html):
                chapter_url = urljoin(page_url, href)
                if chapter_url in seen:
                    continue
                seen.add(chapter_url)
                chapters.append({
                    "sourceId": self.id,
                    "title": title,
                    "chapterUrl": chapter_url,
                    "isVip": False,
                    "isLocked": False,
                })
        for chapter_index, chapter in enumerate(chapters, start=1):
            chapter["index"] = chapter_index
        return chapters

    async def chapter(self, ctx, chapter_url: str):
        chapter_url = urljoin(self.base_url, chapter_url)
        original_stem = self._chapter_stem(chapter_url)
        visited: set[str] = set()
        parts: list[str] = []
        title = ""
        current_url = chapter_url

        while current_url and current_url not in visited and len(parts) < self._MAX_CHAPTER_PAGES:
            visited.add(current_url)
            html = await ctx.access.http.fetch_text(current_url)
            if not title:
                title = self._chapter_title(ctx, html)
            content_html = (
                ctx.html(html, "div#chaptercontent")
                or ctx.html(html, "#nr1")
                or ctx.html(html, "#content")
            )
            content = self._clean_chapter_content(content_html, title)
            if content:
                parts.append(content)

            next_href = str(ctx.attr(html, "a#pt_next", "href") or "").strip()
            if not next_href.endswith(".html"):
                break
            next_url = urljoin(current_url, next_href)
            if self._chapter_stem(next_url) != original_stem:
                break
            current_url = next_url

        return {
            "sourceId": self.id,
            "title": title,
            "content": "\n\n".join(parts),
            "chapterUrl": chapter_url,
            "format": "text",
            "authRequired": False,
            "isPaid": False,
        }
