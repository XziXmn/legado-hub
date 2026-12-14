"""Candidate TOC matching: an indexed prefilter plus a read-only shadow report.

The behaviour must stay byte-for-byte equivalent to the legacy linear scan in
``AggregateProcessor._match_candidate_toc_entries_legacy``: the same distance
checks, the same title ranking, the same index fallbacks, the same sort keys and
the same ``[:3]`` truncation. Only the number of rows the scorer visits changes.

Two invariants make the prefilter safe:

* A row farther than ``max_index_drift`` from the target can only contribute
  through the distant-ordinal check, which requires the row ordinal to be within
  ``ordinal_window`` of the target ordinal. So ``|gap| <= drift`` OR
  ``ordinal in target ± window`` is a superset of every contributing row.
* Missing indexes are never renumbered: a row without an explicit index keeps
  its 1-based catalog position, exactly like the legacy scan.
"""

from __future__ import annotations

import re
import statistics
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Sequence

DEFAULT_MAX_INDEX_DRIFT = 30
DEFAULT_ORDINAL_WINDOW = 5
DEFAULT_MAX_MATCHES = 3
SHADOW_WINDOW = 10


@dataclass(frozen=True)
class NormalizedTocEntry:
    raw_order: int
    index: int
    explicit_index: bool
    title: str
    ordinal: int | None
    entry: dict[str, Any]


@dataclass(frozen=True)
class TocIndex:
    entries: tuple[NormalizedTocEntry, ...]
    by_index: dict[int, tuple[NormalizedTocEntry, ...]]
    by_ordinal: dict[int, tuple[NormalizedTocEntry, ...]]
    has_reliable_index: bool
    max_index: int


def build_toc_index(
    cand_chapters: Iterable[dict[str, Any]],
    *,
    ordinal_extractor: Callable[[str], int | None],
) -> TocIndex:
    """Normalize a catalog without renaming or compacting any index."""
    entries: list[NormalizedTocEntry] = []
    by_index: dict[int, list[NormalizedTocEntry]] = {}
    by_ordinal: dict[int, list[NormalizedTocEntry]] = {}
    for position, chapter in enumerate(cand_chapters, start=1):
        if not isinstance(chapter, dict):
            continue
        raw_value = chapter.get("index")
        # Mirrors the legacy ``int(ch.get("index") or position)`` exactly,
        # including its ValueError on a non-numeric explicit index.
        index = int(raw_value or position)
        title = str(chapter.get("title", "") or "")
        ordinal = ordinal_extractor(title)
        entry = NormalizedTocEntry(
            raw_order=position,
            index=index,
            explicit_index=bool(raw_value),
            title=title,
            ordinal=ordinal,
            entry=chapter,
        )
        entries.append(entry)
        by_index.setdefault(index, []).append(entry)
        if ordinal is not None:
            by_ordinal.setdefault(ordinal, []).append(entry)
    return TocIndex(
        entries=tuple(entries),
        by_index={key: tuple(value) for key, value in by_index.items()},
        by_ordinal={key: tuple(value) for key, value in by_ordinal.items()},
        has_reliable_index=bool(entries),
        max_index=max((entry.index for entry in entries), default=0),
    )


def _prefilter(
    index: TocIndex,
    *,
    target_index: int,
    target_ordinal: int | None,
    max_index_drift: int,
    ordinal_window: int,
) -> Sequence[NormalizedTocEntry]:
    if target_index <= 0 or not index.has_reliable_index:
        return index.entries
    low = target_index - max_index_drift
    high = target_index + max_index_drift
    selected: dict[int, NormalizedTocEntry] = {}
    for idx in range(low, high + 1):
        for entry in index.by_index.get(idx, ()):
            selected[entry.raw_order] = entry
    if target_ordinal is not None:
        for ordinal in range(
            target_ordinal - ordinal_window, target_ordinal + ordinal_window + 1
        ):
            for entry in index.by_ordinal.get(ordinal, ()):
                selected[entry.raw_order] = entry
    return [selected[key] for key in sorted(selected)]


