"""Read-only cross-position mismatch diagnosis for shared books.

The locator answers one question: *does a local third-party snapshot that is
stored at position A actually read like official chapter B?* It is deliberately
diagnostic only:

* it opens the database with ``mode=ro`` and ``PRAGMA query_only``;
* it imports nothing from the network layer and never calls a source plugin;
* it never writes the database, the library directory or a journal;
* it does not confirm that a snippet hit is a real chapter match. A hit is a
  review lead, not publication evidence (see
  ``docs/architecture/aggregation-replay-study-2026-12-12.zh-CN.md`` §3.2).

The pipeline mirrors the replay study:

1. build a 64-character snippet index from unique official anchors;
2. scan eligible third-party snapshots for a snippet that hits exactly one
   *other* gap target;
3. re-check length, title and the existing preview alignment;
4. require two-sided neighbour support inside ``window`` positions.

Only steps 1-2 are allowed to suggest a candidate. Steps 3-4 either keep it as
a review lead or drop it with an explicit reason.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from app.services.aggregate_alignment import (
    _normalize_for_compare,
    align_candidate_chapter,
    chapter_name_similarity,
    chapter_title_similarity,
    cross_source_content_similarity,
)
from app.services.aggregation_audit import is_synthetic_source_chapter_id
from app.services.local_aggregator import word_count_gate
from app.services.text_convert import to_simplified

ANCHOR_HEAD_CHARS = 350
ANCHOR_MIN_NORM_LEN = 96
ANCHOR_SLICE_START = 32
ANCHOR_SLICE_END = 96
SNIPPET_LENGTH = ANCHOR_SLICE_END - ANCHOR_SLICE_START

CANDIDATE_MIN_CLEAN_LEN = 180
CANDIDATE_SCAN_CHARS = 1500

TITLE_SIMILARITY_MIN = 0.80
DEFAULT_NEIGHBOR_WINDOW = 10
MAX_NEIGHBOR_OFFSET_DIFF = 1

PUBLISHED_STATUSES = {"processed", "fallback", "proofread_complete"}

MAX_RECOVERY_BATCH_SIZE = 10
RECOVERY_PAIR_SIMILARITY_MIN = 0.72
OP_TYPE_RECOVERY = "cross_position_recovery"
OP_TYPE_RECOVERY_ROLLBACK = "cross_position_recovery_rollback"


@dataclass
class _ChapterTask:
    chapter_id: str
    chapter_index: int
    title: str
    source_chapter_id: str
    source_word_count: int
    status: str
    preview_only: int
    content_length: int
    manual_supplement: int

    def is_published(self) -> bool:
        return (
            self.preview_only == 0
            and self.status in PUBLISHED_STATUSES
            and self.content_length > 0
        )


@dataclass
class _SnippetHit:
    source_id: str
    source_book_id: str
    source_chapter_id: str
    title: str
    old_index: int
    target_index: int
    clean_content: str


@dataclass
class _Candidate:
    hit: _SnippetHit
    length_gate: dict[str, Any]
    title_similarity: float
    alignment: dict[str, Any]
    neighbor_support: dict[str, Any] = field(default_factory=dict)
    old_position_published: bool = False

    @property
    def offset(self) -> int:
        return self.hit.target_index - self.hit.old_index

    def to_dict(self) -> dict[str, Any]:
        return {
            "sourceId": self.hit.source_id,
            "sourceBookId": self.hit.source_book_id,
            "sourceChapterId": self.hit.source_chapter_id,
            "sourceChapterTitle": self.hit.title,
            "oldIndex": self.hit.old_index,
            "offset": self.offset,
            "contentLength": len(self.hit.clean_content.strip()),
            "lengthGate": self.length_gate,
            "titleSimilarity": round(self.title_similarity, 4),
            "alignment": self.alignment,
            "neighborSupport": self.neighbor_support,
            "oldPositionPublished": self.old_position_published,
        }


def _configured_db_path() -> Path:
    """Resolve the live ``DB_PATH`` at call time.

    Importing the constant at module load would freeze the value, so tests
    and runtime reconfiguration could never redirect the diagnosis away from
    the real database.
    """
    from app.config import DB_PATH as configured

    return Path(configured)


def _connect_readonly(db_path: str | Path) -> sqlite3.Connection:
    path = Path(db_path)
    if not path.is_file():
        raise LookupError("book_not_found")
    uri = f"file:{path.resolve().as_posix()}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True)
    except sqlite3.Error as exc:  # pragma: no cover - defensive
        raise LookupError("book_not_found") from exc
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("PRAGMA busy_timeout=5000")
    except sqlite3.Error:  # pragma: no cover - defensive
        conn.close()
        raise
    return conn


def _strip_source_prefix(value: str, source_id: str) -> str:
    prefix = f"{source_id}:"
    text = str(value or "").strip()
    return text[len(prefix):] if text.startswith(prefix) else text


def _book_identity_variants(source_id: str, raw_values: Iterable[str]) -> set[str]:
    variants: set[str] = set()
    for raw in raw_values:
        text = str(raw or "").strip()
        if not text:
            continue
        variants.add(text)
        stripped = _strip_source_prefix(text, source_id)
        if stripped:
            variants.add(stripped)
    return variants


def _book_id_allowed(
    raw_value: str,
    allowed: set[str],
    source_id: str,
) -> bool:
    if not allowed:
        return True
    text = str(raw_value or "").strip()
    if not text:
        return False
    return text in allowed or _strip_source_prefix(text, source_id) in allowed


def _normalized_text(text: str) -> str:
    simplified = to_simplified(str(text or ""))
    if not isinstance(simplified, str):
        simplified = str(text or "")
    return _normalize_for_compare(simplified).lower()


def _unique_snippets(
    anchors: Iterable[tuple[int, str]],
) -> tuple[dict[str, int], int, int, int, int]:
    """Build ``snippet -> chapter_index`` for snippets unique in the book.

    Returns ``(index, short_skipped, ambiguous_snippets, ambiguous_anchors,
    anchor_count)``.
    """
    by_snippet: dict[str, list[int]] = {}
    short_skipped = 0
    anchor_count = 0
    for chapter_index, raw_text in anchors:
        normalized = _normalized_text(raw_text[:ANCHOR_HEAD_CHARS])
        if len(normalized) < ANCHOR_MIN_NORM_LEN:
            short_skipped += 1
            continue
        anchor_count += 1
        snippet = normalized[ANCHOR_SLICE_START:ANCHOR_SLICE_END]
        by_snippet.setdefault(snippet, []).append(chapter_index)
    unique: dict[str, int] = {}
    ambiguous_snippets = 0
    ambiguous_anchors = 0
    for snippet, positions in by_snippet.items():
        if len(positions) > 1:
            ambiguous_snippets += 1
            ambiguous_anchors += len(positions)
            continue
        unique[snippet] = positions[0]
    return unique, short_skipped, ambiguous_snippets, ambiguous_anchors, anchor_count


def _snippet_targets(text: str, unique_snippets: dict[str, int]) -> set[int]:
    normalized = _normalized_text(text[:CANDIDATE_SCAN_CHARS])
    targets: set[int] = set()
    for start in range(0, max(0, len(normalized) - SNIPPET_LENGTH + 1)):
        target = unique_snippets.get(normalized[start:start + SNIPPET_LENGTH])
        if target is not None:
            targets.add(target)
    return targets


def _load_tasks(conn: sqlite3.Connection, book_id: str) -> tuple[dict[int, _ChapterTask], int]:
    rows = conn.execute(
        """
        SELECT chapter_id, source_chapter_id, chapter_index, title, status,
               content_length, source_word_count, preview_only, manual_supplement
        FROM aggregate_chapter_tasks
        WHERE aggregate_book_id = ?
        """,
        (book_id,),
    ).fetchall()
    by_position: dict[int, list[_ChapterTask]] = {}
    for row in rows:
        index = int(row["chapter_index"] or 0)
        task = _ChapterTask(
            chapter_id=str(row["chapter_id"] or ""),
            chapter_index=index,
            title=str(row["title"] or ""),
            source_chapter_id=str(row["source_chapter_id"] or ""),
            source_word_count=int(row["source_word_count"] or 0),
            status=str(row["status"] or ""),
            preview_only=int(row["preview_only"] or 0),
            content_length=int(row["content_length"] or 0),
            manual_supplement=int(row["manual_supplement"] or 0),
        )
        by_position.setdefault(index, []).append(task)
    unique: dict[int, _ChapterTask] = {}
    conflicts = 0
    for index, tasks in by_position.items():
        if index <= 0 or len(tasks) != 1:
            conflicts += 1
            continue
        unique[index] = tasks[0]
    return unique, conflicts


def _official_anchor_texts(
    conn: sqlite3.Connection,
    book_id: str,
    primary_source_id: str,
    primary_book_ids: set[str],
    unique_tasks: dict[int, _ChapterTask],
) -> dict[int, str]:
    """Return one official preview per target that passes the identity check."""
    rows = conn.execute(
        """
        SELECT chapter_index, source_book_id, source_chapter_id, clean_content
        FROM aggregate_source_snapshots
        WHERE aggregate_book_id = ? AND source_id = ?
        """,
        (book_id, primary_source_id),
    ).fetchall()
    anchors: dict[int, str] = {}
    for row in rows:
        index = int(row["chapter_index"] or 0)
        task = unique_tasks.get(index)
        if task is None:
            continue
        if not _book_id_allowed(row["source_book_id"], primary_book_ids, primary_source_id):
            continue
        snapshot_chapter_id = _strip_source_prefix(
            str(row["source_chapter_id"] or ""), primary_source_id
        )
        task_chapter_id = _strip_source_prefix(task.source_chapter_id, primary_source_id)
        if not snapshot_chapter_id or not task_chapter_id:
            continue
        if snapshot_chapter_id != task_chapter_id:
            continue
        content = str(row["clean_content"] or "")
        if not content.strip():
            continue
        anchors.setdefault(index, content)
    return anchors


def _enabled_third_party_book_ids(
    conn: sqlite3.Connection,
    book_id: str,
    primary_source_id: str,
) -> dict[str, set[str]]:
    rows = conn.execute(
        """
        SELECT source_id, source_book_id, enabled
        FROM aggregate_book_sources
        WHERE aggregate_book_id = ?
        """,
        (book_id,),
    ).fetchall()
    enabled: dict[str, set[str]] = {}
    for row in rows:
        source_id = str(row["source_id"] or "")
        if not source_id or source_id == primary_source_id:
            continue
        if int(row["enabled"] or 0) == 0:
            continue
        enabled.setdefault(source_id, set()).update(
            _book_identity_variants(source_id, [row["source_book_id"]])
        )
    return enabled


def _primary_book_ids(
    conn: sqlite3.Connection,
    book_id: str,
    primary_source_id: str,
) -> set[str]:
    raw: list[str] = []
    row = conn.execute(
        "SELECT primary_book_id FROM aggregate_book_tasks WHERE aggregate_book_id = ?",
        (book_id,),
    ).fetchone()
    if row is not None:
        raw.append(str(row["primary_book_id"] or ""))
    rows = conn.execute(
        """
        SELECT source_book_id FROM aggregate_book_sources
        WHERE aggregate_book_id = ? AND source_id = ? AND role = 'primary'
        """,
        (book_id, primary_source_id),
    ).fetchall()
    raw.extend(str(item["source_book_id"] or "") for item in rows)
    return _book_identity_variants(primary_source_id, raw)


def _scan_third_party_snapshots(
    conn: sqlite3.Connection,
    book_id: str,
    primary_source_id: str,
    enabled_third_party: dict[str, set[str]],
    unique_tasks: dict[int, _ChapterTask],
    gap_targets: set[int],
    unique_snippets: dict[str, int],
) -> tuple[list[_SnippetHit], dict[str, int]]:
    rows = conn.execute(
        """
        SELECT chapter_index, source_id, source_book_id, source_chapter_id,
               title, clean_content
        FROM aggregate_source_snapshots
        WHERE aggregate_book_id = ? AND source_id <> ?
        ORDER BY chapter_index ASC, source_id ASC
        """,
        (book_id, primary_source_id),
    ).fetchall()
    stats = {
        "thirdPartySnapshotsScanned": len(rows),
        "thirdPartySnapshotsEligible": 0,
        "snippetHitSnapshots": 0,
        "multiTargetSnippetHits": 0,
        "snippetHitsOutsideGap": 0,
        "snippetHitsAtSamePosition": 0,
    }
    hits: list[_SnippetHit] = []
    for row in rows:
        source_id = str(row["source_id"] or "")
        if source_id not in enabled_third_party:
            continue
        if not _book_id_allowed(
            row["source_book_id"], enabled_third_party[source_id], source_id
        ):
            continue
        source_chapter_id = str(row["source_chapter_id"] or "").strip()
        if not source_chapter_id:
            continue
        old_index = int(row["chapter_index"] or 0)
        if old_index not in unique_tasks:
            continue
        content = str(row["clean_content"] or "")
        if len(content.strip()) < CANDIDATE_MIN_CLEAN_LEN:
            continue
        stats["thirdPartySnapshotsEligible"] += 1
        targets = _snippet_targets(content, unique_snippets)
        if not targets:
            continue
        stats["snippetHitSnapshots"] += 1
        if len(targets) > 1:
            stats["multiTargetSnippetHits"] += 1
            continue
        target_index = next(iter(targets))
        if target_index == old_index:
            stats["snippetHitsAtSamePosition"] += 1
            continue
        if target_index not in gap_targets:
            stats["snippetHitsOutsideGap"] += 1
            continue
        hits.append(
            _SnippetHit(
                source_id=source_id,
                source_book_id=str(row["source_book_id"] or ""),
                source_chapter_id=source_chapter_id,
                title=str(row["title"] or ""),
                old_index=old_index,
                target_index=target_index,
                clean_content=content,
            )
        )
    return hits, stats


def _verify_hits(
    hits: list[_SnippetHit],
    unique_tasks: dict[int, _ChapterTask],
    official_anchors: dict[int, str],
) -> tuple[dict[int, list[_Candidate]], dict[str, int]]:
    stats = {
        "titleRejected": 0,
        "lengthRejected": 0,
        "previewRejected": 0,
        "alignmentRejected": 0,
        "duplicateSourceChapters": 0,
    }
    by_key: dict[tuple[int, str], _Candidate] = {}
    for hit in hits:
        target_task = unique_tasks.get(hit.target_index)
        official_preview = official_anchors.get(hit.target_index, "")
        if target_task is None or not official_preview:
            continue

        official_words = int(target_task.source_word_count or 0)
        gate = word_count_gate(hit.clean_content, official_words)
        if official_words > 0 and not gate["passed"]:
            stats["lengthRejected"] += 1
            continue
        if official_words > 0 and len(hit.clean_content.strip()) + 80 < official_words:
            stats["lengthRejected"] += 1
            continue
        if len(hit.clean_content.strip()) <= len(official_preview.strip()):
            stats["lengthRejected"] += 1
            continue

        title_similarity = max(
            chapter_title_similarity(target_task.title, hit.title),
            chapter_name_similarity(target_task.title, hit.title),
        )
        if title_similarity < TITLE_SIMILARITY_MIN:
            stats["titleRejected"] += 1
            continue

        alignment = align_candidate_chapter(
            official_preview=official_preview,
            candidate_title=hit.title,
            candidate_content=hit.clean_content,
            expected_title=target_task.title,
        )
        if not alignment.get("alignmentPassed"):
            stats["previewRejected"] += 1
            continue

        candidate = _Candidate(
            hit=hit,
            length_gate=gate,
            title_similarity=title_similarity,
            alignment=alignment,
        )
        key = (hit.target_index, hit.source_id)
        existing = by_key.get(key)
        if existing is not None:
            stats["duplicateSourceChapters"] += 1
            if _candidate_rank(candidate) > _candidate_rank(existing):
                by_key[key] = candidate
            continue
        by_key[key] = candidate

    grouped: dict[int, list[_Candidate]] = {}
    for candidate in by_key.values():
        grouped.setdefault(candidate.hit.target_index, []).append(candidate)
    for candidates in grouped.values():
        candidates.sort(
            key=lambda item: (
                item.hit.source_id,
                item.hit.old_index,
                item.hit.source_chapter_id,
            )
        )
    return grouped, stats


def _candidate_rank(candidate: _Candidate) -> tuple[float, float, int]:
    return (
        float(candidate.alignment.get("previewSimilarity") or 0.0),
        float(candidate.alignment.get("titleSimilarity") or 0.0),
        -candidate.hit.old_index,
    )


def _neighbor_support(
    candidate: _Candidate,
    peers: list[_Candidate],
    *,
    window: int,
) -> dict[str, Any]:
    center = candidate.hit

    def same_direction(peer: _Candidate, side: str) -> bool:
        if side == "left":
            return (
                0 < center.target_index - peer.hit.target_index <= window
                and peer.hit.old_index < center.old_index
            )
        return (
            0 < peer.hit.target_index - center.target_index <= window
            and center.old_index < peer.hit.old_index
        )

    left_pool = [peer for peer in peers if same_direction(peer, "left")]
    right_pool = [peer for peer in peers if same_direction(peer, "right")]

    def nearest(pool: list[_Candidate], side: str) -> _Candidate | None:
        if not pool:
            return None
        if side == "left":
            return max(pool, key=lambda item: item.hit.target_index)
        return min(pool, key=lambda item: item.hit.target_index)

    left = nearest(left_pool, "left")
    right = nearest(right_pool, "right")

    result: dict[str, Any] = {
        "passed": False,
        "window": window,
        "left": None,
        "right": None,
        "reason": "",
    }
    issues: list[str] = []
    for side, peer in (("left", left), ("right", right)):
        if peer is None:
            issues.append(f"missing_{side}_neighbor")
            continue
        offset_diff = abs(peer.offset - candidate.offset)
        if offset_diff > MAX_NEIGHBOR_OFFSET_DIFF:
            issues.append("offset_jump_exceeded")
            continue
        if peer.hit.source_chapter_id == center.source_chapter_id:
            issues.append("duplicate_source_chapter_id")
            continue
        result[side] = {
            "targetIndex": peer.hit.target_index,
            "oldIndex": peer.hit.old_index,
            "offset": peer.offset,
            "offsetDiff": offset_diff,
            "sourceChapterId": peer.hit.source_chapter_id,
        }
    if (
        result["left"] is not None
        and result["right"] is not None
        and result["left"]["sourceChapterId"] != result["right"]["sourceChapterId"]
    ):
        result["passed"] = True
        return result
    if result["left"] is not None and result["right"] is not None:
        issues.append("shared_neighbor_source_chapter_id")
    result["reason"] = issues[0] if issues else "insufficient_neighbors"
    return result


def _apply_neighbor_support(
    grouped: dict[int, list[_Candidate]],
    *,
    window: int,
) -> dict[str, int]:
    by_source: dict[str, list[_Candidate]] = {}
    for candidates in grouped.values():
        for candidate in candidates:
            by_source.setdefault(candidate.hit.source_id, []).append(candidate)
    stats = {"bilateralCandidates": 0, "bilateralTargets": 0, "bilateralTwoSourceTargets": 0}
    for source_id, peers in by_source.items():
        for candidate in peers:
            candidate.neighbor_support = _neighbor_support(
                candidate, peers, window=window
            )
            if candidate.neighbor_support.get("passed"):
                stats["bilateralCandidates"] += 1
    per_target_sources: dict[int, set[str]] = {}
    for target_index, candidates in grouped.items():
        passed_sources = {
            candidate.hit.source_id
            for candidate in candidates
            if candidate.neighbor_support.get("passed")
        }
        if passed_sources:
            stats["bilateralTargets"] += 1
        if len(passed_sources) >= 2:
            stats["bilateralTwoSourceTargets"] += 1
        per_target_sources[target_index] = passed_sources
    return stats


def _collect_warnings(
    grouped: dict[int, list[_Candidate]],
    unique_tasks: dict[int, _ChapterTask],
) -> list[dict[str, Any]]:
    warnings: list[dict[str, Any]] = []
    for target_index in sorted(grouped):
        for candidate in grouped[target_index]:
            old_task = unique_tasks.get(candidate.hit.old_index)
            if old_task is not None and old_task.is_published():
                candidate.old_position_published = True
                warnings.append(
                    {
                        "code": "old_position_published",
                        "targetIndex": target_index,
                        "sourceId": candidate.hit.source_id,
                        "oldIndex": candidate.hit.old_index,
                        "sourceChapterId": candidate.hit.source_chapter_id,
                        "message": "旧位置已有已发布正文，禁止移动或删除原文件",
                    }
                )
    return warnings


def diagnose_book_cross_position(
    db_path: str | Path | None = None,
    aggregate_book_id: str = "",
    *,
    window: int = DEFAULT_NEIGHBOR_WINDOW,
) -> dict[str, Any]:
    """Return a read-only cross-position report for one shared book.

    Raises ``LookupError`` when the book (or the database file) is missing.
    Every candidate in the report is a *review lead*: the function never
    publishes, moves, copies or deletes content.
    """
    book_id = str(aggregate_book_id or "").strip()
    if not book_id:
        raise LookupError("book_not_found")
    safe_window = max(1, min(int(window or DEFAULT_NEIGHBOR_WINDOW), 50))

    conn = _connect_readonly(db_path or _configured_db_path())
    try:
        book_row = conn.execute(
            """
            SELECT primary_source_id, primary_book_id
            FROM aggregate_book_tasks
            WHERE aggregate_book_id = ?
            """,
            (book_id,),
        ).fetchone()
        if book_row is None:
            raise LookupError("book_not_found")
        primary_source_id = str(book_row["primary_source_id"] or "").strip()
        if not primary_source_id:
            return {
                "readOnly": True,
                "bookId": book_id,
                "window": safe_window,
                "summary": {
                    "uniquePositions": 0,
                    "gapTargets": 0,
                    "conflictPositionsSkipped": 0,
                    "shortPreviewSkipped": 0,
                    "ambiguousTemplateAnchors": 0,
                    "ambiguousTemplateAnchorChapters": 0,
                    "uniqueAnchors": 0,
                    "thirdPartySnapshotsScanned": 0,
                    "thirdPartySnapshotsEligible": 0,
                    "snippetHitSnapshots": 0,
                    "multiTargetSnippetHits": 0,
                    "snippetHitsOutsideGap": 0,
                    "snippetHitsAtSamePosition": 0,
                    "targetsWithSnippetHit": 0,
                    "targetsWithAlignedCandidate": 0,
                    "bilateralCandidates": 0,
                    "bilateralTargets": 0,
                    "bilateralTwoSourceTargets": 0,
                },
                "targets": [],
                "warnings": [
                    {
                        "code": "missing_primary_source",
                        "message": "该书没有主源，无法建立官方片段锚点",
                    }
                ],
            }

        unique_tasks, conflicts = _load_tasks(conn, book_id)
        primary_book_ids = _primary_book_ids(conn, book_id, primary_source_id)
        official_anchors = _official_anchor_texts(
            conn, book_id, primary_source_id, primary_book_ids, unique_tasks
        )
        unique_snippets, short_skipped, ambiguous_snippets, ambiguous_anchors, anchor_count = (
            _unique_snippets(
                (index, text) for index, text in official_anchors.items()
            )
        )
        gap_targets = {
            index
            for index, task in unique_tasks.items()
            if not task.is_published() and task.manual_supplement == 0
        }
        enabled_third_party = _enabled_third_party_book_ids(
            conn, book_id, primary_source_id
        )
        hits, scan_stats = _scan_third_party_snapshots(
            conn,
            book_id,
            primary_source_id,
            enabled_third_party,
            unique_tasks,
            gap_targets,
            unique_snippets,
        )
        grouped, verify_stats = _verify_hits(hits, unique_tasks, official_anchors)
        bilateral = _apply_neighbor_support(grouped, window=safe_window)
        warnings = _collect_warnings(grouped, unique_tasks)
    finally:
        conn.close()

    targets: list[dict[str, Any]] = []
    for target_index in sorted(grouped):
        task = unique_tasks[target_index]
        candidates = grouped[target_index]
        targets.append(
            {
                "targetIndex": target_index,
                "title": task.title,
                "officialWordCount": task.source_word_count,
                "officialPreviewLength": len(
                    official_anchors.get(target_index, "").strip()
                ),
                "published": task.is_published(),
                "manualSupplement": bool(task.manual_supplement),
                "candidates": [candidate.to_dict() for candidate in candidates],
            }
        )

    summary: dict[str, Any] = {
        "uniquePositions": len(unique_tasks),
        "gapTargets": len(gap_targets),
        "conflictPositionsSkipped": conflicts,
        "shortPreviewSkipped": short_skipped,
        "ambiguousTemplateAnchors": ambiguous_snippets,
        "ambiguousTemplateAnchorChapters": ambiguous_anchors,
        "uniqueAnchors": len(unique_snippets),
        "officialAnchors": anchor_count,
        "targetsWithSnippetHit": len({hit.target_index for hit in hits}),
        "targetsWithAlignedCandidate": len(grouped),
        **scan_stats,
        **verify_stats,
        **bilateral,
    }
    return {
        "readOnly": True,
        "bookId": book_id,
        "window": safe_window,
        "summary": summary,
        "targets": targets,
        "warnings": warnings,
    }


# ---------------------------------------------------------------------------
# Historical recovery: read-only preview, bounded apply, exact rollback
# ---------------------------------------------------------------------------


def _sha256_payload(payload: Any) -> str:
    return hashlib.sha256(
        json.dumps(
            payload, ensure_ascii=False, sort_keys=True, default=str
        ).encode("utf-8")
    ).hexdigest()


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _now_text() -> str:
    return _utc_now().strftime("%Y-%m-%d %H:%M:%S")


def _recovery_task_row(
    conn: sqlite3.Connection, aggregate_book_id: str, target_index: int
) -> dict[str, Any] | None:
    row = conn.execute(
        """
        SELECT chapter_id, chapter_index, title, source_chapter_id, status,
               preview_only, content_length, content_file_path,
               fallback_source_id, COALESCE(processed_content, ''),
               COALESCE(error, ''), COALESCE(source_alignment_json, ''),
               COALESCE(manual_supplement, 0), COALESCE(source_word_count, 0),
               COALESCE(primary_source_chapter_url, '')
        FROM aggregate_chapter_tasks
        WHERE aggregate_book_id = ? AND chapter_index = ?
        ORDER BY
            CASE WHEN status IN ('processed', 'fallback') THEN 0 ELSE 1 END,
            chapter_id ASC
        LIMIT 1
        """,
        (aggregate_book_id, target_index),
    ).fetchone()
    if row is None:
        return None
    return {
        "chapterId": str(row[0] or ""),
        "chapterIndex": int(row[1] or 0),
        "title": str(row[2] or ""),
        "sourceChapterId": str(row[3] or ""),
        "status": str(row[4] or ""),
        "previewOnly": int(row[5] or 0),
        "contentLength": int(row[6] or 0),
        "contentFilePath": str(row[7] or ""),
        "fallbackSourceId": str(row[8] or ""),
        "processedContent": str(row[9] or ""),
        "error": str(row[10] or ""),
        "sourceAlignmentJson": str(row[11] or ""),
        "manualSupplement": int(row[12] or 0),
        "sourceWordCount": int(row[13] or 0),
        "primarySourceChapterUrl": str(row[14] or ""),
    }


def _read_file_text(path: str) -> str:
    text = str(path or "").strip()
    if not text:
        return ""
    try:
        return Path(text).read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return ""


def _recovery_before_hash(task: dict[str, Any], file_text: str) -> str:
    return _sha256_payload(
        {
            "chapterId": task["chapterId"],
            "chapterIndex": task["chapterIndex"],
            "status": task["status"],
            "previewOnly": task["previewOnly"],
            "contentLength": task["contentLength"],
            "contentFilePath": task["contentFilePath"],
            "sourceChapterId": task["sourceChapterId"],
            "fileHash": (
                hashlib.sha256(file_text.encode("utf-8")).hexdigest()
                if file_text
                else ""
            ),
        }
    )


def _snapshot_content(
    conn: sqlite3.Connection,
    *,
    aggregate_book_id: str,
    old_index: int,
    source_id: str,
    source_chapter_id: str,
) -> str:
    row = conn.execute(
        """
        SELECT source_chapter_id, clean_content
        FROM aggregate_source_snapshots
        WHERE aggregate_book_id = ? AND chapter_index = ? AND source_id = ?
        """,
        (aggregate_book_id, old_index, source_id),
    ).fetchone()
    if row is None:
        return ""
    stored_chapter_id = str(row[0] or "").strip()
    if stored_chapter_id and stored_chapter_id != str(source_chapter_id or ""):
        return ""
    return str(row[1] or "").strip()


def _candidate_family_map(
    candidates: list[dict[str, Any]],
    *,
    family_overrides: dict[str, str] | None = None,
    plugin_metadata: dict[str, dict[str, Any]] | None = None,
) -> dict[str, str]:
    """Resolve one independent family id per candidate source id."""
    from app.services import source_family

    host_families = source_family._shared_host_families(candidates)
    mapping: dict[str, str] = {}
    for item in candidates:
        source_id = str(item.get("sourceId") or "")
        if not source_id:
            continue
        mapping[source_id] = source_family.resolve_source_family_id(
            item,
            family_overrides=family_overrides,
            plugin_metadata=plugin_metadata,
            host_families=host_families,
        )
    return mapping


def _select_recovery_body(
    candidates: list[dict[str, Any]],
    *,
    family_overrides: dict[str, str] | None = None,
    plugin_metadata: dict[str, dict[str, Any]] | None = None,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """Pick the best body with at least one independent same-text peer.

    Two mirror domains that share one source family are a single vote even
    when their text is identical, and a pair must agree in both directions:
    an asymmetric match means one side is only a fragment.
    """
    families = _candidate_family_map(
        candidates,
        family_overrides=family_overrides,
        plugin_metadata=plugin_metadata,
    )
    ordered = sorted(
        candidates,
        key=lambda item: (
            -float(
                (item.get("alignment") or {}).get("previewSimilarity") or 0.0
            ),
            str(item.get("sourceId") or ""),
            int(item.get("oldIndex") or 0),
        ),
    )
    for candidate in ordered:
        candidate_source = str(candidate.get("sourceId") or "")
        candidate_family = families.get(candidate_source, f"source:{candidate_source}")
        peers: list[dict[str, Any]] = []
        for peer in ordered:
            if peer is candidate:
                continue
            peer_source = str(peer.get("sourceId") or "")
            if peer_source == candidate_source:
                continue
            peer_family = families.get(peer_source, f"source:{peer_source}")
            if peer_family == candidate_family:
                continue
            forward = cross_source_content_similarity(
                str(candidate.get("_content") or ""),
                str(peer.get("_content") or ""),
            )
            backward = cross_source_content_similarity(
                str(peer.get("_content") or ""),
                str(candidate.get("_content") or ""),
            )
            agreement = min(float(forward), float(backward))
            if agreement >= RECOVERY_PAIR_SIMILARITY_MIN:
                peers.append(
                    {
                        "sourceId": peer_source,
                        "sourceChapterId": str(peer.get("sourceChapterId") or ""),
                        "familyId": peer_family,
                        "similarity": round(agreement, 4),
                        "forwardSimilarity": round(float(forward), 4),
                        "reverseSimilarity": round(float(backward), 4),
                    }
                )
        if peers:
            return candidate, peers
    return None, []


def preview_cross_position_recovery(
    db_path: str | Path | None = None,
    aggregate_book_id: str = "",
    *,
    window: int = DEFAULT_NEIGHBOR_WINDOW,
    max_batch_size: int = MAX_RECOVERY_BATCH_SIZE,
    target_indexes: Iterable[int] | None = None,
    include_content: bool = False,
    family_overrides: dict[str, str] | None = None,
    plugin_metadata: dict[str, dict[str, Any]] | None = None,
    suspected_correlated_sources: set[str] | None = None,
) -> dict[str, Any]:
    """Return read-only recovery leads that satisfy every hard gate.

    The preview never writes: it opens the database read-only, reuses the
    diagnostic report, and adds only the checks that publication requires
    (target identity, manual protection, bilateral support, two-source text
    agreement). At most ``max_batch_size`` leads are returned; the rest are
    counted in ``summary.remainingEligibleCount``.
    """
    book_id = str(aggregate_book_id or "").strip()
    if not book_id:
        raise LookupError("book_not_found")
    batch_size = max(1, min(int(max_batch_size or MAX_RECOVERY_BATCH_SIZE), MAX_RECOVERY_BATCH_SIZE))
    requested: set[int] | None = None
    if target_indexes is not None:
        requested = {
            int(value)
            for value in target_indexes
            if str(value or "").strip().isdigit() and int(value) > 0
        }

    report = diagnose_book_cross_position(
        db_path or _configured_db_path(), book_id, window=window
    )
    suspected = {
        str(item) for item in (suspected_correlated_sources or set()) if str(item)
    }
    conn = _connect_readonly(db_path or _configured_db_path())
    eligible: list[dict[str, Any]] = []
    ineligible: list[dict[str, Any]] = []
    try:
        for target in report.get("targets", []):
            target_index = int(target.get("targetIndex") or 0)
            if requested is not None and target_index not in requested:
                continue
            task = _recovery_task_row(conn, book_id, target_index)
            if task is None:
                ineligible.append(
                    {
                        "targetIndex": target_index,
                        "title": str(target.get("title") or ""),
                        "reasons": ["missing_chapter_task"],
                    }
                )
                continue
            reasons: list[str] = []
            if bool(target.get("published")) or (
                task["previewOnly"] == 0
                and task["status"] in PUBLISHED_STATUSES
                and task["contentLength"] > 0
            ):
                reasons.append("target_already_published")
            if task["manualSupplement"] or bool(target.get("manualSupplement")):
                reasons.append("manual_supplement")
            source_chapter_id = str(task["sourceChapterId"] or "").strip()
            if not source_chapter_id:
                reasons.append("missing_primary_chapter_identity")
            elif is_synthetic_source_chapter_id(book_id, source_chapter_id):
                reasons.append("synthetic_primary_chapter_identity")

            candidates: list[dict[str, Any]] = []
            saw_old_published = False
            saw_bilateral = False
            saw_suspected_correlated = False
            for candidate in target.get("candidates", []):
                if str(candidate.get("sourceId") or "") in suspected:
                    saw_suspected_correlated = True
                    continue
                if bool(candidate.get("oldPositionPublished")):
                    saw_old_published = True
                    continue
                if not (candidate.get("neighborSupport") or {}).get("passed"):
                    continue
                saw_bilateral = True
                content = _snapshot_content(
                    conn,
                    aggregate_book_id=book_id,
                    old_index=int(candidate.get("oldIndex") or 0),
                    source_id=str(candidate.get("sourceId") or ""),
                    source_chapter_id=str(candidate.get("sourceChapterId") or ""),
                )
                if not content:
                    continue
                candidates.append({**candidate, "_content": content})
            if not candidates:
                if saw_old_published and not saw_bilateral:
                    reasons.append("old_position_published")
                elif not saw_bilateral:
                    reasons.append("neighbor_support_missing")
                elif saw_old_published:
                    reasons.append("old_position_published")
                else:
                    reasons.append("snapshot_missing")
                if saw_suspected_correlated:
                    reasons.append("suspected_correlated_source")
            distinct_sources = {
                str(item.get("sourceId") or "") for item in candidates
            }
            family_map = _candidate_family_map(
                candidates,
                family_overrides=family_overrides,
                plugin_metadata=plugin_metadata,
            )
            distinct_families = set(family_map.values())
            if len(distinct_sources) < 2:
                if candidates:
                    reasons.append("single_source_only")
                if saw_suspected_correlated:
                    reasons.append("suspected_correlated_source")
            elif len(distinct_families) < 2:
                # Several plugin ids that share one family are still one vote: a
                # mirror pair cannot prove an independent second opinion.
                reasons.append("insufficient_independent_families")
            selected, peers = (
                _select_recovery_body(
                    candidates,
                    family_overrides=family_overrides,
                    plugin_metadata=plugin_metadata,
                )
                if len(distinct_families) >= 2
                else (None, [])
            )
            if (
                len(distinct_families) >= 2
                and len(candidates) >= 2
                and selected is None
            ):
                reasons.append("no_cross_source_pair")
            if selected is None and not reasons:
                reasons.append("no_eligible_candidate")
            if reasons:
                ineligible.append(
                    {
                        "targetIndex": target_index,
                        "title": str(target.get("title") or task["title"]),
                        "chapterId": task["chapterId"],
                        "reasons": sorted(set(reasons)),
                    }
                )
                continue

            content = str(selected.get("_content") or "").strip()
            file_text = _read_file_text(task["contentFilePath"])
            item = {
                "targetIndex": target_index,
                "chapterId": task["chapterId"],
                "title": task["title"] or str(target.get("title") or ""),
                "primarySourceChapterId": source_chapter_id,
                "officialWordCount": task["sourceWordCount"],
                "officialPreviewLength": int(
                    target.get("officialPreviewLength") or 0
                ),
                "beforeHash": _recovery_before_hash(task, file_text),
                "afterHash": hashlib.sha256(content.encode("utf-8")).hexdigest(),
                "selectedSourceId": str(selected.get("sourceId") or ""),
                "selectedFamilyId": family_map.get(
                    str(selected.get("sourceId") or ""), ""
                ),
                "independentFamilyCount": len(
                    {family_map.get(str(selected.get("sourceId") or ""), "")}
                    | {str(peer.get("familyId") or "") for peer in peers}
                ),
                "selectedSourceBookId": str(selected.get("sourceBookId") or ""),
                "selectedSourceChapterId": str(
                    selected.get("sourceChapterId") or ""
                ),
                "selectedOldIndex": int(selected.get("oldIndex") or 0),
                "offset": int(selected.get("offset") or 0),
                "supportingSources": peers,
                "supportingSourceCount": len(
                    {str(peer["sourceId"]) for peer in peers}
                )
                + 1,
                "contentLength": len(content),
            }
            if include_content:
                item["selectedContent"] = content
            eligible.append(item)
    finally:
        conn.close()

    eligible.sort(key=lambda item: int(item["targetIndex"]))
    ineligible.sort(key=lambda item: int(item["targetIndex"]))
    handoff = eligible[:batch_size]
    remaining = max(0, len(eligible) - len(handoff))
    warnings = list(report.get("warnings") or [])
    if remaining:
        warnings.append(
            {
                "code": "batch_truncated",
                "message": f"另有 {remaining} 个合格目标未进入本批，请分批试写",
            }
        )
    return {
        "readOnly": True,
        "bookId": book_id,
        "window": int(report.get("window") or window),
        "maxBatchSize": batch_size,
        "summary": {
            "eligibleCount": len(eligible),
            "ineligibleCount": len(ineligible),
            "remainingEligibleCount": remaining,
            "maxBatchSize": batch_size,
            "reviewedTargets": len(eligible) + len(ineligible),
        },
        "eligibleItems": handoff,
        "ineligibleItems": ineligible,
        "warnings": warnings,
    }


def _index_entry_at(index_path: Path, chapter_index: int) -> dict[str, Any] | None:
    try:
        payload = json.loads(index_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    for item in payload.get("chapters") or []:
        if isinstance(item, dict) and int(item.get("index") or 0) == chapter_index:
            return dict(item)
    return None


def _restore_index_entry(
    storage: Any,
    index_path: Path,
    chapter_index: int,
    original_entry: dict[str, Any] | None,
) -> None:
    payload = storage._read_json(index_path) or {}
    chapters = [
        item
        for item in (payload.get("chapters") or [])
        if isinstance(item, dict) and int(item.get("index") or 0) != chapter_index
    ]
    if original_entry:
        chapters.append(dict(original_entry))
    chapters.sort(key=lambda item: int(item.get("index") or 0))
    payload["schemaVersion"] = payload.get("schemaVersion") or 2
    payload["chapters"] = chapters
    storage.atomic_write_json(index_path, payload)


def _parse_json_dict(raw: Any) -> dict[str, Any]:
    text = str(raw or "").strip()
    if not text:
        return {}
    try:
        value = json.loads(text)
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _expected_hash_for(
    expected_hashes: dict[str, Any] | None, item: dict[str, Any]
) -> dict[str, str] | None:
    if not expected_hashes:
        return None
    keys = (str(item.get("targetIndex")), str(item.get("chapterId")))
    for key in keys:
        if key and key in expected_hashes:
            raw = expected_hashes.get(key)
            if isinstance(raw, str):
                return {"beforeHash": raw, "afterHash": ""}
            if isinstance(raw, dict):
                return {
                    "beforeHash": str(raw.get("beforeHash") or ""),
                    "afterHash": str(raw.get("afterHash") or ""),
                }
    return None


def apply_cross_position_recovery(
    processor: Any,
    aggregate_book_id: str,
    *,
    target_indexes: Iterable[int],
    actor_user_id: str = "",
    actor_role: str = "admin",
    window: int = DEFAULT_NEIGHBOR_WINDOW,
    expected_hashes: dict[str, Any] | None = None,
    family_overrides: dict[str, str] | None = None,
    plugin_metadata: dict[str, dict[str, Any]] | None = None,
    suspected_correlated_sources: set[str] | None = None,
) -> dict[str, Any]:
    """Write back a bounded, re-verified batch of cross-position repairs.

    The old position is never touched: only the target chapter file is written,
    ``manual_supplement`` stays ``0``, and every applied item keeps a complete
    ``before`` snapshot for ``rollback_cross_position_batch``.
    """
    book_id = str(aggregate_book_id or "").strip()
    if not book_id:
        raise LookupError("book_not_found")
    ordered: list[int] = []
    for value in target_indexes or []:
        try:
            index = int(value)
        except (TypeError, ValueError):
            continue
        if index > 0 and index not in ordered:
            ordered.append(index)
    if not ordered:
        raise ValueError("empty_target_indexes")
    if len(ordered) > MAX_RECOVERY_BATCH_SIZE:
        raise ValueError("batch_size_exceeds_limit")

    preview = preview_cross_position_recovery(
        processor.db_path,
        book_id,
        window=window,
        max_batch_size=MAX_RECOVERY_BATCH_SIZE,
        target_indexes=ordered,
        include_content=True,
        family_overrides=family_overrides,
        plugin_metadata=plugin_metadata,
        suspected_correlated_sources=suspected_correlated_sources,
    )
    eligible_by_index = {
        int(item["targetIndex"]): item for item in preview["eligibleItems"]
    }
    ineligible_by_index = {
        int(item["targetIndex"]): item for item in preview["ineligibleItems"]
    }
    batch_id = f"cpr-{uuid.uuid4().hex[:16]}"
    applied: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    before_items: list[dict[str, Any]] = []
    after_items: list[dict[str, Any]] = []

    with processor._conn() as conn:
        book_row = conn.execute(
            """
            SELECT primary_source_id, name, author
            FROM aggregate_book_tasks
            WHERE aggregate_book_id = ?
            """,
            (book_id,),
        ).fetchone()
    if book_row is None:
        raise LookupError("book_not_found")
    primary_source_id = str(book_row[0] or "")
    book_name = str(book_row[1] or "")
    book_author = str(book_row[2] or "")
    storage = processor._shared_book_storage()
    index_path = storage.chapter_index_path(book_name=book_name, author=book_author)

    for target_index in ordered:
        item = eligible_by_index.get(target_index)
        if item is None:
            blocked = ineligible_by_index.get(target_index) or {}
            skipped.append(
                {
                    "targetIndex": target_index,
                    "reason": "not_eligible",
                    "reasons": list(blocked.get("reasons") or []),
                }
            )
            continue
        expected = _expected_hash_for(expected_hashes, item)
        if expected is not None:
            if expected["beforeHash"] and expected["beforeHash"] != item["beforeHash"]:
                skipped.append({"targetIndex": target_index, "reason": "hash_mismatch"})
                continue
            if expected["afterHash"] and expected["afterHash"] != item["afterHash"]:
                skipped.append({"targetIndex": target_index, "reason": "hash_mismatch"})
                continue
        content = str(item.get("selectedContent") or "").strip()
        if not content:
            skipped.append({"targetIndex": target_index, "reason": "snapshot_missing"})
            continue
        task = None
        with processor._conn() as conn:
            task = _recovery_task_row(conn, book_id, target_index)
        if task is None:
            skipped.append({"targetIndex": target_index, "reason": "missing_chapter_task"})
            continue
        file_text = _read_file_text(task["contentFilePath"])
        before_hash = _recovery_before_hash(task, file_text)
        if before_hash != item["beforeHash"]:
            skipped.append({"targetIndex": target_index, "reason": "hash_mismatch"})
            continue
        chapter_index_value = int(task["chapterIndex"] or target_index)
        before_index_entry = _index_entry_at(index_path, chapter_index_value)
        alignment_json = {
            "selectedContentSource": "cross_position_recovery",
            "alignmentPassed": True,
            "alignmentReason": "cross_position_history_repair",
            "primarySourceId": primary_source_id,
            "fallbackSourceId": item["selectedSourceId"],
            "crossPositionRecovery": {
                "batchId": batch_id,
                "oldIndex": item["selectedOldIndex"],
                "offset": item["offset"],
                "supportingSources": item["supportingSources"],
                "beforeHash": item["beforeHash"],
                "afterHash": item["afterHash"],
            },
        }
        write = processor._write_chapter_result(
            chapter_id=task["chapterId"],
            aggregate_book_id=book_id,
            title=task["title"] or item["title"],
            chapter_index=int(task["chapterIndex"] or target_index),
            status="fallback",
            content=content,
            alignment_json=alignment_json,
            fallback_source_id=item["selectedSourceId"],
            source_word_count=int(task["sourceWordCount"] or 0),
            primary_source_chapter_url=task["primarySourceChapterUrl"],
            preview_only=False,
            manual_meta=None,
            source_chapter_id=task["sourceChapterId"],
            expected_source_chapter_id=task["sourceChapterId"],
        )
        if not write.get("written"):
            skipped.append(
                {
                    "targetIndex": target_index,
                    "reason": "write_blocked",
                    "detail": str(write.get("reason") or ""),
                }
            )
            continue
        after_path = str(write.get("filePath") or "")
        with processor._conn() as conn:
            after_row = conn.execute(
                "SELECT content_file_path FROM aggregate_chapter_tasks WHERE chapter_id = ?",
                (task["chapterId"],),
            ).fetchone()
        if after_row is not None and str(after_row[0] or ""):
            after_path = str(after_row[0])
        before = {
            "targetIndex": target_index,
            "chapterId": task["chapterId"],
            "chapterIndex": int(task["chapterIndex"] or target_index),
            "title": task["title"],
            "status": task["status"],
            "previewOnly": task["previewOnly"],
            "contentLength": task["contentLength"],
            "contentFilePath": task["contentFilePath"],
            "fallbackSourceId": task["fallbackSourceId"],
            "processedContent": task["processedContent"],
            "error": task["error"],
            "sourceAlignmentJson": task["sourceAlignmentJson"],
            "sourceChapterId": task["sourceChapterId"],
            "manualSupplement": task["manualSupplement"],
            "sourceWordCount": task["sourceWordCount"],
            "primarySourceChapterUrl": task["primarySourceChapterUrl"],
            "fileExisted": bool(task["contentFilePath"] and file_text),
            "fileText": file_text,
            "indexEntry": before_index_entry,
            "beforeHash": before_hash,
        }
        after = {
            "targetIndex": target_index,
            "chapterId": task["chapterId"],
            "chapterIndex": int(task["chapterIndex"] or target_index),
            "status": "fallback",
            "previewOnly": 0,
            "contentLength": len(content),
            "contentFilePath": after_path,
            "fallbackSourceId": item["selectedSourceId"],
            "sourceChapterId": task["sourceChapterId"],
            "afterHash": hashlib.sha256(content.encode("utf-8")).hexdigest(),
        }
        before_items.append(before)
        after_items.append(after)
        applied.append(
            {
                "targetIndex": target_index,
                "chapterId": task["chapterId"],
                "title": task["title"],
                "selectedSourceId": item["selectedSourceId"],
                "contentLength": len(content),
                "contentFilePath": after_path,
            }
        )

    if applied:
        with processor._conn() as conn:
            conn.execute(
                """
                INSERT INTO aggregate_operation_logs
                    (aggregate_book_id, actor_user_id, actor_role,
                     operation_type, before_json, after_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    book_id,
                    actor_user_id,
                    actor_role,
                    OP_TYPE_RECOVERY,
                    json.dumps(
                        {"batchId": batch_id, "items": before_items},
                        ensure_ascii=False,
                    ),
                    json.dumps(
                        {"batchId": batch_id, "items": after_items},
                        ensure_ascii=False,
                    ),
                    _now_text(),
                ),
            )
            conn.commit()
    return {
        "batchId": batch_id if applied else "",
        "bookId": book_id,
        "appliedCount": len(applied),
        "skippedCount": len(skipped),
        "applied": applied,
        "skipped": skipped,
        "summary": preview["summary"],
    }


