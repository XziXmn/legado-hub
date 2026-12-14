"""Local-only aggregation over already-captured inputs.

Contract (mirrors ``docs/architecture/aggregation-evolution-roadmap`` §5):

* This module never imports ``BookCatalog``/``Catalog``/``PluginScheduler`` or
  any HTTP client. Every input comes from SQLite plus chapter files that a
  previous capture already wrote.
* One decision uses one immutable input manifest. The manifest carries the main
  source body/preview, the accepted source versions, the mapping generation and
  the policy version; ordinary check timestamps are excluded from the
  fingerprint so a no-change scan never re-runs aggregation.
* A newer pending generation wins: a late result computed from an older
  manifest must not overwrite a newer one.
* A previously published full body is never demoted to a preview or emptied.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

from app.services.aggregate_alignment import (
    align_candidate_chapter,
    build_source_alignment_json,
    build_word_count_diagnostics,
    chapter_name_similarity,
    chapter_title_similarity,
    classify_source_content,
)
from app.services.aggregate_settings import (
    WORD_COUNT_TOLERANCE_LOWER,
    WORD_COUNT_TOLERANCE_UPPER,
)
from app.services.shared_book_storage import SharedBookStorage

POLICY_VERSION = "local-aggregation-v1"
FINGERPRINT_SCHEMA = "local-input-v1"
LOCAL_COMPARE_COUNT = 3

HISTORICAL_REVIEW_BUDGET_30M = 2
HISTORICAL_REVIEW_BUDGET_DAILY = 24
HISTORICAL_REVIEW_SOURCE_KEY = "__local_review__"
HISTORICAL_REVIEW_BOOK_KEY = "__global__"
HISTORICAL_REVIEW_WINDOWS = ("review_30m", "review_daily")

ACTION_PUBLISH_OFFICIAL = "publish_official"
ACTION_PUBLISH_CANDIDATE = "publish_candidate"
ACTION_PUBLISH_PREVIEW = "publish_preview"
ACTION_KEEP_EXISTING = "keep_existing"
ACTION_WAIT = "wait"
ACTION_SKIP = "skip"
ACTION_NOOP = "noop_unchanged"
ACTION_STALE = "stale_generation_rejected"


@dataclass(frozen=True)
class LocalSourceCandidate:
    """One captured source-side body available for a local decision."""

    source_id: str
    source_book_id: str
    source_chapter_id: str
    version_id: str
    title: str
    content: str
    content_hash: str
    raw_content_hash: str
    is_complete: bool
    quality_flag: str
    content_length: int
    observed_at: str
    origin: str


@dataclass
class LocalChapterManifest:
    """Immutable inputs for one target chapter decision."""

    aggregate_book_id: str
    target_chapter_id: str
    chapter_index: int
    target_title: str
    primary_source_id: str
    primary_source_chapter_id: str = ""
    book_name: str = ""
    book_author: str = ""
    official_word_count: int = 0
    official_preview: str = ""
    official_full_content: str = ""
    official_classification: str = ""
    official_content_hash: str = ""
    mapping_generation: int = 1
    policy_version: str = POLICY_VERSION
    current_publish_version: int = 0
    current_published_hash: str = ""
    current_preview_only: bool = False
    manual_protected: bool = False
    position_conflict: bool = False
    candidates: tuple[LocalSourceCandidate, ...] = ()
    cross_target_conflicts: tuple[str, ...] = ()
    pending_generation: int = 0
    processed_generation: int = 0
    binding_anchor_versions: tuple[str, ...] = ()
    missing_reasons: tuple[str, ...] = ()
    input_fingerprint: str = ""

    def candidate_identity(self) -> list[tuple[str, ...]]:
        return sorted(
            (
                candidate.source_id,
                candidate.source_book_id,
                candidate.source_chapter_id,
                candidate.version_id,
                candidate.content_hash,
                "1" if candidate.is_complete else "0",
                candidate.quality_flag,
            )
            for candidate in self.candidates
        )


@dataclass
class LocalAggregationDecision:
    """Outcome of one manifest evaluation (no writes, no network)."""

    action: str
    reason: str = ""
    selected_source_id: str = ""
    selected_source_chapter_id: str = ""
    selected_version_id: str = ""
    content: str = ""
    final_content_hash: str = ""
    preview_only: bool = False
    status: str = ""
    alignment_json: dict[str, Any] = field(default_factory=dict)
    input_fingerprint: str = ""
    captured_generation: int = 0
    diagnostics: dict[str, Any] = field(default_factory=dict)
    selected_candidate: dict[str, Any] | None = None
    accepted_candidates: list[dict[str, Any]] = field(default_factory=list)
    consensus: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "reason": self.reason,
            "selectedSourceId": self.selected_source_id,
            "selectedSourceChapterId": self.selected_source_chapter_id,
            "selectedVersionId": self.selected_version_id,
            "contentLength": len(self.content or ""),
            "finalContentHash": self.final_content_hash,
            "previewOnly": self.preview_only,
            "status": self.status,
            "inputFingerprint": self.input_fingerprint,
            "capturedGeneration": self.captured_generation,
            "diagnostics": self.diagnostics,
        }


def _sha256_text(value: str) -> str:
    return hashlib.sha256((value or "").encode("utf-8")).hexdigest()


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _format_time(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _parse_time(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M:%S.%f"):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _parse_book_settings(raw: Any) -> dict[str, Any]:
    text = str(raw or "").strip()
    if not text:
        return {}
    try:
        value = json.loads(text)
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def compute_input_fingerprint(
    *,
    target_chapter_id: str,
    primary_source_id: str,
    official_word_count: int,
    official_content_hash: str,
    official_classification: str,
    mapping_generation: int,
    policy_version: str,
    candidates: Iterable[tuple[str, ...]],
) -> str:
    """Deterministic fingerprint of the *decision inputs*, not of the clock."""
    payload = {
        "schema": FINGERPRINT_SCHEMA,
        "target": str(target_chapter_id or ""),
        "primary": str(primary_source_id or ""),
        "wordCount": int(official_word_count or 0),
        "officialHash": str(official_content_hash or ""),
        "officialClass": str(official_classification or ""),
        "mappingGeneration": int(mapping_generation or 0),
        "policyVersion": str(policy_version or ""),
        "candidates": [list(item) for item in candidates],
    }
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()


def word_count_gate(content: str, official_word_count: int) -> dict[str, Any]:
    """Same 90%–120% gate as ``AggregateProcessor._validate_word_count``.

    Kept local and side-effect free so ``decide`` stays a pure function.
    """
    result: dict[str, Any] = {
        "passed": True,
        "actual": 0,
        "expected": int(official_word_count or 0),
        "ratio": 0.0,
        "lowerBound": WORD_COUNT_TOLERANCE_LOWER,
        "upperBound": WORD_COUNT_TOLERANCE_UPPER,
    }
    expected = int(official_word_count or 0)
    if expected <= 0:
        result["wordCountDiagnostics"] = build_word_count_diagnostics(
            content, official_word_count=0
        )
        return result
    actual = len((content or "").replace("\n", "").replace(" ", "").replace("\r", ""))
    ratio = actual / expected
    passed = WORD_COUNT_TOLERANCE_LOWER <= ratio <= WORD_COUNT_TOLERANCE_UPPER
    result.update(
        {
            "actual": actual,
            "ratio": round(ratio, 4),
            "passed": passed,
        }
    )
    result["wordCountDiagnostics"] = build_word_count_diagnostics(
        content,
        official_word_count=expected,
        reject_gate="" if passed else "word_count_out_of_tolerance",
    )
    return result


class LocalAggregator:
    """Read local inputs, decide, optionally publish — never fetch."""

    def __init__(
        self,
        processor: Any,
        *,
        storage: SharedBookStorage | None = None,
        storage_root: str | Path | None = None,
    ) -> None:
        self.processor = processor
        self._storage = storage
        self._storage_root = Path(storage_root) if storage_root is not None else None

    # ------------------------------------------------------------------
    # Connections / storage
    # ------------------------------------------------------------------

    def _conn(self) -> sqlite3.Connection:
        return self.processor._conn()

    @property
    def db_path(self) -> Path:
        return Path(getattr(self.processor, "db_path", "") or "")

    @property
    def storage(self) -> SharedBookStorage:
        if self._storage is None:
            root = self._storage_root
            if root is None:
                root = self.db_path.parent / "library"
            self._storage = SharedBookStorage(root=root)
        return self._storage

    def _book_dir(self, manifest: LocalChapterManifest) -> Path | None:
        if not manifest.book_name:
            return None
        return self.storage.shared_book_dir(
            book_name=manifest.book_name,
            author=manifest.book_author or "",
        )

    def _index_entry(self, manifest: LocalChapterManifest) -> dict[str, Any]:
        book_dir = self._book_dir(manifest)
        if book_dir is None:
            return {}
        path = book_dir / "chapter_index.json"
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        chapters = payload.get("chapters") if isinstance(payload, dict) else None
        if not isinstance(chapters, list):
            return {}
        for entry in chapters:
            if not isinstance(entry, dict):
                continue
            try:
                if int(entry.get("index") or 0) == int(manifest.chapter_index or 0):
                    return entry
            except (TypeError, ValueError):
                continue
        return {}

    def _resolve_local_path(self, manifest: LocalChapterManifest, raw: str) -> Path | None:
        text = str(raw or "").strip()
        if not text:
            return None
        path = Path(text)
        if path.is_absolute():
            return path
        book_dir = self._book_dir(manifest)
        if book_dir is None:
            return None
        return book_dir / path

    def _read_version_body(
        self, manifest: LocalChapterManifest, path_text: str, expected_hash: str
    ) -> str:
        path = self._resolve_local_path(manifest, path_text)
        if path is None or not path.is_file():
            return ""
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            return ""
        expected = str(expected_hash or "").strip().lower()
        if expected and _sha256_text(text) != expected:
            return ""
        return text

    def _published_file_hash(self, manifest: LocalChapterManifest) -> str:
        """Hash the file the current index actually points at."""
        entry = self._index_entry(manifest)
        file_name = str((entry or {}).get("file") or "").strip()
        if not file_name:
            return ""
        path = self._resolve_local_path(manifest, file_name)
        if path is None or not path.is_file():
            return ""
        try:
            return hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError:
            return ""

    # ------------------------------------------------------------------
    # Manifest
    # ------------------------------------------------------------------

    def _load_chapter_row(
        self, conn: sqlite3.Connection, aggregate_book_id: str, target_chapter_id: str
    ) -> dict[str, Any] | None:
        row = conn.execute(
            """
            SELECT chapter_id, chapter_index, title, status, source_word_count,
                   preview_only, manual_supplement, content_file_path,
                   policy_version, source_chapter_id, fallback_source_id
            FROM aggregate_chapter_tasks
            WHERE aggregate_book_id = ?
              AND (chapter_id = ? OR (? = '' AND chapter_index > 0))
            ORDER BY CASE WHEN chapter_id = ? THEN 0 ELSE 1 END, chapter_index ASC
            LIMIT 1
            """,
            (aggregate_book_id, target_chapter_id, target_chapter_id, target_chapter_id),
        ).fetchone()
        if row is None:
            return None
        return {
            "chapterId": str(row[0] or ""),
            "chapterIndex": int(row[1] or 0),
            "title": str(row[2] or ""),
            "status": str(row[3] or ""),
            "sourceWordCount": int(row[4] or 0),
            "previewOnly": bool(row[5]),
            "manualSupplement": bool(row[6]),
            "contentFilePath": str(row[7] or ""),
            "policyVersion": int(row[8] or 1),
            "sourceChapterId": str(row[9] or ""),
            "fallbackSourceId": str(row[10] or ""),
        }

    def _enabled_sources(
        self, conn: sqlite3.Connection, aggregate_book_id: str
    ) -> dict[str, str]:
        rows = conn.execute(
            """
            SELECT source_id, source_book_id
            FROM aggregate_book_sources
            WHERE aggregate_book_id = ? AND enabled = 1
            ORDER BY CASE role WHEN 'primary' THEN 0 ELSE 1 END, source_id ASC
            """,
            (aggregate_book_id,),
        ).fetchall()
        return {str(row[0] or ""): str(row[1] or "") for row in rows if str(row[0] or "")}

    def _mapping_generation(
        self, conn: sqlite3.Connection, aggregate_book_id: str
    ) -> int:
        row = conn.execute(
            """
            SELECT MAX(mapping_generation) FROM source_sync_states
            WHERE aggregate_book_id = ?
            """,
            (aggregate_book_id,),
        ).fetchone()
        return max(1, int((row or (0,))[0] or 1))

    def _bindings(
        self, conn: sqlite3.Connection, aggregate_book_id: str, target_chapter_id: str
    ) -> list[dict[str, Any]]:
        rows = conn.execute(
            """
            SELECT target_chapter_id, source_id, source_book_id, source_chapter_id,
                   source_version_id, pending_generation, processed_generation,
                   status, anchor_version, policy_version, match_basis, confidence,
                   reject_reason
            FROM target_chapter_bindings
            WHERE aggregate_book_id = ? AND target_chapter_id = ?
            ORDER BY source_id ASC
            """,
            (aggregate_book_id, target_chapter_id),
        ).fetchall()
        return [
            {
                "targetChapterId": str(row[0] or ""),
                "sourceId": str(row[1] or ""),
                "sourceBookId": str(row[2] or ""),
                "sourceChapterId": str(row[3] or ""),
                "sourceVersionId": str(row[4] or ""),
                "pendingGeneration": int(row[5] or 0),
                "processedGeneration": int(row[6] or 0),
                "status": str(row[7] or ""),
                "anchorVersion": str(row[8] or ""),
                "policyVersion": str(row[9] or ""),
                "matchBasis": str(row[10] or ""),
                "confidence": float(row[11] or 0.0),
                "rejectReason": str(row[12] or ""),
            }
            for row in rows
        ]

    def _version_row(
        self,
        conn: sqlite3.Connection,
        *,
        aggregate_book_id: str,
        version_id: str,
        source_id: str,
        source_book_id: str,
        source_chapter_id: str,
    ) -> dict[str, Any] | None:
        if version_id:
            row = conn.execute(
                """
                SELECT version_id, source_book_id, source_chapter_id, content_path,
                       raw_content_hash, is_complete, quality_flag, content_length,
                       last_seen_at, first_seen_at
                FROM source_chapter_versions
                WHERE aggregate_book_id = ? AND source_id = ? AND version_id = ?
                LIMIT 1
                """,
                (aggregate_book_id, source_id, version_id),
            ).fetchone()
        else:
            row = conn.execute(
                """
                SELECT version_id, source_book_id, source_chapter_id, content_path,
                       raw_content_hash, is_complete, quality_flag, content_length,
                       last_seen_at, first_seen_at
                FROM source_chapter_versions
                WHERE aggregate_book_id = ? AND source_id = ?
                  AND source_book_id = ? AND source_chapter_id = ?
                ORDER BY is_complete DESC, last_seen_at DESC
                LIMIT 1
                """,
                (aggregate_book_id, source_id, source_book_id, source_chapter_id),
            ).fetchone()
        if row is None:
            return None
        return {
            "versionId": str(row[0] or ""),
            "sourceBookId": str(row[1] or ""),
            "sourceChapterId": str(row[2] or ""),
            "contentPath": str(row[3] or ""),
            "rawContentHash": str(row[4] or ""),
            "isComplete": bool(row[5]),
            "qualityFlag": str(row[6] or ""),
            "contentLength": int(row[7] or 0),
            "observedAt": str(row[8] or row[9] or ""),
        }

    def _snapshot_rows(
        self, conn: sqlite3.Connection, aggregate_book_id: str, chapter_index: int
    ) -> list[dict[str, Any]]:
        rows = conn.execute(
            """
            SELECT source_id, source_book_id, source_chapter_id, title,
                   clean_content, raw_content, classification
            FROM aggregate_source_snapshots
            WHERE aggregate_book_id = ? AND chapter_index = ?
            ORDER BY source_id ASC
            """,
            (aggregate_book_id, chapter_index),
        ).fetchall()
        return [
            {
                "sourceId": str(row[0] or ""),
                "sourceBookId": str(row[1] or ""),
                "sourceChapterId": str(row[2] or ""),
                "title": str(row[3] or ""),
                "content": str(row[4] or row[5] or ""),
                "classification": str(row[6] or ""),
            }
            for row in rows
        ]

    def _cross_target_conflicts(
        self, conn: sqlite3.Connection, aggregate_book_id: str
    ) -> set[str]:
        rows = conn.execute(
            """
            SELECT source_id, source_book_id, source_chapter_id,
                   COUNT(DISTINCT target_chapter_id) AS targets
            FROM target_chapter_bindings
            WHERE aggregate_book_id = ?
              AND status NOT IN ('rejected', 'abandoned')
            GROUP BY source_id, source_book_id, source_chapter_id
            HAVING COUNT(DISTINCT target_chapter_id) > 1
            """,
            (aggregate_book_id,),
        ).fetchall()
        return {
            "|".join((str(row[0] or ""), str(row[1] or ""), str(row[2] or "")))
            for row in rows
        }

    def build_manifest(
        self, aggregate_book_id: str, target_chapter_id: str = ""
    ) -> LocalChapterManifest:
        conn = self._conn()
        try:
            book = conn.execute(
                """
                SELECT name, author, primary_source_id, status
                FROM aggregate_book_tasks WHERE aggregate_book_id = ?
                """,
                (aggregate_book_id,),
            ).fetchone()
            if book is None:
                raise ValueError("book_not_found")
            chapter = self._load_chapter_row(conn, aggregate_book_id, target_chapter_id)
            if chapter is None:
                raise ValueError("chapter_not_found")
            target_id = chapter["chapterId"]
            enabled = self._enabled_sources(conn, aggregate_book_id)
            generation = self._mapping_generation(conn, aggregate_book_id)
            bindings = self._bindings(conn, aggregate_book_id, target_id)
            # Load every binding's version row inside the open connection: the
            # manifest is assembled after the connection is closed.
            binding_versions: list[dict[str, Any] | None] = []
            for binding in bindings:
                if not binding["sourceId"] or binding["sourceId"] not in enabled:
                    binding_versions.append(None)
                    continue
                binding_versions.append(
                    self._version_row(
                        conn,
                        aggregate_book_id=aggregate_book_id,
                        version_id=binding["sourceVersionId"],
                        source_id=binding["sourceId"],
                        source_book_id=binding["sourceBookId"]
                        or enabled.get(binding["sourceId"], ""),
                        source_chapter_id=binding["sourceChapterId"],
                    )
                )
            snapshots = self._snapshot_rows(conn, aggregate_book_id, chapter["chapterIndex"])
            conflict_count = conn.execute(
                """
                SELECT COUNT(*) FROM aggregate_chapter_tasks
                WHERE aggregate_book_id = ? AND chapter_index = ?
                """,
                (aggregate_book_id, chapter["chapterIndex"]),
            ).fetchone()
            conflicts = self._cross_target_conflicts(conn, aggregate_book_id)
        finally:
            try:
                conn.close()
            except sqlite3.Error:  # pragma: no cover - best-effort close
                pass

        book_name = str(book[0] or "")
        book_author = str(book[1] or "")
        primary_source_id = str(book[2] or "")
        manifest = LocalChapterManifest(
            aggregate_book_id=aggregate_book_id,
            target_chapter_id=target_id,
            chapter_index=chapter["chapterIndex"],
            target_title=chapter["title"],
            primary_source_id=primary_source_id,
            primary_source_chapter_id=chapter["sourceChapterId"],
            book_name=book_name,
            book_author=book_author,
            official_word_count=chapter["sourceWordCount"],
            mapping_generation=generation,
            policy_version=POLICY_VERSION,
            manual_protected=chapter["manualSupplement"],
            position_conflict=int((conflict_count or (0,))[0] or 0) > 1,
            cross_target_conflicts=tuple(sorted(conflicts)),
            pending_generation=max(
                [int(item["pendingGeneration"] or 0) for item in bindings] or [0]
            ),
            processed_generation=max(
                [int(item["processedGeneration"] or 0) for item in bindings] or [0]
            ),
            binding_anchor_versions=tuple(
                sorted({item["anchorVersion"] for item in bindings if item["anchorVersion"]})
            ),
        )

        # ---- main-source anchor -------------------------------------
        official_snapshot = next(
            (
                row
                for row in snapshots
                if row["sourceId"] == primary_source_id and row["content"].strip()
            ),
            None,
        )
        if official_snapshot is not None:
            official_content = official_snapshot["content"].strip()
            classification = official_snapshot["classification"] or str(
                classify_source_content(
                    official_content,
                    source_id=primary_source_id,
                    source_word_count=manifest.official_word_count,
                ).get("classification", "")
            )
            manifest.official_classification = classification
            manifest.official_content_hash = _sha256_text(official_content)
            if classification == "full":
                manifest.official_full_content = official_content
            else:
                manifest.official_preview = official_content
        else:
            # A main-source binding can still carry the body the collector saved.
            # A VIP preview is stored with is_complete=0, so completeness must not
            # decide whether it counts as the official anchor.
            primary_index = next(
                (
                    index
                    for index, item in enumerate(bindings)
                    if item["sourceId"] == primary_source_id
                    and item["sourceChapterId"]
                    and binding_versions[index] is not None
                ),
                None,
            )
            if primary_index is not None:
                version = binding_versions[primary_index] or {}
                body = self._read_version_body(
                    manifest,
                    str(version.get("contentPath") or ""),
                    str(version.get("rawContentHash") or ""),
                ).strip()
                if body:
                    classification = str(
                        classify_source_content(
                            body,
                            source_id=primary_source_id,
                            source_word_count=manifest.official_word_count,
                        ).get("classification", "")
                    )
                    manifest.official_classification = classification
                    manifest.official_content_hash = _sha256_text(body)
                    if classification == "full":
                        manifest.official_full_content = body
                    else:
                        manifest.official_preview = body
            if not manifest.official_content_hash:
                manifest.missing_reasons = tuple(
                    [*manifest.missing_reasons, "official_anchor_missing"]
                )

        # ---- candidate versions -------------------------------------
        collected: dict[tuple[str, str, str], LocalSourceCandidate] = {}
        for index, binding in enumerate(bindings):
            source_id = binding["sourceId"]
            if not source_id or source_id == primary_source_id:
                continue
            if source_id not in enabled:
                continue
            if binding["matchBasis"] == "local_anchor":
                continue
            version = binding_versions[index]
            if version is None or not version["sourceChapterId"]:
                continue
            body = self._read_version_body(
                manifest, version["contentPath"], version["rawContentHash"]
            ).strip()
            if not body:
                continue
            if binding["status"] == "rejected":
                continue
            candidate = LocalSourceCandidate(
                source_id=source_id,
                source_book_id=version["sourceBookId"] or enabled.get(source_id, ""),
                source_chapter_id=version["sourceChapterId"],
                version_id=version["versionId"],
                title=binding.get("matchBasis") or manifest.target_title,
                content=body,
                content_hash=_sha256_text(body),
                raw_content_hash=version["rawContentHash"],
                is_complete=bool(version["isComplete"]),
                quality_flag=version["qualityFlag"],
                content_length=len(body),
                observed_at=version["observedAt"],
                origin="local_version",
            )
            collected[
                (candidate.source_id, candidate.source_chapter_id, candidate.content_hash)
            ] = candidate

        # Compatibility layer: snapshots captured before the version store.
        for row in snapshots:
            source_id = row["sourceId"]
            if not source_id or source_id == primary_source_id:
                continue
            if source_id not in enabled:
                continue
            expected_book = enabled.get(source_id, "")
            if expected_book and row["sourceBookId"] and row["sourceBookId"] != expected_book:
                continue
            body = row["content"].strip()
            if not body:
                continue
            classification = row["classification"] or str(
                classify_source_content(
                    body,
                    source_id=source_id,
                    source_word_count=manifest.official_word_count,
                ).get("classification", "")
            )
            candidate = LocalSourceCandidate(
                source_id=source_id,
                source_book_id=row["sourceBookId"] or expected_book,
                source_chapter_id=row["sourceChapterId"],
                version_id="",
                title=row["title"] or manifest.target_title,
                content=body,
                content_hash=_sha256_text(body),
                raw_content_hash="",
                is_complete=classification == "full",
                quality_flag=classification or "unknown",
                content_length=len(body),
                observed_at="",
                origin="local_snapshot",
            )
            key = (candidate.source_id, candidate.source_chapter_id, candidate.content_hash)
            existing = collected.get(key)
            if existing is None or (existing.origin != "local_version"):
                collected[key] = candidate

        manifest.candidates = tuple(
            sorted(
                collected.values(),
                key=lambda item: (
                    item.source_id,
                    item.source_chapter_id,
                    item.content_hash,
                ),
            )
        )
        manifest.input_fingerprint = compute_input_fingerprint(
            target_chapter_id=manifest.target_chapter_id,
            primary_source_id=manifest.primary_source_id,
            official_word_count=manifest.official_word_count,
            official_content_hash=manifest.official_content_hash,
            official_classification=manifest.official_classification,
            mapping_generation=manifest.mapping_generation,
            policy_version=manifest.policy_version,
            candidates=manifest.candidate_identity(),
        )

        # ---- current publication ------------------------------------
        entry = self._index_entry(manifest)
        if entry:
            manifest.current_publish_version = int(entry.get("publishVersion") or 0)
            manifest.current_published_hash = str(entry.get("finalContentHash") or "")
            manifest.current_preview_only = bool(entry.get("previewOnly"))
        if not manifest.current_published_hash:
            manifest.current_published_hash = self._published_file_hash(manifest)
        if not entry:
            manifest.current_preview_only = bool(chapter["previewOnly"])
        return manifest

    # ------------------------------------------------------------------
    # Decision (pure)
    # ------------------------------------------------------------------

    @staticmethod
    def _call_with_supported_kwargs(fn: Any, *args: Any, **kwargs: Any) -> Any:
        """Forward only the keyword arguments the (possibly stubbed) callable takes."""
        try:
            params = inspect.signature(fn).parameters
        except (TypeError, ValueError):
            params = {}
        accepts_extra = any(
            param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values()
        )
        if accepts_extra:
            return fn(*args, **kwargs)
        filtered = {key: value for key, value in kwargs.items() if key in params}
        return fn(*args, **filtered)

    def _primary_is_official(
        self,
        primary_source_id: str,
        override: bool | None = None,
    ) -> bool:
        """Return whether the target's main source is an official plugin.

        A caller-supplied ``override`` wins. Otherwise the processor's metadata
        cache is consulted; an unknown plugin is treated as official so a
        missing preview can never be silently replaced from history.
        """
        if override is not None:
            return bool(override)
        source_id = str(primary_source_id or "")
        if not source_id:
            return True
        checker = getattr(self.processor, "_is_official_source", None)
        if callable(checker):
            try:
                if bool(checker(source_id)):
                    return True
            except Exception:
                pass
        flags = getattr(self.processor, "_official_source_flags", None)
        if isinstance(flags, dict) and source_id in flags:
            return bool(flags[source_id])
        return True

    def decide(
        self,
        manifest: LocalChapterManifest,
        *,
        candidate_limit: int = 0,
        family_overrides: dict[str, str] | None = None,
        suspected_correlated_sources: set[str] | None = None,
        primary_is_official: bool | None = None,
    ) -> LocalAggregationDecision:
        diagnostics: dict[str, Any] = {
            "candidateCount": len(manifest.candidates),
            "acceptedCount": 0,
            "mappingGeneration": manifest.mapping_generation,
            "policyVersion": manifest.policy_version,
            "positionConflict": manifest.position_conflict,
            "manualProtected": manifest.manual_protected,
            "missingReasons": list(manifest.missing_reasons),
            "purificationDeferred": True,
            "candidateLimit": max(0, int(candidate_limit or 0)),
        }
        common = {
            "input_fingerprint": manifest.input_fingerprint,
            "captured_generation": manifest.pending_generation,
            "diagnostics": diagnostics,
        }
        if manifest.manual_protected:
            return LocalAggregationDecision(
                action=ACTION_SKIP, reason="manual_protected", **common
            )
        if manifest.position_conflict:
            return LocalAggregationDecision(
                action=ACTION_SKIP, reason="position_conflict", **common
            )
        if manifest.official_full_content:
            content = manifest.official_full_content
            return LocalAggregationDecision(
                action=ACTION_PUBLISH_OFFICIAL,
                reason="official_full_body",
                selected_source_id=manifest.primary_source_id,
                content=content,
                final_content_hash=_sha256_text(content),
                preview_only=False,
                status="processed",
                alignment_json=build_source_alignment_json(
                    selected_content_source="official",
                    alignment_passed=True,
                    alignment_reason="official_full_body",
                    primary_source_id=manifest.primary_source_id,
                ),
                **common,
            )

        # Without any main-source anchor there is nothing to align against, so a
        # third-party body must never be promoted over an empty chapter.
        if not manifest.official_preview and not manifest.official_word_count:
            diagnostics["anchorMissing"] = True
            if manifest.current_published_hash and not manifest.current_preview_only:
                return LocalAggregationDecision(
                    action=ACTION_KEEP_EXISTING,
                    reason="preserve_existing_full",
                    **common,
                )
            return LocalAggregationDecision(
                action=ACTION_WAIT, reason="official_anchor_missing", **common
            )

        # A main-source chapter that only reports a word count is not an anchor:
        # no character-level evidence exists to align a historical snapshot
        # against, so the body must not be promoted on length alone.
        if (
            not manifest.official_preview
            and int(manifest.official_word_count or 0) > 0
            and self._primary_is_official(
                manifest.primary_source_id, primary_is_official
            )
        ):
            diagnostics["officialPreviewMissing"] = True
            if manifest.current_published_hash and not manifest.current_preview_only:
                return LocalAggregationDecision(
                    action=ACTION_KEEP_EXISTING,
                    reason="preserve_existing_full",
                    **common,
                )
            return LocalAggregationDecision(
                action=ACTION_WAIT,
                reason="official_preview_missing",
                **common,
            )

        accepted: list[dict[str, Any]] = []
        candidate_word_counts: list[dict[str, Any]] = []
        for candidate in manifest.candidates:
            identity = "|".join(
                (
                    candidate.source_id,
                    candidate.source_book_id,
                    candidate.source_chapter_id,
                )
            )
            if identity in manifest.cross_target_conflicts:
                continue
            if not candidate.is_complete:
                continue
            cls_result = classify_source_content(
                candidate.content,
                source_id=candidate.source_id,
                source_word_count=manifest.official_word_count,
            )
            classification = str(cls_result.get("classification", "") or "")
            gate: dict[str, Any] = {}
            if classification != "full":
                if len(candidate_word_counts) < 20:
                    candidate_word_counts.append(
                        {
                            "sourceId": candidate.source_id,
                            "rejectGate": "classification_not_full",
                            "classification": classification,
                            "wordCountDiagnostics": cls_result.get(
                                "wordCountDiagnostics"
                            )
                            or build_word_count_diagnostics(
                                candidate.content,
                                official_word_count=manifest.official_word_count,
                                reject_gate="classification_not_full",
                            ),
                        }
                    )
                continue
            if manifest.official_word_count:
                gate = word_count_gate(candidate.content, manifest.official_word_count)
                if not gate.get("passed"):
                    if len(candidate_word_counts) < 20:
                        candidate_word_counts.append(
                            {
                                "sourceId": candidate.source_id,
                                "rejectGate": "word_count_out_of_tolerance",
                                "wordCountDiagnostics": gate.get(
                                    "wordCountDiagnostics"
                                ),
                            }
                        )
                    continue
            if len(candidate_word_counts) < 20:
                candidate_word_counts.append(
                    {
                        "sourceId": candidate.source_id,
                        "rejectGate": "",
                        "wordCountDiagnostics": gate.get("wordCountDiagnostics")
                        or cls_result.get("wordCountDiagnostics")
                        or build_word_count_diagnostics(
                            candidate.content,
                            official_word_count=manifest.official_word_count,
                        ),
                    }
                )
            if manifest.official_preview and len(candidate.content) <= len(
                manifest.official_preview
            ):
                continue
            aligned = (
                align_candidate_chapter(
                    official_preview=manifest.official_preview,
                    candidate_title=candidate.title or manifest.target_title,
                    candidate_content=candidate.content,
                    expected_title=manifest.target_title,
                )
                if manifest.official_preview
                else {
                    "alignmentPassed": True,
                    "alignmentReason": "no_official_preview",
                }
            )
            if not aligned.get("alignmentPassed"):
                continue
            accepted.append(
                {
                    "source_id": candidate.source_id,
                    "source_chapter_id": candidate.source_chapter_id,
                    "source_book_id": candidate.source_book_id,
                    "captured_at": candidate.observed_at,
                    "version_id": candidate.version_id,
                    "content": candidate.content,
                    "word_count_diagnostics": gate.get("wordCountDiagnostics")
                    or cls_result.get("wordCountDiagnostics"),
                    "alignment_json": build_source_alignment_json(
                        selected_content_source="candidate",
                        official_content_length=len(manifest.official_preview),
                        candidate_content_length=len(candidate.content),
                        title_similarity=float(
                            aligned.get("titleSimilarity", 0.0) or 0.0
                        ),
                        preview_similarity=float(
                            aligned.get("previewSimilarity", 0.0) or 0.0
                        ),
                        head_preview_similarity=float(
                            aligned.get("headPreviewSimilarity", 0.0) or 0.0
                        ),
                        alignment_passed=True,
                        alignment_reason=str(aligned.get("alignmentReason", "") or ""),
                        candidate_source_id=candidate.source_id,
                        primary_source_id=manifest.primary_source_id,
                    ),
                }
            )
        diagnostics["acceptedCount"] = len(accepted)
        diagnostics["candidateWordCountDiagnostics"] = candidate_word_counts
        limit = max(0, int(candidate_limit or 0))
        # The limit only narrows the consensus comparison. Every captured
        # candidate is still evaluated and reported, so a qualifying eighth
        # mirror is visible in diagnostics instead of being silently dropped.
        compared = accepted[:limit] if limit > 0 else accepted
        diagnostics["comparedCount"] = len(compared)
        diagnostics["singleSourceCap"] = limit == 1
        diagnostics["candidateLimitApplied"] = bool(limit > 0 and limit < len(accepted))

        if not accepted:
            if manifest.current_published_hash and not manifest.current_preview_only:
                return LocalAggregationDecision(
                    action=ACTION_KEEP_EXISTING,
                    reason="preserve_existing_full",
                    **common,
                )
            if manifest.official_preview:
                content = manifest.official_preview
                return LocalAggregationDecision(
                    action=ACTION_PUBLISH_PREVIEW,
                    reason="official_preview_fallback",
                    selected_source_id=manifest.primary_source_id,
                    content=content,
                    final_content_hash=_sha256_text(content),
                    preview_only=True,
                    status="fallback",
                    alignment_json=build_source_alignment_json(
                        selected_content_source="preview_fallback",
                        official_content_length=len(content),
                        alignment_passed=False,
                        alignment_reason="official_preview_saved",
                        primary_source_id=manifest.primary_source_id,
                    ),
                    **common,
                )
            return LocalAggregationDecision(
                action=ACTION_WAIT, reason="awaiting_local_inputs", **common
            )

        selected, consensus = self._call_with_supported_kwargs(
            self.processor._select_consistent_candidate,
            compared,
            allow_degraded=len(compared) in (1, 2),
            family_overrides=family_overrides,
            suspected_correlated_sources=suspected_correlated_sources,
        )
        diagnostics["multiSourceConsensusClaimed"] = bool(
            len(compared) >= 2 and consensus
        )
        family_meta = next(
            (item for item in consensus if item.get("cliqueStatus")), {}
        )
        active_families = int(
            family_meta.get("activeFamilyCount")
            or len(
                [
                    item
                    for item in consensus
                    if item.get("sentenceOrderStatus") != "rejected_order_mismatch"
                ]
            )
        )
        clique_size = int(family_meta.get("cliqueSize") or 0)
        diagnostics.update(
            {
                "independentFamilyCount": active_families,
                "cliqueStatus": str(family_meta.get("cliqueStatus") or ""),
                "cliqueSize": clique_size,
                "collapsedMirrorCount": int(
                    family_meta.get("collapsedMirrorCount") or 0
                ),
                "twoSourceConflict": bool(
                    len(compared) >= 2 and active_families == 2 and clique_size < 2
                ),
            }
        )
        if suspected_correlated_sources:
            diagnostics["suspectedCorrelatedSources"] = sorted(
                str(item) for item in suspected_correlated_sources
            )
        if selected is not None and len(compared) >= LOCAL_COMPARE_COUNT:
            stable = self.processor._has_stable_candidate_consensus(
                consensus,
                candidate_count=len(compared),
                # Three accepted sources must agree unanimously (a sentence-order
                # outlier drops out of the active set first), exactly like the
                # live candidate path. Only an expanded set uses strict majority.
                require_unanimous=len(compared) == LOCAL_COMPARE_COUNT,
            )
            diagnostics["stableConsensus"] = bool(stable)
            if not stable:
                selected = None
                diagnostics["rejectedReason"] = "no_stable_majority"
        if selected is None:
            if manifest.current_published_hash and not manifest.current_preview_only:
                return LocalAggregationDecision(
                    action=ACTION_KEEP_EXISTING,
                    reason="preserve_existing_full",
                    accepted_candidates=accepted,
                    consensus=consensus,
                    **common,
                )
            if manifest.official_preview:
                content = manifest.official_preview
                return LocalAggregationDecision(
                    action=ACTION_PUBLISH_PREVIEW,
                    reason="no_supported_candidate",
                    selected_source_id=manifest.primary_source_id,
                    content=content,
                    final_content_hash=_sha256_text(content),
                    preview_only=True,
                    status="fallback",
                    alignment_json=build_source_alignment_json(
                        selected_content_source="preview_fallback",
                        official_content_length=len(content),
                        alignment_passed=False,
                        alignment_reason="no_supported_candidate",
                        primary_source_id=manifest.primary_source_id,
                    ),
                    accepted_candidates=accepted,
                    consensus=consensus,
                    **common,
                )
            return LocalAggregationDecision(
                action=ACTION_WAIT,
                reason="no_supported_candidate",
                accepted_candidates=accepted,
                consensus=consensus,
                **common,
            )

        content = str(selected.get("content", "") or "")
        alignment_json = dict(selected.get("alignment_json") or {})
        deletion_check = getattr(
            self.processor, "_deletion_supported_by_families", None
        )
        majority_deletion_allowed = (
            bool(deletion_check(consensus)) if callable(deletion_check) else False
        )
        selected_word_counts = selected.get("word_count_diagnostics")
        if isinstance(selected_word_counts, dict) and selected_word_counts:
            diagnostics["wordCountDiagnostics"] = selected_word_counts
        alignment_json.update(
            {
                "crossSourceConsensus": consensus,
                "crossSourceConsensusMode": (
                    "single_source"
                    if len(compared) == 1
                    else "two_source"
                    if len(compared) == 2
                    else "multi_source"
                ),
                "crossSourceAcceptedCount": len(accepted),
                "crossSourceComparedCount": len(compared),
                "sourceCandidateLimit": limit,
                "singleSourceCap": limit == 1,
                "majorityDeletionAllowed": majority_deletion_allowed,
                "independentFamilyCount": diagnostics.get(
                    "independentFamilyCount", 0
                ),
                "cliqueStatus": diagnostics.get("cliqueStatus", ""),
                "cliqueSize": diagnostics.get("cliqueSize", 0),
                "collapsedMirrorCount": diagnostics.get("collapsedMirrorCount", 0),
            }
        )
        if isinstance(selected_word_counts, dict) and selected_word_counts:
            alignment_json["wordCountDiagnostics"] = selected_word_counts
        return LocalAggregationDecision(
            action=ACTION_PUBLISH_CANDIDATE,
            reason="supported_candidate",
            selected_source_id=str(selected.get("source_id", "") or ""),
            selected_source_chapter_id=str(selected.get("source_chapter_id", "") or ""),
            selected_version_id=str(selected.get("version_id", "") or ""),
            content=content,
            final_content_hash=_sha256_text(content),
            preview_only=False,
            status="fallback",
            alignment_json=alignment_json,
            selected_candidate=dict(selected),
            accepted_candidates=accepted,
            consensus=consensus,
            **common,
        )

    # ------------------------------------------------------------------
    # Publish
    # ------------------------------------------------------------------

    def _already_processed(self, manifest: LocalChapterManifest) -> bool:
        if not manifest.binding_anchor_versions:
            return False
        expected = f"fp:{manifest.input_fingerprint}"
        if any(item != expected for item in manifest.binding_anchor_versions):
            return False
        if manifest.processed_generation < manifest.pending_generation:
            return False
        return bool(manifest.current_published_hash)

    def _latest_pending_generation(
        self, aggregate_book_id: str, target_chapter_id: str
    ) -> int:
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT MAX(pending_generation) FROM target_chapter_bindings
                WHERE aggregate_book_id = ? AND target_chapter_id = ?
                """,
                (aggregate_book_id, target_chapter_id),
            ).fetchone()
        return int((row or (0,))[0] or 0)

    def _mark_processed(
        self,
        manifest: LocalChapterManifest,
        *,
        status: str,
        reject_reason: str = "",
        selected_source_id: str = "",
    ) -> None:
        anchor = f"fp:{manifest.input_fingerprint}"
        with self._conn() as conn:
            cursor = conn.execute(
                """
                UPDATE target_chapter_bindings
                SET processed_generation = ?,
                    anchor_version = ?,
                    policy_version = ?,
                    status = ?,
                    reject_reason = ?,
                    updated_at = datetime('now')
                WHERE aggregate_book_id = ? AND target_chapter_id = ?
                """,
                (
                    int(manifest.pending_generation or 0),
                    anchor,
                    manifest.policy_version,
                    status,
                    reject_reason,
                    manifest.aggregate_book_id,
                    manifest.target_chapter_id,
                ),
            )
            if int(cursor.rowcount or 0) == 0:
                # A chapter fed only by snapshots or the main source has no binding
                # row; persist an anchor row so a re-run can no-op on this fingerprint.
                conn.execute(
                    """
                    INSERT INTO target_chapter_bindings (
                        aggregate_book_id, target_chapter_id, source_id, source_book_id,
                        source_chapter_id, source_version_id, anchor_version, match_basis,
                        confidence, policy_version, pending_generation, processed_generation,
                        status, reject_reason, updated_at
                    ) VALUES (?, ?, ?, '', ?, '', ?, 'local_anchor', 1.0, ?, ?, ?, ?, ?, datetime('now'))
                    ON CONFLICT(
                        aggregate_book_id, target_chapter_id, source_id,
                        source_book_id, source_chapter_id
                    ) DO UPDATE SET
                        processed_generation = excluded.processed_generation,
                        anchor_version = excluded.anchor_version,
                        policy_version = excluded.policy_version,
                        status = excluded.status,
                        reject_reason = excluded.reject_reason,
                        updated_at = datetime('now')
                    """,
                    (
                        manifest.aggregate_book_id,
                        manifest.target_chapter_id,
                        selected_source_id or manifest.primary_source_id or "__local__",
                        manifest.primary_source_chapter_id or manifest.target_chapter_id,
                        anchor,
                        manifest.policy_version,
                        int(manifest.pending_generation or 0),
                        int(manifest.pending_generation or 0),
                        status,
                        reject_reason,
                    ),
                )
            conn.commit()

    async def _publish(
        self,
        manifest: LocalChapterManifest,
        decision: LocalAggregationDecision,
        *,
        use_versioned_publication: bool,
        lease: Any,
    ) -> dict[str, Any]:
        chapter_for_strip = {
            "sourceChapterId": decision.selected_source_chapter_id
            or manifest.primary_source_chapter_id
            or manifest.target_chapter_id,
            "chapterId": manifest.target_chapter_id,
            "title": manifest.target_title,
        }
        if decision.action == ACTION_PUBLISH_CANDIDATE:
            family_map_fn = getattr(
                self.processor, "_family_map_from_consensus", None
            )
            consensus = list(decision.consensus or [])
            if callable(family_map_fn):
                family_map = family_map_fn(consensus)
            else:
                family_map = {
                    str(item.get("sourceId") or ""): str(item.get("familyId") or "")
                    for item in consensus
                    if item.get("sourceId") and item.get("familyId")
                }
            suspected = set(
                (decision.diagnostics or {}).get("suspectedCorrelatedSources") or []
            )
            purified = self._call_with_supported_kwargs(
                self.processor._apply_line_consensus_purification,
                selected_candidate=dict(decision.selected_candidate or {}),
                accepted_candidates=list(decision.accepted_candidates),
                consensus=consensus,
                official_preview=manifest.official_preview,
                official_word_count=manifest.official_word_count,
                primary_source_id=manifest.primary_source_id,
                chapter_title=manifest.target_title,
                family_map=family_map or None,
                suspected_correlated_sources=suspected or None,
            )
            content = str(purified.get("content", "") or decision.content)
            alignment_json = dict(purified.get("alignment_json") or decision.alignment_json)
            chapter_for_strip["sourceChapterId"] = (
                decision.selected_source_chapter_id
                or manifest.primary_source_chapter_id
                or manifest.target_chapter_id
            )
        else:
            content = decision.content
            alignment_json = dict(decision.alignment_json)

        strip = await self.processor._strip_embedded_author_say(
            catalog=None,
            chapter=chapter_for_strip,
            content=content,
            aggregate_book_id=manifest.aggregate_book_id,
            chapter_index=manifest.chapter_index,
            allow_remote=False,
        )
        content = str(strip.get("content", content) or content)
        if strip.get("stripped"):
            alignment_json = {
                **alignment_json,
                "authorSayStripped": True,
                "authorSayRemovedChars": int(strip.get("removedChars", 0) or 0),
            }

        write = self.processor._write_chapter_result(
            chapter_id=manifest.target_chapter_id,
            aggregate_book_id=manifest.aggregate_book_id,
            title=manifest.target_title,
            chapter_index=manifest.chapter_index,
            status=decision.status or "processed",
            content=content,
            alignment_json=alignment_json,
            fallback_source_id=decision.selected_source_id
            if decision.action == ACTION_PUBLISH_CANDIDATE
            else "",
            source_word_count=manifest.official_word_count,
            preview_only=decision.preview_only,
            source_chapter_id=manifest.primary_source_chapter_id,
            expected_source_chapter_id=manifest.primary_source_chapter_id,
            use_versioned_publication=use_versioned_publication,
            lease=lease,
        )
        return {
            "written": bool((write or {}).get("written", True)),
            "publishResult": write,
            "finalContentHash": _sha256_text(content),
        }

    def _effective_candidate_limit(
        self, aggregate_book_id: str, explicit: int | None
    ) -> int:
        if explicit is not None:
            return max(0, int(explicit or 0))
        try:
            settings = self.processor._book_workflow_settings(aggregate_book_id) or {}
            return max(0, int(settings.get("sourceCandidateLimit", 0) or 0))
        except Exception:
            return 0

    def _invoke_decide(
        self,
        manifest: LocalChapterManifest,
        *,
        candidate_limit: int = 0,
    ) -> LocalAggregationDecision:
        """Call ``decide`` with the optional ``candidate_limit`` hint.

        The keyword is passed only when the (possibly monkeypatched) callable
        accepts it, so wrappers written against the original two-argument
        contract keep working.
        """
        decide_fn = self.decide
        try:
            params = inspect.signature(decide_fn).parameters
        except (TypeError, ValueError):
            params = {}
        accepts_limit = "candidate_limit" in params or any(
            param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values()
        )
        if accepts_limit:
            return decide_fn(manifest, candidate_limit=candidate_limit)
        return decide_fn(manifest)

    async def aggregate_chapter(
        self,
        aggregate_book_id: str,
        target_chapter_id: str = "",
        *,
        apply_publish: bool = True,
        use_versioned_publication: bool = False,
        lease: Any = None,
        candidate_limit: int | None = None,
    ) -> dict[str, Any]:
        manifest = self.build_manifest(aggregate_book_id, target_chapter_id)
        if self._already_processed(manifest):
            return {
                "chapterId": manifest.target_chapter_id,
                "chapterIndex": manifest.chapter_index,
                "applied": False,
                "decision": LocalAggregationDecision(
                    action=ACTION_NOOP,
                    reason="unchanged_inputs",
                    input_fingerprint=manifest.input_fingerprint,
                    captured_generation=manifest.pending_generation,
                ).to_dict(),
            }
        effective_limit = self._effective_candidate_limit(
            aggregate_book_id, candidate_limit
        )
        decision = self._invoke_decide(
            manifest,
            candidate_limit=effective_limit,
        )
        result: dict[str, Any] = {
            "chapterId": manifest.target_chapter_id,
            "chapterIndex": manifest.chapter_index,
            "applied": False,
            "decision": decision.to_dict(),
        }
        if not apply_publish or decision.action in {
            ACTION_SKIP,
            ACTION_WAIT,
            ACTION_KEEP_EXISTING,
        }:
            return result
        if decision.action == ACTION_NOOP:
            return result

        latest_pending = self._latest_pending_generation(
            aggregate_book_id, manifest.target_chapter_id
        )
        if latest_pending > int(manifest.pending_generation or 0):
            result["decision"] = LocalAggregationDecision(
                action=ACTION_STALE,
                reason="newer_pending_generation",
                input_fingerprint=manifest.input_fingerprint,
                captured_generation=manifest.pending_generation,
                diagnostics={
                    "latestPendingGeneration": latest_pending,
                },
            ).to_dict()
            result["applied"] = False
            return result

        published = await self._publish(
            manifest,
            decision,
            use_versioned_publication=use_versioned_publication,
            lease=lease,
        )
        result.update(published)
        result["applied"] = bool(published.get("written"))
        if result["applied"]:
            self._mark_processed(
                manifest,
                status="published" if not decision.preview_only else "published_preview",
                selected_source_id=decision.selected_source_id,
            )
        return result

    async def aggregate_book(
        self,
        aggregate_book_id: str,
        chapter_ids: list[str] | None = None,
        *,
        apply_publish: bool = True,
        use_versioned_publication: bool = False,
        lease: Any = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        if chapter_ids:
            targets = [str(item) for item in chapter_ids if str(item)]
        else:
            with self._conn() as conn:
                rows = conn.execute(
                    """
                    SELECT chapter_id FROM aggregate_chapter_tasks
                    WHERE aggregate_book_id = ? AND chapter_index > 0
                    ORDER BY chapter_index ASC
                    """,
                    (aggregate_book_id,),
                ).fetchall()
            targets = [str(row[0] or "") for row in rows if str(row[0] or "")]
        if limit is not None and limit > 0:
            targets = targets[: int(limit)]

        details: list[dict[str, Any]] = []
        errors: list[dict[str, str]] = []
        counts: dict[str, int] = {}
        for target in targets:
            try:
                detail = await self.aggregate_chapter(
                    aggregate_book_id,
                    target,
                    apply_publish=apply_publish,
                    use_versioned_publication=use_versioned_publication,
                    lease=lease,
                )
            except Exception as exc:  # one bad chapter must not abort the book
                errors.append({"chapterId": target, "error": str(exc) or exc.__class__.__name__})
                continue
            action = str((detail.get("decision") or {}).get("action") or "")
            counts[action] = counts.get(action, 0) + 1
            details.append(detail)
        return {
            "bookId": aggregate_book_id,
            "readOnly": not apply_publish,
            "chapterCount": len(targets),
            "processedCount": len(details),
            "counts": counts,
            "details": details,
            "errors": errors,
        }

    # ------------------------------------------------------------------
    # Historical review budget
    # ------------------------------------------------------------------

    @staticmethod
    def _review_budget_windows(
        now: datetime, budget_30m: int, budget_daily: int
    ) -> list[tuple[str, str, int]]:
        bucket = now.replace(minute=(now.minute // 30) * 30, second=0, microsecond=0)
        return [
            (
                "review_30m",
                bucket.strftime("%Y-%m-%d %H:%M:%S"),
                max(0, int(budget_30m or 0)),
            ),
            ("review_daily", now.strftime("%Y-%m-%d"), max(0, int(budget_daily or 0))),
        ]

    @staticmethod
    def _review_budget_usage(
        conn: sqlite3.Connection, windows: list[tuple[str, str, int]]
    ) -> dict[str, int]:
        usage: dict[str, int] = {}
        for window_type, window_key, _limit in windows:
            row = conn.execute(
                """
                SELECT request_count FROM collector_budget_usage
                WHERE aggregate_book_id = ? AND source_id = ?
                  AND window_type = ? AND window_key = ?
                """,
                (
                    HISTORICAL_REVIEW_BOOK_KEY,
                    HISTORICAL_REVIEW_SOURCE_KEY,
                    window_type,
                    window_key,
                ),
            ).fetchone()
            usage[window_type] = int((row or (0,))[0] or 0)
        return usage

    @staticmethod
    def _review_budget_remaining(
        windows: list[tuple[str, str, int]], usage: dict[str, int]
    ) -> dict[str, int]:
        return {
            window_type: max(0, limit - int(usage.get(window_type, 0) or 0))
            for window_type, _window_key, limit in windows
        }

    def consume_historical_review_budget(
        self,
        *,
        now: datetime | None = None,
        budget_30m: int = HISTORICAL_REVIEW_BUDGET_30M,
        budget_daily: int = HISTORICAL_REVIEW_BUDGET_DAILY,
    ) -> dict[str, Any]:
        """Persist one historical-review unit, or report which window is full.

        The counters live in ``collector_budget_usage`` so a process restart or a
        new ``LocalAggregator`` instance continues the same budget.
        """
        current = now or _utc_now()
        windows = self._review_budget_windows(current, budget_30m, budget_daily)
        with self._conn() as conn:
            usage = self._review_budget_usage(conn, windows)
            for window_type, _window_key, limit in windows:
                if limit <= 0:
                    return {
                        "allowed": False,
                        "reason": "review_budget_disabled",
                        "windowType": window_type,
                        "remaining": self._review_budget_remaining(windows, usage),
                    }
                if usage.get(window_type, 0) >= limit:
                    return {
                        "allowed": False,
                        "reason": "review_budget_exhausted",
                        "windowType": window_type,
                        "remaining": self._review_budget_remaining(windows, usage),
                    }
            stamp = _format_time(current)
            for window_type, window_key, _limit in windows:
                conn.execute(
                    """
                    INSERT INTO collector_budget_usage
                        (aggregate_book_id, source_id, window_type, window_key,
                         request_count, updated_at)
                    VALUES (?, ?, ?, ?, 1, ?)
                    ON CONFLICT(aggregate_book_id, source_id, window_type, window_key)
                    DO UPDATE SET request_count = request_count + 1,
                                  updated_at = excluded.updated_at
                    """,
                    (
                        HISTORICAL_REVIEW_BOOK_KEY,
                        HISTORICAL_REVIEW_SOURCE_KEY,
                        window_type,
                        window_key,
                        stamp,
                    ),
                )
            conn.commit()
            usage = self._review_budget_usage(conn, windows)
        return {
            "allowed": True,
            "reason": "",
            "windowType": "",
            "remaining": self._review_budget_remaining(windows, usage),
        }

    async def run_historical_review_batch(
        self,
        aggregate_book_id: str,
        *,
        now: datetime | None = None,
        budget_30m: int = HISTORICAL_REVIEW_BUDGET_30M,
        budget_daily: int = HISTORICAL_REVIEW_BUDGET_DAILY,
        apply_publish: bool = True,
        max_items: int | None = None,
        use_versioned_publication: bool = False,
        lease: Any = None,
    ) -> dict[str, Any]:
        """Review already-captured bodies for unresolved targets, bounded by a budget."""
        current = now or _utc_now()
        book_id = str(aggregate_book_id or "").strip()
        base: dict[str, Any] = {
            "bookId": book_id,
            "readOnly": not apply_publish,
            "reviewedCount": 0,
            "appliedCount": 0,
            "targetCount": 0,
            "counts": {},
            "details": [],
            "errors": [],
            "stoppedReason": "",
        }
        if not book_id:
            return {**base, "stoppedReason": "missing_book_id"}
        with self._conn() as conn:
            book = conn.execute(
                """
                SELECT status, book_status, settings_json
                FROM aggregate_book_tasks
                WHERE aggregate_book_id = ?
                """,
                (book_id,),
            ).fetchone()
        if book is None:
            return {**base, "stoppedReason": "book_not_found"}
        status = str(book[0] or "").strip().lower()
        if status != "active":
            return {**base, "stoppedReason": "book_inactive"}
        book_status = str(book[1] or "").strip().lower()
        settings = _parse_book_settings(book[2])
        deadline = _parse_time(settings.get("completionReviewDeadlineAt", ""))
        completion_window = {
            "bookStatus": book_status,
            "freezeAt": str(settings.get("completionReviewFreezeAt") or ""),
            "deadlineAt": str(settings.get("completionReviewDeadlineAt") or ""),
            "expired": bool(deadline is not None and current >= deadline),
        }
        if book_status == "completed" and deadline is not None and current >= deadline:
            return {
                **base,
                "stoppedReason": "completion_window_expired",
                "completionWindow": completion_window,
            }
        frozen_ids: set[str] = set()
        if book_status == "completed":
            raw_frozen = settings.get("completionFrozenChapterIds")
            if isinstance(raw_frozen, list):
                frozen_ids = {str(item) for item in raw_frozen if str(item)}

        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT t.chapter_id
                FROM aggregate_chapter_tasks t
                WHERE t.aggregate_book_id = ? AND t.chapter_index > 0
                  AND COALESCE(t.manual_supplement, 0) = 0
                  AND (
                      NOT (
                          t.status IN ('processed', 'fallback')
                          AND COALESCE(t.preview_only, 0) = 0
                          AND COALESCE(t.content_length, 0) > 0
                      )
                      OR EXISTS (
                          SELECT 1 FROM target_chapter_bindings b
                          WHERE b.aggregate_book_id = t.aggregate_book_id
                            AND b.target_chapter_id = t.chapter_id
                            AND COALESCE(b.pending_generation, 0)
                                > COALESCE(b.processed_generation, 0)
                      )
                  )
                ORDER BY
                    CASE WHEN EXISTS (
                        SELECT 1 FROM target_chapter_bindings b
                        WHERE b.aggregate_book_id = t.aggregate_book_id
                          AND b.target_chapter_id = t.chapter_id
                          AND b.source_id <> '__local__'
                          AND COALESCE(b.pending_generation, 0)
                              > COALESCE(b.processed_generation, 0)
                    ) THEN 0 ELSE 1 END,
                    t.chapter_index ASC
                """,
                (book_id,),
            ).fetchall()
        targets = [str(row[0] or "") for row in rows if str(row[0] or "")]
        if frozen_ids:
            targets = [item for item in targets if item in frozen_ids]
        if max_items is not None and max_items > 0:
            targets = targets[: int(max_items)]
        base["targetCount"] = len(targets)
        if not targets:
            return {
                **base,
                "stoppedReason": "no_review_targets",
                "completionWindow": completion_window,
            }

        details: list[dict[str, Any]] = []
        errors: list[dict[str, str]] = []
        counts: dict[str, int] = {}
        attempted = 0
        applied = 0
        budget_exhausted = False
        for target in targets:
            budget = self.consume_historical_review_budget(
                now=current, budget_30m=budget_30m, budget_daily=budget_daily
            )
            if not budget.get("allowed"):
                budget_exhausted = True
                break
            attempted += 1
            try:
                detail = await self.aggregate_chapter(
                    book_id,
                    target,
                    apply_publish=apply_publish,
                    use_versioned_publication=use_versioned_publication,
                    lease=lease,
                )
            except Exception as exc:  # one bad chapter must not abort the batch
                errors.append(
                    {"chapterId": target, "error": str(exc) or exc.__class__.__name__}
                )
                continue
            action = str((detail.get("decision") or {}).get("action") or "")
            counts[action] = counts.get(action, 0) + 1
            if detail.get("applied"):
                applied += 1
            details.append(detail)

        windows = self._review_budget_windows(current, budget_30m, budget_daily)
        with self._conn() as conn:
            usage = self._review_budget_usage(conn, windows)
        return {
            **base,
            "reviewedCount": len(details),
            "appliedCount": applied,
            "counts": counts,
            "details": details,
            "errors": errors,
            "stoppedReason": (
                "review_budget_exhausted"
                if budget_exhausted
                else ("completed_with_errors" if errors else "completed")
            ),
            "completionWindow": completion_window,
            "budget": {
                "limit30m": max(0, int(budget_30m or 0)),
                "limitDaily": max(0, int(budget_daily or 0)),
                "attempted": attempted,
                "remaining": self._review_budget_remaining(windows, usage),
            },
        }
