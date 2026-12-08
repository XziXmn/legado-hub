"""Plugin for 爱看小说 (m.2kk.la).

Live structure (verified 2026-12-07):

* search  → ``POST /search.php`` with ``searchkey`` (``Referer`` required)
* detail  → ``GET /ks{bookId}/`` → ``div.synopsisArea_detail`` + ``p.review``
* toc     → ``GET /ks{bookId}/all.html`` → ``div#chapterlist a[href]``
* chapter → ``GET /ks{bookId}/{chapterId}.html`` (+ ``_2``, ``_3`` same-chapter
  pages)

Traps:

1. ``https://m.2kk.la`` fails the TLS handshake (``SSLV3_ALERT_HANDSHAKE_FAILURE``),
   so the plugin is pinned to ``http://``.
2. The detail page only exposes an *ascending latest-chapter teaser* inside
   ``div#chapterlist``; the full ascending catalog lives on ``all.html``.
   ``chapterCount`` therefore has to come from the catalog page, never from the
   detail teaser (which is 10 entries and reverse ordered).
3. ``all.html`` is a single page even for 2500+ chapters, so ``toc()`` must not
   invent pagination.
4. The reader injects a ``最新网址：m.2kk.la`` banner plus a
   ``（本章未完，请点击下一页继续阅读）`` footer on every page of a split chapter.
   Both are stripped as exact strings in ``metadata.yaml`` ``adPatterns`` and
   again defensively in ``chapter()``.
5. Same-chapter pagination cannot be guessed: read the ``下一页`` anchor and
   continue only while its stem (``_N`` suffix removed) equals the first page's
   stem. On the final page the anchor is ``下一章`` with a different stem.
"""

import re
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from app.source_plugins.search_enrichment import enrich_search_items_from_detail