def rollback_cross_position_batch(
    processor: Any,
    aggregate_book_id: str,
    batch_id: str,
    *,
    actor_user_id: str = "",
    actor_role: str = "admin",
) -> dict[str, Any]:
    """Restore every item of one recovery batch, exactly and idempotently."""
    book_id = str(aggregate_book_id or "").strip()
    target_batch = str(batch_id or "").strip()
    if not book_id:
        raise LookupError("book_not_found")
    if not target_batch:
        raise LookupError("batch_not_found")
    with processor._conn() as conn:
        recovery_rows = conn.execute(
            """
            SELECT id, before_json, after_json
            FROM aggregate_operation_logs
            WHERE aggregate_book_id = ? AND operation_type = ?
            ORDER BY id DESC
            """,
            (book_id, OP_TYPE_RECOVERY),
        ).fetchall()
        rollback_rows = conn.execute(
            """
            SELECT id, before_json, after_json
            FROM aggregate_operation_logs
            WHERE aggregate_book_id = ? AND operation_type = ?
            ORDER BY id DESC
            """,
            (book_id, OP_TYPE_RECOVERY_ROLLBACK),
        ).fetchall()
    matched: tuple[Any, dict[str, Any]] | None = None
    for row in recovery_rows:
        after = _parse_json_dict(row[2])
        if str(after.get("batchId") or "") == target_batch:
            matched = (row, after)
            break
    if matched is None:
        raise LookupError("batch_not_found")
    for row in rollback_rows:
        after = _parse_json_dict(row[2])
        if str(after.get("batchId") or "") == target_batch:
            return {
                "batchId": target_batch,
                "bookId": book_id,
                "restoredCount": 0,
                "alreadyRolledBack": True,
            }

    before_payload = _parse_json_dict(matched[0][1])
    before_items = [
        item for item in (before_payload.get("items") or []) if isinstance(item, dict)
    ]
    if not before_items:
        raise LookupError("batch_not_found")
    with processor._conn() as conn:
        book_row = conn.execute(
            """
            SELECT name, author
            FROM aggregate_book_tasks
            WHERE aggregate_book_id = ?
            """,
            (book_id,),
        ).fetchone()
    if book_row is None:
        raise LookupError("book_not_found")
    book_name = str(book_row[0] or "")
    book_author = str(book_row[1] or "")
    storage = processor._shared_book_storage()
    index_path = storage.chapter_index_path(book_name=book_name, author=book_author)

    restored: list[dict[str, Any]] = []
    with processor._conn() as conn:
        for item in before_items:
            chapter_id = str(item.get("chapterId") or "")
            if not chapter_id:
                continue
            conn.execute(
                """
                UPDATE aggregate_chapter_tasks
                SET status = ?, preview_only = ?, content_length = ?,
                    content_file_path = ?, fallback_source_id = ?,
                    processed_content = ?, error = ?, source_alignment_json = ?,
                    updated_at = ?
                WHERE chapter_id = ? AND aggregate_book_id = ?
                """,
                (
                    str(item.get("status") or "pending"),
                    int(item.get("previewOnly") or 0),
                    int(item.get("contentLength") or 0),
                    str(item.get("contentFilePath") or ""),
                    str(item.get("fallbackSourceId") or ""),
                    str(item.get("processedContent") or ""),
                    str(item.get("error") or ""),
                    str(item.get("sourceAlignmentJson") or ""),
                    _now_text(),
                    chapter_id,
                    book_id,
                ),
            )
            restored.append(
                {
                    "targetIndex": int(item.get("targetIndex") or 0),
                    "chapterId": chapter_id,
                    "restoredStatus": str(item.get("status") or "pending"),
                }
            )
        conn.commit()

    for item in before_items:
        original_path = str(item.get("contentFilePath") or "")
        after_path = ""
        for after_item in (matched[1].get("items") or []):
            if isinstance(after_item, dict) and str(
                after_item.get("chapterId") or ""
            ) == str(item.get("chapterId") or ""):
                after_path = str(after_item.get("contentFilePath") or "")
                break
        if item.get("fileExisted") and original_path:
            path = Path(original_path)
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(str(item.get("fileText") or ""), encoding="utf-8")
            except OSError:
                pass
            if after_path and Path(after_path) != path:
                try:
                    replacement = Path(after_path)
                    if replacement.is_file():
                        replacement.unlink()
                except OSError:
                    pass
        elif after_path:
            path = Path(after_path)
            try:
                if path.is_file():
                    path.unlink()
            except OSError:
                pass
        _restore_index_entry(
            storage,
            index_path,
            int(item.get("chapterIndex") or 0),
            item.get("indexEntry")
            if isinstance(item.get("indexEntry"), dict)
            else None,
        )

    processor._refresh_shared_book_state(book_id)
    with processor._conn() as conn:
        conn.execute(
            """
            INSERT INTO aggregate_operation_logs
                (aggregate_book_id, actor_user_id, actor_role,
                 operation_type, before_json, after_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                book_id,
                actor_user_id,
                actor_role,
                OP_TYPE_RECOVERY_ROLLBACK,
                json.dumps(
                    {"batchId": target_batch, "restoredCount": len(restored)},
                    ensure_ascii=False,
                ),
                json.dumps(
                    {
                        "batchId": target_batch,
                        "restoredCount": len(restored),
                        "items": restored,
                    },
                    ensure_ascii=False,
                ),
                _now_text(),
            ),
        )
        conn.commit()
    return {
        "batchId": target_batch,
        "bookId": book_id,
        "restoredCount": len(restored),
        "alreadyRolledBack": False,
    }
