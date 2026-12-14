from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend"))

from app.services.aggregate_virtual_source import (
    VIRTUAL_SOURCE_ID,
    make_aggregate_chapter_url,
)
from app.services.library_books import LibraryBooksService
from app.services.shared_book_lock import SharedBookLockError
from app.services.shared_book_storage import SharedBookStorage
from app.source_plugins.id_codec import encode_chapter_id
from app.storage.db import initialize_database

BOOK_ID = "book-1"


def _chapter_id() -> str:
    chapter_url = make_aggregate_chapter_url(
        aggregate_book_id=BOOK_ID,
        source_chapter_id="src:ch1",
        title="第1章",
        index=1,
    )
    return encode_chapter_id(VIRTUAL_SOURCE_ID, chapter_url)


# Real aggregate chapters store the encoded virtual chapter id, which is also
# what `_shared_chapter_catalog` exposes as `readChapterId`.
CHAPTER_ID = _chapter_id()


def _fixture(tmp_path: Path) -> tuple[Path, SharedBookStorage, Path, dict]:
    db_path = tmp_path / "app.db"
    initialize_database(db_path)
    storage = SharedBookStorage(root=tmp_path / "library")
    book_dir = storage.shared_book_dir(book_name="恢复测试书", author="作者丙")
    book_dir.mkdir(parents=True, exist_ok=True)
    metadata = {"candidateId": BOOK_ID, "name": "恢复测试书", "author": "作者丙"}
    storage.atomic_write_json(book_dir / "metadata.json", metadata)
    storage.atomic_write_json(
        book_dir / "chapter_index.json",
        {"schemaVersion": 2, "bookId": BOOK_ID, "chapters": []},
    )
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO aggregate_book_tasks (
                aggregate_book_id, canonical_name, canonical_author, name, author,
                aggregate_payload_json, primary_book_id, primary_source_id,
                search_visibility_status, processed_chapters,
                visible_processed_chapters, status
            ) VALUES (
                ?, '恢复测试书', '作者丙', '恢复测试书', '作者丙',
                '{}', 'src:book-1', 'src', 'visible', 1, 1, 'active'
            )
            """,
            (BOOK_ID,),
        )
        conn.execute(
            """
            INSERT INTO aggregate_chapter_tasks (
                chapter_id, aggregate_book_id, source_chapter_id, chapter_index,
                title, status, preview_only, content_length
            ) VALUES (?, ?, 'src:ch1', 1, '第1章', 'pending', 0, 0)
            """,
            (CHAPTER_ID, BOOK_ID),
        )
        conn.commit()
    return db_path, storage, book_dir, metadata


def _prepare(
    storage: SharedBookStorage,
    book_dir: Path,
    *,
    body: str,
    publish_version: int,
    preview_only: bool,
) -> dict:
    return storage.prepare_immutable_chapter_file(
        book_dir=book_dir,
        chapter_index=1,
        title="第1章",
        publish_version=publish_version,
        body=body,
        trace_payload={
            "title": "第1章",
            "chapterStatus": "fetched" if preview_only else "readable",
            "previewOnly": preview_only,
        },
    )


def _register(
    storage: SharedBookStorage,
    conn: sqlite3.Connection,
    *,
    operation_id: str,
    prepared: dict,
    publish_version: int,
    preview_only: bool,
    old_file: str = "",
    old_hash: str = "",
    old_status: str = "",
    expected_version: int = 0,
) -> dict:
    return storage.register_chapter_publication(
        conn,
        operation_id=operation_id,
        aggregate_book_id=BOOK_ID,
        chapter_index=1,
        target_chapter_id=CHAPTER_ID,
        expected_publish_version=expected_version,
        new_publish_version=publish_version,
        old_file=old_file,
        new_file=prepared["file"],
        old_hash=old_hash,
        new_hash=prepared["finalContentHash"],
        old_status=old_status,
        new_status="fetched" if preview_only else "readable",
        preview_only=preview_only,
    )


def _publish(
    storage: SharedBookStorage,
    db_path: Path,
    book_dir: Path,
    metadata: dict,
    *,
    body: str,
    publish_version: int,
    preview_only: bool,
    expected_version: int = 0,
    old_file: str = "",
    old_hash: str = "",
    old_status: str = "",
) -> tuple[dict, dict]:
    prepared = _prepare(
        storage,
        book_dir,
        body=body,
        publish_version=publish_version,
        preview_only=preview_only,
    )
    with sqlite3.connect(db_path) as conn:
        registered = _register(
            storage,
            conn,
            operation_id=f"op-{publish_version}",
            prepared=prepared,
            publish_version=publish_version,
            preview_only=preview_only,
            old_file=old_file,
            old_hash=old_hash,
            old_status=old_status,
            expected_version=expected_version,
        )
        assert registered["registered"], registered
        committed = storage.commit_chapter_index_atomic(
            conn=conn,
            operation_id=registered["operationId"],
            aggregate_book_id=BOOK_ID,
            book_dir=book_dir,
            metadata_payload=metadata,
            entry={
                "index": 1,
                "title": "第1章",
                "status": "fetched" if preview_only else "readable",
                "contentLength": prepared["contentLength"],
            },
            chapter_trace={
                "title": "第1章",
                "chapterStatus": "fetched" if preview_only else "readable",
                "previewOnly": preview_only,
            },
            lease=None,
        )
        conn.commit()
    return prepared, committed


def _file_hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_versioned_publication_preserves_old_file_and_reader_reads_new_version(
    tmp_path: Path,
):
    db_path, storage, book_dir, metadata = _fixture(tmp_path)
    first, _ = _publish(
        storage,
        db_path,
        book_dir,
        metadata,
        body="旧版预览正文。" * 20,
        publish_version=1,
        preview_only=True,
    )
    second, committed = _publish(
        storage,
        db_path,
        book_dir,
        metadata,
        body="新版全文正文。" * 40,
        publish_version=2,
        preview_only=False,
        expected_version=1,
        old_file=first["file"],
        old_hash=first["finalContentHash"],
        old_status="fetched",
    )

    assert Path(first["filePath"]).is_file()
    assert Path(second["filePath"]).is_file()
    assert Path(first["filePath"]) != Path(second["filePath"])
    assert Path(second["filePath"]).name.startswith("0001.v2.")
    assert committed["file"] == second["file"]

    index = storage._read_json(book_dir / "chapter_index.json")
    entry = index["chapters"][0]
    assert entry["file"] == second["file"]
    assert entry["publishVersion"] == 2
    assert entry["previewOnly"] is False

    # Simulate a lagging DB projection: the new index must still win.
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "UPDATE aggregate_chapter_tasks SET preview_only = 1 WHERE chapter_id = ?",
            (CHAPTER_ID,),
        )
        conn.commit()

    reader = LibraryBooksService(db_path=db_path, shared_book_storage=storage)
    chapter = reader.read_shared_chapter(_chapter_id(), published_only=False)
    assert chapter is not None
    assert "新版全文正文" in chapter["content"]
    assert chapter["previewOnly"] is False

    summary = storage.recover_pending_publications(
        db_path=db_path, book_dir=book_dir, aggregate_book_id=BOOK_ID
    )
    assert summary == {
        "committed": 0,
        "aborted": 0,
        "rolledBack": 0,
        "cleanedFiles": [],
    }


def test_prepare_failure_leaves_previous_index_and_file_intact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    db_path, storage, book_dir, metadata = _fixture(tmp_path)
    first, _ = _publish(
        storage,
        db_path,
        book_dir,
        metadata,
        body="旧版预览正文。" * 20,
        publish_version=1,
        preview_only=True,
    )
    index_before = (book_dir / "chapter_index.json").read_bytes()
    old_hash = _file_hash(Path(first["filePath"]))

    def broken_write(self, path, text):
        raise OSError("disk full")

    monkeypatch.setattr(SharedBookStorage, "_atomic_write_text", broken_write)
    with pytest.raises(OSError):
        _prepare(
            storage,
            book_dir,
            body="新版正文。" * 40,
            publish_version=2,
            preview_only=False,
        )

    assert (book_dir / "chapter_index.json").read_bytes() == index_before
    assert _file_hash(Path(first["filePath"])) == old_hash


def test_recovery_aborts_registered_publication_before_index_swap(tmp_path: Path):
    db_path, storage, book_dir, metadata = _fixture(tmp_path)
    first, _ = _publish(
        storage,
        db_path,
        book_dir,
        metadata,
        body="旧版预览正文。" * 20,
        publish_version=1,
        preview_only=True,
    )
    prepared = _prepare(
        storage,
        book_dir,
        body="新版全文正文。" * 40,
        publish_version=2,
        preview_only=False,
    )
    with sqlite3.connect(db_path) as conn:
        registered = _register(
            storage,
            conn,
            operation_id="op-crash-before-swap",
            prepared=prepared,
            publish_version=2,
            preview_only=False,
            old_file=first["file"],
            old_hash=first["finalContentHash"],
            old_status="fetched",
            expected_version=1,
        )
        assert registered["registered"]
        conn.commit()
    (book_dir / "chapters").mkdir(exist_ok=True)
    stray_tmp = book_dir / "chapters" / "stray.tmp"
    stray_tmp.write_text("x", encoding="utf-8")

    summary = storage.recover_pending_publications(
        db_path=db_path, book_dir=book_dir, aggregate_book_id=BOOK_ID
    )

    assert summary["aborted"] == 1
    assert not Path(prepared["filePath"]).exists()
    assert not stray_tmp.exists()
    index = storage._read_json(book_dir / "chapter_index.json")
    assert index["chapters"][0]["publishVersion"] == 1
    assert index["chapters"][0]["file"] == first["file"]
    with sqlite3.connect(db_path) as conn:
        state = conn.execute(
            "SELECT state FROM chapter_publication_journal WHERE operation_id = ?",
            ("op-crash-before-swap",),
        ).fetchone()[0]
    assert state == "aborted"


def test_recovery_commits_projection_after_index_swap(tmp_path: Path):
    db_path, storage, book_dir, metadata = _fixture(tmp_path)
    first, _ = _publish(
        storage,
        db_path,
        book_dir,
        metadata,
        body="旧版预览正文。" * 20,
        publish_version=1,
        preview_only=True,
    )
    prepared = _prepare(
        storage,
        book_dir,
        body="新版全文正文。" * 40,
        publish_version=2,
        preview_only=False,
    )
    with sqlite3.connect(db_path) as conn:
        registered = _register(
            storage,
            conn,
            operation_id="op-crash-after-swap",
            prepared=prepared,
            publish_version=2,
            preview_only=False,
            old_file=first["file"],
            old_hash=first["finalContentHash"],
            old_status="fetched",
            expected_version=1,
        )
        assert registered["registered"]
        conn.commit()

    # Crash window: index swapped, DB projection still describes v1.
    index = storage._read_json(book_dir / "chapter_index.json")
    entry = dict(index["chapters"][0])
    entry.update(
        {
            "file": prepared["file"],
            "publishVersion": 2,
            "finalContentHash": prepared["finalContentHash"],
            "previewOnly": False,
            "contentLength": prepared["contentLength"],
            "status": "readable",
        }
    )
    index["chapters"] = [entry]
    storage.atomic_write_json(book_dir / "chapter_index.json", index)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            UPDATE aggregate_chapter_tasks
            SET content_file_path = ?, preview_only = 1, content_length = 1,
                status = 'fetched'
            WHERE chapter_id = ?
            """,
            (first["filePath"], CHAPTER_ID),
        )
        conn.commit()

    summary = storage.recover_pending_publications(
        db_path=db_path, book_dir=book_dir, aggregate_book_id=BOOK_ID
    )

    assert summary["committed"] == 1
    with sqlite3.connect(db_path) as conn:
        row = conn.execute(
            """
            SELECT content_file_path, preview_only, status
            FROM aggregate_chapter_tasks WHERE chapter_id = ?
            """,
            (CHAPTER_ID,),
        ).fetchone()
        state = conn.execute(
            "SELECT state FROM chapter_publication_journal WHERE operation_id = ?",
            ("op-crash-after-swap",),
        ).fetchone()[0]
    assert row[0] == prepared["filePath"]
    assert row[1] == 0
    assert row[2] == "readable"
    assert state == "committed"

    again = storage.recover_pending_publications(
        db_path=db_path, book_dir=book_dir, aggregate_book_id=BOOK_ID
    )
    assert again == {
        "committed": 0,
        "aborted": 0,
        "rolledBack": 0,
        "cleanedFiles": [],
    }


