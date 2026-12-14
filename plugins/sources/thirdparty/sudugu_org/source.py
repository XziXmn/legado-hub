"""Sudugu (速读谷) source plugin.

Three live hosts share one template family but **not** one book-id space, so a
blanket host rewrite is unsafe:

``www.sudugu520.com``
    Primary host.  ``base_url``; book ids here are the canonical ones.
``www.suduguu.com``
    Same template, different book ids (``/128/`` vs ``/104/`` for the same
    title).  Used as a read-only mirror when the primary search fails.
``www.sudugu.cc``
    Second template with its own search endpoint and its own book ids
    (``/191/`` is 《凡人修仙传》 there, while ``/191/`` on the primary host is an
    unrelated title).  Search backup only.

Legacy hosts answer with a bare-domain 301 that either drops the request path
(``sudugu.org`` -> ``https://www.sudugu520.com``) or keeps it
(``sudugu.co`` -> ``https://www.sudugu.cc``).  Because the two legacy hosts
land in *different* book-id spaces, :meth:`Source._normalize_url` maps each of
them explicitly and never rewrites ``sudugu.cc`` itself.
"""

import re
from urllib.parse import urldefrag, urljoin, urlparse

from bs4 import BeautifulSoup
from app.source_plugins.search_enrichment import enrich_search_items_from_detail


_AUTHOR_PREFIX_RE = re.compile(r"^作者[：:]\s*")
_INTRO_PREFIX_RE = re.compile(r"^简介[：:]\s*")
_WORD_COUNT_RE = re.compile(r"^\s*[\d.]+\s*万字\s*")
_TITLE_SERIAL_RE = re.compile(r"[（(]\s*[\d/]+\s*[）)]\s*$")
_CHAPTER_END_MARKER_RE = re.compile(r"^[（(]\s*本章完\s*[）)]$")


