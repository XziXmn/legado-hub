"""File-backed shared-book storage helpers."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import uuid
from pathlib import Path
from typing import Any

from app.config import DATA_DIR

RESERVED_WINDOWS_NAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}

TRACE_BEGIN = "LEGADOHUB_TRACE_BEGIN"
TRACE_END = "LEGADOHUB_TRACE_END"
CHAPTER_STATUS_PROCESSED = {"proofread_complete", "supplemented", "readable", "suspect", "fetched"}
CHAPTER_STATUS_READABLE = {"proofread_complete", "supplemented", "readable", "suspect"}
CHAPTER_STATUS_PREVIEW = {"fetched"}
CHAPTER_STATUS_FAILED = {"failed"}


def _safe_segment(value: str, *, max_length: int = 96) -> str:
    normalized = str(value or "").strip().strip(".")
    normalized = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", normalized)
    normalized = re.sub(r"\s+", " ", normalized).strip()
    if not normalized:
        normalized = "unknown"
    if normalized.upper() in RESERVED_WINDOWS_NAMES:
        normalized = f"{normalized}_"
    return normalized[:max_length].rstrip(" .") or "unknown"


def _book_folder_name(book_name: str, author: str) -> str:
    safe_name = _safe_segment(book_name or "unknown-book", max_length=80)
    safe_author = _safe_segment(author or "", max_length=40)
    if safe_author:
        return f"{safe_name}_{safe_author}"
    return safe_name


def _chapter_file_name(chapter_index: int, title: str) -> str:
    safe_title = _safe_segment(title or "untitled-chapter", max_length=120)
    return f"{chapter_index:04d}-{safe_title}.md"


class SharedBookStorage:
    """Resolve shared-book paths and perform atomic file writes."""

    def __init__(self, root: Path | None = None):
        self.root = Path(root) if root is not None else DATA_DIR / "library"
        self.private_root = self.root.parent / "library_private"

    def shared_book_dir(self, *, book_name: str, author: str) -> Path:
        return self.root / _book_folder_name(book_name, author)

    def metadata_path(self, *, book_name: str, author: str) -> Path:
        return self.shared_book_dir(book_name=book_name, author=author) / "metadata.json"

    def chapter_index_path(self, *, book_name: str, author: str) -> Path:
        return self.shared_book_dir(book_name=book_name, author=author) / "chapter_index.json"

    def chapters_dir(self, *, book_name: str, author: str) -> Path:
        return self.shared_book_dir(book_name=book_name, author=author) / "chapters"

    def source_snapshots_dir(self, *, book_name: str, author: str, source_id: str) -> Path:
        return (
            self.shared_book_dir(book_name=book_name, author=author)
            / "sources"
            / _safe_segment(source_id or "unknown-source", max_length=96)
            / "chapters"
        )

    def source_snapshot_path(
        self,
        *,
        book_name: str,
        author: str,
        source_id: str,
        chapter_index: int,
    ) -> Path:
        return self.source_snapshots_dir(
            book_name=book_name,
            author=author,
            source_id=source_id,
        ) / f"{chapter_index:06d}.json"

    def source_snapshot_manifest_path(self, *, book_name: str, author: str, source_id: str) -> Path:
        return self.source_snapshots_dir(
            book_name=book_name,
            author=author,
            source_id=source_id,
        ).parent / "manifest.json"

    def chapter_markdown_path(self, *, book_name: str, author: str, chapter_index: int, title: str) -> Path:
        return self.chapters_dir(book_name=book_name, author=author) / _chapter_file_name(chapter_index, title)

    def runtime_dir(self, *, book_name: str, author: str) -> Path:
        return self.private_root / _book_folder_name(book_name, author) / "runtime"

    def lock_runtime_dir(self, aggregate_book_id: str) -> Path:
        return self.private_root / "_locks" / _safe_segment(aggregate_book_id) / "runtime"

    def logs_dir(self, *, book_name: str, author: str) -> Path:
        return self.private_root / _book_folder_name(book_name, author) / "logs"

    def source_refs_path(self, *, book_name: str, author: str) -> Path:
        return self.private_root / _book_folder_name(book_name, author) / "source_refs.json"

    def build_shared_metadata(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Build API-safe shared metadata without private source URLs."""
        data = dict(payload or {})
        return {
            "candidateId": data.get("candidateId", "") or "",
            "name": data.get("name", "") or "",
            "author": data.get("author", "") or "",
            "coverUrl": data.get("coverUrl", "") or "",
            "intro": data.get("intro", "") or "",
            "bookStatus": data.get("bookStatus", "") or "",
            "wordCount": data.get("wordCount", "") or "",
            "totalChaptersAtSubscribe": int(data.get("totalChaptersAtSubscribe", 0) or 0),
            "primaryBookId": data.get("primaryBookId", "") or "",
            "primarySourceId": data.get("primarySourceId", "") or "",
            "primarySourceName": data.get("primarySourceName", "") or "",
            "sourceMapSummary": self._build_shared_source_map_summary(data.get("sources")),
            "bookState": self.build_book_state_summary(data.get("bookState")),
        }

    def build_private_source_refs(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Build private source references with full source URLs."""
        data = dict(payload or {})
        source_rows = self._build_private_source_rows(data.get("sources"))
        primary_source_id = data.get("primarySourceId", "") or ""
        primary_book_id = data.get("primaryBookId", "") or ""
        primary_row = next(
            (
                row for row in source_rows
                if row.get("sourceId", "") == primary_source_id and row.get("bookId", "") == primary_book_id
            ),
            None,
        )
        return {
            "primary": {
                "sourceId": primary_source_id,
                "bookId": primary_book_id,
                "bookUrl": data.get("primaryBookUrl", "") or (primary_row or {}).get("bookUrl", ""),
                "tocUrl": data.get("primaryTocUrl", "") or (primary_row or {}).get("tocUrl", ""),
            },
            "sources": source_rows,
        }

    def atomic_write_json(self, path: Path, payload: dict[str, Any] | list[Any]) -> None:
        text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        self._atomic_write_text(path, text)

    def atomic_write_markdown(self, path: Path, text: str) -> None:
        normalized = str(text).replace("\r\n", "\n").replace("\r", "\n")
        if not normalized.endswith("\n"):
            normalized = f"{normalized}\n"
        self._atomic_write_text(path, normalized)

    def write_chapter_file(self, *, path: Path, title: str, body: str, trace_payload: dict[str, Any]) -> None:
        """Write a single chapter .md file with heading and trace block."""
        markdown = self.render_chapter_markdown(title=title, body=body, trace_payload=trace_payload)
        self.atomic_write_markdown(path, markdown)

    def update_chapter_index_entry(
        self,
        *,
        chapter_index_path: Path,
        metadata_path: Path,
        metadata_payload: dict[str, Any],
        entry: dict[str, Any],
        chapter_trace: dict[str, Any],
    ) -> dict[str, Any]:
        """Update one chapter entry and refresh metadata counts."""
        payload = self._read_json(chapter_index_path) or {}
        chapters = payload.get("chapters")
        if not isinstance(chapters, list):
            chapters = []

        chapter_index = int(entry.get("index", 0) or 0)
        replaced = False
        updated_chapters: list[dict[str, Any]] = []
        for item in chapters:
            if not isinstance(item, dict):
                continue
            if int(item.get("index", 0) or 0) == chapter_index:
                updated_chapters.append(self._normalize_chapter_index_entry({**item, **entry}))
                replaced = True
            else:
                updated_chapters.append(self._normalize_chapter_index_entry(item))
        if not replaced:
            updated_chapters.append(self._normalize_chapter_index_entry(entry))
        updated_chapters.sort(key=lambda item: int(item.get("index", 0) or 0))

        payload["schemaVersion"] = 2
        payload["chapters"] = updated_chapters
        if "bookId" not in payload and metadata_payload.get("candidateId"):
            payload["bookId"] = metadata_payload.get("candidateId", "")

        chapter_traces = {chapter_index: chapter_trace}
        book_dir = chapter_index_path.parent
        for item in updated_chapters:
            if not isinstance(item, dict):
                continue
            item_index = int(item.get("index", 0) or 0)
            if item_index <= 0 or item_index == chapter_index:
                continue
            # A new-format entry already carries the derived counters, so
            # replacing one chapter never opens the other 1700+ bodies.
            if self._chapter_entry_is_self_describing(item):
                continue
            file_name = str(item.get("file", "") or "").strip()
            if not file_name:
                continue
            try:
                markdown = (book_dir / file_name).read_text(encoding="utf-8")
            except (OSError, UnicodeError):
                continue
            try:
                trace = self.parse_trace_block(markdown)
            except ValueError:
                trace = {}
            # Migrate the legacy entry in place so the next update is read-free.
            item.update(self._chapter_entry_fields_from_markdown(item, markdown, trace))
            if trace:
                chapter_traces[item_index] = trace

        self.atomic_write_json(chapter_index_path, payload)
        rebuilt_metadata = self.rebuild_metadata_summary(
            metadata_payload,
            chapter_index_payload=payload,
            chapter_traces=chapter_traces,
        )
        self.atomic_write_json(metadata_path, rebuilt_metadata)
        return rebuilt_metadata

    def _normalize_chapter_index_entry(self, entry: dict[str, Any]) -> dict[str, Any]:
        normalized = dict(entry)
        normalized.setdefault("isVip", False)
        normalized.setdefault("officialWordCount", 0)
        normalized.setdefault("officialPreviewWords", None)
        normalized.setdefault("sourceId", "")
        normalized.setdefault("sourceChapterId", "")
        normalized.setdefault("alignedWith", "")
        normalized.setdefault("alignmentScore", None)
        for key in ("previewOnly", "proofreadComplete"):
            # Absent stays absent: old indexes are migrated by reading the body
            # once, and a missing flag must never be faked as full text.
            if normalized.get(key) is not None:
                normalized[key] = bool(normalized[key])
        if normalized.get("publishVersion") is not None:
            normalized["publishVersion"] = int(normalized["publishVersion"] or 0)
        if normalized.get("finalContentHash") is not None:
            normalized["finalContentHash"] = str(normalized["finalContentHash"] or "")
        if normalized.get("contentLength") is not None:
            normalized["contentLength"] = int(normalized["contentLength"] or 0)
        return normalized

    @staticmethod
    def _chapter_entry_is_self_describing(entry: dict[str, Any]) -> bool:
        """True when an index entry carries everything the summary recomputes."""
        status = str(entry.get("status", "") or "").strip()
        return bool(status) and entry.get("previewOnly") is not None

    def _chapter_entry_fields_from_markdown(
        self,
        entry: dict[str, Any],
        markdown: str,
        trace: dict[str, Any],
    ) -> dict[str, Any]:
        """Derive index counters from one chapter body so they can be cached."""
        body, _, _ = str(markdown or "").partition(f"<!-- {TRACE_BEGIN}")
        title = str(entry.get("title", "") or "")
        fields: dict[str, Any] = {
            "contentLength": len(body.replace(f"# {title}", "", 1).strip())
        }
        if "previewOnly" in trace or "previewOnly" in entry:
            fields["previewOnly"] = bool(
                trace.get("previewOnly", entry.get("previewOnly", False))
            )
        if "proofreadComplete" in trace:
            fields["proofreadComplete"] = bool(trace["proofreadComplete"])
        if "publishVersion" in trace:
            fields["publishVersion"] = int(trace.get("publishVersion") or 0)
        if "finalContentHash" in trace:
            fields["finalContentHash"] = str(trace.get("finalContentHash") or "")
        return fields

    def render_trace_block(self, trace_payload: dict[str, Any]) -> str:
        payload = json.dumps(trace_payload or {}, ensure_ascii=False, indent=2)
        return f"<!-- {TRACE_BEGIN}\n{payload}\n{TRACE_END} -->"

    def render_chapter_markdown(self, *, title: str, body: str, trace_payload: dict[str, Any]) -> str:
        normalized_body = str(body or "").replace("\r\n", "\n").replace("\r", "\n").strip()
        heading = str(title or "").strip() or "未命名章节"
        trace_block = self.render_trace_block(trace_payload)
        if normalized_body.startswith(f"# {heading}"):
            content_body = normalized_body
        elif normalized_body:
            content_body = f"# {heading}\n\n{normalized_body}"
        else:
            content_body = f"# {heading}"
        return f"{content_body}\n\n{trace_block}\n"

    def parse_trace_block(self, markdown_text: str) -> dict[str, Any]:
        text = str(markdown_text or "")
        begin_index = text.find(TRACE_BEGIN)
        if begin_index < 0:
            raise ValueError("trace block markers not found")

        payload_start = begin_index + len(TRACE_BEGIN)
        end_index = text.find(TRACE_END, payload_start)
        if end_index < 0:
            raise ValueError("trace block markers not found")

        raw_payload = text[payload_start:end_index].strip()
        if raw_payload.startswith("-->"):
            raw_payload = raw_payload[3:].lstrip()
        if raw_payload.endswith("<!--"):
            raw_payload = raw_payload[:-4].rstrip()

        try:
            payload = json.loads(raw_payload)
        except json.JSONDecodeError as exc:
            raise ValueError(f"trace block contains invalid JSON: {exc}") from exc

        if not isinstance(payload, dict):
            raise ValueError(f"trace block must decode to a JSON object, got {type(payload).__name__}")
        return payload

    def build_book_state_summary(self, raw_state: Any, *, chapter_count: int | None = None) -> dict[str, Any]:
        """Return a normalized shared metadata bookState summary."""
        state = dict(raw_state) if isinstance(raw_state, dict) else {}
        summary = {
            "status": state.get("status", "") or "",
            "searchVisibilityStatus": state.get("searchVisibilityStatus", "") or "",
            "chapterCount": int(state.get("chapterCount", 0) or 0),
            "processedChapterCount": int(state.get("processedChapterCount", 0) or 0),
            "readableChapterCount": int(state.get("readableChapterCount", 0) or 0),
            "previewChapterCount": int(state.get("previewChapterCount", 0) or 0),
            "proofreadCompleteCount": int(state.get("proofreadCompleteCount", 0) or 0),
            "suspectChapterCount": int(state.get("suspectChapterCount", 0) or 0),
            "failedChapterCount": int(state.get("failedChapterCount", 0) or 0),
            "sourceSnapshotChapterCount": int(state.get("sourceSnapshotChapterCount", 0) or 0),
            "sourceSnapshotSourceCount": int(state.get("sourceSnapshotSourceCount", 0) or 0),
            "sourceSnapshotFailedCount": int(state.get("sourceSnapshotFailedCount", 0) or 0),
            "latestChapterIndex": int(state.get("latestChapterIndex", 0) or 0),
            "latestChapterTitle": state.get("latestChapterTitle", "") or "",
            "lastUpdateCheckAt": state.get("lastUpdateCheckAt", "") or "",
        }
        if chapter_count is not None:
            summary["chapterCount"] = int(chapter_count or 0)
        return summary

    def normalize_chapter_status(
        self,
        chapter_entry: dict[str, Any] | None = None,
        chapter_trace: dict[str, Any] | None = None,
    ) -> str:
        """Resolve the normalized chapter status from index first, trace second."""
        index_status = str((chapter_entry or {}).get("status", "") or "").strip().lower()
        if index_status:
            return index_status
        trace_status = str((chapter_trace or {}).get("chapterStatus", "") or "").strip().lower()
        if trace_status:
            return trace_status
        return ""

    def rebuild_book_state_from_files(
        self,
        *,
        chapter_index_payload: dict[str, Any] | None,
        chapter_traces: dict[int, dict[str, Any]] | None = None,
        existing_state: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Recalculate derived counts from chapter_index.json plus chapter traces."""
        chapter_index_payload = chapter_index_payload if isinstance(chapter_index_payload, dict) else {}
        chapter_traces = chapter_traces if isinstance(chapter_traces, dict) else {}
        existing_state = existing_state if isinstance(existing_state, dict) else {}
        chapter_entries = chapter_index_payload.get("chapters")
        if not isinstance(chapter_entries, list):
            chapter_entries = []

        processed_count = 0
        readable_count = 0
        preview_count = 0
        proofread_complete_count = 0
        suspect_count = 0
        failed_count = 0
        latest_index = 0
        latest_title = ""

        for item in chapter_entries:
            if not isinstance(item, dict):
                continue
            chapter_index = int(item.get("index", 0) or 0)
            title = item.get("title", "") or ""
            status = self.normalize_chapter_status(item, chapter_traces.get(chapter_index))

            if chapter_index >= latest_index:
                latest_index = chapter_index
                latest_title = title
            if status in CHAPTER_STATUS_PROCESSED:
                processed_count += 1
            if status in CHAPTER_STATUS_READABLE:
                readable_count += 1
            if status in CHAPTER_STATUS_FAILED:
                failed_count += 1
            if status == "proofread_complete" or bool(item.get("proofreadComplete")):
                proofread_complete_count += 1
            if status == "suspect":
                suspect_count += 1

            trace = chapter_traces.get(chapter_index)
            if item.get("previewOnly") is not None:
                preview_only = bool(item.get("previewOnly"))
            else:
                preview_only = bool((trace or {}).get("previewOnly"))
            if status in CHAPTER_STATUS_PREVIEW or preview_only:
                preview_count += 1

        return self.build_book_state_summary(
            {
                **existing_state,
                "chapterCount": len([item for item in chapter_entries if isinstance(item, dict)]),
                "processedChapterCount": processed_count,
                "readableChapterCount": readable_count,
                "previewChapterCount": preview_count,
                "proofreadCompleteCount": proofread_complete_count,
                "suspectChapterCount": suspect_count,
                "failedChapterCount": failed_count,
                "latestChapterIndex": latest_index,
                "latestChapterTitle": latest_title,
            }
        )

    def book_state_needs_rebuild(
        self,
        *,
        metadata_payload: dict[str, Any] | None,
        chapter_index_payload: dict[str, Any] | None,
        chapter_traces: dict[int, dict[str, Any]] | None = None,
    ) -> bool:
        metadata_payload = metadata_payload if isinstance(metadata_payload, dict) else {}
        expected = self.rebuild_book_state_from_files(
            chapter_index_payload=chapter_index_payload,
            chapter_traces=chapter_traces,
            existing_state=metadata_payload.get("bookState"),
        )
        current = self.build_book_state_summary(
            metadata_payload.get("bookState"),
            chapter_count=expected["chapterCount"],
        )
        for key in (
            "chapterCount",
            "processedChapterCount",
            "readableChapterCount",
            "previewChapterCount",
            "proofreadCompleteCount",
            "suspectChapterCount",
            "failedChapterCount",
            "latestChapterIndex",
            "latestChapterTitle",
        ):
            if current.get(key) != expected.get(key):
                return True
        return False

    def update_free_chapter_end_index(
        self, *, book_name: str, author: str, free_chapter_end_index: int
    ) -> None:
        """更新 metadata.json 中的 freeChapterEndIndex 字段（书级元数据）。

        如果 metadata.json 不存在则跳过（等章节处理时创建）。
        """
        path = self.metadata_path(book_name=book_name, author=author)
        if not path.exists():
            return
        payload = self._read_json(path) or {}
        payload["freeChapterEndIndex"] = int(free_chapter_end_index)
        self.atomic_write_json(path, payload)

    def rebuild_metadata_summary(
        self,
        metadata_payload: dict[str, Any] | None,
        *,
        chapter_index_payload: dict[str, Any] | None,
        chapter_traces: dict[int, dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        metadata_payload = dict(metadata_payload or {})
        metadata_payload["bookState"] = self.rebuild_book_state_from_files(
            chapter_index_payload=chapter_index_payload,
            chapter_traces=chapter_traces,
            existing_state=metadata_payload.get("bookState"),
        )
        return metadata_payload

    def write_book_bundle(
        self,
        *,
        metadata_path: Path,
        metadata_payload: dict[str, Any],
        chapter_index_path: Path,
        chapter_index_payload: dict[str, Any],
        chapter_files: list[tuple[Path, str]],
    ) -> dict[str, Any]:
        """Persist chapter files, then chapter_index.json, then metadata.json."""
        chapter_traces: dict[int, dict[str, Any]] = {}
        for path, markdown in chapter_files:
            self.atomic_write_markdown(path, markdown)
            try:
                trace = self.parse_trace_block(markdown)
            except ValueError:
                continue
            chapter_index = int(trace.get("chapterIndex", 0) or 0)
            if chapter_index > 0:
                chapter_traces[chapter_index] = trace

        self.atomic_write_json(chapter_index_path, chapter_index_payload)
        rebuilt_metadata = self.rebuild_metadata_summary(
            metadata_payload,
            chapter_index_payload=chapter_index_payload,
            chapter_traces=chapter_traces,
        )
        self.atomic_write_json(metadata_path, rebuilt_metadata)
        return rebuilt_metadata

    def _build_shared_source_map_summary(self, raw_sources: Any) -> list[dict[str, Any]]:
        """Build API-safe source summary without private source URLs or book IDs.

        The ``bookId`` value produced by the id codec embeds the source book URL,
        so it must not be included in the shared metadata that may be served to
        anonymous readers.
        """
        if not isinstance(raw_sources, list):
            return []
        summary: list[dict[str, Any]] = []
        for item in raw_sources:
            if not isinstance(item, dict):
                continue
            summary.append(
                {
                    "sourceId": item.get("sourceId", "") or "",
                    "sourceName": item.get("sourceName", "") or "",
                    "score": int(item.get("score", 0) or 0),
                    "lastChapter": item.get("lastChapter", "") or "",
                    "chapterCount": int(item.get("chapterCount", 0) or 0),
                    "bookStatus": item.get("bookStatus", "") or "",
                    "author": item.get("author", "") or "",
                    "name": item.get("name", "") or "",
                }
            )
        return summary

    def _build_private_source_rows(self, raw_sources: Any) -> list[dict[str, str]]:
        if not isinstance(raw_sources, list):
            return []
        rows: list[dict[str, str]] = []
        for item in raw_sources:
            if not isinstance(item, dict):
                continue
            source_id = item.get("sourceId", "") or ""
            book_id = item.get("bookId", "") or ""
            if not source_id or not book_id:
                continue
            rows.append(
                {
                    "sourceId": source_id,
                    "sourceName": item.get("sourceName", "") or "",
                    "bookId": book_id,
                    "bookUrl": item.get("bookUrl", "") or "",
                    "tocUrl": item.get("tocUrl", "") or "",
                }
            )
        return rows

    def _atomic_write_text(self, path: Path, text: str) -> None:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = target.with_name(f"{target.name}.{uuid.uuid4().hex}.tmp")

        with tmp_path.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())

        os.replace(tmp_path, target)

    def cleanup_tmp_files(self, *, book_name: str, author: str) -> list[Path]:
        """Remove leftover *.tmp files under the shared book directory.

        Returns the list of removed paths.
        """
        removed: list[Path] = []
        book_dir = self.shared_book_dir(book_name=book_name, author=author)
        if not book_dir.exists():
            return removed
        for tmp_path in book_dir.rglob("*.tmp"):
            try:
                tmp_path.unlink()
                removed.append(tmp_path)
            except OSError:
                pass
        return removed

    def versioned_chapter_file_name(
        self,
        *,
        chapter_index: int,
        publish_version: int,
        content_hash: str,
    ) -> str:
        """Immutable file name for one published chapter version."""
        return (
            f"{int(chapter_index):04d}.v{int(publish_version)}."
            f"{str(content_hash or '')[:8]}.md"
        )

    def prepare_immutable_chapter_file(
        self,
        *,
        book_dir: Path,
        chapter_index: int,
        title: str,
        publish_version: int,
        body: str,
        trace_payload: dict[str, Any],
    ) -> dict[str, Any]:
        """Write a new version file without ever overwriting an older one.

        The bytes are read back and re-hashed before the caller may register
        the publication, so a torn write can never be committed.
        """
        markdown = self.render_chapter_markdown(
            title=title, body=body, trace_payload=trace_payload
        )
        final_hash = hashlib.sha256(markdown.encode("utf-8")).hexdigest()
        file_name = self.versioned_chapter_file_name(
            chapter_index=chapter_index,
            publish_version=publish_version,
            content_hash=final_hash,
        )
        chapters_dir = Path(book_dir) / "chapters"
        target = chapters_dir / file_name
        if target.exists():
            existing_hash = hashlib.sha256(target.read_bytes()).hexdigest()
            if existing_hash != final_hash:
                raise IOError(
                    f"immutable chapter file already exists with different content: {target}"
                )
        else:
            self._atomic_write_text(target, markdown)
        written_hash = hashlib.sha256(target.read_bytes()).hexdigest()
        if written_hash != final_hash:
            try:
                target.unlink()
            except OSError:
                pass
            raise IOError(f"immutable chapter file failed hash verification: {target}")
        return {
            "file": f"chapters/{file_name}",
            "filePath": str(target),
            "finalContentHash": final_hash,
            "contentLength": len(str(body or "").strip()),
            "publishVersion": int(publish_version),
        }

    def register_chapter_publication(
        self,
        conn: sqlite3.Connection,
        *,
        operation_id: str,
        aggregate_book_id: str,
        chapter_index: int,
        target_chapter_id: str,
        expected_publish_version: int,
        new_publish_version: int,
        old_file: str,
        new_file: str,
        old_hash: str,
        new_hash: str,
        old_status: str,
        new_status: str,
        preview_only: bool,
        allow_overwrite_manual: bool = False,
    ) -> dict[str, Any]:
        """Reserve one publication before the index is swapped."""
        rows = conn.execute(
            """
            SELECT chapter_id, manual_supplement
            FROM aggregate_chapter_tasks
            WHERE aggregate_book_id = ? AND chapter_index = ?
            """,
            (aggregate_book_id, int(chapter_index)),
        ).fetchall()
        if len(rows) > 1:
            return {"registered": False, "reason": "position_conflict"}
        if rows and not allow_overwrite_manual and int(rows[0][1] or 0):
            return {"registered": False, "reason": "manual_protected"}
        committed = conn.execute(
            """
            SELECT new_publish_version FROM chapter_publication_journal
            WHERE aggregate_book_id = ? AND chapter_index = ? AND state = 'committed'
            ORDER BY new_publish_version DESC
            LIMIT 1
            """,
            (aggregate_book_id, int(chapter_index)),
        ).fetchone()
        current_version = int((committed or [0])[0] or 0)
        if current_version and current_version != int(expected_publish_version):
            return {"registered": False, "reason": "version_conflict"}
        conn.execute(
            """
            INSERT INTO chapter_publication_journal (
                operation_id, aggregate_book_id, chapter_index, target_chapter_id,
                state, old_file, new_file, old_publish_version, new_publish_version,
                old_hash, new_hash, old_status, new_status, preview_only, updated_at
            ) VALUES (
                ?, ?, ?, ?, 'registered', ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now')
            )
            ON CONFLICT(operation_id) DO UPDATE SET
                state = 'registered', updated_at = datetime('now')
            """,
            (
                operation_id,
                aggregate_book_id,
                int(chapter_index),
                target_chapter_id or "",
                old_file or "",
                new_file or "",
                int(expected_publish_version or 0),
                int(new_publish_version or 0),
                old_hash or "",
                new_hash or "",
                old_status or "",
                new_status or "",
                1 if preview_only else 0,
            ),
        )
        return {"registered": True, "operationId": operation_id}

    def commit_chapter_index_atomic(
        self,
        *,
        conn: sqlite3.Connection,
        operation_id: str,
        aggregate_book_id: str,
        book_dir: Path,
        metadata_payload: dict[str, Any],
        entry: dict[str, Any],
        chapter_trace: dict[str, Any],
        lease: Any = None,
    ) -> dict[str, Any]:
        """Swap the index only after the new file verifies, then project it."""
        from app.services.shared_book_lock import SharedBookLockError

        journal = conn.execute(
            """
            SELECT new_file, new_hash, new_publish_version, preview_only, chapter_index
            FROM chapter_publication_journal
            WHERE operation_id = ?
            """,
            (operation_id,),
        ).fetchone()
        if not journal:
            raise ValueError(f"publication journal entry not found: {operation_id}")
        new_file = str(journal[0] or "")
        new_hash = str(journal[1] or "")
        new_version = int(journal[2] or 0)
        preview_only = bool(journal[3])
        chapter_index = int(journal[4] or 0)

        if lease is not None and not lease.can_write:
            conn.execute(
                """
                UPDATE chapter_publication_journal
                SET state = 'aborted', updated_at = datetime('now')
                WHERE operation_id = ?
                """,
                (operation_id,),
            )
            raise SharedBookLockError(
                f"shared-book lease for '{aggregate_book_id}' is no longer writable"
            )

        target_path = Path(book_dir) / new_file if new_file else None
        if target_path is None or not target_path.is_file():
            conn.execute(
                """
                UPDATE chapter_publication_journal
                SET state = 'aborted', updated_at = datetime('now')
                WHERE operation_id = ?
                """,
                (operation_id,),
            )
            raise ValueError(f"published chapter file is missing: {new_file}")
        actual_hash = hashlib.sha256(target_path.read_bytes()).hexdigest()
        if new_hash and actual_hash != new_hash:
            conn.execute(
                """
                UPDATE chapter_publication_journal
                SET state = 'aborted', updated_at = datetime('now')
                WHERE operation_id = ?
                """,
                (operation_id,),
            )
            raise ValueError(
                f"published chapter file failed hash verification: {new_file}"
            )

        entry_payload = dict(entry)
        entry_payload["file"] = new_file
        entry_payload["publishVersion"] = new_version
        entry_payload["finalContentHash"] = new_hash
        entry_payload["previewOnly"] = preview_only
        entry_payload["contentLength"] = int(entry_payload.get("contentLength", 0) or 0)
        self.update_chapter_index_entry(
            chapter_index_path=Path(book_dir) / "chapter_index.json",
            metadata_path=Path(book_dir) / "metadata.json",
            metadata_payload=metadata_payload,
            entry=entry_payload,
            chapter_trace=chapter_trace,
        )

        projection = (
            str(target_path),
            1 if preview_only else 0,
            int(entry_payload.get("contentLength", 0) or 0),
            str(entry_payload.get("status", "") or ""),
        )
        target_chapter_id = str(
            entry_payload.get("chapterId", "") or entry.get("chapterId", "") or ""
        )
        if target_chapter_id:
            conn.execute(
                """
                UPDATE aggregate_chapter_tasks
                SET content_file_path = ?, preview_only = ?, content_length = ?,
                    status = ?, updated_at = datetime('now')
                WHERE chapter_id = ? AND aggregate_book_id = ?
                """,
                (*projection, target_chapter_id, aggregate_book_id),
            )
        else:
            conn.execute(
                """
                UPDATE aggregate_chapter_tasks
                SET content_file_path = ?, preview_only = ?, content_length = ?,
                    status = ?, updated_at = datetime('now')
                WHERE aggregate_book_id = ? AND chapter_index = ?
                """,
                (*projection, aggregate_book_id, chapter_index),
            )
        conn.execute(
            """
            UPDATE chapter_publication_journal
            SET state = 'committed', updated_at = datetime('now')
            WHERE operation_id = ?
            """,
            (operation_id,),
        )
        return {
            "committed": True,
            "file": new_file,
            "filePath": str(target_path),
            "publishVersion": new_version,
            "finalContentHash": new_hash,
        }

    def recover_pending_publications(
        self,
        *,
        db_path: Path,
        book_dir: Path,
        aggregate_book_id: str,
    ) -> dict[str, Any]:
        """Finish or roll back publications interrupted mid-flight.

        Idempotent: a second run over the same book reports zero changes.
        """
        summary: dict[str, Any] = {
            "committed": 0,
            "aborted": 0,
            "rolledBack": 0,
            "cleanedFiles": [],
        }
        book_dir = Path(book_dir)
        chapter_index_path = book_dir / "chapter_index.json"
        try:
            index_payload = self._read_json(chapter_index_path) or {}
        except (OSError, ValueError):
            index_payload = {}
        entries = index_payload.get("chapters")
        if not isinstance(entries, list):
            entries = []
        by_index: dict[int, dict[str, Any]] = {
            int(item.get("index", 0) or 0): item
            for item in entries
            if isinstance(item, dict)
        }
        index_changed = False
        referenced_files = {
            str(item.get("file", "") or "")
            for item in entries
            if isinstance(item, dict)
        }

        with sqlite3.connect(db_path) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                """
                SELECT * FROM chapter_publication_journal
                WHERE aggregate_book_id = ? AND state IN ('prepared', 'registered')
                ORDER BY created_at ASC
                """,
                (aggregate_book_id,),
            ).fetchall()
            for row in rows:
                operation_id = str(row["operation_id"])
                chapter_index = int(row["chapter_index"] or 0)
                new_file = str(row["new_file"] or "")
                new_hash = str(row["new_hash"] or "")
                old_file = str(row["old_file"] or "")
                old_hash = str(row["old_hash"] or "")
                preview_only = bool(row["preview_only"])
                index_entry = by_index.get(chapter_index)
                index_file = str((index_entry or {}).get("file", "") or "")
                new_path = book_dir / new_file if new_file else None
                new_ok = bool(
                    new_path
                    and new_path.is_file()
                    and (
                        not new_hash
                        or hashlib.sha256(new_path.read_bytes()).hexdigest() == new_hash
                    )
                )

                if index_file != new_file:
                    # Case A: the index still points at the old version.
                    conn.execute(
                        """
                        UPDATE chapter_publication_journal
                        SET state = 'aborted', updated_at = datetime('now')
                        WHERE operation_id = ?
                        """,
                        (operation_id,),
                    )
                    summary["aborted"] += 1
                    if (
                        new_path
                        and new_path.is_file()
                        and new_file not in referenced_files
                    ):
                        try:
                            new_path.unlink()
                            summary["cleanedFiles"].append(str(new_path))
                        except OSError:
                            pass
                    continue

                if new_ok:
                    # Case B: the index is already swapped; finish the projection.
                    target_chapter_id = str(row["target_chapter_id"] or "")
                    projection = (
                        str(new_path),
                        1 if preview_only else 0,
                        int((index_entry or {}).get("contentLength", 0) or 0),
                        str(row["new_status"] or ""),
                    )
                    if target_chapter_id:
                        conn.execute(
                            """
                            UPDATE aggregate_chapter_tasks
                            SET content_file_path = ?, preview_only = ?,
                                content_length = ?, status = ?,
                                updated_at = datetime('now')
                            WHERE chapter_id = ? AND aggregate_book_id = ?
                            """,
                            (*projection, target_chapter_id, aggregate_book_id),
                        )
                    else:
                        conn.execute(
                            """
                            UPDATE aggregate_chapter_tasks
                            SET content_file_path = ?, preview_only = ?,
                                content_length = ?, status = ?,
                                updated_at = datetime('now')
                            WHERE aggregate_book_id = ? AND chapter_index = ?
                            """,
                            (*projection, aggregate_book_id, chapter_index),
                        )
                    conn.execute(
                        """
                        UPDATE chapter_publication_journal
                        SET state = 'committed', updated_at = datetime('now')
                        WHERE operation_id = ?
                        """,
                        (operation_id,),
                    )
                    summary["committed"] += 1
                    continue

                # Case C: the index points at a broken new file. Restore the old
                # version only when its bytes can still be verified.
                old_path = book_dir / old_file if old_file else None
                old_ok = bool(
                    old_path
                    and old_path.is_file()
                    and (
                        not old_hash
                        or hashlib.sha256(old_path.read_bytes()).hexdigest() == old_hash
                    )
                )
                if index_entry is not None:
                    if old_ok:
                        restored = dict(index_entry)
                        restored["file"] = old_file
                        restored["publishVersion"] = int(
                            row["old_publish_version"] or 0
                        )
                        restored["status"] = str(row["old_status"] or "")
                        restored["previewOnly"] = self._read_preview_flag(old_path)
                        index_entry.clear()
                        index_entry.update(restored)
                    else:
                        index_entry.update(
                            {"file": None, "status": "failed", "previewOnly": True}
                        )
                    index_changed = True
                conn.execute(
                    """
                    UPDATE chapter_publication_journal
                    SET state = 'rolled_back', updated_at = datetime('now')
                    WHERE operation_id = ?
                    """,
                    (operation_id,),
                )
                summary["rolledBack"] += 1

            if index_changed:
                index_payload["chapters"] = entries
                self.atomic_write_json(chapter_index_path, index_payload)
            conn.commit()

        for tmp_path in book_dir.rglob("*.tmp"):
            try:
                tmp_path.unlink()
                summary["cleanedFiles"].append(str(tmp_path))
            except OSError:
                pass
        return summary

    def _read_preview_flag(self, chapter_path: Path | None) -> bool:
        """Never promote a preview body to full text on rollback."""
        if chapter_path is None:
            return True
        try:
            trace = self.parse_trace_block(chapter_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError):
            return True
        return bool(trace.get("previewOnly", True))

    def check_chapter_traces(
        self,
        *,
        book_name: str,
        author: str,
        chapter_index_payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Validate that every indexed chapter has a parseable trace block.

        Returns {"valid": bool, "total": int, "broken": list[int], "missing": list[int]}
        """
        if chapter_index_payload is None:
            chapter_index_path = self.chapter_index_path(book_name=book_name, author=author)
            chapter_index_payload = self._read_json(chapter_index_path) or {}

        entries = chapter_index_payload.get("chapters", []) if isinstance(chapter_index_payload, dict) else []
        broken: list[int] = []
        missing: list[int] = []
        valid_count = 0
        book_dir = self.shared_book_dir(book_name=book_name, author=author)

        for item in entries:
            if not isinstance(item, dict):
                continue
            chapter_index = int(item.get("index", 0) or 0)
            file_name = str(item.get("file", "") or "").strip()
            chapter_path = book_dir / file_name if file_name else None
            if chapter_path is None or not chapter_path.exists():
                missing.append(chapter_index)
                continue
            try:
                self.parse_trace_block(chapter_path.read_text(encoding="utf-8"))
                valid_count += 1
            except ValueError:
                broken.append(chapter_index)

        return {
            "valid": len(broken) == 0 and len(missing) == 0,
            "total": len([item for item in entries if isinstance(item, dict)]),
            "broken": broken,
            "missing": missing,
        }

    def _read_json(self, path: Path) -> dict[str, Any] | None:
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        payload = json.loads(text)
        if not isinstance(payload, dict):
            raise ValueError(f"JSON file must contain an object: {path}")
        return payload
