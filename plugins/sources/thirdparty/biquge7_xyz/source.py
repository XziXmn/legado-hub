"""Plugin for 新笔趣阁 (www.biquge7.xyz).

Live structure (verified 2026-12-07):

* search  → ``GET /search?keyword=<kw>&page=<n>`` → ``div.tui_1_item`` cards
* detail  → ``GET /{bookId}`` → ``og:novel:*`` meta block + ``div.detail``
* toc     → same page, ``div.list ul li a`` (one block, already ascending)
* chapter → ``GET /{bookId}/{chapterId}`` → ``div.text``

Traps:

1. ``og:url`` / ``og:novel:read_url`` point at a legacy domain
   (``www.biquge9527.com``). Always keep the caller's ``www.biquge7.xyz`` URL
   as ``bookUrl``/``tocUrl`` so the host never emits a dead host.
2. The catalog is a single page for books up to a few thousand chapters, so
   ``toc()`` must not invent pagination. If a future book does split, the
   ``div.list`` block is the only chapter container on the page.
3. Search cards carry name, author, cover and intro only; ``bookStatus``,
   ``chapterCount`` and ``lastChapter`` come from the detail page, so the
   first ranked hit is enriched through ``detail()``.
4. The chapter body is ``div.text`` with ``<br/>`` paragraph breaks and no
   site watermark. Trailing placeholder chapters ("正在手打中") are returned
   with their real short text instead of being faked.
"""

import re
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from app.source_plugins.search_enrichment import enrich_search_items_from_detail


