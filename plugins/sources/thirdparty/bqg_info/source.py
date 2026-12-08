"""Plugin for 笔趣阁info (www.bqg.info), seeded from the so-novel rule bundle.

Live structure (verified 2026-12-05):

* search  → ``GET /search/?searchkey=<kw>``  **(a ``Referer`` header is
  mandatory — without it the origin drops the connection)**
* detail  → ``GET /book/{id}/``  (``og:novel:*`` + the full catalog inline)
* toc     → same page, ``dl#newlist > dd > a`` (ascending; the sibling
  ``dl`` above it is the reverse-ordered "latest chapters" teaser)
* chapter → ``GET /read/{id}/{chapterId}.html`` (``div#booktxt``)

Content notes:

* Search results are dominated by fan-fiction and sequels, with the canonical
  book usually ranked last. ``search()`` therefore promotes an exact title match
  to the front so the canonical book can be subscribed directly.
* Every chapter body is wrapped in two watermarks: a plain
  ``[笔趣阁信息]:bqg.info 超级好记！`` line and a homoglyph line such as
  ``🅑  q  g.𝙄n  f  𝑂``. The first is handled by ``adPatterns`` in metadata; the
  homoglyph line is stripped in-plugin by folding Unicode letter names down to
  ASCII (see :meth:`Source._looks_like_brand_watermark`).
* Same-chapter pagination is real: ``a#linkNext`` points at ``…_{n}.html`` while
  the chapter continues, then at the next chapter once it ends. The loop keeps
  the two apart by comparing stems.
"""

import re
import unicodedata
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from app.source_plugins.search_enrichment import enrich_search_items_from_detail