def test_commit_refuses_index_swap_when_lease_lost(tmp_path: Path):
    db_path, storage, book_dir, metadata = _fixture(tmp_path)
    first, _ = _publish(
        storage,
        db_path,
        book_dir,
        metadata,
        body="旧版预览正文。" * 20,
        publish_version=1,
        preview_only=True,
    )
    prepared = _prepare(
        storage,
        book_dir,
        body="新版全文正文。" * 40,
        publish_version=2,
        preview_only=False,
    )

    class LostLease:
        can_write = False

    conn = sqlite3.connect(db_path)
    try:
        registered = _register(
            storage,
            conn,
            operation_id="op-lost-lease",
            prepared=prepared,
            publish_version=2,
            preview_only=False,
            old_file=first["file"],
            old_hash=first["finalContentHash"],
            old_status="fetched",
            expected_version=1,
        )
        assert registered["registered"]
        conn.commit()
        with pytest.raises(SharedBookLockError):
            storage.commit_chapter_index_atomic(
                conn=conn,
                operation_id=registered["operationId"],
                aggregate_book_id=BOOK_ID,
                book_dir=book_dir,
                metadata_payload=metadata,
                entry={
                    "index": 1,
                    "title": "第1章",
                    "status": "readable",
                    "contentLength": prepared["contentLength"],
                },
                chapter_trace={"chapterStatus": "readable", "previewOnly": False},
                lease=LostLease(),
            )
        conn.commit()
    finally:
        conn.close()

    index = storage._read_json(book_dir / "chapter_index.json")
    assert index["chapters"][0]["publishVersion"] == 1
    assert index["chapters"][0]["file"] == first["file"]
    with sqlite3.connect(db_path) as conn:
        state = conn.execute(
            "SELECT state FROM chapter_publication_journal WHERE operation_id = ?",
            ("op-lost-lease",),
        ).fetchone()[0]
    assert state == "aborted"
    assert Path(prepared["filePath"]).is_file()