class Source:
    id = "biquge7_xyz"
    name = "新笔趣阁(biquge7)"
    contract_version = "1.0"
    last_modified = "2026-12-07"
    base_url = "https://www.biquge7.xyz"

    _BOOK_PATH_RE = re.compile(r"/(\d+)/?$")
    _CHAPTER_PATH_RE = re.compile(r"/(\d+)/(\d+)(?:_\d+)?$")
    _MAX_CHAPTER_PAGES = 10

    # -- helpers --

    def _meta(self, html: str, key: str) -> str:
        soup = BeautifulSoup(html or "", "html.parser")
        for attributes in ({"property": key}, {"name": key}):
            node = soup.find("meta", attrs=attributes)
            if node is not None:
                value = str(node.get("content", "") or "").strip()
                if value:
                    return value
        return ""

    def _book_id(self, url: str) -> str:
        path = (url or "").split("?")[0].split("#")[0].rstrip("/")
        match = self._BOOK_PATH_RE.search(path)
        if match:
            return match.group(1)
        match = self._CHAPTER_PATH_RE.search(path)
        return match.group(1) if match else ""

    def _book_url(self, book_id: str) -> str:
        return f"{self.base_url}/{book_id}" if book_id else ""

    def _chapter_stem(self, url: str) -> str:
        path = (url or "").split("?")[0].split("#")[0]
        if not path.endswith(".html") and not re.search(r"/\d+$", path):
            return ""
        stem = re.sub(r"\.html$", "", path)
        head, _, tail = stem.rpartition("_")
        if head and tail.isdigit():
            return head
        return stem

    def _chapter_links(self, html: str) -> list[tuple[str, str]]:
        soup = BeautifulSoup(html or "", "html.parser")
        links: list[tuple[str, str]] = []
        for anchor in soup.select("div.list ul li a[href]"):
            href = str(anchor.get("href", "") or "").strip()
            title = " ".join(anchor.get_text(" ", strip=True).split())
            if href and title:
                links.append((href, title))
        return links

    def _clean_content(self, html: str, title: str) -> str:
        soup = BeautifulSoup(html or "", "html.parser")
        for tag in soup.find_all(["script", "style", "ins", "iframe"]):
            tag.decompose()
        for br in soup.find_all("br"):
            br.replace_with("\n")
        raw = soup.get_text("\n", strip=False)
        normalized_title = re.sub(r"\s+", "", title or "")
        cleaned: list[str] = []
        for line in raw.splitlines():
            stripped = " ".join(line.split())
            if not stripped:
                continue
            if normalized_title and re.sub(r"\s+", "", stripped) == normalized_title:
                continue
            if "正在手打中" in stripped or "内容更新后，请重新刷新页面" in stripped:
                continue
            cleaned.append(stripped)
        return "\n".join(cleaned)

    def _chapter_title(self, html: str) -> str:
        soup = BeautifulSoup(html or "", "html.parser")
        heading = soup.select_one("h1")
        if heading is not None:
            value = " ".join(heading.get_text(" ", strip=True).split())
            if value:
                return value
        return self._meta(html, "og:title")

    # -- capabilities --

    async def search(self, ctx, keyword: str, page: int):
        keyword = (keyword or "").strip()
        if not keyword:
            return []
        html = await ctx.access.http.fetch_text(
            f"{self.base_url}/search",
            params={"keyword": keyword, "page": max(1, int(page or 1))},
            headers={"Referer": f"{self.base_url}/"},
        )
        soup = BeautifulSoup(html or "", "html.parser")
        items: list[dict] = []
        seen: set[str] = set()
        for card in soup.select("div.tui_1_item"):
            anchor = card.select_one("div.item_title div.title a[href]")
            if anchor is None:
                continue
            name = " ".join(anchor.get_text(" ", strip=True).split())
            book_id = self._book_id(str(anchor.get("href", "") or ""))
            book_url = self._book_url(book_id)
            if not name or not book_url or book_url in seen:
                continue
            seen.add(book_url)
            author_node = card.select_one("div.item_title div.title span.author")
            cover_node = card.select_one("img[src]")
            intro_node = card.select_one("div.item_title p")
            cover = str(cover_node.get("src", "") or "").strip() if cover_node is not None else ""
            items.append({
                "sourceId": self.id,
                "name": name,
                "author": " ".join(author_node.get_text(" ", strip=True).split()) if author_node is not None else "",
                "bookUrl": book_url,
                "tocUrl": book_url,
                "coverUrl": urljoin(self.base_url, cover) if cover else "",
                "intro": " ".join(intro_node.get_text(" ", strip=True).split()) if intro_node is not None else "",
                "bookStatus": "",
                "lastChapter": "",
                "kind": "",
                "chapterCount": 0,
                "rank": len(items) + 1,
            })
        if not items:
            return []

        normalized = re.sub(r"\s+", "", keyword)
        exact = [item for item in items if re.sub(r"\s+", "", item["name"]) == normalized]
        fuzzy = [item for item in items if item not in exact and normalized and normalized in re.sub(r"\s+", "", item["name"])]
        ranked = exact + fuzzy + [item for item in items if item not in exact and item not in fuzzy]
        return await enrich_search_items_from_detail(
            self,
            ctx,
            ranked,
            limit=1,
            timeout=8.0,
            fields=("author", "bookStatus", "chapterCount", "lastChapter", "kind", "intro", "coverUrl", "updateTime"),
        )

    async def detail(self, ctx, book_url: str):
        book_id = self._book_id(book_url)
        canonical_url = self._book_url(book_id) or urljoin(self.base_url, book_url)
        html = await ctx.access.http.fetch_text(canonical_url)

        soup = BeautifulSoup(html or "", "html.parser")
        heading = soup.select_one("div.detail h1")
        name = self._meta(html, "og:novel:book_name") or (
            " ".join(heading.get_text(" ", strip=True).split()) if heading is not None else ""
        )
        status = self._meta(html, "og:novel:status")
        kind = self._meta(html, "og:novel:category")
        author = self._meta(html, "og:novel:author")
        if not author:
            author_node = soup.select_one("div.detail div.up span.author")
            if author_node is not None:
                author = re.sub(r"^作者[：:]\s*", "", " ".join(author_node.get_text(" ", strip=True).split()))
        update_time = self._meta(html, "og:novel:update_time")
        last_chapter = self._meta(html, "og:novel:latest_chapter_name")
        cover = self._meta(html, "og:image")
        intro = self._meta(html, "og:description") or ""
        if not intro:
            intro_node = soup.select_one("div.detail p.des")
            if intro_node is not None:
                intro = intro_node.get_text(" ", strip=True)
        intro = intro.lstrip("> \u3000").strip()

        links = self._chapter_links(html)
        if not last_chapter and links:
            last_chapter = links[-1][1]

        return {
            "sourceId": self.id,
            "name": name,
            "author": author,
            "bookUrl": canonical_url,
            "coverUrl": cover,
            "intro": intro,
            "kind": kind,
            "bookStatus": status,
            "lastChapter": last_chapter,
            "wordCount": "",
            "updateTime": update_time,
            "tocUrl": canonical_url,
            "chapterCount": len(links),
            "authRequired": False,
        }

    async def toc(self, ctx, toc_url: str):
        book_id = self._book_id(toc_url)
        canonical_url = self._book_url(book_id) or urljoin(self.base_url, toc_url)
        html = await ctx.access.http.fetch_text(canonical_url)

        chapters: list[dict] = []
        seen: set[str] = set()
        for href, title in self._chapter_links(html):
            chapter_url = urljoin(canonical_url, href)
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
        for index, chapter in enumerate(chapters, start=1):
            chapter["index"] = index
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
                title = self._chapter_title(html)

            soup = BeautifulSoup(html or "", "html.parser")
            body = soup.select_one("div.text")
            if body is not None:
                content = self._clean_content(body.decode_contents(), title)
                if content:
                    parts.append(content)

            next_href = ""
            for anchor in soup.select("a[href]"):
                if "下一页" in anchor.get_text(strip=True):
                    next_href = str(anchor.get("href", "") or "").strip()
                    break
            if not next_href:
                break
            next_url = urljoin(current_url, next_href)
            if self._chapter_stem(next_url) != original_stem:
                break
            current_url = next_url

        return {
            "sourceId": self.id,
            "title": title,
            "content": "\n".join(parts),
            "chapterUrl": chapter_url,
            "format": "text",
            "authRequired": False,
            "isPaid": False,
        }
