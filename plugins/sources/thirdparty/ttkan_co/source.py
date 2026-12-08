"""Plugin for 天天看小说 (www.ttkan.cc).

2026-12-05: the legacy ``www.ttkan.co`` Traditional-Chinese mirror stopped
answering (403 "正在验证浏览器"). The site still runs Simplified Chinese on
``www.ttkan.cc`` with a completely different URL shape, so the whole parser was
rewritten:

* search  → ``GET /book/so/{keyword}.html``
* detail  → ``GET /book/{bookId}.html``  (``og:novel:*`` meta block)
* toc     → ``GET /book/chapter/{bookId}.html``  (single page, all chapters)
* chapter → ``GET /book/{bookId}/{chapterId}.html``  (``div.txtnav``)

The old ``/search?searchkey=`` form endpoint answers HTTP 401/0 bytes and must
not be used. The host only reaches this site directly; routing through the
proxy triggers a Cloudflare block, hence ``proxy.mode: never`` in metadata.
"""

import re
from urllib.parse import quote, urljoin

from bs4 import BeautifulSoup

from app.source_plugins.search_enrichment import enrich_search_items_from_detail


class Source:
    id = "ttkan_co"
    name = "天天看小说"
    contract_version = "1.0"
    last_modified = "2026-12-05"
    base_url = "https://www.ttkan.cc"

    _BOOK_PAGE_RE = re.compile(r"/book/([A-Za-z0-9]+)\.html")
    _TOC_PAGE_RE = re.compile(r"/book/chapter/([A-Za-z0-9]+)\.html")
    _CHAPTER_PAGE_RE = re.compile(r"/book/([A-Za-z0-9]+)/[A-Za-z0-9]+\.html")
    _WORD_COUNT_RE = re.compile(r"(\d+(?:\.\d+)?\s*万字|\d+\s*字)")

    # -- helpers --

    def _meta(self, ctx, html: str, key: str) -> str:
        return (
            ctx.attr(html, f'meta[property="{key}"]', "content")
            or ctx.attr(html, f'meta[name="{key}"]', "content")
            or ""
        ).strip()

    def _book_id(self, url: str) -> str:
        text = url or ""
        # Order matters: ``/book/chapter/{id}.html`` also matches the book-page
        # pattern when only ``/book/`` is checked, so match the most specific
        # shape first.
        for pattern in (self._TOC_PAGE_RE, self._CHAPTER_PAGE_RE, self._BOOK_PAGE_RE):
            match = pattern.search(text)
            if match:
                return match.group(1)
        return ""

    def _book_url(self, book_id: str) -> str:
        return f"{self.base_url}/book/{book_id}.html" if book_id else ""

    def _toc_url(self, book_id: str) -> str:
        return f"{self.base_url}/book/chapter/{book_id}.html" if book_id else ""

    # -- parsing --

    def _parse_toc(self, ctx, html: str, book_id: str) -> list[dict]:
        """Parse ``div#catalog`` only.

        The page header also carries a bookmark block (``div.catalog > h3 书签``
        with an empty ``a#bookcase``), so selecting every ``li a`` would pollute
        the catalog. ``div#catalog`` is the real chapter list and is already in
        ascending order (``li[data-num]`` 1..N).
        """
        chapters: list[dict] = []
        seen: set[str] = set()
        for anchor in ctx.select(html, "div#catalog ul li a[href]"):
            href = str(anchor.get("href", "") or "").strip()
            title = ctx.clean_text(anchor.text_content())
            if not href or not title:
                continue
            chapter_url = urljoin(self.base_url, href)
            if book_id and f"/book/{book_id}/" not in chapter_url:
                continue
            if not chapter_url.endswith(".html") or chapter_url in seen:
                continue
            seen.add(chapter_url)
            chapters.append({
                "sourceId": self.id,
                "title": title,
                "chapterUrl": chapter_url,
                "isVip": False,
                "isLocked": False,
            })
        for index, chapter in enumerate(chapters, start=1):
            chapter["index"] = index
        return chapters

    def _search_rows(self, ctx, html: str) -> list[dict]:
        items: list[dict] = []
        seen: set[str] = set()
        for row in ctx.select(html, "div.newbox > ul > li"):
            anchor = None
            for candidate in ctx.select(row, "div.newnav > h3 > a[href]"):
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

            labels = [ctx.clean_text(node.text_content()) for node in ctx.select(row, "div.labelbox > label")]
            cover = ctx.attr(row, "a.imgbox > img", "data-src") or ctx.attr(row, "a.imgbox > img", "src")
            latest_text = ctx.text(row, "div.zxzj > p")
            latest = re.sub(r"^最近章节\s*", "", latest_text).strip()
            items.append({
                "sourceId": self.id,
                "name": name,
                "author": labels[0] if len(labels) > 0 else "",
                "bookUrl": book_url,
                "coverUrl": urljoin(self.base_url, cover) if cover else "",
                "intro": ctx.text(row, "ol.ellipsis_2"),
                "kind": labels[1] if len(labels) > 1 else "",
                "bookStatus": labels[2] if len(labels) > 2 else "",
                "lastChapter": latest,
                "updateTime": ctx.text(row, "div.zxzj > span"),
                "tocUrl": self._toc_url(book_id),
                "chapterCount": 0,
            })
        return items

    def _clean_chapter_content(self, html: str, title: str) -> str:
        soup = BeautifulSoup(html or "", "html.parser")
        for tag in soup.find_all(["script", "style", "nav", "header", "footer", "iframe", "ins", "center"]):
            tag.decompose()
        # ``div.txtnav`` carries the chapter heading and the date/author strip.
        for tag in soup.find_all(["h1", "h2", "h3"]):
            tag.decompose()
        for node in soup.find_all(class_=re.compile(r"txtinfo|bottom-ad|baocuo|ad-", re.I)):
            node.decompose()
        for br in soup.find_all("br"):
            br.replace_with("\n")

        paragraphs: list[str] = []
        for p in soup.find_all("p"):
            text = p.get_text(" ", strip=True)
            if text:
                paragraphs.append(text)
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
            cleaned.append(stripped)
        return "\n\n".join(cleaned)

    # -- capabilities --

    async def search(self, ctx, keyword: str, page: int):
        if page > 1:
            return []
        html = await ctx.access.http.fetch_text(
            f"{self.base_url}/book/so/{quote(keyword)}.html"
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

        # The listing already carries author/category/status/latest chapter; only
        # ``chapterCount`` needs the catalog, so enrich a single best candidate.
        return await enrich_search_items_from_detail(
            self,
            ctx,
            ranked,
            limit=1,
            timeout=8.0,
            fields=("chapterCount",),
        )

    async def detail(self, ctx, book_url: str):
        book_id = self._book_id(book_url)
        book_url = self._book_url(book_id) or book_url
        html = await ctx.access.http.fetch_text(book_url)

        name = self._meta(ctx, html, "og:novel:book_name") or ctx.text(html, "div.booknav2 > h1")
        author = self._meta(ctx, html, "og:novel:author")
        category = self._meta(ctx, html, "og:novel:category")
        status = self._meta(ctx, html, "og:novel:status")
        last = self._meta(ctx, html, "og:novel:latest_chapter_name")
        update_time = self._meta(ctx, html, "og:novel:update_time")
        cover = self._meta(ctx, html, "og:image")
        intro = self._meta(ctx, html, "og:description")

        word_count = ""
        for line in ctx.select(html, "div.booknav2 > p"):
            match = self._WORD_COUNT_RE.search(ctx.clean_text(line.text_content()))
            if match:
                word_count = match.group(1).replace(" ", "")
                break

        toc_url = self._toc_url(book_id)
        chapters: list[dict] = []
        if book_id:
            toc_html = await ctx.access.http.fetch_text(toc_url)
            chapters = self._parse_toc(ctx, toc_html, book_id)
        if not last and chapters:
            last = chapters[-1]["title"]

        return {
            "sourceId": self.id,
            "name": name,
            "author": author,
            "bookUrl": book_url,
            "coverUrl": cover,
            "intro": intro,
            "kind": category,
            "bookStatus": status,
            "lastChapter": last,
            "wordCount": word_count,
            "updateTime": update_time,
            "tocUrl": toc_url,
            "chapterCount": len(chapters),
            "authRequired": False,
        }

    async def toc(self, ctx, toc_url: str):
        book_id = self._book_id(toc_url)
        if not book_id:
            return []
        html = await ctx.access.http.fetch_text(self._toc_url(book_id))
        return self._parse_toc(ctx, html, book_id)

    async def chapter(self, ctx, chapter_url: str):
        html = await ctx.access.http.fetch_text(chapter_url)
        title = ctx.text(html, "div.txtnav > h1") or ctx.text(html, "h1")
        content_html = (
            ctx.html(html, "div.txtnav")
            or ctx.html(html, ".content")
            or ctx.html(html, "#content")
        )
        content = self._clean_chapter_content(content_html, title)
        return {
            "sourceId": self.id,
            "title": title,
            "content": content,
            "chapterUrl": chapter_url,
            "format": "text",
            "authRequired": False,
            "isPaid": False,
        }
