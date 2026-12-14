"""Public third-party book catalog index (0.5.0 / schema 16).

The index stores only fields a third-party source made public through a search
result, a catalog sync or a detail sync. It never stores subscriptions, user
ids, aggregate book ids or chapter bodies.

Two rules make the index safe to consult from the Reading path:

* only a real site observation refreshes ``verified_at`` / ``expires_at``;
  cached fallbacks, empty results and rebuilds never extend a TTL;
* ``search`` is strictly read-only - it never updates a row, never inserts and
  never extends a TTL. Expired rows are simply invisible.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import unicodedata
from pathlib import Path
from typing import Any, Iterable, Mapping

from app.services.text_convert import to_simplified
from app.source_plugins.id_codec import encode_book_id

# Kept local so importing the catalog does not pull in the plugin loader.
# Authoritative definition: ``app.services.aggregate_virtual_source``.
VIRTUAL_SOURCE_ID = "legadohub_ai_aggregate"

DEFAULT_TTL_DAYS = 7
DEFAULT_SEARCH_LIMIT = 30
_BOOKMARK_CHARS = "《》「」『』【】"
_HTTP_PREFIXES = ("http://", "https://")


def normalize_catalog_key(text: Any) -> str:
    """NFKC-normalize, drop book-title marks and whitespace, lowercase."""
    value = unicodedata.normalize("NFKC", str(text or ""))
    for char in _BOOKMARK_CHARS:
        value = value.replace(char, "")
    return "".join(value.split()).lower()


def simplified_catalog_key(text: Any) -> str:
    """Simplified-Chinese auxiliary key. Never merges two different books."""
    simplified = to_simplified(str(text or ""))
    if not isinstance(simplified, str):
        simplified = str(text or "")
    return normalize_catalog_key(simplified)


def escape_sql_like(text: Any) -> str:
    """Escape a literal for ``LIKE ... ESCAPE '\\'``."""
    return (
        str(text or "")
        .replace("\\", "\\\\")
        .replace("%", "\\%")
        .replace("_", "\\_")
    )


def _configured_db_path() -> Path:
    from app.config import DB_PATH as configured

    return Path(configured)


def _clean(value: Any) -> str:
    return str(value or "").strip()


def _source_book_key(source_book_id: str, raw_book_url: str) -> str:
    stable_id = _clean(source_book_id)
    if stable_id and not stable_id.lower().startswith(_HTTP_PREFIXES):
        return f"id:{stable_id}"
    digest = hashlib.sha256(raw_book_url.encode("utf-8")).hexdigest()
    return f"url:{digest}"


def _item_aliases(item: Mapping[str, Any]) -> list[str]:
    raw = item.get("aliases")
    aliases: list[str] = []
    if isinstance(raw, (list, tuple, set)):
        aliases = [_clean(value) for value in raw]
    elif isinstance(raw, str):
        aliases = [part.strip() for part in raw.split(",")]
    extra = _clean(item.get("alias"))
    if extra:
        aliases.append(extra)
    return [alias for alias in aliases if alias]


class PublicCatalogIndex:
    """A small, rebuildable index of public third-party bibliographic hits."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        self._explicit_db_path = Path(db_path) if db_path is not None else None

    # ------------------------------------------------------------------
    # Connection / schema
    # ------------------------------------------------------------------

    def _db_path(self) -> Path:
        return self._explicit_db_path or _configured_db_path()

    def _conn(self) -> sqlite3.Connection:
        from app.storage.db import ensure_database_initialized

        path = self._db_path()
        ensure_database_initialized(path)
        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        return conn

    # ------------------------------------------------------------------
    # Writes (only from real observations)
    # ------------------------------------------------------------------

    def upsert_public_book(
        self,
        *,
        source_id: str,
        raw_book_url: str,
        name: str,
        author: str = "",
        source_book_id: str = "",
        source_name: str = "",
        cover_url: str = "",
        intro: str = "",
        kind: str = "",
        last_chapter: str = "",
        word_count: str = "",
        aliases: Iterable[str] | None = None,
        verified_at: str | None = None,
        expires_at: str | None = None,
        ttl_days: int = DEFAULT_TTL_DAYS,
        official_source_ids: Iterable[str] | None = None,
        availability_status: str = "available",
    ) -> bool:
        """Insert or refresh one public hit.

        Returns ``False`` for anything the index must not store: official or
        virtual sources, empty names and non-HTTP addresses.
        """
        source_id = _clean(source_id)
        raw_book_url = _clean(raw_book_url)
        name = _clean(name)
        official = {_clean(item) for item in (official_source_ids or []) if _clean(item)}
        if not source_id or not name or source_id == VIRTUAL_SOURCE_ID:
            return False
        if source_id in official:
            return False
        if not raw_book_url.lower().startswith(_HTTP_PREFIXES):
            return False

        alias_list = sorted({_clean(item) for item in (aliases or []) if _clean(item)})
        book_key = _source_book_key(source_book_id, raw_book_url)
        verified_value = _clean(verified_at) or None
        expires_value = _clean(expires_at) or None
        ttl_expr = f"+{max(0, int(ttl_days))} days"
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO public_book_catalog_index (
                    source_id, source_book_key, source_book_id, source_name,
                    raw_book_url, display_name, display_author,
                    normalized_name, normalized_author,
                    simplified_name, simplified_author, aliases_json,
                    cover_url, intro, kind, last_chapter, word_count,
                    verified_at, expires_at, availability_status, updated_at
                ) VALUES (
                    ?, ?, ?, ?,
                    ?, ?, ?,
                    ?, ?,
                    ?, ?, ?,
                    ?, ?, ?, ?, ?,
                    COALESCE(?, datetime('now')),
                    CASE WHEN ? IS NOT NULL THEN ?
                         ELSE datetime(COALESCE(?, datetime('now')), ?) END,
                    ?, datetime('now')
                )
                ON CONFLICT(source_id, source_book_key) DO UPDATE SET
                    source_book_id = excluded.source_book_id,
                    source_name = excluded.source_name,
                    raw_book_url = excluded.raw_book_url,
                    display_name = excluded.display_name,
                    display_author = excluded.display_author,
                    normalized_name = excluded.normalized_name,
                    normalized_author = excluded.normalized_author,
                    simplified_name = excluded.simplified_name,
                    simplified_author = excluded.simplified_author,
                    aliases_json = excluded.aliases_json,
                    cover_url = excluded.cover_url,
                    intro = excluded.intro,
                    kind = excluded.kind,
                    last_chapter = excluded.last_chapter,
                    word_count = excluded.word_count,
                    verified_at = excluded.verified_at,
                    expires_at = excluded.expires_at,
                    availability_status = excluded.availability_status,
                    updated_at = datetime('now')
                """,
                (
                    source_id,
                    book_key,
                    _clean(source_book_id),
                    _clean(source_name),
                    raw_book_url,
                    name,
                    _clean(author),
                    normalize_catalog_key(name),
                    normalize_catalog_key(author),
                    simplified_catalog_key(name),
                    simplified_catalog_key(author),
                    json.dumps(alias_list, ensure_ascii=False),
                    _clean(cover_url),
                    _clean(intro),
                    _clean(kind),
                    _clean(last_chapter),
                    _clean(word_count),
                    verified_value,
                    expires_value,
                    expires_value,
                    verified_value,
                    ttl_expr,
                    _clean(availability_status) or "available",
                ),
            )
            conn.commit()
        return True

    def upsert_from_search_items(
        self,
        items: Iterable[Mapping[str, Any]],
        *,
        ttl_days: int = DEFAULT_TTL_DAYS,
        official_source_ids: Iterable[str] | None = None,
    ) -> int:
        """Persist real (non-cached) search observations. Returns row count."""
        written = 0
        for item in items or []:
            if not isinstance(item, Mapping):
                continue
            if _clean(item.get("freshness")) == "cached":
                # A cached fallback is not a fresh site observation.
                continue
            source_id = _clean(item.get("sourceId"))
            raw_book_url = _clean(
                item.get("rawBookUrl") or item.get("bookUrl") or ""
            )
            name = _clean(item.get("name") or item.get("bookName") or "")
            if not source_id or not raw_book_url or not name:
                continue
            wrote = self.upsert_public_book(
                source_id=source_id,
                raw_book_url=raw_book_url,
                name=name,
                author=_clean(item.get("author") or item.get("bookAuthor")),
                source_book_id=_clean(item.get("sourceBookId")),
                source_name=_clean(item.get("sourceName") or item.get("bookSourceName")),
                cover_url=_clean(item.get("coverUrl") or item.get("bookCoverUrl")),
                intro=_clean(item.get("intro") or item.get("bookIntro")),
                kind=_clean(item.get("kind")),
                last_chapter=_clean(
                    item.get("lastChapter") or item.get("latestChapterTitle")
                ),
                word_count=_clean(item.get("wordCount")),
                aliases=_item_aliases(item),
                ttl_days=ttl_days,
                official_source_ids=official_source_ids,
            )
            if wrote:
                written += 1
        return written

    def mark_unavailable(
        self,
        source_id: str,
        source_book_key: str,
        *,
        status: str = "unavailable",
    ) -> int:
        """Hide one entry. Accepts a stored key or the raw book URL."""
        raw = _clean(source_book_key)
        if not _clean(source_id) or not raw:
            return 0
        with self._conn() as conn:
            cursor = conn.execute(
                """
                UPDATE public_book_catalog_index
                SET availability_status = ?, updated_at = datetime('now')
                WHERE source_id = ?
                  AND (source_book_key = ? OR raw_book_url = ?)
                """,
                (_clean(status) or "unavailable", _clean(source_id), raw, raw),
            )
            conn.commit()
            return int(cursor.rowcount or 0)

    def rebuild_from_cache(
        self,
        ttl_days: int = DEFAULT_TTL_DAYS,
        *,
        official_source_ids: Iterable[str] | None = None,
    ) -> int:
        """Rebuild from unexpired cache rows without extending their TTL."""
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT payload_json, source_id, last_seen_at, expires_at
                FROM book_search_cache
                WHERE expires_at > datetime('now')
                  AND last_seen_at IS NOT NULL
                  AND last_seen_at <> ''
                """
            ).fetchall()
        written = 0
        for row in rows:
            payload_json = row["payload_json"]
            if not payload_json:
                continue
            try:
                item = json.loads(payload_json)
            except Exception:
                continue
            if not isinstance(item, dict):
                continue
            copied = dict(item)
            copied.pop("freshness", None)
            copied["sourceId"] = _clean(copied.get("sourceId") or row["source_id"])
            raw_book_url = _clean(
                copied.get("rawBookUrl") or copied.get("bookUrl") or ""
            )
            name = _clean(copied.get("name") or copied.get("bookName") or "")
            if not copied["sourceId"] or not raw_book_url or not name:
                continue
            wrote = self.upsert_public_book(
                source_id=copied["sourceId"],
                raw_book_url=raw_book_url,
                name=name,
                author=_clean(copied.get("author") or copied.get("bookAuthor")),
                source_book_id=_clean(copied.get("sourceBookId")),
                source_name=_clean(
                    copied.get("sourceName") or copied.get("bookSourceName")
                ),
                cover_url=_clean(
                    copied.get("coverUrl") or copied.get("bookCoverUrl")
                ),
                intro=_clean(copied.get("intro") or copied.get("bookIntro")),
                kind=_clean(copied.get("kind")),
                last_chapter=_clean(
                    copied.get("lastChapter")
                    or copied.get("latestChapterTitle")
                ),
                word_count=_clean(copied.get("wordCount")),
                aliases=_item_aliases(copied),
                verified_at=_clean(row["last_seen_at"]),
                expires_at=_clean(row["expires_at"]),
                ttl_days=ttl_days,
                official_source_ids=official_source_ids,
            )
            if wrote:
                written += 1
        return written

    # ------------------------------------------------------------------
    # Reads
    # ------------------------------------------------------------------

    def search(
        self,
        keyword: str,
        *,
        base_api: str = "",
        allowed_source_ids: Iterable[str] | None = None,
        limit: int = DEFAULT_SEARCH_LIMIT,
        include_unavailable: bool = False,
    ) -> list[dict[str, Any]]:
        """Return matching public hits. Strictly read-only and never renews TTL."""
        normalized_keyword = normalize_catalog_key(keyword)
        simplified_keyword = simplified_catalog_key(keyword)
        if not normalized_keyword and not simplified_keyword:
            return []

        allowed: set[str] | None = None
        if allowed_source_ids is not None:
            allowed = {
                _clean(source_id)
                for source_id in allowed_source_ids
                if _clean(source_id)
            }
            if not allowed:
                return []

        norm_pattern = f"%{escape_sql_like(normalized_keyword or simplified_keyword)}%"
        simp_pattern = f"%{escape_sql_like(simplified_keyword or normalized_keyword)}%"
        conditions = [
            "("
            "normalized_name LIKE ? ESCAPE '\\' OR "
            "normalized_author LIKE ? ESCAPE '\\' OR "
            "simplified_name LIKE ? ESCAPE '\\' OR "
            "simplified_author LIKE ? ESCAPE '\\'"
            ")"
        ]
        params: list[Any] = [norm_pattern, norm_pattern, simp_pattern, simp_pattern]
        if not include_unavailable:
            conditions.append("availability_status = 'available'")
        conditions.append("expires_at > datetime('now')")
        if allowed is not None:
            placeholders = ",".join("?" for _ in allowed)
            conditions.append(f"source_id IN ({placeholders})")
            params.extend(sorted(allowed))
        fetch_limit = max(int(limit or DEFAULT_SEARCH_LIMIT) * 4, 80)
        params.append(fetch_limit)

        try:
            with self._conn() as conn:
                rows = conn.execute(
                    f"""
                    SELECT *
                    FROM public_book_catalog_index
                    WHERE {" AND ".join(conditions)}
                    ORDER BY verified_at DESC, source_id ASC, source_book_key ASC
                    LIMIT ?
                    """,
                    params,
                ).fetchall()
        except sqlite3.Error:
            return []

        ranked: list[tuple[tuple[int, str], sqlite3.Row]] = []
        for row in rows:
            rank = _match_rank(
                row, normalized_keyword, simplified_keyword
            )
            if rank is None:
                continue
            ranked.append((rank, row))
        ranked.sort(
            key=lambda item: (
                item[0][0],
                -_timestamp_key(item[1]["verified_at"]),
                item[1]["source_id"],
                item[1]["source_book_key"],
            )
        )

        results: list[dict[str, Any]] = []
        seen: set[str] = set()
        for (_, basis), row in ranked:
            source_id = _clean(row["source_id"])
            raw_book_url = _clean(row["raw_book_url"])
            book_id = encode_book_id(source_id, raw_book_url)
            if book_id in seen:
                continue
            seen.add(book_id)
            book_url = (
                f"{base_api.rstrip('/')}/api/legado/book/{book_id}"
                if base_api
                else raw_book_url
            )
            results.append(
                {
                    "bookId": book_id,
                    "bookUrl": book_url,
                    "rawBookUrl": raw_book_url,
                    "sourceId": source_id,
                    "sourceName": _clean(row["source_name"]),
                    "sourceBookId": _clean(row["source_book_id"]),
                    "name": _clean(row["display_name"]),
                    "author": _clean(row["display_author"]),
                    "coverUrl": _clean(row["cover_url"]),
                    "intro": _clean(row["intro"]),
                    "kind": _clean(row["kind"]),
                    "lastChapter": _clean(row["last_chapter"]),
                    "wordCount": _clean(row["word_count"]),
                    "verifiedAt": _clean(row["verified_at"]),
                    "freshness": "cached",
                    "catalogMatchBasis": basis,
                }
            )
            if len(results) >= max(1, min(int(limit or DEFAULT_SEARCH_LIMIT), 100)):
                break
        return results


def _timestamp_key(value: Any) -> int:
    text = _clean(value)
    digits = "".join(char for char in text if char.isdigit())
    return int(digits) if digits else 0


def _match_rank(
    row: sqlite3.Row,
    normalized_keyword: str,
    simplified_keyword: str,
) -> tuple[int, str] | None:
    norm_name = _clean(row["normalized_name"])
    norm_author = _clean(row["normalized_author"])
    simp_name = _clean(row["simplified_name"])
    simp_author = _clean(row["simplified_author"])
    if normalized_keyword:
        if norm_name == normalized_keyword:
            return (0, "original")
        if norm_author == normalized_keyword:
            return (1, "original")
        if normalized_keyword in norm_name or normalized_keyword in norm_author:
            return (2, "original")
    if simplified_keyword:
        if simp_name == simplified_keyword:
            return (3, "simplified")
        if simp_author == simplified_keyword:
            return (4, "simplified")
        if simplified_keyword in simp_name or simplified_keyword in simp_author:
            return (5, "simplified")
    return None