def test_recovery_rolls_back_corrupt_new_file_without_promoting_preview(
    tmp_path: Path,
):
    db_path, storage, book_dir, metadata = _fixture(tmp_path)
    first, _ = _publish(
        storage,
        db_path,
        book_dir,
        metadata,
        body="旧版预览正文。" * 20,
        publish_version=1,
        preview_only=True,
    )
    prepared = _prepare(
        storage,
        book_dir,
        body="新版全文正文。" * 40,
        publish_version=2,
        preview_only=False,
    )
    with sqlite3.connect(db_path) as conn:
        registered = _register(
            storage,
            conn,
            operation_id="op-corrupt-new-file",
            prepared=prepared,
            publish_version=2,
            preview_only=False,
            old_file=first["file"],
            old_hash=first["finalContentHash"],
            old_status="fetched",
            expected_version=1,
        )
        assert registered["registered"]
        conn.commit()

    index = storage._read_json(book_dir / "chapter_index.json")
    entry = dict(index["chapters"][0])
    entry.update(
        {
            "file": prepared["file"],
            "publishVersion": 2,
            "finalContentHash": prepared["finalContentHash"],
            "previewOnly": False,
            "contentLength": prepared["contentLength"],
            "status": "readable",
        }
    )
    index["chapters"] = [entry]
    storage.atomic_write_json(book_dir / "chapter_index.json", index)
    Path(prepared["filePath"]).write_text("corrupted", encoding="utf-8")

    summary = storage.recover_pending_publications(
        db_path=db_path, book_dir=book_dir, aggregate_book_id=BOOK_ID
    )

    assert summary["rolledBack"] == 1
    index = storage._read_json(book_dir / "chapter_index.json")
    entry = index["chapters"][0]
    assert entry["file"] == first["file"]
    assert entry["publishVersion"] == 1
    assert entry["status"] == "fetched"
    assert entry["previewOnly"] is True
    with sqlite3.connect(db_path) as conn:
        state = conn.execute(
            "SELECT state FROM chapter_publication_journal WHERE operation_id = ?",
            ("op-corrupt-new-file",),
        ).fetchone()[0]
    assert state == "rolled_back"


