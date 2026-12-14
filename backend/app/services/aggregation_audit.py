"""Read-only inventory for shared-book aggregation identity and coverage.

Nothing in this module writes. SQLite is opened with ``mode=ro`` and every
connection also sets ``PRAGMA query_only = ON``. Chapter index files are only
read when they already exist, so repeating an audit leaves the database and the
shared library byte-identical.

The report is intentionally diagnostic: it points at positions whose identity
cannot be trusted, mappings without any captured snapshot, and index entries
that still miss ``sourceChapterId``. It never decides to publish or withdraw
content on its own.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from app.services.shared_book_storage import SharedBookStorage

# Mirrors len(aggregate_settings.PREVIEW_RETRY_DELAYS_MINUTES). Importing the
# processor settings module here would pull in the whole runtime; the audit is
# deliberately standalone and read-only.
PREVIEW_RETRY_LIMIT = 5

PUBLISHED_STATUSES = {"processed", "fallback"}
INDEX_SOURCE_STATUSES = {"readable", "supplemented", "proofread_complete", "fetched", "suspect", "fallback"}


def is_synthetic_source_chapter_id(
    aggregate_book_id: str, source_chapter_id: str
) -> bool:
    """True when the stored id was synthesised from position only.

    ``register_toc`` falls back to ``f"{aggregate_book_id}:{index}"`` when the
    source TOC has no usable chapter URL. Such an id carries no source identity
    and must never be used to authorise an in-place overwrite.
    """
    book_id = str(aggregate_book_id or "").strip()
    chapter_id = str(source_chapter_id or "").strip()
    if not book_id or not chapter_id.startswith(f"{book_id}:"):
        return False
    suffix = chapter_id[len(book_id) + 1 :]
    return bool(suffix) and suffix.isdigit()


def _configured_db_path() -> Path:
    """Resolve the live ``DB_PATH`` at call time.

    Importing the constant at module load would freeze the value, so tests and
    runtime reconfiguration could never redirect the audit away from the real
    database.
    """
    from app.config import DB_PATH as configured

    return Path(configured)


def _ro_conn(db_path: Path) -> sqlite3.Connection:
    """Open an existing SQLite file strictly read-only.

    Raises ``FileNotFoundError`` when the database does not exist so callers
    never create an empty file as a side effect of auditing.
    """
    path = Path(db_path)
    if not path.is_file():
        raise FileNotFoundError(str(path))
    conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    return conn


def _table_columns(conn: sqlite3.Connection, table_name: str) -> set[str]:
    try:
        rows = conn.execute(f"PRAGMA table_info({table_name})").fetchall()
    except sqlite3.DatabaseError:
        return set()
    return {str(row[1]) for row in rows}


def _read_index_entries(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return []
    entries = payload.get("chapters") if isinstance(payload, dict) else None
    if not isinstance(entries, list):
        return []
    return [item for item in entries if isinstance(item, dict)]


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _empty_report(aggregate_book_id: str, *, reason: str = "") -> dict[str, Any]:
    report: dict[str, Any] = {
        "bookId": str(aggregate_book_id or ""),
        "found": False,
        "readOnly": True,
        "checkedAt": _now_iso(),
        "positionConflicts": [],
        "syntheticSourceChapterIds": [],
        "mappingsWithoutSnapshot": [],
        "mismatchedMappings": [],
        "exhaustedPreviewRetries": [],
        "indexMissingSourceChapterId": [],
        "totals": {
            "chapterTasks": 0,
            "publishedTasks": 0,
            "previewTasks": 0,
            "manualTasks": 0,
            "conflictPositions": 0,
            "conflictTasks": 0,
        },
        "warnings": [],
    }
    if reason:
        report["reason"] = reason
    return report


def audit_aggregate_book(
    aggregate_book_id: str,
    *,
    db_path: str | Path | None = None,
    storage_root: str | Path | None = None,
) -> dict[str, Any]:
    """Audit one shared book without touching the database or library files."""
    book_id = str(aggregate_book_id or "").strip()
    if not book_id:
        return _empty_report(book_id, reason="missing_book_id")

    resolved_db = Path(db_path or _configured_db_path())
    try:
        conn = _ro_conn(resolved_db)
    except FileNotFoundError:
        return _empty_report(book_id, reason="database_missing")
    except sqlite3.DatabaseError:
        return _empty_report(book_id, reason="database_unreadable")

    try:
        return _audit_with_conn(
            conn,
            book_id,
            storage_root=Path(storage_root) if storage_root is not None else resolved_db.parent / "library",
        )
    finally:
        conn.close()


def _audit_with_conn(
    conn: sqlite3.Connection,
    aggregate_book_id: str,
    *,
    storage_root: Path,
) -> dict[str, Any]:
    book_columns = _table_columns(conn, "aggregate_book_tasks")
    if not book_columns:
        return _empty_report(aggregate_book_id, reason="schema_missing")
    book_row = conn.execute(
        "SELECT name, author, primary_source_id FROM aggregate_book_tasks WHERE aggregate_book_id = ?",
        (aggregate_book_id,),
    ).fetchone()
    if book_row is None:
        return _empty_report(aggregate_book_id, reason="book_not_found")

    task_columns = _table_columns(conn, "aggregate_chapter_tasks")
    if not task_columns:
        return _empty_report(aggregate_book_id, reason="schema_missing")

    report = _empty_report(aggregate_book_id)
    report["found"] = True
    report.pop("reason", None)

    select_columns = [
        column
        for column in (
            "chapter_id",
            "chapter_index",
            "source_chapter_id",
            "title",
            "status",
            "preview_only",
            "manual_supplement",
            "preview_retry_count",
            "next_retry_time",
        )
        if column in task_columns
    ]
    rows = conn.execute(
        f"""
        SELECT {", ".join(select_columns)}
        FROM aggregate_chapter_tasks
        WHERE aggregate_book_id = ?
        ORDER BY COALESCE(chapter_index, 0) ASC, COALESCE(created_at, '') ASC, chapter_id ASC
        """,
        (aggregate_book_id,),
    ).fetchall()

    by_position: dict[int, list[dict[str, Any]]] = {}
    synthetic: list[dict[str, Any]] = []
    exhausted_preview: list[dict[str, Any]] = []
    published = 0
    preview_tasks = 0
    manual_tasks = 0

    for row in rows:
        task = {
            "chapterId": str(row["chapter_id"] or ""),
            "chapterIndex": int(row["chapter_index"] or 0) if "chapter_index" in task_columns else 0,
            "sourceChapterId": str(row["source_chapter_id"] or "") if "source_chapter_id" in task_columns else "",
            "title": str(row["title"] or ""),
            "status": str(row["status"] or ""),
            "previewOnly": bool(row["preview_only"]) if "preview_only" in task_columns else False,
            "manualSupplement": bool(row["manual_supplement"]) if "manual_supplement" in task_columns else False,
        }
        task["syntheticSourceChapterId"] = is_synthetic_source_chapter_id(
            aggregate_book_id, task["sourceChapterId"]
        )
        if task["status"] in PUBLISHED_STATUSES:
            published += 1
        if task["previewOnly"]:
            preview_tasks += 1
        if task["manualSupplement"]:
            manual_tasks += 1
        if task["syntheticSourceChapterId"]:
            synthetic.append(
                {
                    "chapterId": task["chapterId"],
                    "chapterIndex": task["chapterIndex"],
                    "status": task["status"],
                }
            )
        if task["chapterIndex"] > 0:
            by_position.setdefault(task["chapterIndex"], []).append(task)

        if "preview_retry_count" in task_columns and task["previewOnly"]:
            retries = int(row["preview_retry_count"] or 0)
            next_retry = str(row["next_retry_time"] or "") if "next_retry_time" in task_columns else ""
            if retries >= PREVIEW_RETRY_LIMIT and not next_retry:
                exhausted_preview.append(
                    {
                        "chapterId": task["chapterId"],
                        "chapterIndex": task["chapterIndex"],
                        "status": task["status"],
                        "previewRetryCount": retries,
                    }
                )

    conflicts: list[dict[str, Any]] = []
    conflict_tasks = 0
    for chapter_index in sorted(by_position):
        tasks = by_position[chapter_index]
        if len(tasks) <= 1:
            continue
        conflict_tasks += len(tasks)
        conflicts.append(
            {
                "chapterIndex": chapter_index,
                "taskCount": len(tasks),
                "tasks": [
                    {
                        "chapterId": task["chapterId"],
                        "sourceChapterId": task["sourceChapterId"],
                        "status": task["status"],
                        "title": task["title"],
                        "syntheticSourceChapterId": task["syntheticSourceChapterId"],
                    }
                    for task in tasks
                ],
            }
        )

    mappings = _load_source_mappings(conn, aggregate_book_id)
    snapshot_identities = _load_snapshot_identities(conn, aggregate_book_id)
    mappings_without_snapshot: list[dict[str, Any]] = []
    mismatched: list[dict[str, Any]] = []

    snapshot_pairs = {(item["sourceId"], item["sourceBookId"]) for item in snapshot_identities}
    snapshot_books_by_source: dict[str, set[str]] = {}
    snapshot_positions_by_source: dict[str, set[int]] = {}
    for item in snapshot_identities:
        if item["sourceBookId"]:
            snapshot_books_by_source.setdefault(item["sourceId"], set()).add(item["sourceBookId"])
        snapshot_positions_by_source.setdefault(item["sourceId"], set()).add(item["chapterIndex"])

    for mapping in mappings:
        source_id = mapping["sourceId"]
        source_book_id = mapping["sourceBookId"]
        if not source_id or not source_book_id:
            continue
        if (source_id, source_book_id) not in snapshot_pairs:
            mappings_without_snapshot.append(mapping)

    for source_id, snapshot_books in sorted(snapshot_books_by_source.items()):
        mapping_books = {
            mapping["sourceBookId"]
            for mapping in mappings
            if mapping["sourceId"] == source_id and mapping["sourceBookId"]
        }
        if not mapping_books:
            continue
        if mapping_books & snapshot_books:
            continue
        mismatched.append(
            {
                "sourceId": source_id,
                "mappingBookIds": sorted(mapping_books),
                "snapshotBookIds": sorted(snapshot_books),
                "chapterIndexes": sorted(snapshot_positions_by_source.get(source_id, set()))[:50],
            }
        )

    index_missing = _index_missing_source_chapter_ids(
        storage_root=storage_root,
        book_name=str(book_row["name"] or ""),
        author=str(book_row["author"] or ""),
        by_position=by_position,
    )

    report.update(
        {
            "primarySourceId": str(book_row["primary_source_id"] or ""),
            "positionConflicts": conflicts,
            "syntheticSourceChapterIds": synthetic,
            "mappingsWithoutSnapshot": mappings_without_snapshot,
            "mismatchedMappings": mismatched,
            "exhaustedPreviewRetries": exhausted_preview,
            "indexMissingSourceChapterId": index_missing,
            "totals": {
                "chapterTasks": len(rows),
                "publishedTasks": published,
                "previewTasks": preview_tasks,
                "manualTasks": manual_tasks,
                "conflictPositions": len(conflicts),
                "conflictTasks": conflict_tasks,
            },
        }
    )
    if conflicts:
        report["warnings"].append("position_conflicts_present")
    if mismatched:
        report["warnings"].append("snapshot_mapping_mismatch")
    if mappings_without_snapshot:
        report["warnings"].append("mapping_without_snapshot")
    if index_missing:
        report["warnings"].append("chapter_index_missing_source_chapter_id")
    return report


def _load_source_mappings(
    conn: sqlite3.Connection, aggregate_book_id: str
) -> list[dict[str, Any]]:
    columns = _table_columns(conn, "aggregate_book_sources")
    if not columns:
        return []
    selected = [
        column
        for column in ("source_id", "source_book_id", "source_name", "role", "enabled")
        if column in columns
    ]
    rows = conn.execute(
        f"""
        SELECT {", ".join(selected)}
        FROM aggregate_book_sources
        WHERE aggregate_book_id = ?
        ORDER BY role ASC, source_id ASC
        """,
        (aggregate_book_id,),
    ).fetchall()
    return [
        {
            "sourceId": str(row["source_id"] or ""),
            "sourceBookId": str(row["source_book_id"] or "") if "source_book_id" in columns else "",
            "sourceName": str(row["source_name"] or "") if "source_name" in columns else "",
            "role": str(row["role"] or "") if "role" in columns else "",
            "enabled": bool(row["enabled"]) if "enabled" in columns else True,
        }
        for row in rows
    ]


def _load_snapshot_identities(
    conn: sqlite3.Connection, aggregate_book_id: str
) -> list[dict[str, Any]]:
    columns = _table_columns(conn, "aggregate_source_snapshots")
    if not columns:
        return []
    rows = conn.execute(
        """
        SELECT source_id, source_book_id, chapter_index
        FROM aggregate_source_snapshots
        WHERE aggregate_book_id = ?
        ORDER BY chapter_index ASC, source_id ASC
        """,
        (aggregate_book_id,),
    ).fetchall()
    return [
        {
            "sourceId": str(row["source_id"] or ""),
            "sourceBookId": str(row["source_book_id"] or ""),
            "chapterIndex": int(row["chapter_index"] or 0),
        }
        for row in rows
    ]


def _index_missing_source_chapter_ids(
    *,
    storage_root: Path,
    book_name: str,
    author: str,
    by_position: dict[int, list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    if not book_name.strip():
        return []
    storage = SharedBookStorage(root=storage_root)
    entries = _read_index_entries(
        storage.chapter_index_path(book_name=book_name, author=author)
    )
    missing: list[dict[str, Any]] = []
    for entry in entries:
        index = int(entry.get("index", 0) or 0)
        if index <= 0:
            continue
        source_chapter_id = str(entry.get("sourceChapterId", "") or "").strip()
        if source_chapter_id:
            continue
        status = str(entry.get("status", "") or "").strip()
        source_id = str(entry.get("sourceId", "") or "").strip()
        if not source_id and status not in INDEX_SOURCE_STATUSES:
            continue
        tasks = by_position.get(index) or []
        backfillable = (
            len(tasks) == 1
            and bool(tasks[0]["sourceChapterId"])
            and not tasks[0]["syntheticSourceChapterId"]
        )
        missing.append(
            {
                "index": index,
                "title": str(entry.get("title", "") or ""),
                "status": status,
                "sourceId": source_id,
                "safeToBackfill": backfillable,
                "taskCount": len(tasks),
            }
        )
    return missing


def audit_all_books(
    *,
    db_path: str | Path | None = None,
    storage_root: str | Path | None = None,
    limit: int = 200,
) -> dict[str, Any]:
    """Audit every shared book, newest first, using one read-only connection."""
    resolved_db = Path(db_path or _configured_db_path())
    try:
        conn = _ro_conn(resolved_db)
    except FileNotFoundError:
        return {
            "readOnly": True,
            "checkedAt": _now_iso(),
            "bookCount": 0,
            "books": [],
            "reason": "database_missing",
        }
    except sqlite3.DatabaseError:
        return {
            "readOnly": True,
            "checkedAt": _now_iso(),
            "bookCount": 0,
            "books": [],
            "reason": "database_unreadable",
        }
    root = Path(storage_root) if storage_root is not None else resolved_db.parent / "library"
    try:
        if not _table_columns(conn, "aggregate_book_tasks"):
            return {
                "readOnly": True,
                "checkedAt": _now_iso(),
                "bookCount": 0,
                "books": [],
                "reason": "schema_missing",
            }
        book_ids: Iterable[str] = [
            str(row["aggregate_book_id"])
            for row in conn.execute(
                """
                SELECT aggregate_book_id FROM aggregate_book_tasks
                ORDER BY COALESCE(created_at, '') DESC, aggregate_book_id ASC
                LIMIT ?
                """,
                (max(1, min(int(limit or 200), 2000)),),
            ).fetchall()
        ]
        books = [
            _audit_with_conn(conn, book_id, storage_root=root) for book_id in book_ids
        ]
    finally:
        conn.close()
    attention = [
        book for book in books if book.get("warnings")
    ]
    return {
        "readOnly": True,
        "checkedAt": _now_iso(),
        "bookCount": len(books),
        "attentionCount": len(attention),
        "books": books,
    }