class Source:
    id = "m_2kk_la"
    name = "爱看小说(2kk)"
    contract_version = "1.0"
    last_modified = "2026-12-07"
    base_url = "http://m.2kk.la"

    _BOOK_PATH_RE = re.compile(r"/ks(\d+)/?$")
    _CATALOG_PATH_RE = re.compile(r"/ks(\d+)/all\.html$")
    _CHAPTER_PATH_RE = re.compile(r"/ks(\d+)/(\d+)(?:_\d+)?\.html$")
    _PAGE_MARK_RE = re.compile(r"[（(]\s*第?\s*\d+\s*/\s*\d+\s*页?\s*[）)]")
    _MAX_CHAPTER_PAGES = 10
    _SENTENCE_TAIL = "。！？…”』」》）~—!?.\"'"

    # -- helpers --

    def _book_id(self, url: str) -> str:
        path = (url or "").split("?")[0].split("#")[0].rstrip("/") + "/"
        for pattern in (self._BOOK_PATH_RE, self._CATALOG_PATH_RE, self._CHAPTER_PATH_RE):
            match = pattern.search((url or "").split("?")[0].split("#")[0])
            if match:
                return match.group(1)
        match = self._BOOK_PATH_RE.search(path)
        return match.group(1) if match else ""

    def _book_url(self, book_id: str) -> str:
        return f"{self.base_url}/ks{book_id}/" if book_id else ""

    def _catalog_url(self, book_id: str) -> str:
        return f"{self.base_url}/ks{book_id}/all.html" if book_id else ""

    def _chapter_stem(self, url: str) -> str:
        path = (url or "").split("?")[0].split("#")[0]
        if not path.endswith(".html"):
            return ""
        stem = path[: -len(".html")]
        head, _, tail = stem.rpartition("_")
        if head and tail.isdigit():
            return head
        return stem

    def _catalog_links(self, ctx, html: str, book_id: str) -> list[tuple[str, str]]:
        if not book_id:
            return []
        expected = re.compile(rf"/ks{book_id}/\d+\.html$")
        links: list[tuple[str, str]] = []
        seen: set[str] = set()
        for anchor in ctx.select(html, "div#chapterlist a[href]"):
            href = str(anchor.get("href", "") or "").strip()
            if not expected.search(href.split("?")[0]):
                continue
            title = ctx.clean_text(anchor.text_content())
            if not href or not title or href in seen:
                continue
            seen.add(href)
            links.append((href, title))
        return links

    def _clean_chapter_content(self, html: str, title: str) -> str:
        soup = BeautifulSoup(html or "", "html.parser")
        for tag in soup.find_all(["script", "style", "ins", "iframe"]):
            tag.decompose()
        for tip in soup.select("div#center_tip"):
            tip.decompose()
        for br in soup.find_all("br"):
            br.replace_with("\n")

        normalized_title = re.sub(r"\s+", "", title or "")
        cleaned: list[str] = []
        for line in soup.get_text("\n").splitlines():
            stripped = " ".join(line.split())
            if not stripped:
                continue
            without_mark = self._PAGE_MARK_RE.sub("", stripped)
            normalized_line = re.sub(r"\s+", "", without_mark)
            if normalized_title and normalized_line == normalized_title:
                continue
            if "最新网址" in stripped and "m.2kk.la" in stripped:
                continue
            if "本章未完" in stripped and "下一页" in stripped:
                continue
            cleaned.append(stripped)
        return "\n".join(cleaned)

    def _chapter_title(self, html: str, fallback: str = "") -> str:
        soup = BeautifulSoup(html or "", "html.parser")
        node = soup.find("title")
        if node is not None:
            text = " ".join(node.get_text(" ", strip=True).split())
            if text:
                return self._PAGE_MARK_RE.sub("", text.split("_", 1)[0]).strip()
        return fallback

    # -- capabilities --

    async def search(self, ctx, keyword: str, page: int):
        keyword = (keyword or "").strip()
        if not keyword or int(page or 1) > 1:
            return []
        html = await ctx.access.http.fetch_text(
            f"{self.base_url}/search.php",
            method="POST",
            data={"searchkey": keyword},
            headers={"Referer": f"{self.base_url}/"},
        )
        soup = BeautifulSoup(html or "", "html.parser")
        items: list[dict] = []
        seen: set[str] = set()
        for card in soup.select("div.hot_sale"):
            anchor = card.select_one("a[href]")
            if anchor is None:
                continue
            book_id = self._book_id(str(anchor.get("href", "") or ""))
            if not book_id:
                continue
            title_node = card.select_one("p.title")
            name = " ".join(title_node.get_text(" ", strip=True).split()) if title_node is not None else ""
            if not name:
                image = card.select_one("img[alt]")
                name = " ".join(str(image.get("alt", "") or "").split()) if image is not None else ""
            book_url = self._book_url(book_id)
            if not name or book_url in seen:
                continue
            seen.add(book_url)
            author_node = card.select_one("p.author")
            author = ""
            if author_node is not None:
                author = re.sub(r"^作者[：:]\s*", "", " ".join(author_node.get_text(" ", strip=True).split()))
            review_node = card.select_one("p.review")
            intro = ""
            if review_node is not None:
                intro = re.sub(r"^简介[：:]\s*", "", " ".join(review_node.get_text(" ", strip=True).split()))
                if intro.strip(".． ").strip() == "":
                    intro = ""
            cover_node = card.select_one("img[src]")
            cover = str(cover_node.get("src", "") or "").strip() if cover_node is not None else ""
            items.append({
                "sourceId": self.id,
                "name": name,
                "author": author,
                "bookUrl": book_url,
                "tocUrl": self._catalog_url(book_id),
                "coverUrl": urljoin(self.base_url, cover) if cover else "",
                "intro": intro,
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

        name = ""
        header = soup.select_one("header.channelHeader span.title")
        if header is not None:
            name = " ".join(header.get_text(" ", strip=True).split())
        if not name:
            title = soup.find("title")
            if title is not None:
                name = self._PAGE_MARK_RE.sub("", " ".join(title.get_text(" ", strip=True).split()).split("_", 1)[0]).strip()

        info = soup.select_one("div.synopsisArea_detail")
        author = ""
        kind = ""
        status = ""
        update_time = ""
        last_chapter = ""
        cover = ""
        if info is not None:
            image = info.select_one("img[src]")
            cover = str(image.get("src", "") or "").strip() if image is not None else ""
            author_node = info.select_one("p.author")
            if author_node is not None:
                author = re.sub(r"^作者[：:]\s*", "", " ".join(author_node.get_text(" ", strip=True).split()))
            kind_node = info.select_one("p.sort")
            if kind_node is not None:
                kind = re.sub(r"^类别[：:]\s*", "", " ".join(kind_node.get_text(" ", strip=True).split()))
            for paragraph in info.select("p"):
                text = " ".join(paragraph.get_text(" ", strip=True).split())
                if text.startswith("状态："):
                    status = text[len("状态："):].strip()
                elif text.startswith("更新："):
                    update_time = text[len("更新："):].strip()
                elif text.startswith("最新："):
                    last_chapter = text[len("最新："):].strip()

        intro_node = soup.select_one("div.synopsisArea p.review")
        intro = " ".join(intro_node.get_text(" ", strip=True).split()) if intro_node is not None else ""

        chapter_count = 0
        catalog_url = self._catalog_url(book_id)
        if catalog_url:
            try:
                catalog_html = await ctx.access.http.fetch_text(catalog_url)
                chapter_count = len(self._catalog_links(ctx, catalog_html, book_id))
            except Exception:
                chapter_count = 0

        return {
            "sourceId": self.id,
            "name": name,
            "author": author,
            "bookUrl": canonical_url,
            "coverUrl": urljoin(self.base_url, cover) if cover else "",
            "intro": intro,
            "kind": kind,
            "bookStatus": status,
            "lastChapter": last_chapter,
            "wordCount": "",
            "updateTime": update_time,
            "tocUrl": catalog_url or canonical_url,
            "chapterCount": chapter_count,
            "authRequired": False,
        }

    async def toc(self, ctx, toc_url: str):
        book_id = self._book_id(toc_url)
        if not book_id:
            return []
        catalog_url = self._catalog_url(book_id)
        html = await ctx.access.http.fetch_text(catalog_url, headers={"Referer": self._book_url(book_id)})

        chapters: list[dict] = []
        for href, title in self._catalog_links(ctx, html, book_id):
            chapters.append({
                "sourceId": self.id,
                "title": title,
                "chapterUrl": urljoin(catalog_url, href),
                "isVip": False,
                "isLocked": False,
            })
        for index, chapter in enumerate(chapters, start=1):
            chapter["index"] = index
        return chapters

    async def chapter(self, ctx, chapter_url: str):
        chapter_url = urljoin(self.base_url, chapter_url)
        original_stem = self._chapter_stem(chapter_url)
        if not original_stem:
            return {
                "sourceId": self.id,
                "title": "",
                "content": "",
                "chapterUrl": chapter_url,
                "format": "text",
                "authRequired": False,
                "isPaid": False,
            }

        visited: set[str] = set()
        title = ""
        paragraphs: list[str] = []
        current_url = chapter_url

        while current_url and current_url not in visited and len(visited) < self._MAX_CHAPTER_PAGES:
            visited.add(current_url)
            html = await ctx.access.http.fetch_text(current_url)
            if not title:
                title = self._chapter_title(html)

            content_html = ctx.html(html, "div#chaptercontent") or ctx.html(html, "#nr1") or ctx.html(html, "#content")
            content = self._clean_chapter_content(content_html, title)
            if content:
                first_line, _, rest = content.partition("\n")
                if paragraphs:
                    previous = paragraphs[-1]
                    if (
                        previous
                        and previous[-1] not in self._SENTENCE_TAIL
                        and first_line
                        and first_line[0] not in "“「『\"'（("
                    ):
                        paragraphs[-1] = previous + first_line
                    else:
                        paragraphs.append(first_line)
                else:
                    paragraphs.append(first_line)
                if rest:
                    paragraphs.extend(rest.splitlines())

            next_href = ""
            for anchor in BeautifulSoup(html or "", "html.parser").select("a[href]"):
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
            "content": "\n".join(paragraphs),
            "chapterUrl": chapter_url,
            "format": "text",
            "authRequired": False,
            "isPaid": False,
        }