class Source:
    id = "bqg_info"
    name = "笔趣阁info"
    contract_version = "1.0"
    last_modified = "2026-12-05"
    base_url = "https://www.bqg.info"

    _BOOK_URL_RE = re.compile(r"/book/(\d+)/?$")
    _CHAPTER_URL_RE = re.compile(r"/read/(\d+)/(\d+)(?:_\d+)?\.html")

    # Brand tokens the watermark spells out, in normalised order.
    _BRAND_TOKEN = "bqg.info"
    # A homoglyph watermark line is at most this long once spaces are dropped.
    _WATERMARK_MAX_CHARS = 16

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
        return f"{self.base_url}/book/{book_id}/" if book_id else ""

    def _clean_cover(self, cover: str) -> str:
        """Repair the duplicated-origin bug in ``og:image``.

        The page literally ships ``https://www.bqg.infohttps://www.bqg.info/…``.
        """
        text = (cover or "").strip()
        if not text:
            return ""
        match = re.match(r"^(https?://[^/]+)(https?://.+)$", text)
        if match:
            return match.group(2)
        return text

    def _chapter_stem(self, url: str) -> str:
        path = (url or "").split("?")[0].split("#")[0]
        if not path.endswith(".html"):
            return ""
        stem = path[: -len(".html")]
        head, _, tail = stem.rpartition("_")
        if head and tail.isdigit():
            return head
        return stem

    # -- watermark detection --

    @staticmethod
    def _fold_letters(text: str) -> str:
        """Fold a homoglyph string down to plain lower-case ASCII letters.

        Every character must be an ASCII letter/digit, a dot, or whitespace, or
        a Unicode letter whose name ends with a single ``A``–``Z`` (this covers
        mathematical alphanumerics and the circled/negative-circled blocks).
        Anything else (CJK, punctuation, emoji without a letter name) makes the
        whole string ineligible, which keeps real prose out of the matcher.
        """
        folded: list[str] = []
        for char in text:
            if char.isascii():
                if char.isalnum():
                    folded.append(char.lower())
                    continue
                if char == ".":
                    folded.append(".")
                    continue
                if char.isspace():
                    continue
                return ""
            if char.isspace():
                continue
            try:
                name = unicodedata.name(char)
            except ValueError:
                return ""
            tail = name.rsplit(" ", 1)[-1]
            if len(tail) == 1 and "A" <= tail <= "Z":
                folded.append(tail.lower())
                continue
            return ""
        return "".join(folded)

    def _looks_like_brand_watermark(self, line: str) -> bool:
        """True for the homoglyph ``bqg.info`` brand line."""
        text = (line or "").strip()
        if not text or len(text) > 64:
            return False
        folded = self._fold_letters(text)
        if not folded or len(folded) > self._WATERMARK_MAX_CHARS:
            return False
        return folded == self._BRAND_TOKEN

    def _strip_brand_watermarks(self, lines: list[str]) -> list[str]:
        return [line for line in lines if not self._looks_like_brand_watermark(line)]

    # -- catalog --

    def _catalog_links(self, ctx, html: str, book_id: str) -> list[tuple[str, str]]:
        """Read ``dl#newlist > dd > a``; fall back to the second ``<dt>`` block."""
        links: list[tuple[str, str]] = []
        seen: set[str] = set()
        nodes = ctx.select(html, "dl#newlist > dd > a[href]")
        if not nodes:
            # Older mirrors render the catalog as ``<dl><dt>最新章节`` first and
            # the ascending list second; skip the teaser by taking the 2nd dt.
            all_dt = ctx.select(html, "dl > dt")
            if len(all_dt) >= 2:
                nodes = []
                for dd in ctx.select(html, "dl > dt:nth-of-type(2) ~ dd > a[href]"):
                    nodes.append(dd)
        for anchor in nodes:
            href = str(anchor.get("href", "") or "").strip()
            title = ctx.clean_text(anchor.text_content())
            if not href or not title:
                continue
            chapter_url = urljoin(self.base_url, href)
            if book_id and f"/read/{book_id}/" not in chapter_url:
                continue
            if chapter_url in seen:
                continue
            seen.add(chapter_url)
            links.append((chapter_url, title))
        return links

    # -- search --

    def _search_rows(self, ctx, html: str) -> list[dict]:
        items: list[dict] = []
        seen: set[str] = set()
        for card in ctx.select(html, "div.book-coverlist"):
            anchor = None
            for candidate in ctx.select(card, "h4 a[href]"):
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

            cover = ""
            style = ctx.attr(card, "a.cover_46f", "style")
            match = re.search(r"url\((?:'|\")?([^)'\"]+)", style or "")
            if match:
                cover = match.group(1)
            items.append({
                "sourceId": self.id,
                "name": name,
                "author": ctx.text(card, "small"),
                "bookUrl": self._book_url(book_id),
                "coverUrl": urljoin(self.base_url, cover) if cover else "",
                "intro": ctx.text(card, "div.caption p"),
                "kind": "",
                "bookStatus": "",
                "lastChapter": "",
                "tocUrl": self._book_url(book_id),
                "chapterCount": 0,
            })
        return items

    # -- chapter body --

    def _clean_chapter_content(self, html: str, title: str) -> str:
        soup = BeautifulSoup(html or "", "html.parser")
        for tag in soup.find_all(["script", "style", "ins", "iframe"]):
            tag.decompose()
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

        paragraphs = self._strip_brand_watermarks(paragraphs)

        normalized_title = re.sub(r"\s+", "", title or "")
        cleaned: list[str] = []
        for line in paragraphs:
            stripped = line.strip()
            if not stripped:
                continue
            if normalized_title and re.sub(r"\s+", "", stripped) == normalized_title:
                continue
            if "本章未完，请点击下一页继续阅读" in stripped:
                continue
            cleaned.append(stripped)
        return "\n\n".join(cleaned)

    # -- capabilities --

    async def search(self, ctx, keyword: str, page: int):
        if page > 1:
            return []
        html = await ctx.access.http.fetch_text(
            f"{self.base_url}/search/",
            params={"searchkey": keyword},
            # Without a Referer the origin closes the connection outright.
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
            fields=("author", "bookStatus", "chapterCount", "lastChapter", "kind"),
        )

    async def detail(self, ctx, book_url: str):
        book_id = self._book_id(book_url)
        book_url = self._book_url(book_id) or book_url
        html = await ctx.access.http.fetch_text(book_url)

        name = self._meta(ctx, html, "og:novel:book_name")
        author = self._meta(ctx, html, "og:novel:author")
        kind = self._meta(ctx, html, "og:novel:category")
        status = self._meta(ctx, html, "og:novel:status")
        last = self._meta(ctx, html, "og:novel:latest_chapter_name")
        update_time = self._meta(ctx, html, "og:novel:update_time")
        cover = self._clean_cover(self._meta(ctx, html, "og:image"))
        intro = self._meta(ctx, html, "og:description") or ctx.text(html, "#bookIntro")

        chapters = self._catalog_links(ctx, html, book_id) if book_id else []
        if not last and chapters:
            last = chapters[-1][1]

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
            "chapterCount": len(chapters),
            "authRequired": False,
        }

    async def toc(self, ctx, toc_url: str):
        book_id = self._book_id(toc_url)
        if not book_id:
            return []
        book_url = self._book_url(book_id)
        html = await ctx.access.http.fetch_text(book_url)
        chapters: list[dict] = []
        for index, (chapter_url, title) in enumerate(self._catalog_links(ctx, html, book_id), start=1):
            chapters.append({
                "sourceId": self.id,
                "index": index,
                "title": title,
                "chapterUrl": chapter_url,
                "isVip": False,
                "isLocked": False,
            })
        return chapters

    async def chapter(self, ctx, chapter_url: str):
        chapter_url = urljoin(self.base_url, chapter_url)
        original_stem = self._chapter_stem(chapter_url)
        visited: set[str] = set()
        parts: list[str] = []
        title = ""
        current_url = chapter_url

        while current_url and current_url not in visited and len(parts) < 10:
            visited.add(current_url)
            html = await ctx.access.http.fetch_text(current_url)
            if not title:
                title = ctx.text(html, "h1.readTitle") or ctx.text(html, "h1")
            content_html = (
                ctx.html(html, "div#booktxt")
                or ctx.html(html, "#booktxt")
                or ctx.html(html, "#content")
            )
            content = self._clean_chapter_content(content_html, title)
            if content:
                parts.append(content)

            next_href = str(ctx.attr(html, "a#linkNext", "href") or "").strip()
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