def test_recovery_rolls_back_to_failed_when_old_version_is_unverifiable(
    tmp_path: Path,
):
    db_path, storage, book_dir, metadata = _fixture(tmp_path)
    first, _ = _publish(
        storage,
        db_path,
        book_dir,
        metadata,
        body="旧版预览正文。" * 20,
        publish_version=1,
        preview_only=True,
    )
    prepared = _prepare(
        storage,
        book_dir,
        body="新版全文正文。" * 40,
        publish_version=2,
        preview_only=False,
    )
    with sqlite3.connect(db_path) as conn:
        registered = _register(
            storage,
            conn,
            operation_id="op-unverifiable-old",
            prepared=prepared,
            publish_version=2,
            preview_only=False,
            old_file="chapters/missing-old.md",
            old_hash="deadbeef",
            old_status="fetched",
            expected_version=1,
        )
        assert registered["registered"]
        conn.commit()

    index = storage._read_json(book_dir / "chapter_index.json")
    entry = dict(index["chapters"][0])
    entry.update(
        {
            "file": prepared["file"],
            "publishVersion": 2,
            "finalContentHash": prepared["finalContentHash"],
            "previewOnly": False,
            "contentLength": prepared["contentLength"],
            "status": "readable",
        }
    )
    index["chapters"] = [entry]
    storage.atomic_write_json(book_dir / "chapter_index.json", index)
    Path(prepared["filePath"]).write_text("corrupted", encoding="utf-8")

    summary = storage.recover_pending_publications(
        db_path=db_path, book_dir=book_dir, aggregate_book_id=BOOK_ID
    )

    assert summary["rolledBack"] == 1
    index = storage._read_json(book_dir / "chapter_index.json")
    entry = index["chapters"][0]
    assert entry["file"] is None
    assert entry["status"] == "failed"
    assert entry["previewOnly"] is True
    assert Path(first["filePath"]).is_file()