class Source:
    id = "sudugu_org"
    name = "速读谷"
    contract_version = "1.0"
    last_modified = "2026-12-14"
    base_url = "https://www.sudugu520.com"
    mirrors = ("https://www.suduguu.com",)
    backup_url = "https://www.sudugu.cc"

    # Explicit legacy-host table.  ``sudugu.org`` loses its path on the site
    # side, so keeping the path is a best-effort guess; ``sudugu.co`` really
    # does serve the same ids under ``sudugu.cc``.  ``sudugu.cc`` is absent on
    # purpose: rewriting it onto the primary host is what used to cross book
    # ids and return an unrelated novel.
    _LEGACY_HOST_MAP = {
        "sudugu.org": "https://www.sudugu520.com",
        "www.sudugu.org": "https://www.sudugu520.com",
        "sudugu.co": "https://www.sudugu.cc",
        "www.sudugu.co": "https://www.sudugu.cc",
    }
    # Directory anchors that are navigation, not chapters.
    _NON_CHAPTER_TITLES = {"开始阅读", "最新章节", "返回目录", "加入书签", "章节目录"}
    # The live template injects obfuscated-domain promo lines such as
    # ``??????5?? 5??.??????最快的``.  Only short blocks made of a run of
    # question marks plus a dotted host qualify, so normal dialogue survives.
    _OBFUSCATED_DOMAIN_NOISE_RE = re.compile(r"\?{4,}[^\n]*\.[^\n]*\?{2,}|\?{4,}\.")
    _ISOLATED_QUOTES = {'"', "'", "“", "”", "\u300c", "\u300d"}
    # Short single-line boilerplate that survives the container filter.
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
    _JUNK_BLOCK_KEYWORDS = (
        "广告",
        "声明",
        "本章结束",
        "返回目录",
        "加入书签",
        "推荐",
        "最新网址",
        "章节内容缺失",
        "章节不存在",
        "速读谷",
        "sudugu",
    )
    # Guard against a pagination loop on the content pages.
    _MAX_CONTENT_PAGES = 20

    # -- URL handling -----------------------------------------------------

    def _normalize_url(self, url: str, *, trailing_slash: bool = False) -> str:
        """Rewrite legacy hosts in place, preserving path and query.

        ``trailing_slash=True`` also appends ``/`` to a book directory such as
        ``/104`` so the canonical detail URL is fetched without a redirect.
        """
        raw = urldefrag(str(url or "").strip())[0]
        if not raw:
            return ""
        parsed = urlparse(raw)
        target_base = self._LEGACY_HOST_MAP.get(parsed.netloc.lower())
        if target_base:
            rebuilt = f"{target_base}{parsed.path}"
            if parsed.query:
                rebuilt += f"?{parsed.query}"
            parsed = urlparse(rebuilt)
            raw = rebuilt
        if trailing_slash and parsed.path and not parsed.path.endswith("/"):
            last_segment = parsed.path.rsplit("/", 1)[-1]
            if last_segment and "." not in last_segment:
                raw = parsed._replace(path=f"{parsed.path}/").geturl()
        return raw

    # -- Search -----------------------------------------------------------

    def _search_keywords(self, ctx, keyword: str) -> list[str]:
        """Return the simplified term first, then the original when it differs."""
        keyword = (keyword or "").strip()
        if not keyword:
            return []
        try:
            simplified = str(ctx.to_simplified(keyword) or "").strip()
        except Exception:
            simplified = ""
        terms: list[str] = []
        for term in (simplified, keyword):
            if term and term not in terms:
                terms.append(term)
        return terms

    def _kind_from_card(self, ctx, card, fallback: str = "") -> str:
        labels = [
            ctx.clean_text(span.text_content())
            for span in ctx.select(card, ".itemtxt > p:first-of-type > span")
        ]
        labels = [label for label in labels if label]
        for label in reversed(labels):
            if "小说" in label:
                return label
        if labels:
            last = labels[-1]
            return last if last.endswith("小说") else f"{last}小说"
        return fallback

    def _parse_search_items(self, ctx, html: str, base: str) -> list[dict]:
        """Parse a result list, tolerating both live templates.

        ``sudugu520.com`` / ``suduguu.com`` render ``p`` rows for the author and
        the status; ``sudugu.cc`` renders plain ``li`` rows instead.
        """
        items: list[dict] = []
        seen_urls: set[str] = set()
        for card in ctx.select(html, ".container div.item, .content div.item"):
            name = ctx.text(card, "h3 > a")
            href = ctx.attr(card, "h3 > a", "href")
            if not name or not href:
                continue
            book_url = urldefrag(urljoin(base, href))[0]
            if not book_url or book_url in seen_urls:
                continue
            seen_urls.add(book_url)
            author = _AUTHOR_PREFIX_RE.sub("", ctx.text(card, ".itemtxt > p:nth-of-type(2) > a"))
            if not author:
                for row in ctx.select(card, ".itemtxt > ul > li"):
                    row_text = ctx.clean_text(row.text_content())
                    if row_text.startswith("作者"):
                        author = _AUTHOR_PREFIX_RE.sub("", row_text)
                        break
            last_chapter = ctx.text(card, ".itemtxt > ul > li:first-child > a")
            if not last_chapter:
                anchors = ctx.select(card, ".itemtxt > ul > li > a")
                last_chapter = ctx.clean_text(anchors[-1].text_content()) if anchors else ""
            entry = {
                "sourceId": self.id,
                "name": name,
                "author": author,
                "bookUrl": book_url,
                "lastChapter": last_chapter,
                "updateTime": ctx.text(card, ".itemtxt > ul > li:first-child > i"),
            }
            kind = self._kind_from_card(ctx, card, "")
            if kind:
                entry["kind"] = kind
            # Only an explicit ``简介：`` row is an intro.  The primary template
            # starts with the status row (``已完结 仙侠``), so blanket-reading
            # the first ``p`` would suppress detail enrichment with garbage.
            for paragraph in ctx.select(card, ".itemtxt > p"):
                paragraph_text = ctx.clean_text(paragraph.text_content())
                if not _INTRO_PREFIX_RE.match(paragraph_text):
                    continue
                intro = _INTRO_PREFIX_RE.sub("", paragraph_text)
                if intro:
                    entry["intro"] = intro
                break
            cover = ctx.attr(card, "a > img", "src")
            if cover:
                entry["coverUrl"] = urljoin(base, cover)
            items.append(entry)
        return items

    async def search(self, ctx, keyword: str, page: int):
        if page and page > 1:
            return []
        keywords = self._search_keywords(ctx, keyword)
        if not keywords:
            return []

        items: list[dict] = []
        last_error: Exception | None = None
        succeeded = 0
        for term in keywords:
            for base in (self.base_url, *self.mirrors):
                url = f"{base}/i/sor.aspx"
                try:
                    html = await ctx.access.http.fetch_text(url, params={"key": term})
                except Exception as exc:
                    last_error = exc
                    ctx.trace("search_error", url=url, message=str(exc))
                    continue
                succeeded += 1
                items = self._parse_search_items(ctx, html, base)
                if items:
                    break
            if items:
                break

        if not items:
            items = await self._search_backup(ctx, keywords, page)
        if items:
            return await enrich_search_items_from_detail(self, ctx, items)
        if succeeded == 0 and last_error is not None:
            raise last_error
        return []

    async def _search_backup(self, ctx, keywords: list[str], page: int) -> list[dict]:
        """Search ``sudugu.cc``, whose book ids are independent of the primary."""
        if page > 1:
            return []
        for term in keywords:
            url = f"{self.backup_url}/modules/article/search.php"
            try:
                html = await ctx.access.http.fetch_text(url, params={"searchkey": term})
            except Exception as exc:
                ctx.trace("search_backup_error", url=url, message=str(exc))
                return []
            items = self._parse_search_items(ctx, html, self.backup_url)
            if items:
                return items
            # The backup host answers an exact key with a 302 to the detail
            # page, so the fetcher's follow-redirect lands on ``.item h1 > a``.
            href = ctx.attr(html, ".item h1 > a", "href")
            if not href:
                continue
            name = self._name_from_title(ctx.text(html, ".item h1 > a"))
            return [{
                "sourceId": self.id,
                "name": name,
                "author": _AUTHOR_PREFIX_RE.sub(
                    "", ctx.text(html, ".item > div > p:nth-of-type(2) > a")
                ),
                "bookUrl": self._normalize_url(urljoin(self.backup_url, href), trailing_slash=True),
                "intro": ctx.text(html, ".des"),
                "lastChapter": ctx.text(html, ".item > div > ul > li:first-child > a"),
                "kind": self._kind_from_card(ctx, html, ""),
            }]
        return []

    # -- Detail -----------------------------------------------------------

    @staticmethod
    def _name_from_title(value: str) -> str:
        """Drop the ``724.9万字`` prefix the ``h1`` carries on the live pages."""
        return _WORD_COUNT_RE.sub("", value or "").strip()

    async def detail(self, ctx, book_url: str):
        book_url = self._normalize_url(book_url, trailing_slash=True)
        html = await ctx.access.http.fetch_text(book_url)
        name = (
            ctx.text(html, ".item > div > h1 > a")
            or ctx.text(html, ".itemtxt h1 > a")
            or self._name_from_title(ctx.text(html, "h1"))
        )
        author = ""
        for paragraph in ctx.select(html, ".item > div > p"):
            paragraph_text = ctx.clean_text(paragraph.text_content())
            if not paragraph_text.startswith("作者"):
                continue
            author = _AUTHOR_PREFIX_RE.sub("", paragraph_text)
            break
        if not author:
            author = _AUTHOR_PREFIX_RE.sub(
                "",
                ctx.text(html, ".item > div > p:nth-of-type(2) > a")
                or ctx.text(html, ".item > div > p:last-of-type > a"),
            )
        cover = ctx.attr(html, ".item > a > img", "src")
        return {
            "sourceId": self.id,
            "name": name,
            "author": author,
            "bookUrl": book_url,
            "coverUrl": urljoin(book_url, cover) if cover else "",
            "intro": ctx.text(html, ".des"),
            "kind": self._kind_from_card(ctx, html, ""),
            "wordCount": ctx.text(html, ".item > div > h1 > i"),
            "lastChapter": ctx.text(html, ".item > div > ul > li:nth-child(1) > a"),
            "tocUrl": book_url,
            "authRequired": False,
            "extra": {},
        }

    # -- Table of contents ------------------------------------------------

    def _next_toc_page_url(self, ctx, html: str, page_url: str) -> str:
        """Follow only the ``下一页`` pager link, never ``上一页``/``下一章``."""
        for anchor in ctx.select(html, "#pages a.gr, .pages a.gr"):
            if ctx.clean_text(anchor.text_content()) != "下一页":
                continue
            href = str(anchor.get("href") or "").strip()
            if not href or href.startswith("javascript:"):
                continue
            candidate = urldefrag(urljoin(page_url, href))[0]
            if candidate and candidate != page_url:
                return candidate
        return ""

    async def toc(self, ctx, toc_url: str):
        chapters: list[dict] = []
        seen_urls: set[str] = set()
        seen_pages: set[str] = set()
        page_url = self._normalize_url(toc_url, trailing_slash=True)
        while page_url and page_url not in seen_pages:
            seen_pages.add(page_url)
            html = await ctx.access.http.fetch_text(page_url)
            new_count = 0
            for anchor in ctx.select(html, "#list > ul > li > a"):
                href = str(anchor.get("href") or "").strip()
                title = ctx.clean_text(anchor.text_content())
                if not href or not title:
                    continue
                if title in self._NON_CHAPTER_TITLES:
                    continue
                chapter_url = urldefrag(urljoin(page_url, href))[0]
                if chapter_url in seen_urls:
                    continue
                seen_urls.add(chapter_url)
                chapters.append({
                    "sourceId": self.id,
                    "index": len(chapters) + 1,
                    "title": title,
                    "chapterUrl": chapter_url,
                    "isVip": False,
                    "isLocked": False,
                })
                new_count += 1
            if new_count == 0:
                break
            page_url = self._next_toc_page_url(ctx, html, page_url)
        return chapters

    # -- Chapter ----------------------------------------------------------

    @staticmethod
    def _chapter_stem(url: str) -> str:
        path = url.split("?")[0].split("#")[0]
        stem = path.rsplit(".", 1)[0] if "." in path else path
        return re.sub(r"[-_]\d+$", "", stem)

    @staticmethod
    def _bump_chapter_id(url: str) -> str:
        """Return the page with the chapter id incremented by one."""
        m = re.search(r"(\d+)(\.html)", url.split("?")[0].split("#")[0])
        if not m:
            return ""
        return url[: m.start(1)] + str(int(m.group(1)) + 1) + url[m.end(1):]

    def _is_junk_line(self, text: str) -> bool:
        text = (text or "").strip()
        if not text:
            return True
        if _CHAPTER_END_MARKER_RE.match(text):
            return True
        if len(text) > 40:
            return False
        lowered = text.lower()
        return any(keyword in lowered for keyword in self._JUNK_LINE_KEYWORDS)

    def _clean_chapter_content(self, html: str, *, drop_first_line: str = "") -> str:
        soup = BeautifulSoup(html or "", "html.parser")
        for tag in soup.find_all(["script", "style", "nav", "header", "footer", "iframe", "ins", "center"]):
            tag.decompose()
        for div in soup.find_all("div"):
            classes = div.get("class") or []
            if "con" in classes or div.get("id") == "content":
                # Never drop the body container itself on a short chapter.
                continue
            text = div.get_text(strip=True)
            if len(text) < 80 and any(keyword in text for keyword in self._JUNK_BLOCK_KEYWORDS):
                div.decompose()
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
        # The template wraps the body in stray quote-only paragraphs.
        while paragraphs and paragraphs[0].strip() in self._ISOLATED_QUOTES:
            paragraphs.pop(0)
        while paragraphs and paragraphs[-1].strip() in self._ISOLATED_QUOTES:
            paragraphs.pop()
        if drop_first_line:
            while paragraphs and paragraphs[0].strip() == drop_first_line:
                paragraphs = paragraphs[1:]
        cleaned: list[str] = []
        for text in paragraphs:
            if len(text) <= 40 and self._OBFUSCATED_DOMAIN_NOISE_RE.search(text):
                continue
            if self._is_junk_line(text):
                continue
            cleaned.append(text)
        return "\n\n".join(cleaned)

    def _next_content_url(
        self,
        ctx,
        html: str,
        page_url: str,
        stem: str,
        visited: set[str],
    ) -> str:
        """Follow only ``下一页`` links that stay inside the same chapter."""
        for anchor in ctx.select(html, ".prenext a"):
            if ctx.clean_text(anchor.text_content()) != "下一页":
                continue
            href = str(anchor.get("href") or "").strip()
            if not href or href.startswith("javascript:"):
                continue
            candidate = urldefrag(urljoin(page_url, href))[0]
            if candidate in visited:
                continue
            if self._chapter_stem(candidate) != stem:
                continue
            return candidate
        return ""

    @staticmethod
    def _chapter_title(ctx, html: str) -> str:
        """Read ``凡人修仙传> 第一章 山边小村`` down to the bare chapter title."""
        raw = ctx.text(html, ".submenu > h1") or ctx.text(html, "h1")
        if not raw:
            return ""
        title = raw.rsplit(">", 1)[-1].strip()
        return _TITLE_SERIAL_RE.sub("", title).strip()

    async def chapter(self, ctx, chapter_url: str):
        chapter_url = self._normalize_url(chapter_url)
        parts: list[str] = []
        visited: set[str] = set()
        stem = self._chapter_stem(chapter_url)
        title = ""
        current = chapter_url
        pages = 0
        while current and pages < self._MAX_CONTENT_PAGES:
            pages += 1
            visited.add(current)
            html = await ctx.access.http.fetch_text(current)
            title = title or self._chapter_title(ctx, html)
            content_html = ctx.html(html, ".con") or ctx.html(html, "#content")
            content = self._clean_chapter_content(content_html, drop_first_line=title)
            if not content:
                # Some chapter ids render as empty interstitials; the real body
                # sits on the page with the id bumped by one.
                bumped_url = self._bump_chapter_id(current)
                if bumped_url and bumped_url not in visited:
                    visited.add(bumped_url)
                    bumped_html = await ctx.access.http.fetch_text(bumped_url)
                    title = title or self._chapter_title(ctx, bumped_html)
                    bumped_content = ctx.html(bumped_html, ".con") or ctx.html(bumped_html, "#content")
                    content = self._clean_chapter_content(bumped_content, drop_first_line=title)
                    if content:
                        # Continue paginating from the page that actually held
                        # the body, replaying its own ``下一页`` chain.
                        html = bumped_html
                        current = bumped_url
                        stem = self._chapter_stem(bumped_url)
            if content:
                parts.append(content)
            current = self._next_content_url(ctx, html, current, stem, visited)
        return {
            "sourceId": self.id,
            "title": title,
            "content": "\n\n".join(parts),
            "chapterUrl": chapter_url,
            "format": "text",
            "authRequired": False,
            "isPaid": False,
        }