def match_candidate_toc_entries_indexed(
    *,
    cand_chapters: Sequence[dict[str, Any]],
    target_index: int,
    target_title: str,
    ordinal_extractor: Callable[[str], int | None],
    title_rank_fn: Callable[[str, str], tuple[int, float, int] | None],
    distant_allowed_fn: Callable[..., bool],
    max_index_drift: int = DEFAULT_MAX_INDEX_DRIFT,
    ordinal_window: int = DEFAULT_ORDINAL_WINDOW,
    max_matches: int = DEFAULT_MAX_MATCHES,
    toc_index: TocIndex | None = None,
) -> list[dict[str, Any]]:
    """Match one official chapter against a candidate catalog."""
    index = toc_index or build_toc_index(
        cand_chapters, ordinal_extractor=ordinal_extractor
    )
    target_index = int(target_index or 0)
    target_ordinal = ordinal_extractor(target_title)

    title_matches: list[tuple[tuple[int, float, int], int, dict[str, Any]]] = []
    index_fallbacks: list[tuple[int, dict[str, Any]]] = []
    for entry in _prefilter(
        index,
        target_index=target_index,
        target_ordinal=target_ordinal,
        max_index_drift=max_index_drift,
        ordinal_window=ordinal_window,
    ):
        ch_index = entry.index
        index_gap = abs(ch_index - target_index)
        title = entry.title
        candidate_ordinal = entry.ordinal
        if target_index and index_gap > max_index_drift:
            if not distant_allowed_fn(
                target_index=target_index,
                target_ordinal=target_ordinal,
                candidate_index=ch_index,
                candidate_ordinal=candidate_ordinal,
                index_gap=index_gap,
            ):
                continue
            rank = title_rank_fn(target_title, title)
            if rank is not None and rank[0] == 0:
                title_matches.append((rank, index_gap, entry.entry))
            continue
        rank = title_rank_fn(target_title, title)
        if rank is not None:
            title_matches.append((rank, index_gap, entry.entry))
            continue
        if (
            ch_index
            and target_index
            and index_gap <= 2
            and (target_ordinal is None or candidate_ordinal is None)
        ):
            index_fallbacks.append((index_gap, entry.entry))
    title_matches.sort(
        key=lambda item: (
            item[0][0],
            -item[0][1],
            item[1],
            item[0][2],
        )
    )
    if title_matches:
        return [item[2] for item in title_matches[:max_matches]]
    index_fallbacks.sort(key=lambda item: item[0])
    return [item[1] for item in index_fallbacks[:max_matches]]


def chapter_ordinal_from_title(title: str) -> int | None:
    """Extract the chapter ordinal, preferring the chapter marker.

    Mirrors ``AggregateProcessor._chapter_ordinal_from_title`` exactly: volume
    markers are only a fallback, because a title like ``第一卷 第128章`` must
    compare against the chapter number (128), not the volume number (1).
    """
    from app.services.aggregate_alignment import _parse_chinese_number

    text = str(title or "")
    for pattern in (
        r"第\s*([零〇一二两三四五六七八九十百千万\d]+)\s*[章节回话]",
        r"第\s*([零〇一二两三四五六七八九十百千万\d]+)\s*[卷篇部集]",
    ):
        match = re.search(pattern, text)
        if match:
            return _parse_chinese_number(match.group(1))
    return None


def candidate_title_match_rank(
    target_title: str,
    candidate_title: str,
) -> tuple[int, float, int] | None:
    """Rank one candidate title against a target title.

    Mirrors ``AggregateProcessor._candidate_title_match_rank`` exactly so the
    collector can reuse the catalog matcher without owning a processor.
    """
    if not target_title or not candidate_title:
        return None
    from app.services.aggregate_alignment import (
        chapter_name_similarity,
        chapter_title_similarity,
    )

    similarity = chapter_title_similarity(target_title, candidate_title)
    target_ordinal = chapter_ordinal_from_title(target_title)
    candidate_ordinal = chapter_ordinal_from_title(candidate_title)
    if target_ordinal is not None and candidate_ordinal is not None:
        ordinal_gap = abs(target_ordinal - candidate_ordinal)
        name_similarity = chapter_name_similarity(target_title, candidate_title)
        if name_similarity >= 0.8:
            return (0, name_similarity, ordinal_gap)
        if similarity >= 0.75 and ordinal_gap <= 5:
            return (1, similarity, ordinal_gap)
        if ordinal_gap <= 2:
            return (2, similarity, ordinal_gap)
        return None
    if similarity >= 0.75:
        return (0, similarity, 0)
    return None


def distant_ordinal_match_allowed(
    *,
    target_index: int,
    target_ordinal: int | None,
    candidate_index: int,
    candidate_ordinal: int | None,
    index_gap: int,
) -> bool:
    """Allow a far catalog row only for a high-confidence ordinal match.

    Mirrors ``AggregateProcessor._distant_ordinal_match_allowed`` exactly.
    """
    if target_ordinal is None or candidate_ordinal is None:
        return False
    if target_ordinal < 20 or candidate_ordinal < 20:
        return False
    if abs(target_ordinal - candidate_ordinal) > 5:
        return False
    if abs(target_index - target_ordinal) > max(
        DEFAULT_MAX_INDEX_DRIFT, int(target_index * 0.25)
    ):
        return False
    if abs(candidate_index - candidate_ordinal) > max(
        DEFAULT_MAX_INDEX_DRIFT, int(candidate_index * 0.25)
    ):
        return False
    allowed_gap = max(
        DEFAULT_MAX_INDEX_DRIFT,
        int(max(target_index, candidate_index) * 0.20),
    )
    return index_gap <= allowed_gap


