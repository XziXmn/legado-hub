"""Reading-only match tiers and result ordering.

Admission is deliberately separate from the admin ``scoreFilter``. The Reading
endpoint accepts an exact author name, a full title or a title prefix even when
a source reports a low site score, while the console search and subscription
discovery keep their own threshold untouched.

The four tiers follow
``docs/architecture/reading-search-evolution-plan.zh-CN.md`` §5.1:

1. exact full title, or a clearly parseable title + author pair;
2. exact author name or a trusted alias (placeholder authors never qualify);
3. title prefix, then title substring;
4. author partial match, at least two effective characters and capped in count.

Every comparison uses the original normalized key first and the
Simplified-Chinese key only as an auxiliary key, so a conversion collision can
never merge two different books.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Iterable

from app.services.public_catalog_index import (
    VIRTUAL_SOURCE_ID,
    normalize_catalog_key,
    simplified_catalog_key,
)

MAX_TIER4_AUTHOR_PARTIAL_ITEMS = 5

PLACEHOLDER_AUTHORS = frozenset(
    {
        "",
        "未知",
        "未知作者",
        "佚名",
        "无",
        "作者",
        "匿名",
        "不详",
        "anonymous",
        "unknown",
        "n/a",
        "na",
        "none",
    }
)

_ALIAS_SPLIT = re.compile(r"[,，/、;；|]+")
_COMPOSITE_SPLIT = re.compile(r"[\s\-—–_·/]+")
_CACHE_RESULT_SOURCES = frozenset({"cache", "catalog", "cached", "local"})


def _clean(value: Any) -> str:
    return str(value or "").strip()


def is_placeholder_author(author: Any) -> bool:
    """Return whether ``author`` carries no real identity."""
    text = _clean(author)
    if not text:
        return True
    if text.lower() in PLACEHOLDER_AUTHORS:
        return True
    return normalize_catalog_key(text) in PLACEHOLDER_AUTHORS


def _as_aliases(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        raw: Iterable[Any] = _ALIAS_SPLIT.split(value)
    elif isinstance(value, (list, tuple, set, frozenset)):
        raw = value
    else:
        return []
    aliases: list[str] = []
    for entry in raw:
        text = _clean(entry)
        if text and not is_placeholder_author(text) and text not in aliases:
            aliases.append(text)
    return aliases


def _composite_parts(keyword: str) -> tuple[str, str]:
    """Split ``书名 作者`` into two non-empty halves, or return ``("", "")``."""
    text = _clean(keyword)
    if not text:
        return "", ""
    parts = [part for part in _COMPOSITE_SPLIT.split(text) if _clean(part)]
    if len(parts) != 2:
        return "", ""
    return parts[0], parts[1]


def _match(
    tier: int,
    subtier: int,
    matched_by_simplified: bool,
    reason: str,
) -> dict[str, Any]:
    return {
        "eligible": True,
        "tier": tier,
        "subtier": subtier,
        "matchedBySimplified": matched_by_simplified,
        "reason": reason,
    }


def _unmatched(reason: str = "unmatched") -> dict[str, Any]:
    return {
        "eligible": False,
        "tier": 0,
        "subtier": 99,
        "matchedBySimplified": False,
        "reason": reason,
    }


def classify_reading_match(item: Any, keyword: str) -> dict[str, Any]:
    """Classify one result against the Reading four-tier admission rules."""
    if not isinstance(item, dict):
        return _unmatched("not_a_dict")
    kw = normalize_catalog_key(keyword)
    if not kw:
        return _unmatched("empty_keyword")
    simp_kw = simplified_catalog_key(keyword)

    name = normalize_catalog_key(item.get("name", ""))
    simp_name = simplified_catalog_key(item.get("name", ""))
    raw_author = item.get("author", "")
    author = normalize_catalog_key(raw_author)
    simp_author = simplified_catalog_key(raw_author)
    author_is_real = bool(author) and not is_placeholder_author(raw_author)

    title_part, author_part = _composite_parts(keyword)
    title_key = normalize_catalog_key(title_part)
    author_key = normalize_catalog_key(author_part)
    simp_title_key = simplified_catalog_key(title_part)
    simp_author_key = simplified_catalog_key(author_part)

    # ── tier 1: full title / title + author ────────────────────────────────
    if name and kw == name:
        return _match(1, 0, False, "exact_title")
    if (
        title_key
        and author_key
        and author_is_real
        and name
        and author
        and (
            (title_key == name and author_key == author)
            or (author_key == name and title_key == author)
        )
    ):
        return _match(1, 1, False, "exact_title_and_author")
    if simp_name and simp_kw == simp_name:
        return _match(1, 2, True, "exact_title")
    if (
        simp_title_key
        and simp_author_key
        and author_is_real
        and simp_name
        and simp_author
        and (
            (simp_title_key == simp_name and simp_author_key == simp_author)
            or (simp_author_key == simp_name and simp_title_key == simp_author)
        )
    ):
        return _match(1, 3, True, "exact_title_and_author")

    # ── tier 2: exact author / trusted alias ───────────────────────────────
    if author_is_real and author and kw == author:
        return _match(2, 0, False, "exact_author")
    alias_keys: list[tuple[str, str]] = []
    for alias in _as_aliases(item.get("aliases")) + _as_aliases(
        item.get("authorAliases")
    ):
        alias_keys.append(
            (normalize_catalog_key(alias), simplified_catalog_key(alias))
        )
    if any(kw == original for original, _ in alias_keys if original):
        return _match(2, 1, False, "exact_alias")
    if author_is_real and simp_author and simp_kw == simp_author:
        return _match(2, 2, True, "exact_author")
    if any(
        simp_kw == simplified
        for _, simplified in alias_keys
        if simplified
    ):
        return _match(2, 3, True, "exact_alias")

    # ── tier 3: title prefix, then title substring ─────────────────────────
    if name and name.startswith(kw):
        return _match(3, 0, False, "title_prefix")
    if simp_name and simp_name.startswith(simp_kw):
        return _match(3, 1, True, "title_prefix")
    if name and kw in name:
        return _match(3, 2, False, "title_contains")
    if simp_name and simp_kw in simp_name:
        return _match(3, 3, True, "title_contains")

    # ── tier 4: author partial match (needs two effective characters) ──────
    if author_is_real and len(kw) >= 2:
        if author and kw in author:
            return _match(4, 0, False, "author_partial")
        if simp_author and simp_kw in simp_author:
            return _match(4, 1, True, "author_partial")

    return _unmatched()


def _is_cached_row(item: dict[str, Any]) -> bool:
    if item.get("cachedFallback") or item.get("fromCache") or item.get("_fromCache"):
        return True
    return _clean(item.get("resultSource")).lower() in _CACHE_RESULT_SOURCES


def _origin_rank(
    item: dict[str, Any],
    subscribed_book_ids: set[str],
) -> int:
    """0 subscribed shared book, 1 published shared book, 2 live, 3 cached."""
    if _clean(item.get("sourceId")) == VIRTUAL_SOURCE_ID:
        aggregate_book_id = _clean(item.get("aggregateBookId"))
        subscribed = bool(item.get("_readingSubscribed"))
        if not subscribed and aggregate_book_id and subscribed_book_ids:
            subscribed = aggregate_book_id in subscribed_book_ids
        return 0 if subscribed else 1
    if _is_cached_row(item):
        return 3
    return 2


def _verified_timestamp(item: dict[str, Any]) -> float:
    for key in ("verifiedAt", "lastVerifiedAt", "fetchedAt", "updatedAt"):
        value = item.get(key)
        if value is None or value == "":
            continue
        if isinstance(value, (int, float)):
            number = float(value)
            return number / 1000.0 if number > 1e11 else number
        text = _clean(value)
        if not text:
            continue
        try:
            return float(text)
        except ValueError:
            pass
        try:
            return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
        except ValueError:
            continue
    return 0.0


def _quality_signal(item: dict[str, Any]) -> float:
    for key in ("visibleProcessedChapters", "processedChapters"):
        try:
            value = int(item.get(key) or 0)
        except (TypeError, ValueError):
            value = 0
        if value > 0:
            return float(value)
    try:
        score = float(item.get("score") or 0)
    except (TypeError, ValueError):
        score = 0.0
    return score / 100.0 if score else 0.0


def reading_item_sort_key(
    item: dict[str, Any],
    keyword: str,
    *,
    subscribed_book_ids: set[str] | None = None,
    match_info: dict[str, Any] | None = None,
    original_index: int = 0,
) -> tuple:
    """Sort key: tier → original key → subtier → origin → freshness → quality."""
    info = match_info if isinstance(match_info, dict) else classify_reading_match(
        item, keyword
    )
    tier = int(info.get("tier") or 0) if info.get("eligible") else 9
    return (
        tier,
        1 if info.get("matchedBySimplified") else 0,
        int(info.get("subtier") or 0),
        _origin_rank(item, set(subscribed_book_ids or set())),
        -_verified_timestamp(item),
        -_quality_signal(item),
        normalize_catalog_key(item.get("name", "")),
        normalize_catalog_key(item.get("author", "")),
        _clean(item.get("bookId")),
        _clean(item.get("sourceId")),
        int(original_index or 0),
    )


def _dedupe_key(item: dict[str, Any]) -> tuple:
    """One row per source + book identity; different sources stay separate."""
    source_id = _clean(item.get("sourceId"))
    book_id = _clean(item.get("bookId"))
    if book_id:
        return ("book", source_id, book_id)
    return (
        "identity",
        source_id,
        normalize_catalog_key(item.get("name", "")),
        normalize_catalog_key(item.get("author", "")),
        _clean(item.get("rawBookUrl") or item.get("bookUrl")),
    )


def rank_reading_items(
    items: Iterable[dict[str, Any]] | None,
    keyword: str,
    *,
    subscribed_book_ids: set[str] | None = None,
    max_tier4: int = MAX_TIER4_AUTHOR_PARTIAL_ITEMS,
    fallback_score_threshold: int | None = None,
    drop_unmatched: bool = True,
) -> list[dict[str, Any]]:
    """Filter, de-duplicate and order one Reading result pool.

    ``fallback_score_threshold`` keeps the historical ``scoreFilter`` admission
    for local shared books: a row that clears the threshold but matches no tier
    is kept as tier 5 instead of being silently dropped. ``drop_unmatched=False``
    keeps every remaining row as tier 5 in its original relative order; the
    Reading page uses it for pools that were already admitted upstream (shared
    books, or rows the search service itself surfaced) so pagination never
    loses a book to a keyword echo that the SQL pre-filter accepted.
    """
    subscribed = {str(value) for value in (subscribed_book_ids or set()) if str(value)}
    threshold: int | None
    if fallback_score_threshold is None:
        threshold = None
    else:
        try:
            threshold = int(fallback_score_threshold)
        except (TypeError, ValueError):
            threshold = None

    selected: dict[tuple, tuple[dict[str, Any], dict[str, Any], int]] = {}
    for index, raw in enumerate(items or []):
        if not isinstance(raw, dict):
            continue
        item = dict(raw)
        info = classify_reading_match(item, keyword)
        if not info.get("eligible"):
            if threshold is not None:
                try:
                    score = int(item.get("score", 0) or 0)
                except (TypeError, ValueError):
                    score = 0
                if score >= threshold:
                    info = {
                        "eligible": True,
                        "tier": 5,
                        "subtier": 0,
                        "matchedBySimplified": False,
                        "reason": "fallback_score",
                    }
                elif not drop_unmatched:
                    info = {
                        "eligible": True,
                        "tier": 5,
                        "subtier": 1,
                        "matchedBySimplified": False,
                        "reason": "passthrough",
                    }
                else:
                    continue
            elif not drop_unmatched:
                info = {
                    "eligible": True,
                    "tier": 5,
                    "subtier": 1,
                    "matchedBySimplified": False,
                    "reason": "passthrough",
                }
            else:
                continue
        key = _dedupe_key(item)
        existing = selected.get(key)
        if existing is None:
            selected[key] = (item, info, index)
            continue
        # A fresh live row wins over the cached copy of the same identity.
        if _is_cached_row(existing[0]) and not _is_cached_row(item):
            selected[key] = (item, info, index)

    def _sort_key(entry: tuple[dict[str, Any], dict[str, Any], int]) -> tuple:
        item, info, index = entry
        if int(info.get("tier") or 0) == 5:
            # Tier-5 rows were admitted upstream: keep their relative order and
            # only let the source origin separate a subscription from a cached
            # third-party row.
            return (
                5,
                0,
                int(info.get("subtier") or 0),
                _origin_rank(item, subscribed),
                0.0,
                0.0,
                "",
                "",
                _clean(item.get("bookId")),
                _clean(item.get("sourceId")),
                index,
            )
        return reading_item_sort_key(
            item,
            keyword,
            subscribed_book_ids=subscribed,
            match_info=info,
            original_index=index,
        )

    ranked = list(selected.values())
    ranked.sort(key=_sort_key)

    tier4_limit = max(0, int(max_tier4 if max_tier4 is not None else 0))
    tier4_seen = 0
    result: list[dict[str, Any]] = []
    for item, info, _index in ranked:
        if int(info.get("tier") or 0) == 4:
            if tier4_seen >= tier4_limit:
                continue
            tier4_seen += 1
        result.append(item)
    return result


def count_tier4_items(
    items: Iterable[dict[str, Any]] | None,
    keyword: str,
) -> int:
    """Count the tier-4 rows inside one already-emitted page."""
    return sum(
        1
        for item in items or []
        if isinstance(item, dict) and classify_reading_match(item, keyword).get("tier") == 4
    )