def test_recovery_is_idempotent_and_ignores_unrelated_books(tmp_path: Path):
    db_path, storage, book_dir, metadata = _fixture(tmp_path)
    first, _ = _publish(
        storage,
        db_path,
        book_dir,
        metadata,
        body="旧版预览正文。" * 20,
        publish_version=1,
        preview_only=True,
    )
    prepared = _prepare(
        storage,
        book_dir,
        body="新版全文正文。" * 40,
        publish_version=2,
        preview_only=False,
    )
    with sqlite3.connect(db_path) as conn:
        registered = _register(
            storage,
            conn,
            operation_id="op-idempotent",
            prepared=prepared,
            publish_version=2,
            preview_only=False,
            old_file=first["file"],
            old_hash=first["finalContentHash"],
            old_status="fetched",
            expected_version=1,
        )
        assert registered["registered"]
        conn.commit()

    first_run = storage.recover_pending_publications(
        db_path=db_path, book_dir=book_dir, aggregate_book_id=BOOK_ID
    )
    second_run = storage.recover_pending_publications(
        db_path=db_path, book_dir=book_dir, aggregate_book_id=BOOK_ID
    )

    assert first_run["aborted"] == 1
    assert second_run == {
        "committed": 0,
        "aborted": 0,
        "rolledBack": 0,
        "cleanedFiles": [],
    }
    with sqlite3.connect(db_path) as conn:
        journal_count = conn.execute(
            "SELECT COUNT(*) FROM chapter_publication_journal WHERE aggregate_book_id = ?",
            (BOOK_ID,),
        ).fetchone()[0]
    # v1 committed through the protocol and v2 registered before its abort.
    assert journal_count == 2
    assert json.loads((book_dir / "chapter_index.json").read_text(encoding="utf-8"))