def match_toc_entries(
    *,
    cand_chapters: Sequence[dict[str, Any]],
    target_index: int,
    target_title: str,
    max_matches: int = 1,
    toc_index: TocIndex | None = None,
) -> list[dict[str, Any]]:
    """Match a target chapter against a catalog using the production fns."""
    return match_candidate_toc_entries_indexed(
        cand_chapters=cand_chapters,
        target_index=target_index,
        target_title=target_title,
        ordinal_extractor=chapter_ordinal_from_title,
        title_rank_fn=candidate_title_match_rank,
        distant_allowed_fn=distant_ordinal_match_allowed,
        max_matches=max_matches,
        toc_index=toc_index,
    )


def _volume_boundary(title: str) -> bool:
    for marker in ("卷", "第部", "篇"):
        if marker in title:
            return True
    return False


def shadow_match_toc_entries(
    official_chapters: Sequence[dict[str, Any]],
    cand_chapters: Sequence[dict[str, Any]],
    *,
    ordinal_extractor: Callable[[str], int | None],
    title_rank_fn: Callable[[str, str], tuple[int, float, int] | None],
    distant_allowed_fn: Callable[..., bool],
    max_index_drift: int = DEFAULT_MAX_INDEX_DRIFT,
    window: int = SHADOW_WINDOW,
) -> dict[str, Any]:
    """Read-only diagnosis of how a mirror catalog drifts against the official TOC.

    Never mutates the inputs and never changes the production matcher: it only
    reports anchors, the local median offset, long-gap/volume segments and the
    anchors a human should review.
    """
    index = build_toc_index(cand_chapters, ordinal_extractor=ordinal_extractor)
    anchors: list[dict[str, Any]] = []
    for position, chapter in enumerate(official_chapters, start=1):
        if not isinstance(chapter, dict):
            continue
        official_index = int(chapter.get("index") or position)
        official_title = str(chapter.get("title", "") or "")
        matches = match_candidate_toc_entries_indexed(
            cand_chapters=cand_chapters,
            target_index=official_index,
            target_title=official_title,
            ordinal_extractor=ordinal_extractor,
            title_rank_fn=title_rank_fn,
            distant_allowed_fn=distant_allowed_fn,
            max_index_drift=max_index_drift,
            max_matches=1,
            toc_index=index,
        )
        if len(matches) != 1:
            continue
        matched = matches[0]
        matched_title = str(matched.get("title", "") or "")
        candidate_index = int(matched.get("index") or 0)
        anchors.append(
            {
                "officialIndex": official_index,
                "officialTitle": official_title,
                "candidateTitle": matched_title,
                "candidateIndex": candidate_index,
                "offset": candidate_index - official_index,
            }
        )

    offsets = [item["offset"] for item in anchors]
    median_offset = statistics.median(offsets) if offsets else 0
    for anchor in anchors:
        nearby = [
            item["offset"]
            for item in anchors
            if abs(item["officialIndex"] - anchor["officialIndex"]) <= window
        ]
        local_median = statistics.median(nearby) if nearby else anchor["offset"]
        anchor["localMedianOffset"] = local_median
        anchor["needsReview"] = abs(anchor["offset"] - local_median) > 1

    segments: list[dict[str, Any]] = []
    previous: dict[str, Any] | None = None
    for anchor in anchors:
        if previous is not None:
            index_gap = anchor["officialIndex"] - previous["officialIndex"]
            offset_jump = abs(anchor["offset"] - previous["offset"])
            if index_gap > max_index_drift or offset_jump > 1:
                segments.append(
                    {
                        "fromOfficialIndex": previous["officialIndex"],
                        "toOfficialIndex": anchor["officialIndex"],
                        "indexGap": index_gap,
                        "offsetJump": offset_jump,
                        "segmentReason": (
                            "volume_boundary"
                            if _volume_boundary(anchor["officialTitle"])
                            else "long_gap"
                        ),
                    }
                )
        previous = anchor

    return {
        "anchorCount": len(anchors),
        "medianOffset": median_offset,
        "anchors": anchors,
        "segments": segments,
        "needsReview": [
            item for item in anchors if item.get("needsReview")
        ],
    }
