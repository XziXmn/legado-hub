"""Tests that /api/subscribe/books/* reads from shared files, not DB truth."""

import json
import os
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend"))

from app.main import app
from app.services.library_books import LibraryBooksService
from app.services.shared_book_storage import SharedBookStorage
from app.services.user_subscriptions import UserSubscriptionsService
from app.storage.db import initialize_database


_PRIVATE_RESPONSE_KEYS = {
    "addedbyuserid",
    "addedbyusername",
    "aggregatepayloadjson",
    "authorization",
    "cookie",
    "cookies",
    "debug",
    "filepath",
    "password",
    "passwordhash",
    "path",
    "primarybookurl",
    "primarytocurl",
    "settingsjson",
    "sourcemap",
    "sourcemaprefresh",
    "sourcemapsummary",
    "sources",
    "trace",
}


@pytest.fixture
def client(tmp_path, monkeypatch):
    db = tmp_path / "test.db"
    monkeypatch.setattr("app.config.DB_PATH", db)
    monkeypatch.setattr("app.services.cache.DB_PATH", db)
    initialize_database(db)

    # Ensure shared storage writes under the temp directory.
    storage = SharedBookStorage(root=tmp_path / "library")
    service = LibraryBooksService(db_path=db, shared_book_storage=storage)
    subscription_service = UserSubscriptionsService(db_path=db)
    monkeypatch.setattr("app.api.subscribe.library_books_service", service)
    monkeypatch.setattr("app.api.legado.library_books_service", service)
    monkeypatch.setattr("app.api.subscribe.user_subscriptions_service", subscription_service)
    monkeypatch.setattr("app.services.library_books.library_books_service", service)

    class EmptyReadingScheduler:
        @staticmethod
        def _enabled_plugins():
            return []

        @staticmethod
        def _search_priority_plugins(plugins):
            return plugins

    class EmptyReadingSearchService:
        scheduler = EmptyReadingScheduler()

    monkeypatch.setattr(
        "app.api.subscribe._get_legado_search_service",
        lambda: EmptyReadingSearchService(),
    )

    tc = TestClient(app)
    login = tc.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
    if login.status_code != 200:
        pytest.skip(f"admin login unavailable: {login.status_code} {login.text}")
    return tc


def test_legado_manifest_is_anonymous_but_reading_requires_valid_bearer(client):
    import hashlib
    import sqlite3
    import uuid

    from app.services.user_auth import auth_service

    anonymous = TestClient(app)
    assert anonymous.get("/api/subscribe/legado/source").status_code == 401
    created = auth_service.create_access_user(f"source-{uuid.uuid4().hex[:8]}")
    manifest = anonymous.get(
        "/api/subscribe/legado/source",
        params={"code": created["accessCode"]},
    )
    assert manifest.status_code == 200
    assert manifest.json()[0]["loginUi"]

    protected_paths = [
        "/api/subscribe/legado/search?keyword=test",
        "/api/subscribe/legado/search/missing-job",
        "/api/subscribe/legado/explore",
        "/api/legado/book/not-a-book-id",
        "/api/legado/chapter/not-a-chapter-id",
        "/api/legado/chapter/not-a-chapter-id/reviews",
        "/api/legado/chapter/not-a-chapter-id/reviews/view",
    ]
    for path in protected_paths:
        response = anonymous.get(path)
        assert response.status_code == 401
        if path == "/api/subscribe/legado/explore":
            # 探索响应必须保持可解析：客户端会把 ruleBookInfo.init（"$.data"）
            # 套在它上面解析，401 时缺 data/items 会抛 PathNotFoundException。
            body = response.json()
            assert body["detail"] == "当前未登陆，请登陆后使用。"
            assert body["items"] == []
            assert body["data"]["items"] == []
        else:
            assert response.json() == {"detail": "当前未登陆，请登陆后使用。"}

    console_response = anonymous.get("/api/console/chapter/invalid")
    assert console_response.status_code == 401
    assert console_response.json() == {"detail": "请先登录"}

    assert client.get(
        "/api/subscribe/legado/search?keyword=test",
        headers={"Authorization": "Bearer invalid-session-token"},
    ).status_code == 401

    created = auth_service.create_access_user(f"reading-{uuid.uuid4().hex[:10]}")
    redeemed = anonymous.post(
        "/api/auth/access/redeem",
        json={"accessCode": created["accessCode"]},
    )
    assert redeemed.status_code == 200
    token = redeemed.json()["token"]
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    with sqlite3.connect(auth_service.db_path) as conn:
        before_last_seen = conn.execute(
            "SELECT last_seen_at FROM user_sessions WHERE session_id = ?",
            (token_hash,),
        ).fetchone()[0]

    bearer = TestClient(app)
    headers = {"Authorization": f"Bearer {token}"}
    assert bearer.get(
        "/api/subscribe/legado/search?keyword=test",
        headers=headers,
    ).status_code == 200
    assert bearer.get("/api/subscribe/legado/explore", headers=headers).status_code == 200

    with sqlite3.connect(auth_service.db_path) as conn:
        after_last_seen = conn.execute(
            "SELECT last_seen_at FROM user_sessions WHERE session_id = ?",
            (token_hash,),
        ).fetchone()[0]
    assert after_last_seen == before_last_seen


def test_legado_source_release_ignores_stale_runtime_version_and_updates_client_marker(monkeypatch):
    import app.core.legado_source as legado_source

    monkeypatch.setattr(
        legado_source,
        "load_aggregate_config",
        lambda: {"version": "0.0.1"},
    )

    # testserver is treated as LAN/local (same as localhost).
    source = legado_source.generate_legado_source("http://testserver")[0]

    assert source["bookSourceName"] == (
        f"LegadoHub 聚合·内网({legado_source._READER_RULE_VERSION})"
    )
    assert source["bookSourceUrl"] == "LegadoHub-LAN"
    assert "内网" in source["bookSourceGroup"]
    assert source["lastUpdateTime"] >= legado_source._reader_rule_version_stamp()
    assert f"规则版本 {legado_source._READER_RULE_VERSION}" in source["bookSourceComment"]
    assert "LegadoHub-LAN" in source["bookSourceComment"]
    assert (
        f'LEGADOHUB_RULE_VERSION = "{legado_source._READER_RULE_VERSION}"' in source["jsLib"]
    )
    assert source["lastUpdateTime"] > 1_700_000_000_000

    public = legado_source.generate_legado_source("https://books.example.com")[0]
    assert public["bookSourceName"] == f"LegadoHub 聚合({legado_source._READER_RULE_VERSION})"
    assert public["bookSourceUrl"] == "LegadoHub"
    assert public["bookSourceUrl"] != source["bookSourceUrl"]
    assert "内网" not in public["bookSourceName"]
    assert "公网书源" in public["bookSourceComment"]

    lan_ip = legado_source.generate_legado_source("http://192.168.1.10:8765")[0]
    assert lan_ip["bookSourceUrl"] == "LegadoHub-LAN"
    assert "·内网" in lan_ip["bookSourceName"]


def test_legado_source_update_marker_advances_with_comment_settings(tmp_path, monkeypatch):
    import app.core.legado_source as legado_source
    from app.core.app_config import AppConfig

    config_path = tmp_path / "app_config.json"
    config_path.write_text(
        json.dumps({"chapterComment": {"segmentEnabled": True}}),
        encoding="utf-8",
    )
    runtime_config = AppConfig(config_path)
    monkeypatch.setattr(
        legado_source.AppConfig,
        "get",
        staticmethod(lambda: runtime_config),
    )

    before = legado_source.generate_legado_source("http://testserver")[0]
    next_update_time = before["lastUpdateTime"] + 2_000
    config_path.write_text(
        json.dumps({"chapterComment": {"segmentEnabled": False}}),
        encoding="utf-8",
    )
    os.utime(
        config_path,
        ns=(next_update_time * 1_000_000, next_update_time * 1_000_000),
    )
    runtime_config.reload()

    after = legado_source.generate_legado_source("http://testserver")[0]

    assert after["lastUpdateTime"] == next_update_time
    assert after["lastUpdateTime"] > before["lastUpdateTime"]
    assert after["ruleContent"]["chapterComment"]["display"]["segment"]["enabled"] is False


@pytest.mark.parametrize("page", [True, "invalid", 1.5, 0, -1, 1001])
def test_subscription_search_rejects_invalid_page(client, page):
    response = client.post("/api/subscribe/search", json={"keyword": "页码测试", "page": page})

    assert response.status_code == 422
    assert response.json()["detail"] == "page 必须是 1 到 1000 的整数"


def _insert_book(
    db_path: Path,
    aggregate_book_id: str,
    name: str,
    author: str,
    *,
    published: bool = False,
    chapter_count: int = 0,
    visible_chapter_count: int = 0,
) -> None:
    import sqlite3

    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO aggregate_book_tasks (
                aggregate_book_id, canonical_name, canonical_author, name, author,
                cover_url, intro, word_count, aggregate_payload_json, primary_book_id,
                primary_source_id, primary_source_name, primary_book_url, primary_toc_url,
                added_by_user_id, start_chapter_index, total_chapters_at_subscribe,
                initial_snapshot_last_index, backfill_started, auto_archive_on_complete,
                search_visibility_status, book_status, total_chapters, processed_chapters,
                visible_processed_chapters, failed_chapters, total_tokens, status,
                settings_json, current_policy_version, interval_minutes, last_check_time,
                next_check_time, error_count, last_error, ai_enabled, last_processed_at,
                archived_at, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, '', '', '', ?, 'src:book', 'src', 'src', '', '',
                      'user-1', 1, 10, 0, 0, 1, 'hidden', 'ongoing', 0, 0, 0, 0, 0, 'active',
                      '{}', 1, 60, NULL, NULL, 0, '', 1, NULL, NULL, datetime('now'), datetime('now'))
            """,
            (
                aggregate_book_id,
                name,
                author,
                name,
                author,
                json.dumps({"name": name, "author": author, "primarySourceId": "src"}, ensure_ascii=False),
            ),
        )
        if published:
            conn.execute(
                """
                UPDATE aggregate_book_tasks
                SET search_visibility_status = 'visible', total_chapters = ?,
                    processed_chapters = ?, visible_processed_chapters = ?
                WHERE aggregate_book_id = ?
                """,
                (chapter_count, chapter_count, visible_chapter_count, aggregate_book_id),
            )
        conn.commit()


def _write_shared_files(
    storage: SharedBookStorage,
    aggregate_book_id: str,
    name: str,
    author: str,
    *,
    chapter_specs: list[tuple[int, str, bool]] | None = None,
    include_source_ids: bool = True,
) -> None:
    specs = chapter_specs or [(1, "第一章", False), (2, "第二章", False)]
    preview_count = sum(1 for _, _, preview_only in specs if preview_only)
    metadata = storage.build_shared_metadata(
        {
            "name": name,
            "author": author,
            "primarySourceId": "src",
            "primarySourceName": "Src",
            "sources": [
                {
                    "sourceId": "src",
                    "sourceName": "Source",
                    "bookId": "src:book",
                    "bookUrl": "https://example.com/book",
                    "tocUrl": "https://example.com/toc",
                    "score": 100,
                }
            ],
            "bookState": {
                "chapterCount": len(specs),
                "readableChapterCount": len(specs),
                "previewChapterCount": preview_count,
                "processedChapterCount": len(specs),
            },
        }
    )
    metadata["sourceMap"] = {
        "summary": metadata.get("sourceMapSummary", []),
        "health": {"lastVerifiedAt": "2026-06-26T00:00:00+00:00", "status": "healthy", "missingCriticalSource": False},
    }

    chapter_files = []
    chapter_entries = []
    for idx, title, preview_only in specs:
        ch_id = f"src:ch{idx}"
        trace = {
            "schemaVersion": 1,
            "chapterIndex": idx,
            "chapterTitle": title,
            "chapterStatus": "readable",
            "previewOnly": preview_only,
            "isVip": preview_only,
            "primarySource": {"sourceId": "src", "chapterId": ch_id, "wordCount": 100},
        }
        body = f"{title} {'付费预览正文' if preview_only else '完整免费正文'}"
        markdown = storage.render_chapter_markdown(title=title, body=body, trace_payload=trace)
        path = storage.chapter_markdown_path(book_name=name, author=author, chapter_index=idx, title=title)
        chapter_files.append((path, markdown))
        chapter_entries.append(
            {
                "index": idx,
                "title": title,
                "file": f"chapters/{path.name}",
                "status": "readable",
                "sourceChapterId": ch_id if include_source_ids else "",
                "isVip": preview_only,
            }
        )

    chapter_index = {"schemaVersion": 1, "bookId": aggregate_book_id, "chapters": chapter_entries}
    storage.write_book_bundle(
        metadata_path=storage.metadata_path(book_name=name, author=author),
        metadata_payload=metadata,
        chapter_index_path=storage.chapter_index_path(book_name=name, author=author),
        chapter_index_payload=chapter_index,
        chapter_files=chapter_files,
    )


def _reader_client(db_path: Path, username: str) -> tuple[TestClient, dict]:
    import sqlite3

    from app.services.user_auth import auth_service

    password = f"{username}-password"
    user = auth_service.get_user_by_username(username)
    if not user:
        user = auth_service.create_user(username, password, role="user")
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            INSERT OR IGNORE INTO users (user_id, username, password_hash, role)
            VALUES (?, ?, 'test-hash', 'user')
            """,
            (user["userId"], username),
        )
        conn.commit()
    reader = TestClient(app)
    login = reader.post(
        "/api/auth/access/redeem",
        json={"accessCode": auth_service.build_access_code(username, password)},
    )
    assert login.status_code == 200
    return reader, user


def _assert_no_private_response_fields(payload) -> None:
    if isinstance(payload, dict):
        for key, value in payload.items():
            assert key.casefold() not in _PRIVATE_RESPONSE_KEYS, f"private response field: {key}"
            _assert_no_private_response_fields(value)
    elif isinstance(payload, list):
        for item in payload:
            _assert_no_private_response_fields(item)

    serialized = json.dumps(payload, ensure_ascii=False)
    assert "https://example.com/book" not in serialized
    assert "https://example.com/toc" not in serialized


def test_get_library_book_reads_shared_metadata_not_db_sources(client, tmp_path, monkeypatch):
    db = tmp_path / "test.db"
    storage = SharedBookStorage(root=tmp_path / "library")
    service = LibraryBooksService(db_path=db, shared_book_storage=storage)
    monkeypatch.setattr("app.api.subscribe.library_books_service", service)

    book_id = "book-shared-read-1"
    _insert_book(db, book_id, "测试书", "作者")
    _write_shared_files(storage, book_id, "测试书", "作者")

    response = client.get(f"/api/subscribe/books/{book_id}")
    assert response.status_code == 200
    data = response.json()
    assert data["found"] is True
    assert data["book"]["aggregateBookId"] == book_id
    assert "primaryBookUrl" not in data["book"]
    assert "primaryTocUrl" not in data["book"]
    assert "settingsJson" not in data["book"]
    assert "addedByUserId" not in data["book"]
    assert "bookState" in data
    assert data["bookState"]["readableChapterCount"] == 2

    assert "sources" not in data
    assert "sourceMap" not in data
    assert "sourceMapRefresh" not in data
    payload = data.get("payload")
    assert payload is None, "private payload must not be exposed to subscribe endpoint"


def test_list_library_book_chapters_reads_shared_files(client, tmp_path, monkeypatch):
    db = tmp_path / "test.db"
    storage = SharedBookStorage(root=tmp_path / "library")
    service = LibraryBooksService(db_path=db, shared_book_storage=storage)
    monkeypatch.setattr("app.api.subscribe.library_books_service", service)

    book_id = "book-shared-read-2"
    _insert_book(db, book_id, "测试书二", "作者二")
    _write_shared_files(storage, book_id, "测试书二", "作者二")

    response = client.get(f"/api/subscribe/books/{book_id}/chapters")
    assert response.status_code == 200
    data = response.json()
    assert data["total"] == 2
    items = data["items"]
    assert len(items) == 2
    assert items[0]["chapterIndex"] == 1
    assert items[0]["hasContent"] is True
    assert items[0]["status"] == "readable"
    assert items[0]["readChapterId"].startswith("legadohub_ai_aggregate:"), f"readChapterId must be encoded aggregate ID, got: {items[0]['readChapterId']}"
    assert not items[0]["readChapterId"].isdigit(), "readChapterId must not be a numeric chapter index"
    assert "sourceChapterId" not in items[0]
    assert "primarySourceChapterUrl" not in items[0]
    assert "processed_content" not in items[0]

    filtered = client.get(
        f"/api/subscribe/books/{book_id}/chapters",
        params={"keyword": "第二"},
    )
    assert filtered.status_code == 200
    assert [item["title"] for item in filtered.json()["items"]] == ["第二章"]


def test_chapter_list_reads_only_requested_page_files(client, tmp_path, monkeypatch):
    import app.api.subscribe as subscribe_api

    db = tmp_path / "test.db"
    storage = SharedBookStorage(root=tmp_path / "library")
    service = LibraryBooksService(db_path=db, shared_book_storage=storage)
    monkeypatch.setattr(subscribe_api, "library_books_service", service)

    book_id = "book-page-read-count"
    _insert_book(db, book_id, "分页读取测试书", "作者")
    _write_shared_files(
        storage,
        book_id,
        "分页读取测试书",
        "作者",
        chapter_specs=[
            (1, "第一章", False),
            (2, "第二章", False),
            (3, "第三章", False),
        ],
    )

    original_read_text = Path.read_text
    markdown_reads: list[Path] = []

    def tracked_read_text(path: Path, *args, **kwargs):
        if path.suffix == ".md":
            markdown_reads.append(path)
        return original_read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", tracked_read_text)
    response = client.get(
        f"/api/subscribe/books/{book_id}/chapters",
        params={"page": 2, "pageSize": 1},
    )

    assert response.status_code == 200
    assert [item["title"] for item in response.json()["items"]] == ["第二章"]
    assert len(markdown_reads) == 1
    assert markdown_reads[0].suffix == ".md"


def test_legado_published_search_pages_in_database_without_metadata_reads(
    client, tmp_path, monkeypatch
):
    import app.api.subscribe as subscribe_api

    service = subscribe_api.library_books_service
    for index in range(25):
        _insert_book(
            service.db_path,
            f"book-paged-{index:02d}",
            f"分页书 {index:02d}",
            "分页作者",
            published=True,
            chapter_count=1,
            visible_chapter_count=1,
        )

    monkeypatch.setattr(
        service,
        "_attach_book_state_summary",
        lambda _item: pytest.fail("published paging must not read per-book metadata"),
    )
    first = client.get(
        "/api/subscribe/legado/search",
        params={"keyword": "分页书", "page": 1},
    )
    second = client.get(
        "/api/subscribe/legado/search",
        params={"keyword": "分页书", "page": 2},
    )
    third = client.get(
        "/api/subscribe/legado/search",
        params={"keyword": "分页书", "page": 3},
    )
    second_retry = client.get(
        "/api/subscribe/legado/search",
        params={"keyword": "分页书", "page": 2},
    )

    assert first.status_code == 200
    assert second.status_code == 200
    assert third.status_code == 200
    assert second_retry.status_code == 200
    # 0.5.1: a pure-local pool keeps paging 25 shared books as 20 / 5 / 0.
    assert len(first.json()["items"]) == 20
    assert len(second.json()["items"]) == 5
    assert len(third.json()["items"]) == 0
    assert "debug" not in first.json()
    assert "debug" not in second.json()
    assert "debug" not in third.json()
    first_ids = [item["aggregateBookId"] for item in first.json()["items"]]
    second_ids = [item["aggregateBookId"] for item in second.json()["items"]]
    assert first_ids
    assert second_ids
    assert len(set(first_ids + second_ids)) == 25
    # Retrying a fixed page returns the same ordered ids, never the next page.
    assert [item["aggregateBookId"] for item in second_retry.json()["items"]] == second_ids


def test_legado_search_includes_published_book_when_third_party_snapshot_is_empty(client):
    import app.api.subscribe as subscribe_api

    aggregate_book_id = "book-empty-third-party-search"
    _insert_book(
        subscribe_api.library_books_service.db_path,
        aggregate_book_id,
        "空快照聚合书",
        "聚合作者",
        published=True,
        chapter_count=1,
        visible_chapter_count=1,
    )

    result = subscribe_api._legado_search_payload(
        keyword="空快照聚合书",
        page=1,
        base_api="http://testserver",
        user_id="reader-empty-snapshot",
        allowed_source_ids={"fixture_thirdparty"},
        snapshot={
            "jobId": "empty-third-party-job",
            "status": "completed",
            "items": [],
        },
    )

    assert [item["aggregateBookId"] for item in result["items"]] == [aggregate_book_id]
    assert result["items"][0]["sourceId"] == "legadohub_ai_aggregate"



@pytest.mark.asyncio
async def test_legado_search_wait_page_window(monkeypatch):
    import app.api.subscribe as subscribe_api

    class RunningSession:
        status = "running"
        live_items: list = []

    class SearchService:
        @staticmethod
        def get_session(_job_id):
            return RunningSession()

    class Clock:
        now = 0.0

        def time(self):
            return self.now

    clock = Clock()

    async def advance_clock(seconds):
        clock.now += seconds

    monkeypatch.setattr(subscribe_api.asyncio, "get_running_loop", lambda: clock)
    monkeypatch.setattr(subscribe_api.asyncio, "sleep", advance_clock)

    completed = await subscribe_api._wait_for_legado_search(
        SearchService(),
        "slow-reader-job",
        650,
        stop_on_first_result=True,
    )
    assert completed == "deadline"
    assert 0.65 <= clock.now < 0.66


@pytest.mark.asyncio
async def test_legado_search_wait_stops_on_first_third_party_item(monkeypatch):
    import app.api.subscribe as subscribe_api
    from app.source_plugins.id_codec import encode_book_id

    book_id = encode_book_id(
        "fixture_thirdparty",
        "https://example.com/book/first-hit",
    )

    class Session:
        def __init__(self):
            self.status = "running"
            self.live_items: list[dict] = []

    session = Session()

    class SearchService:
        @staticmethod
        def get_session(_job_id):
            return session

    class Clock:
        now = 0.0

        def time(self):
            return self.now

    clock = Clock()
    polls = {"n": 0}

    async def advance_clock(seconds):
        clock.now += seconds
        polls["n"] += 1
        if polls["n"] >= 2:
            session.live_items = [
                {
                    "sourceId": "fixture_thirdparty",
                    "name": "命中",
                    "bookId": book_id,
                }
            ]

    monkeypatch.setattr(subscribe_api.asyncio, "get_running_loop", lambda: clock)
    monkeypatch.setattr(subscribe_api.asyncio, "sleep", advance_clock)

    completed = await subscribe_api._wait_for_legado_search(
        SearchService(),
        "first-hit-job",
        120_000,
        stop_on_first_result=True,
        known_book_ids=set(),
        base_api="http://testserver",
        allowed_source_ids={"fixture_thirdparty"},
    )
    assert completed == "ready"
    assert clock.now < 1.0


@pytest.mark.asyncio
async def test_legado_search_page1_short_wait_keeps_job_running(monkeypatch):
    """page=1 returns after short wait; does not cancel the third-party job."""
    import app.api.subscribe as subscribe_api
    from app.source_plugins.id_codec import encode_book_id

    partial_book_id = encode_book_id(
        "fixture_thirdparty",
        "https://example.com/book/early-ready",
    )

    class Job:
        job_id = "reader-page1-job"

    class SearchService:
        cancelled_job_ids: list[str] = []

        @staticmethod
        def create_job(*, keyword, page, source_ids, search_mode):
            assert page == 1
            return Job()

        @classmethod
        def cancel_job(cls, job_id):
            cls.cancelled_job_ids.append(job_id)
            return True

        @staticmethod
        def get_session(_job_id):
            class Running:
                status = "running"
                live_items = [{"name": "hit"}]

            return Running()

        @staticmethod
        def session_snapshot(job_id, *, base_api, include_official_sources):
            return {
                "jobId": job_id,
                "keyword": "分页续搜",
                "page": 1,
                "status": "running",
                "liveSearchPending": True,
                "items": [
                    {
                        "sourceId": "fixture_thirdparty",
                        "sourceName": "Fixture Third Party",
                        "name": "首个结果",
                        "author": "测试作者",
                        "bookId": partial_book_id,
                    }
                ],
            }

    async def ready_wait(*_args, **_kwargs):
        return "ready"

    async def no_deadline(*_args, **_kwargs):
        return None

    service = SearchService()
    monkeypatch.setattr(subscribe_api, "_get_legado_search_service", lambda: service)
    monkeypatch.setattr(
        subscribe_api,
        "_third_party_search_source_ids",
        lambda _service: ["fixture_thirdparty"],
    )
    monkeypatch.setattr(subscribe_api, "_wait_for_legado_search", ready_wait)
    monkeypatch.setattr(subscribe_api, "_enforce_legado_search_deadline", no_deadline)
    monkeypatch.setattr(subscribe_api, "_legado_search_owners", {})
    monkeypatch.setattr(subscribe_api, "_legado_search_progress", {})
    monkeypatch.setattr(
        subscribe_api,
        "_collect_library_search_items",
        lambda **_kwargs: [],
    )

    result = await subscribe_api._legado_search_response(
        keyword="分页续搜",
        page=1,
        wait_ms=0,
        base_api="http://testserver",
        user_id="reader-early",
    )

    assert service.cancelled_job_ids == []
    assert result["liveSearchPending"] is True
    assert result["status"] == "running"
    assert result["jobId"] == Job.job_id
    assert [item["bookId"] for item in result["items"]] == [partial_book_id]


@pytest.mark.asyncio
async def test_legado_search_page2_returns_only_new_third_party_items(monkeypatch):
    import app.api.subscribe as subscribe_api
    from app.source_plugins.id_codec import encode_book_id

    first_id = encode_book_id(
        "fixture_thirdparty", "https://example.com/book/one"
    )
    second_id = encode_book_id(
        "fixture_thirdparty", "https://example.com/book/two"
    )

    class SearchService:
        @staticmethod
        def get_session(_job_id):
            class Running:
                status = "running"
                live_items = []

            return Running()

        @staticmethod
        def session_snapshot(job_id, *, base_api, include_official_sources):
            return {
                "jobId": job_id,
                "status": "running",
                "items": [
                    {
                        "sourceId": "fixture_thirdparty",
                        "name": "第一本",
                        "bookId": first_id,
                    },
                    {
                        "sourceId": "fixture_thirdparty",
                        "name": "第二本",
                        "bookId": second_id,
                    },
                ],
            }

        @staticmethod
        def cancel_job(_job_id):
            return True

    async def ready_wait(*_args, **_kwargs):
        return "ready"

    service = SearchService()
    monkeypatch.setattr(subscribe_api, "_get_legado_search_service", lambda: service)
    monkeypatch.setattr(
        subscribe_api,
        "_third_party_search_source_ids",
        lambda _service: ["fixture_thirdparty"],
    )
    monkeypatch.setattr(subscribe_api, "_wait_for_legado_search", ready_wait)
    monkeypatch.setattr(
        subscribe_api,
        "_legado_search_owners",
        {"job-continue": {"reader-page2"}},
    )
    monkeypatch.setattr(
        subscribe_api,
        "_legado_search_progress",
        {
            "reader-page2\n分页续搜\nlan": {
                "job_id": "job-continue",
                "started_at": __import__("time").time(),
                "emitted_ids": {first_id},
            }
        },
    )

    result = await subscribe_api._legado_search_response(
        keyword="分页续搜",
        page=2,
        wait_ms=0,
        base_api="http://testserver",
        user_id="reader-page2",
    )
    assert [item["bookId"] for item in result["items"]] == [second_id]
    assert result["jobId"] == "job-continue"


def test_legado_search_wait_ms_bounds(client, monkeypatch):
    import app.api.subscribe as subscribe_api

    observed: list[int] = []

    async def fake_search_response(**kwargs):
        observed.append(kwargs["wait_ms"])
        return {"items": [], "status": "completed", "liveSearchPending": False}

    monkeypatch.setattr(subscribe_api, "_legado_search_response", fake_search_response)

    default_response = client.get(
        "/api/subscribe/legado/search",
        params={"keyword": "默认超时边界"},
    )
    exact_response = client.get(
        "/api/subscribe/legado/search",
        params={"keyword": "精确超时边界", "waitMs": 120_000},
    )
    too_long_response = client.get(
        "/api/subscribe/legado/search",
        params={"keyword": "超时边界", "waitMs": 120_001},
    )

    assert default_response.status_code == 200
    assert exact_response.status_code == 200
    assert observed == [0, 120_000]
    assert too_long_response.status_code == 422
    assert too_long_response.json()["detail"] == "waitMs 超出允许范围"


def test_legado_search_prioritizes_current_reader_subscription_without_private_fields(
    client, monkeypatch
):
    import sqlite3

    import app.api.subscribe as subscribe_api
    from app.source_plugins.id_codec import encode_book_id

    service = subscribe_api.library_books_service
    published_id = "book-merged-search"
    other_published_id = "book-merged-search-other"
    unreadable_published_id = "book-merged-search-unreadable"
    _insert_book(
        service.db_path,
        published_id,
        "合并搜索测试书 已订阅",
        "聚合作者",
        published=True,
        chapter_count=1,
        visible_chapter_count=1,
    )
    _insert_book(
        service.db_path,
        other_published_id,
        "合并搜索测试书 其他共享书",
        "聚合作者",
        published=True,
        chapter_count=1,
        visible_chapter_count=1,
    )
    _insert_book(
        service.db_path,
        unreadable_published_id,
        "合并搜索测试书 尚无可读章节",
        "聚合作者",
        published=True,
        chapter_count=1,
        visible_chapter_count=0,
    )

    current_user = client.get("/api/auth/me").json()["user"]
    other_user_id = "reader-other-subscription"
    with sqlite3.connect(service.db_path) as conn:
        conn.executemany(
            """
            INSERT OR IGNORE INTO users (user_id, username, password_hash, role)
            VALUES (?, ?, 'test-hash', 'user')
            """,
            [
                (current_user["userId"], current_user["username"]),
                (other_user_id, "reader-other-subscription"),
            ],
        )
        conn.commit()
    subscribe_api.user_subscriptions_service.ensure(current_user["userId"], published_id)
    subscribe_api.user_subscriptions_service.ensure(
        current_user["userId"], unreadable_published_id
    )
    subscribe_api.user_subscriptions_service.ensure(other_user_id, other_published_id)

    class Metadata:
        id = "fixture_thirdparty"
        name = "Fixture Third Party"
        enabled = True

        @staticmethod
        def is_official_source():
            return False

    class Plugin:
        metadata = Metadata()
        capabilities = ["search", "detail", "toc", "chapter"]

    class Scheduler:
        @staticmethod
        def _enabled_plugins():
            return [Plugin()]

        @staticmethod
        def _search_priority_plugins(plugins):
            return plugins

    class Job:
        job_id = "reader-job"

    class Session:
        status = "completed"

    class SearchService:
        scheduler = Scheduler()

        @staticmethod
        def create_job(*, keyword, page, source_ids, search_mode):
            assert keyword == "合并搜索测试书"
            assert page == 1
            assert source_ids == ["fixture_thirdparty"]
            assert search_mode == "source_lan"
            return Job()

        @staticmethod
        def get_session(job_id):
            assert job_id == "reader-job"
            return Session()

        @staticmethod
        def session_snapshot(job_id, *, base_api, include_official_sources):
            assert job_id == "reader-job"
            assert include_official_sources is False
            published_book = service.page_published_books(
                keyword="合并搜索测试书",
                page=1,
                page_size=20,
            )["items"][0]
            aggregate_item = service.build_search_injected_item(
                published_book,
                base_api=base_api,
            )
            aggregate_item["score"] = 200
            third_party_book_id = encode_book_id(
                "fixture_thirdparty",
                "https://example.com/book/merged",
            )
            official_book_id = encode_book_id(
                "qidian_com_app",
                "https://m.qidian.com/book/1",
            )
            return {
                "jobId": job_id,
                "keyword": "合并搜索测试书",
                "page": 1,
                "status": "completed",
                "liveSearchPending": False,
                "items": [
                    {
                        "sourceId": "fixture_thirdparty",
                        "sourceName": "Fixture Third Party",
                        "name": "合并搜索测试书",
                        "author": "第三方作者",
                        "lastChapter": "第三章",
                        "bookId": third_party_book_id,
                        "bookUrl": "https://example.com/book/merged",
                        "rawBookUrl": "https://example.com/book/merged",
                        "score": 250,
                        "debug": {"cookie": "must-not-leak"},
                        "path": "must-not-leak",
                    },
                    aggregate_item,
                    {
                        "sourceId": "qidian_com_app",
                        "sourceName": "Official",
                        "name": "不应出现",
                        "bookId": official_book_id,
                    },
                ],
            }

    monkeypatch.setattr(subscribe_api, "_get_legado_search_service", lambda: SearchService())
    monkeypatch.setattr(subscribe_api, "_legado_search_owners", {})
    with sqlite3.connect(service.db_path) as conn:
        before_aggregate = conn.execute("SELECT COUNT(*) FROM aggregate_book_tasks").fetchone()[0]
        before_subscriptions = conn.execute("SELECT COUNT(*) FROM user_book_subscriptions").fetchone()[0]

    response = client.get(
        "/api/subscribe/legado/search",
        params={"keyword": "合并搜索测试书", "waitMs": 0},
    )

    assert response.status_code == 200
    items = response.json()["items"]
    assert [item["sourceId"] for item in items] == [
        "legadohub_ai_aggregate",
        "legadohub_ai_aggregate",
        "fixture_thirdparty",
    ]
    assert [item["aggregateBookId"] for item in items[:2]] == [
        published_id,
        other_published_id,
    ]
    assert unreadable_published_id not in {
        item.get("aggregateBookId", "") for item in items
    }
    assert items[2]["readingLastChapter"] == "Fixture Third Party · 第三章"
    assert items[2]["bookUrl"].startswith("http://testserver/api/legado/book/")
    assert "rawBookUrl" not in items[2]
    assert "debug" not in items[2]
    assert "path" not in items[2]

    other_reader_result = subscribe_api._legado_search_payload(
        keyword="合并搜索测试书",
        page=1,
        base_api="http://testserver",
        user_id=other_user_id,
        allowed_source_ids={"fixture_thirdparty"},
        snapshot=SearchService.session_snapshot(
            "reader-job",
            base_api="http://testserver",
            include_official_sources=False,
        ),
    )
    assert [item["aggregateBookId"] for item in other_reader_result["items"][:2]] == [
        other_published_id,
        published_id,
    ]
    with sqlite3.connect(service.db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM aggregate_book_tasks").fetchone()[0] == before_aggregate
        assert conn.execute("SELECT COUNT(*) FROM user_book_subscriptions").fetchone()[0] == before_subscriptions


def test_legado_reads_only_published_shared_content_without_db_side_effects(
    client, tmp_path, monkeypatch
):
    import sqlite3
    import app.api.legado as legado_api

    monkeypatch.delenv("LEGADOHUB_PUBLIC_BASE_URL", raising=False)

    from app.core.legado_source import generate_legado_source
    from app.services.library_books import make_library_book_id

    db = tmp_path / "test.db"
    storage = SharedBookStorage(root=tmp_path / "library")
    service = LibraryBooksService(db_path=db, shared_book_storage=storage)
    monkeypatch.setattr("app.api.subscribe.library_books_service", service)
    monkeypatch.setattr("app.api.legado.library_books_service", service)

    async def empty_reviews(_chapter_id: str, **_kwargs) -> dict:
        return {
            "authorReviews": [],
            "chapterEnd": [],
            "hotParagraphReviews": [],
            "summary": {"totalReviews": 0, "chapterEndCount": 0},
        }

    monkeypatch.setattr(legado_api, "_chapter_reviews", empty_reviews)

    hidden_id = "book-reading-hidden"
    published_id = "book-reading-published"
    _insert_book(db, hidden_id, "阅读契约测试书隐藏", "作者")
    _insert_book(
        db,
        published_id,
        "阅读契约测试书",
        "作者",
        published=True,
        chapter_count=4,
        visible_chapter_count=3,
    )
    _write_shared_files(
        storage,
        published_id,
        "阅读契约测试书",
        "作者",
        chapter_specs=[
            (1, "第一章", False),
            (2, "第二章", False),
            (3, "第三章", False),
            (4, "第四章 付费", True),
        ],
        include_source_ids=False,
    )
    from app.services.aggregate_virtual_source import (
        VIRTUAL_SOURCE_ID,
        make_aggregate_chapter_url,
    )
    from app.source_plugins.id_codec import encode_chapter_id

    with sqlite3.connect(db) as conn:
        for index, title in enumerate(("第一章", "第二章", "第三章", "第四章 付费"), start=1):
            source_chapter_id = f"src:ch{index}"
            aggregate_url = make_aggregate_chapter_url(
                aggregate_book_id=published_id,
                source_chapter_id=source_chapter_id,
                title=title,
                index=index,
            )
            conn.execute(
                """
                INSERT INTO aggregate_chapter_tasks (
                    chapter_id, aggregate_book_id, source_chapter_id,
                    chapter_index, title, status, preview_only, volume_name
                ) VALUES (?, ?, ?, ?, ?, 'processed', ?, ?)
                """,
                (
                    encode_chapter_id(VIRTUAL_SOURCE_ID, aggregate_url),
                    published_id,
                    source_chapter_id,
                    index,
                    title,
                    int(index == 4),
                    "正文卷" if index <= 2 else "死海骑士团",
                ),
            )
        conn.execute(
            """
            UPDATE aggregate_chapter_tasks
            SET last_processed_at = '2026-07-21T03:28:03.696059+00:00'
            WHERE aggregate_book_id = ? AND chapter_index = 1
            """,
            (published_id,),
        )
        conn.commit()

    source = generate_legado_source("http://testserver")[0]
    max_source = generate_legado_source("http://testserver", reader="max")[0]
    assert len(generate_legado_source("http://testserver")) == 1
    assert max_source["bookSourceUrl"] == "LegadoHub-LAN-Max"
    assert "·Max" in max_source["bookSourceName"]
    assert "Legado-Max" in max_source["bookSourceGroup"]
    assert "reviewBubbles=1" in max_source["ruleContent"]["content"]
    assert "reviewBubbles=1" not in source["ruleContent"]["content"]
    assert "chapterComment" not in max_source["ruleContent"]
    assert max_source["loginUrl"] == source["loginUrl"]
    assert source["searchUrl"].startswith("@js:")
    assert 'var _base = "http://testserver"' in source["searchUrl"]
    assert "/api/subscribe/legado/search" in source["searchUrl"]
    assert "waitMs" not in source["searchUrl"]
    assert source["enabledExplore"] is True
    assert source["exploreUrl"].startswith("@js:")
    assert "/api/subscribe/legado/explore" in source["exploreUrl"]
    # 分类串必须是单行：Legado 按换行拆分 exploreUrl 结果，多行会把 JS 当分组标题。
    explore_last_line = source["exploreUrl"].rstrip().splitlines()[-1]
    assert "'已发布书库::'" in explore_last_line
    assert "/api/subscribe/legado/explore?page={{page}}" in explore_last_line
    assert source["ruleToc"]["isVip"] == "$.isVip"
    assert source["ruleToc"]["isPay"] == "$.isPay"
    assert "isVolume" in source["ruleToc"]
    assert "isVolume" in max_source["ruleToc"]
    assert "result.isVolume" in source["ruleToc"]["chapterUrl"]
    assert "reader=max" in max_source["ruleBookInfo"]["tocUrl"]
    assert "result.isVolume" in max_source["ruleToc"]["chapterUrl"]
    assert "reader=max" not in source["ruleBookInfo"]["tocUrl"]
    login_ui = json.loads(source["loginUi"])
    assert [item["name"] for item in login_ui] == ["订阅", "书库"]
    assert "/api/auth/access/redeem" in source["loginUrl"]
    assert "/api/auth/access/me" in source["loginUrl"]
    assert "/api/auth/access/logout" in source["loginUrl"]
    assert 'typeof result !== "undefined"' in source["loginUrl"]
    assert source["loginUrl"].index("var mapped = info.get(name)") < source["loginUrl"].index("info.containsKey(name)")
    assert source["loginUrl"].index("var direct = info[name]") < source["loginUrl"].index("info.containsKey(name)")
    assert "typeof info.get" not in source["loginUrl"]
    assert "info.containsKey(name)" in source["loginUrl"]
    assert "function login()" in source["loginUrl"]
    assert "source.putLoginInfo(\"{}\")" in source["loginUrl"]
    assert "java.ajax(LEGADOHUB_BASE + path" in source["loginUrl"]
    assert "response.body()" not in source["loginUrl"]
    assert "response.code()" not in source["loginUrl"]
    assert "java.log" not in source["loginUrl"]
    assert "data:contentUrl;base64" in source["ruleToc"]["chapterUrl"]
    assert "type: 'legadoHub'" in source["ruleToc"]["chapterUrl"]
    assert "qingci" not in source["ruleToc"]["chapterUrl"].lower()
    assert "java.hexDecodeToString(payload)" in source["ruleContent"]["content"]
    assert "legadoHubAjax(contentUrl)" in source["ruleContent"]["content"]
    assert "java.ajax(contentUrl)" in source["ruleContent"]["content"]
    assert 'legadoHubReviewRoot(contentUrl) + "/reviews"' not in source["ruleContent"]["content"]
    assert "hasReaderCapability" not in source["ruleContent"]["content"]
    assert "legadoHubDecorateChapterReviewOnly" not in source["jsLib"]
    assert "legadoHubDecorateReviews" not in source["jsLib"]
    assert "function legadoHubChapterEndReviewCount" in source["jsLib"]
    assert "function legadoHubSourceBase" in source["jsLib"]
    assert "function legadoHubRewriteApiUrl" in source["jsLib"]
    assert "legadoHubRewriteApiUrl(contentUrl)" in source["ruleContent"]["content"]
    assert "legadoHubRewriteApiUrl(contentUrl)" in source["ruleToc"]["chapterUrl"]
    chapter_comment = source["ruleContent"]["chapterComment"]
    assert chapter_comment["protocolVersion"] == 2
    assert chapter_comment["display"]["segment"]["enabled"] is True
    assert chapter_comment["display"]["segment"]["preset"] == "count"
    assert chapter_comment["display"]["page"]["enabled"] is True
    assert chapter_comment["display"]["chapter"]["enabled"] is True
    assert "matchedParagraphIndex" in chapter_comment["data"]
    assert "matchedParagraphCount" in chapter_comment["data"]
    assert "pageEligible: true" in chapter_comment["data"]
    assert "chapterEndHot" in chapter_comment["data"]
    assert "chapterHot.concat(chapterEnd)" in chapter_comment["data"]
    assert "authorReviews" in chapter_comment["data"]
    assert "badge: '作家说'" in chapter_comment["data"]
    assert "author: author" in chapter_comment["data"]
    assert "version: 2" in chapter_comment["data"]
    assert "version: 1" not in chapter_comment["data"]
    assert "preview:" not in chapter_comment["data"]
    assert "previews: chapterPreviews" in chapter_comment["data"]
    assert "chapterPreviews.length >= 3" in chapter_comment["data"]
    assert "var key = '$' + String" in chapter_comment["data"]
    assert "legadoHubChapterEndReviewCount(reviews)" in chapter_comment["data"]
    assert chapter_comment["url"].startswith("@js:")
    assert chapter_comment["data"].startswith("@js:")
    assert chapter_comment["action"].startswith("@js:")
    assert "commentScope === 'page'" in chapter_comment["action"]
    assert "commentScope === 'segment'" in chapter_comment["action"]
    assert "commentScope === 'chapter'" in chapter_comment["action"]
    assert "chapter.getAbsoluteURL" in chapter_comment["action"]
    assert "typeof baseCandidate !== 'function'" in chapter_comment["action"]
    assert "legadoHubRewriteApiUrl(contentUrl)" in chapter_comment["action"]
    assert "legadoHubRewriteApiUrl(contentUrl)" in chapter_comment["url"]
    assert "sourceWebView" in chapter_comment["action"]
    assert "paragraphIds=" in chapter_comment["action"]
    assert "Authorization" not in chapter_comment["action"]
    assert "legadoHubPageHotReviewEntry" not in source["jsLib"]
    assert "legadoHubReviewTheme" not in source["jsLib"]
    assert "legadoHubOpenReviews" not in source["jsLib"]
    assert "legadohub_session" not in source["jsLib"]
    assert "heightPercentage: 0.78" not in source["jsLib"]
    assert "heightRatio: 0.78" in chapter_comment["action"]
    assert "ruleReview" not in source
    assert "LH1." not in json.dumps(source, ensure_ascii=False)

    search = client.get("/api/subscribe/legado/search", params={"keyword": "阅读契约测试书"})
    assert search.status_code == 200
    search_data = search.json()
    assert search_data["status"] == "completed"
    assert search_data["jobId"] == ""
    assert [item["aggregateBookId"] for item in search_data["items"]] == [published_id]
    assert "addedByUserId" not in search_data["items"][0]
    assert "addedByUsername" not in search_data["items"][0]

    book_id = make_library_book_id(published_id)
    with sqlite3.connect(db) as conn:
        before = {
            "books": conn.execute("SELECT COUNT(*) FROM aggregate_book_tasks").fetchone()[0],
            "chapters": conn.execute("SELECT COUNT(*) FROM aggregate_chapter_tasks").fetchone()[0],
            "logs": conn.execute("SELECT COUNT(*) FROM aggregate_operation_logs").fetchone()[0],
        }

    detail = client.get(f"/api/legado/book/{book_id}")
    assert detail.status_code == 200
    detail_data = detail.json()["data"]
    assert detail_data["name"] == "阅读契约测试书"
    assert "primaryBookUrl" not in detail_data
    assert "sources" not in detail_data

    original_read_text = Path.read_text
    markdown_reads: list[Path] = []

    def tracked_read_text(path: Path, *args, **kwargs):
        if path.suffix == ".md":
            markdown_reads.append(path)
        return original_read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", tracked_read_text)
    delivery = service.subscription_delivery_summary(
        published_id,
        start_chapter_index=1,
    )
    assert markdown_reads == []
    assert delivery["personalProgress"]["fullCount"] == 3
    assert delivery["personalProgress"]["previewCount"] == 1
    assert delivery["provisioning"]["state"] == "ready"
    assert delivery["provisioning"]["firstReadableChapter"]["chapterIndex"] == 1
    assert delivery["provisioning"]["firstReadableChapter"]["contentAccess"] == "full"

    toc = client.get(f"/api/legado/book/{book_id}/toc")
    assert toc.status_code == 200
    assert markdown_reads == []
    chapters = toc.json()["chapters"]
    # Volume headers are generic: the default (X) reader sees them too.
    assert len(chapters) == 6
    volume_rows = [item for item in chapters if item.get("isVolume")]
    assert [item["title"] for item in volume_rows] == ["第一卷 正文卷", "第二卷 死海骑士团"]
    assert all(item["chapterUrl"] == "" for item in volume_rows)
    real_chapters = [item for item in chapters if not item.get("isVolume")]
    assert real_chapters[0]["isVip"] is False
    assert real_chapters[0]["isPay"] is False
    assert real_chapters[0]["previewOnly"] is False
    assert real_chapters[0]["updateTime"] == "2026-07-21 03:28"
    assert real_chapters[-1]["isVip"] is True
    assert real_chapters[-1]["isPay"] is False
    assert real_chapters[-1]["previewOnly"] is True

    # Volume headers are generic: both flavours ship them, X via default reader.
    x_toc_response = client.get(f"/api/legado/book/{book_id}/toc")
    assert x_toc_response.status_code == 200
    max_toc = client.get(f"/api/legado/book/{book_id}/toc?reader=max")
    assert max_toc.status_code == 200
    expected_titles = [
        "第一卷 正文卷", "第一章", "第二章", "第二卷 死海骑士团", "第三章", "第四章 付费",
    ]
    assert [item["title"] for item in x_toc_response.json()["chapters"]] == expected_titles
    assert [item["title"] for item in max_toc.json()["chapters"]] == expected_titles
    for toc in (x_toc_response.json(), max_toc.json()):
        volume_rows = [item for item in toc["chapters"] if item.get("isVolume")]
        assert [item["chapterUrl"] for item in volume_rows] == ["", ""]

    free = client.get(real_chapters[0]["chapterUrl"].replace("http://testserver", ""))
    assert free.status_code == 200
    assert "完整免费正文" in free.json()["content"]
    assert free.json()["extra"]["contentAccess"] == "full"
    assert free.json()["isVip"] is False
    assert len(markdown_reads) == 1

    async def one_review(_chapter_id: str, **_kwargs) -> dict:
        return {
            "hotParagraphReviews": [{
                "paragraphId": 12,
                "matchedParagraphIndex": 0,
                "matchedParagraphCount": 1,
                "matchedText": "完整免费正文",
                "commentCount": 7,
            }],
            "chapterEnd": [],
            "chapterEndHot": [],
            "summary": {},
        }

    monkeypatch.setattr(legado_api, "_chapter_reviews", one_review)
    max_free = client.get(
        real_chapters[0]["chapterUrl"].replace("http://testserver", ""),
        params={"reviewBubbles": "1"},
    )
    assert max_free.status_code == 200
    assert "bubble://paragraph?num=7&status=normal&v=1" in max_free.json()["content"]
    assert "paragraphId=12" in max_free.json()["content"]
    assert "bubble://" not in free.json()["content"]
    assert client.get(
        real_chapters[0]["chapterUrl"].replace("http://testserver", ""),
        params={"reviewBubbles": "wrong"},
    ).status_code == 422
    monkeypatch.setattr(legado_api, "_chapter_reviews", empty_reviews)

    preview = client.get(real_chapters[-1]["chapterUrl"].replace("http://testserver", ""))
    assert preview.status_code == 200
    assert "付费预览正文" in preview.json()["content"]
    assert preview.json()["extra"]["contentAccess"] == "preview"
    assert preview.json()["isVip"] is True
    assert preview.json()["isPay"] is False
    assert preview.json()["extra"]["previewOnly"] is True
    assert preview.json()["previewOnly"] is True
    assert len(markdown_reads) == 3

    with sqlite3.connect(db) as conn:
        after = {
            "books": conn.execute("SELECT COUNT(*) FROM aggregate_book_tasks").fetchone()[0],
            "chapters": conn.execute("SELECT COUNT(*) FROM aggregate_chapter_tasks").fetchone()[0],
            "logs": conn.execute("SELECT COUNT(*) FROM aggregate_operation_logs").fetchone()[0],
        }
    assert after == before

    hidden_book_id = make_library_book_id(hidden_id)
    assert client.get(f"/api/legado/book/{hidden_book_id}").status_code == 404


def test_known_official_free_short_chapter_is_not_misclassified_as_preview():
    from app.services.aggregate_alignment import classify_source_content

    result = classify_source_content(
        "欢迎收藏本书",
        source_id="qidian_com_app",
        is_official=True,
        preview_only_hint=True,
        is_paid=True,
        is_vip=False,
    )

    assert result["classification"] == "full"


def test_shared_chapter_strips_only_matching_leading_source_title():
    from app.services.library_books import strip_leading_duplicate_chapter_title

    body = "第477章 看不见的手\n\n短暂晕眩后，贝塔表现出强烈的食欲。"
    assert strip_leading_duplicate_chapter_title(body, "第234章 看不见的手") == body.split("\n\n", 1)[1]
    assert strip_leading_duplicate_chapter_title("第234章 看不见的手\n\n正文", "第234章 看不见的手") == "正文"
    assert strip_leading_duplicate_chapter_title(body, "第234章 另一只手") == body
    assert strip_leading_duplicate_chapter_title("正文\n\n第477章 看不见的手", "第234章 看不见的手") == "正文\n\n第477章 看不见的手"


def test_generated_chapter_rule_never_returns_encoded_url_on_failure():
    from app.core.legado_source import generate_legado_source

    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to execute generated reader rules")

    harness = r"""
const fs = require('fs');
const input = JSON.parse(fs.readFileSync(0, 'utf8'));
const calls = [];
const java = {
  hexDecodeToString: value => Buffer.from(value, 'hex').toString('utf8'),
  ajax: value => {
    calls.push(['direct', value]);
    if (input.directError) throw new Error(input.directError);
    return input.directResponse;
  }
};
function legadoHubRewriteApiUrl(value) { return value; }
function legadoHubAjax(value) {
  calls.push(['helper', value]);
  if (input.helperError) throw new Error(input.helperError);
  return input.response;
}
let result = Buffer.from(input.url).toString('hex');
try {
  eval(input.rule.slice(4));
  process.stdout.write(JSON.stringify({ ok: true, result, calls }));
} catch (error) {
  process.stdout.write(JSON.stringify({ ok: false, error: String(error), calls }));
}
"""
    url = "https://books.example.test/api/legado/chapter/encoded-id"
    sources = (
        generate_legado_source("https://books.example.test")[0],
        generate_legado_source("https://books.example.test", reader="max")[0],
    )
    for reader, source in enumerate(sources):
        rule = source["ruleContent"]["content"]

        def run_rule(
            *, response: str = "", helper_error: str = "",
            direct_response: str = "", direct_error: str = "",
        ) -> dict:
            completed = subprocess.run(
                [node, "-e", harness],
                input=json.dumps({
                    "rule": rule, "url": url, "response": response,
                    "helperError": helper_error, "directResponse": direct_response,
                    "directError": direct_error,
                }),
                text=True,
                encoding="utf-8",
                capture_output=True,
                check=True,
            )
            return json.loads(completed.stdout)

        success = run_rule(response=json.dumps({"content": "第一段\n\n第二段"}))
        assert success["ok"] is True
        assert success["result"] == "第一段<br><br>第二段"
        chapter_url = url + ("?reviewBubbles=1" if reader else "")
        assert success["calls"] == [["helper", chapter_url]]

        fallback = run_rule(
            helper_error="java.ajax is not a function",
            direct_response=json.dumps({"content": "回退正文"}),
        )
        assert fallback["ok"] is True
        assert fallback["result"] == "回退正文"
        assert fallback["calls"] == [["helper", chapter_url], ["direct", chapter_url]]

        for response, expected in (
            ("not-json", "章节接口返回无效 JSON"),
            (json.dumps({"detail": "Unauthorized"}), "章节接口未返回正文: Unauthorized"),
            (json.dumps({"content": ""}), "章节正文为空"),
        ):
            failed = run_rule(response=response)
            assert failed["ok"] is False
            assert expected in failed["error"]
            assert "68747470" not in failed["error"]

        failed_requests = run_rule(helper_error="temporary timeout", direct_error="still offline")
        assert failed_requests["ok"] is False
        assert "章节请求失败" in failed_requests["error"]
        assert "68747470" not in failed_requests["error"]


def test_legado_max_bubbles_preserve_paragraphs_and_click_targets():
    import base64
    import re
    from xml.etree import ElementTree

    from app.services.legado_max_bubbles import decorate_legado_max_content

    view_url = "https://books.example.test/api/legado/chapter/source:chapter/reviews/view"
    reviews = {
        "hotParagraphReviews": [
            {"paragraphId": 11, "matchedParagraphIndex": 0, "matchedParagraphCount": 1,
             "matchedText": "第一段", "commentCount": 7},
            {"paragraphId": 25, "matchedParagraphIndex": 1, "matchedParagraphCount": 2,
             "matchedText": "第二段\n\n第三段", "commentCount": 3},
            {"paragraphId": 99, "matchedParagraphIndex": 8,
             "matchedText": "未匹配", "commentCount": 9},
        ],
        "chapterEndHot": [
            {"id": "first", "userName": "甲", "content": "<b>第一条</b>评论"},
            {"id": "second", "userName": "乙", "content": "第二条评论"},
        ],
        "chapterEnd": [
            {"id": "second", "userName": "乙", "content": "第二条评论"},
            {"id": "third", "userName": "丙", "content": "第三条评论"},
        ],
        "summary": {"chapterEndCount": 4},
    }
    body = "# 标题\n<p><b>第一段</b></p><p>第二段</p><p>第三段</p>"
    result = decorate_legado_max_content(body, reviews, view_url=view_url)
    assert "<b>第一段</b><img" in result
    assert "<p>第二段</p><p>第三段<img" in result
    assert "paragraphId=11" in result
    assert "paragraphId=25" in result
    assert "paragraphId=99" not in result
    assert "本章说 <img" not in result
    assert "data:image/svg+xml;base64," in result
    img_pattern = re.compile(r'<img[^>]*src="([^"]*(?:"[^>]+\})?)"[^>]*>')
    sources = img_pattern.findall(result)
    assert len(sources) == 3
    for src in sources[:2]:
        bubble_url, options = src.split(",{", 1)
        assert bubble_url.startswith("bubble://paragraph?num=")
        assert json.loads("{" + options)["style"] == "TEXT"
        assert "java.showBrowser" in json.loads("{" + options)["click"]
    card_url, card_options = sources[2].split(",{", 1)
    assert json.loads("{" + card_options)["style"] == "FULL"
    assert "?tab=chapter" in json.loads("{" + card_options)["click"]
    svg = base64.b64decode(card_url.removeprefix("data:image/svg+xml;base64,"))
    texts = [element.text for element in ElementTree.fromstring(svg).iter() if element.tag.endswith("text")]
    assert "本章说" in texts
    assert "4 条评论  >" in texts
    assert any("甲：第一条 评论" in text for text in texts)
    assert any("乙：第二条评论" in text for text in texts)
    assert any("丙：第三条评论" in text for text in texts)
    assert decorate_legado_max_content(body, {"hotParagraphReviews": []}, view_url=view_url) == body


def test_subscribe_candidate_response_does_not_expose_private_primary_urls(client, monkeypatch):
    import app.api.subscribe as subscribe_api

    created_payload = {
        "created": True,
        "payload": {"name": "测试书", "author": "作者", "sources": []},
        "book": {
            "aggregateBookId": "book-new-1",
            "coverUrl": "",
            "name": "测试书",
            "author": "作者",
            "intro": "简介",
            "bookStatus": "ongoing",
            "totalChaptersAtSubscribe": 10,
            "startChapterIndex": 1,
            "autoArchiveOnComplete": True,
            "primarySourceId": "src",
            "primarySourceName": "来源",
            "primaryBookId": "src:book",
            "primaryBookUrl": "https://private.example/book",
            "primaryTocUrl": "https://private.example/toc",
            "settingsJson": "{}",
        },
    }

    monkeypatch.setattr(
        subscribe_api.subscription_search_service,
        "find_card_group_for_user",
        lambda _job_id, _candidate_id, _user_id: {"candidateId": "cand-1", "items": [{}]},
    )
    async def fake_create_or_get_shared_book(*args, **kwargs):
        return created_payload

    monkeypatch.setattr(
        subscribe_api.library_books_service,
        "create_or_get_shared_book",
        fake_create_or_get_shared_book,
    )
    monkeypatch.setattr(
        subscribe_api.library_books_service,
        "find_existing_book",
        lambda _group: None,
    )
    monkeypatch.setattr(
        subscribe_api.user_subscriptions_service,
        "check_capacity",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(
        subscribe_api.user_subscriptions_service,
        "ensure",
        lambda *args, **kwargs: (
            {
                "userId": "admin",
                "aggregateBookId": "book-new-1",
                "status": "active",
                "startChapterIndex": 1,
                "autoArchiveOnComplete": True,
                "createdAt": "",
                "updatedAt": "",
            },
            True,
        ),
    )
    monkeypatch.setattr(
        subscribe_api.AggregateProcessor,
        "enqueue_book",
        lambda self, aggregate_book_id, payload, **kwargs: {"queued": True, "bookId": aggregate_book_id},
    )
    monkeypatch.setattr(
        subscribe_api.SharedBookScheduler,
        "enqueue_initial_subscription",
        lambda self, aggregate_book_id, **kwargs: {"queued": True, "bookId": aggregate_book_id},
    )
    monkeypatch.setattr(
        subscribe_api.SharedBookScheduler,
        "run_periodic_once",
        lambda self, **kwargs: None,
    )
    monkeypatch.setattr(
        subscribe_api.asyncio,
        "create_task",
        lambda coro: coro.close(),
    )

    response = client.post(
        "/api/subscribe/search/job-1/cards/cand-1/subscribe",
        json={"startChapterIndex": 1, "autoArchiveOnComplete": True},
    )

    assert response.status_code == 200
    data = response.json()
    assert "primaryBookUrl" not in data["book"]
    assert "primaryTocUrl" not in data["book"]
    assert "settingsJson" not in data["book"]
    config = data["subscriptionConfig"]
    assert "primaryBookUrl" not in config
    assert "primaryTocUrl" not in config
    assert "primarySourceId" not in config
    assert "primaryBookId" not in config
    assert "supplementSourceConfig" not in config
    assert data["provisioning"]["state"] in {"processing", "error"}
    assert data["provisioning"]["firstReadableChapter"] is None
    assert data["processingWakeRequested"] is True


def test_subscription_activation_wakes_unready_book_but_repeated_active_is_idempotent(
    client, tmp_path, monkeypatch
):
    import sqlite3

    import app.api.subscribe as subscribe_api

    book_id = "book-subscription-wake"
    db = tmp_path / "test.db"
    _insert_book(db, book_id, "订阅唤醒测试书", "作者")
    user = client.get("/api/auth/me").json()["user"]
    with sqlite3.connect(db) as conn:
        conn.execute(
            """
            INSERT OR IGNORE INTO users (user_id, username, password_hash, role)
            VALUES (?, ?, 'test-hash', 'admin')
            """,
            (user["userId"], user["username"]),
        )
        conn.commit()
    wake_calls: list[tuple[str, str]] = []

    def fake_schedule(book, *, payload, provisioning):
        wake_calls.append((book["aggregateBookId"], provisioning["state"]))
        return True

    monkeypatch.setattr(subscribe_api, "_schedule_subscription_wake", fake_schedule)

    created = client.put(
        f"/api/subscribe/books/{book_id}/subscription",
        json={"startChapterIndex": 1, "autoArchiveOnComplete": True},
    )
    repeated = client.put(
        f"/api/subscribe/books/{book_id}/subscription",
        json={"startChapterIndex": 1, "autoArchiveOnComplete": True},
    )
    paused = client.patch(
        f"/api/subscribe/books/{book_id}/subscription",
        json={"status": "paused"},
    )
    resumed = client.patch(
        f"/api/subscribe/books/{book_id}/subscription",
        json={"status": "active"},
    )

    assert created.status_code == 200
    assert created.json()["processingWakeRequested"] is True
    assert created.json()["provisioning"]["state"] == "processing"
    assert repeated.status_code == 200
    assert repeated.json()["processingWakeRequested"] is False
    assert paused.status_code == 200
    assert paused.json()["processingWakeRequested"] is False
    assert resumed.status_code == 200
    assert resumed.json()["processingWakeRequested"] is True
    assert wake_calls == [
        (book_id, "processing"),
        (book_id, "processing"),
    ]


def test_reader_access_requires_own_subscription(client, tmp_path):
    import sqlite3

    from fastapi.testclient import TestClient

    import app.api.subscribe as subscribe_api
    from app.services.user_auth import auth_service

    db = tmp_path / "test.db"
    book_id = "book-owner-scope"
    _insert_book(db, book_id, "归属测试书", "作者")

    username = "reader-owner-scope"
    user = auth_service.get_user_by_username(username)
    if not user:
        user = auth_service.create_user(username, "reader-password", role="user")
    with sqlite3.connect(db) as conn:
        conn.execute(
            """
            INSERT OR IGNORE INTO users (user_id, username, password_hash, role)
            VALUES (?, ?, 'test-hash', 'user')
            """,
            (user["userId"], username),
        )
        conn.commit()
    reader = TestClient(app)
    login = reader.post(
        "/api/auth/access/redeem",
        json={
            "accessCode": auth_service.build_access_code(username, "reader-password")
        },
    )
    assert login.status_code == 200

    assert reader.get(f"/api/subscribe/books/{book_id}").status_code == 404
    assert reader.get("/api/subscribe/library").status_code == 403

    subscribe_api.user_subscriptions_service.ensure(user["userId"], book_id)
    response = reader.get(f"/api/subscribe/books/{book_id}")
    assert response.status_code == 200
    assert response.json()["subscription"]["userId"] == user["userId"]
    mine = reader.get("/api/subscribe/library/mine")
    assert mine.status_code == 200
    mine_book = mine.json()["items"][0]
    assert mine_book["aggregateBookId"] == book_id
    assert "primaryBookUrl" not in mine_book
    assert "primaryTocUrl" not in mine_book
    assert "settingsJson" not in mine_book
    assert "addedByUserId" not in mine_book
    assert reader.get(f"/api/console/library-books/{book_id}/summary").status_code == 403
    assert reader.get(f"/api/console/library-books/{book_id}/chapters").status_code == 403
    assert reader.get(f"/api/console/library-books/{book_id}/logs").status_code == 403


def test_subscription_routes_keep_each_reader_on_their_own_relationship(client, tmp_path):
    import app.api.subscribe as subscribe_api

    db = tmp_path / "test.db"
    storage = SharedBookStorage(root=tmp_path / "library")
    book_id = "book-owner-complete"
    _insert_book(db, book_id, "完整归属测试书", "作者")
    _write_shared_files(storage, book_id, "完整归属测试书", "作者")

    reader_a, user_a = _reader_client(db, "reader-owner-complete-a")
    reader_b, user_b = _reader_client(db, "reader-owner-complete-b")
    subscribe_api.user_subscriptions_service.ensure(
        user_a["userId"],
        book_id,
        start_chapter_index=2,
        auto_archive_on_complete=False,
    )

    search = reader_a.post("/api/subscribe/search", json={"keyword": "归属测试", "page": 1})
    assert search.status_code == 200
    job_id = search.json()["jobId"]
    assert job_id
    assert reader_b.get(f"/api/subscribe/search/{job_id}").status_code == 404

    chapters = reader_a.get(f"/api/subscribe/books/{book_id}/chapters")
    assert chapters.status_code == 200
    chapter_id = chapters.json()["items"][0]["readChapterId"]
    chapter_body = reader_a.get(f"/api/subscribe/chapters/{chapter_id}")
    assert chapter_body.status_code == 200
    assert "完整免费正文" in chapter_body.json()["content"]
    assert chapter_body.json()["extra"]["contentAccess"] == "full"

    assert reader_b.get(f"/api/subscribe/books/{book_id}").status_code == 404
    assert reader_b.get(f"/api/subscribe/books/{book_id}/chapters").status_code == 404
    assert reader_b.get(f"/api/subscribe/books/{book_id}/subscription").status_code == 404
    assert reader_b.patch(
        f"/api/subscribe/books/{book_id}/subscription",
        json={"startChapterIndex": 7},
    ).status_code == 404
    assert reader_b.get(f"/api/subscribe/chapters/{chapter_id}").status_code == 404

    own_subscription = reader_b.put(
        f"/api/subscribe/books/{book_id}/subscription",
        json={"startChapterIndex": 7, "autoArchiveOnComplete": True},
    )
    assert own_subscription.status_code == 200
    assert own_subscription.json()["subscription"]["userId"] == user_b["userId"]
    assert own_subscription.json()["subscription"]["startChapterIndex"] == 7
    assert reader_b.get(f"/api/subscribe/books/{book_id}").status_code == 200
    assert reader_b.get(f"/api/subscribe/books/{book_id}/chapters").status_code == 200
    assert reader_b.get(f"/api/subscribe/chapters/{chapter_id}").status_code == 200

    subscription_a = reader_a.get(f"/api/subscribe/books/{book_id}/subscription").json()["subscription"]
    assert subscription_a["userId"] == user_a["userId"]
    assert subscription_a["startChapterIndex"] == 2
    assert subscription_a["autoArchiveOnComplete"] is False


def test_subscription_api_responses_exclude_private_fields(client, tmp_path):
    import app.api.subscribe as subscribe_api

    db = tmp_path / "test.db"
    storage = SharedBookStorage(root=tmp_path / "library")
    book_id = "book-private-response-scan"
    _insert_book(db, book_id, "安全响应测试书", "作者")
    _write_shared_files(storage, book_id, "安全响应测试书", "作者")
    reader, user = _reader_client(db, "reader-private-response-scan")
    subscribe_api.user_subscriptions_service.ensure(user["userId"], book_id)

    responses = [
        reader.get("/api/subscribe/library/mine"),
        reader.get(f"/api/subscribe/books/{book_id}"),
        reader.get(f"/api/subscribe/books/{book_id}/chapters"),
        reader.get(f"/api/subscribe/books/{book_id}/subscription"),
        reader.put(
            f"/api/subscribe/books/{book_id}/subscription",
            json={"startChapterIndex": 1, "autoArchiveOnComplete": True},
        ),
        reader.patch(
            f"/api/subscribe/books/{book_id}/subscription",
            json={"startChapterIndex": 2},
        ),
        reader.post("/api/subscribe/search", json={"keyword": "安全响应", "page": 1}),
    ]
    chapter_id = responses[2].json()["items"][0]["readChapterId"]
    responses.append(reader.get(f"/api/subscribe/chapters/{chapter_id}"))

    for response in responses:
        assert response.status_code == 200, response.text
        _assert_no_private_response_fields(response.json())


def test_repeated_subscription_patch_is_a_noop_and_does_not_consume_rate_limit(
    client, tmp_path, monkeypatch
):
    import sqlite3
    from types import SimpleNamespace

    import app.api.subscribe as subscribe_api
    from app.core.app_config import AppConfig

    db = tmp_path / "test.db"
    book_id = "book-repeat-patch"
    _insert_book(db, book_id, "重复 PATCH 测试书", "作者")
    user_id = client.get("/api/auth/me").json()["user"]["userId"]
    with sqlite3.connect(db) as conn:
        conn.execute(
            """
            INSERT OR IGNORE INTO users (user_id, username, password_hash, role)
            VALUES (?, 'repeat-patch-admin', 'test-hash', 'admin')
            """,
            (user_id,),
        )
        conn.commit()
    subscribe_api.user_subscriptions_service.ensure(user_id, book_id)
    limits = SimpleNamespace(
        max_active_per_user=100,
        max_new_shared_books_per_day=10,
        max_global_provisioning_books=20,
        rate_limit_window_seconds=60,
        search_rate_limit_per_window=30,
        create_rate_limit_per_window=10,
        update_rate_limit_per_window=1,
    )
    monkeypatch.setattr(
        AppConfig,
        "get",
        classmethod(lambda _cls: SimpleNamespace(subscription=limits)),
    )
    subscribe_api.subscription_rate_limiter.reset()

    changed = client.patch(
        f"/api/subscribe/books/{book_id}/subscription",
        json={"startChapterIndex": 3, "autoArchiveOnComplete": False},
    )
    assert changed.status_code == 200
    with sqlite3.connect(db) as conn:
        counts_after_change = {
            "operations": conn.execute(
                "SELECT COUNT(*) FROM aggregate_operation_logs WHERE aggregate_book_id = ?",
                (book_id,),
            ).fetchone()[0],
            "audits": conn.execute(
                "SELECT COUNT(*) FROM audit_events WHERE target_id = ?",
                (f"{user_id}:{book_id}",),
            ).fetchone()[0],
        }

    repeated = client.patch(
        f"/api/subscribe/books/{book_id}/subscription",
        json={"startChapterIndex": 3, "autoArchiveOnComplete": False},
    )
    assert repeated.status_code == 200
    assert repeated.json() == changed.json()
    with sqlite3.connect(db) as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM aggregate_operation_logs WHERE aggregate_book_id = ?",
            (book_id,),
        ).fetchone()[0] == counts_after_change["operations"]
        assert conn.execute(
            "SELECT COUNT(*) FROM audit_events WHERE target_id = ?",
            (f"{user_id}:{book_id}",),
        ).fetchone()[0] == counts_after_change["audits"]


def test_subscription_inputs_reject_invalid_types_with_422(client, tmp_path, monkeypatch):
    import sqlite3

    import app.api.subscribe as subscribe_api

    db = tmp_path / "test.db"
    book_id = "book-invalid-subscription-input"
    _insert_book(db, book_id, "非法订阅输入测试书", "作者")
    user_id = client.get("/api/auth/me").json()["user"]["userId"]
    with sqlite3.connect(db) as conn:
        conn.execute(
            """
            INSERT OR IGNORE INTO users (user_id, username, password_hash, role)
            VALUES (?, 'invalid-input-admin', 'test-hash', 'admin')
            """,
            (user_id,),
        )
        conn.commit()

    monkeypatch.setattr(
        subscribe_api.subscription_search_service,
        "find_card_group_for_user",
        lambda _job_id, _candidate_id, _user_id: {"candidateId": "candidate-invalid"},
    )
    candidate = client.post(
        "/api/subscribe/search/job-invalid/cards/candidate-invalid/subscribe",
        json={"startChapterIndex": "abc"},
    )
    assert candidate.status_code == 422
    assert candidate.json()["detail"] == "startChapterIndex 必须是大于等于 1 的整数"

    put = client.put(
        f"/api/subscribe/books/{book_id}/subscription",
        json={"startChapterIndex": 1.5},
    )
    assert put.status_code == 422
    assert put.json()["detail"] == "startChapterIndex 必须是大于等于 1 的整数"

    subscribe_api.user_subscriptions_service.ensure(user_id, book_id)
    patch = client.patch(
        f"/api/subscribe/books/{book_id}/subscription",
        json={"autoArchiveOnComplete": "false"},
    )
    assert patch.status_code == 422
    assert patch.json()["detail"] == "autoArchiveOnComplete 必须是布尔值"


def test_concurrent_subscription_api_requests_respect_user_quota(client, tmp_path, monkeypatch):
    import sqlite3
    from types import SimpleNamespace

    import app.api.subscribe as subscribe_api
    from app.core.app_config import AppConfig

    db = tmp_path / "test.db"
    first_book_id = "book-api-quota-a"
    second_book_id = "book-api-quota-b"
    _insert_book(db, first_book_id, "并发配额书 A", "作者")
    _insert_book(db, second_book_id, "并发配额书 B", "作者")
    user_id = client.get("/api/auth/me").json()["user"]["userId"]
    with sqlite3.connect(db) as conn:
        conn.execute(
            """
            INSERT OR IGNORE INTO users (user_id, username, password_hash, role)
            VALUES (?, 'api-quota-admin', 'test-hash', 'admin')
            """,
            (user_id,),
        )
        conn.commit()
    limits = SimpleNamespace(
        max_active_per_user=1,
        max_new_shared_books_per_day=10,
        max_global_provisioning_books=20,
        rate_limit_window_seconds=60,
        search_rate_limit_per_window=30,
        create_rate_limit_per_window=10,
        update_rate_limit_per_window=60,
    )
    second_client = TestClient(app)
    assert second_client.post(
        "/api/auth/login", json={"username": "admin", "password": "admin123"}
    ).status_code == 200
    monkeypatch.setattr(
        AppConfig,
        "get",
        classmethod(lambda _cls: SimpleNamespace(subscription=limits)),
    )
    subscribe_api.subscription_rate_limiter.reset()

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [
            executor.submit(
                request_client.put,
                f"/api/subscribe/books/{book_id}/subscription",
                json={"startChapterIndex": 1, "autoArchiveOnComplete": True},
            )
            for request_client, book_id in (
                (client, first_book_id),
                (second_client, second_book_id),
            )
        ]
        responses = [future.result(timeout=10) for future in futures]

    assert sorted(response.status_code for response in responses) == [200, 429]
    limited = next(response for response in responses if response.status_code == 429)
    assert limited.json()["detail"]["code"] == "subscription_limit_reached"
    with sqlite3.connect(db) as conn:
        active_count = conn.execute(
            """
            SELECT COUNT(*) FROM user_book_subscriptions
            WHERE user_id = ? AND status IN ('active', 'paused')
            """,
            (user_id,),
        ).fetchone()[0]
    assert active_count == 1


def test_subscription_update_rate_limit_returns_structured_429(client, tmp_path, monkeypatch):
    import sqlite3
    from types import SimpleNamespace

    import app.api.subscribe as subscribe_api
    from app.core.app_config import AppConfig

    book_id = "book-rate-limit"
    _insert_book(tmp_path / "test.db", book_id, "限流测试书", "作者")
    user_id = client.get("/api/auth/me").json()["user"]["userId"]
    with sqlite3.connect(tmp_path / "test.db") as conn:
        conn.execute(
            """
            INSERT INTO users (user_id, username, password_hash, role, disabled, created_at, updated_at)
            VALUES (?, 'rate-limit-admin', 'test-hash', 'admin', 0, datetime('now'), datetime('now'))
            """,
            (user_id,),
        )
        conn.commit()
    subscribe_api.user_subscriptions_service.ensure(user_id, book_id)
    limits = SimpleNamespace(
        rate_limit_window_seconds=60,
        search_rate_limit_per_window=10,
        create_rate_limit_per_window=10,
        update_rate_limit_per_window=1,
    )
    monkeypatch.setattr(
        AppConfig,
        "get",
        classmethod(lambda _cls: SimpleNamespace(subscription=limits)),
    )
    subscribe_api.subscription_rate_limiter.reset()
    try:
        assert client.patch(
            f"/api/subscribe/books/{book_id}/subscription",
            json={"unknown": True},
        ).status_code == 422
        assert client.patch(
            "/api/subscribe/books/missing-book/subscription",
            json={"startChapterIndex": 2},
        ).status_code == 404
        assert client.patch(
            f"/api/subscribe/books/{book_id}/subscription",
            json={"startChapterIndex": 2},
        ).status_code == 200
        limited = client.patch(
            f"/api/subscribe/books/{book_id}/subscription",
            json={"startChapterIndex": 3},
        )
        assert limited.status_code == 429
        assert limited.json()["detail"] == {
            "code": "subscription_update_rate_limited",
            "message": "订阅设置更新操作过于频繁，请稍后重试",
            "retryable": True,
            "retryAfterSeconds": 60,
        }
    finally:
        subscribe_api.subscription_rate_limiter.reset()


def test_toc_volume_headers_are_generic_across_readers():
    from app.api.legado import _public_toc_response

    result = {
        "chapters": [
            {
                "index": 1,
                "title": "第一章",
                "chapterUrl": "https://example.test/chapter/1",
                "extra": {"volumeName": "正文卷"},
            },
            {
                "index": 2,
                "title": "第二章",
                "chapterUrl": "https://example.test/chapter/2",
                "extra": {"volumeName": "正文卷"},
            },
            {
                "index": 3,
                "title": "第三章",
                "chapterUrl": "https://example.test/chapter/3",
                "extra": {"volumeName": "死海骑士团"},
            },
        ]
    }

    x_toc = _public_toc_response(
        result,
        source_id="fixture",
        book_id="fixture:book",
        base_api="http://testserver",
        reader="x",
    )
    max_toc = _public_toc_response(
        result,
        source_id="fixture",
        book_id="fixture:book",
        base_api="http://testserver",
        reader="max",
    )

    expected_titles = [
        "第一卷 正文卷",
        "第一章",
        "第二章",
        "第二卷 死海骑士团",
        "第三章",
    ]
    assert [item["title"] for item in x_toc["chapters"]] == expected_titles
    assert [item["title"] for item in max_toc["chapters"]] == expected_titles
    for toc in (x_toc, max_toc):
        volume_nodes = [item for item in toc["chapters"] if item.get("isVolume")]
        assert len(volume_nodes) == 2
        assert all(item["chapterUrl"] == "" for item in volume_nodes)


def test_aggregate_toc_persists_volume_names_for_processed_chapters(tmp_path):
    import sqlite3

    from app.services.aggregate_processor import AggregateProcessor
    from app.storage.db import initialize_database

    db_path = tmp_path / "aggregate.db"
    initialize_database(db_path)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO aggregate_book_tasks (
                aggregate_book_id, name, author, primary_book_id,
                primary_source_id, aggregate_payload_json
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            ("volume-book", "多卷测试", "作者", "fixture:book", "fixture", "{}"),
        )
        conn.commit()

    processor = AggregateProcessor(db_path=db_path)
    chapters = [
        {
            "chapterId": "fixture:1",
            "title": "第一章",
            "chapterUrl": "https://example.test/1",
            "extra": {"volumeName": "第一卷"},
        },
        {
            "chapterId": "fixture:2",
            "title": "第二章",
            "chapterUrl": "https://example.test/2",
            "extra": {"volumeName": "第一卷"},
        },
    ]
    result = processor.register_toc(
        "volume-book",
        {"primaryBookId": "fixture:book"},
        chapters,
    )
    assert result["newChapters"] == 2

    with sqlite3.connect(db_path) as conn:
        assert conn.execute(
            "SELECT volume_name FROM aggregate_chapter_tasks WHERE chapter_index = 1"
        ).fetchone() == ("第一卷",)
        conn.execute(
            "UPDATE aggregate_chapter_tasks SET status = 'processed' WHERE chapter_index = 1"
        )
        conn.commit()

    chapters[0]["extra"]["volumeName"] = "序章"
    processor.register_toc("volume-book", {"primaryBookId": "fixture:book"}, chapters)
    with sqlite3.connect(db_path) as conn:
        assert conn.execute(
            "SELECT volume_name FROM aggregate_chapter_tasks WHERE chapter_index = 1"
        ).fetchone() == ("序章",)


# ── phase 1 (0.4.8): reading eligibility, dedupe and audit permissions ───────


class _ReadingClock:
    def __init__(self):
        self.now = 0.0

    def time(self):
        return self.now

    async def sleep(self, seconds):
        self.now += max(0.0, float(seconds))


def _reading_coordinator(monkeypatch):
    from app.services.search_coordinator import SearchCoordinator

    class ReadingScheduler:
        _plugins: dict = {}

        @staticmethod
        def _enabled_plugins():
            return []

        @staticmethod
        def _search_priority_plugins(plugins):
            return plugins

    coordinator = SearchCoordinator()
    coordinator.scheduler = ReadingScheduler()
    monkeypatch.setattr(coordinator, "_score_filter_threshold", lambda: 100)
    return coordinator


def _reading_session(
    coordinator,
    *,
    keyword,
    live_items=(),
    cached_items=(),
    job_id="reading-spec-job",
):
    from app.services.search_coordinator import SearchSession

    session = SearchSession(
        job_id=job_id,
        keyword=keyword,
        page=1,
        status="running",
        created_at=0.0,
        deadline_at=9_999_999_999.0,
        live_items=[dict(item) for item in live_items],
        cached_fallback_items=[dict(item) for item in cached_items],
    )
    coordinator._sessions[job_id] = session
    return session


def _patch_reading_clock(monkeypatch):
    import app.api.subscribe as subscribe_api

    clock = _ReadingClock()
    monkeypatch.setattr(subscribe_api.asyncio, "get_running_loop", lambda: clock)
    monkeypatch.setattr(subscribe_api.asyncio, "sleep", clock.sleep)
    return clock


@pytest.mark.asyncio
async def test_reading_wait_does_not_short_circuit_on_irrelevant_low_score(
    monkeypatch,
):
    import app.api.subscribe as subscribe_api
    from app.source_plugins.id_codec import encode_book_id

    coordinator = _reading_coordinator(monkeypatch)
    session = _reading_session(
        coordinator,
        keyword="三体",
        live_items=[
            {
                "sourceId": "fixture_thirdparty",
                "name": "完全无关的书",
                "author": "别的作者",
                "bookId": encode_book_id(
                    "fixture_thirdparty", "https://example.com/book/unrelated"
                ),
                "score": 10,
            }
        ],
    )
    clock = _patch_reading_clock(monkeypatch)

    result = await subscribe_api._wait_for_legado_search(
        coordinator,
        session.job_id,
        500,
        stop_on_first_result=True,
        known_book_ids=set(),
        base_api="http://testserver",
        allowed_source_ids={"fixture_thirdparty"},
    )

    assert result == "deadline"
    assert 0.5 <= clock.now < 0.51


@pytest.mark.asyncio
async def test_reading_wait_returns_ready_for_live_exact_match(monkeypatch):
    import app.api.subscribe as subscribe_api
    from app.source_plugins.id_codec import encode_book_id

    coordinator = _reading_coordinator(monkeypatch)
    session = _reading_session(
        coordinator,
        keyword="三体",
        live_items=[
            {
                "sourceId": "fixture_thirdparty",
                "name": "三体",
                "author": "刘慈欣",
                "bookId": encode_book_id(
                    "fixture_thirdparty", "https://example.com/book/santi"
                ),
                "score": 150,
            }
        ],
    )
    clock = _patch_reading_clock(monkeypatch)

    result = await subscribe_api._wait_for_legado_search(
        coordinator,
        session.job_id,
        120_000,
        stop_on_first_result=True,
        known_book_ids=set(),
        base_api="http://testserver",
        allowed_source_ids={"fixture_thirdparty"},
    )

    assert result == "ready"
    assert clock.now == 0.0


def test_reading_visibility_accepts_exact_author_and_rejects_placeholder(monkeypatch):
    coordinator = _reading_coordinator(monkeypatch)
    session = _reading_session(
        coordinator,
        keyword="刘慈欣",
        live_items=[
            {
                "sourceId": "fixture_thirdparty",
                "name": "三体",
                "author": "刘慈欣",
                "rawBookUrl": "https://example.com/book/santi",
                "score": 80,
            },
            {
                "sourceId": "fixture_thirdparty",
                "name": "球状闪电",
                "author": "刘慈欣",
                "rawBookUrl": "https://example.com/book/ball",
                "score": 80,
            },
            {
                "sourceId": "fixture_thirdparty",
                "name": "无主之作",
                "author": "佚名",
                "rawBookUrl": "https://example.com/book/anon",
                "score": 80,
            },
        ],
    )

    items = coordinator.reading_visible_items(
        session.job_id, base_api="http://testserver"
    )

    assert [item["name"] for item in items] == ["三体", "球状闪电"]
    assert all(item["author"] == "刘慈欣" for item in items)


@pytest.mark.asyncio
async def test_reading_wait_wakes_on_trusted_cached_hit(monkeypatch):
    import app.api.subscribe as subscribe_api
    from app.source_plugins.id_codec import encode_book_id

    coordinator = _reading_coordinator(monkeypatch)
    session = _reading_session(
        coordinator,
        keyword="三体",
        cached_items=[
            {
                "sourceId": "fixture_thirdparty",
                "name": "三体",
                "author": "刘慈欣",
                "bookId": encode_book_id(
                    "fixture_thirdparty", "https://example.com/book/santi"
                ),
                "score": 80,
                "freshness": "cached",
            }
        ],
    )
    clock = _patch_reading_clock(monkeypatch)

    result = await subscribe_api._wait_for_legado_search(
        coordinator,
        session.job_id,
        120_000,
        stop_on_first_result=True,
        known_book_ids=set(),
        base_api="http://testserver",
        allowed_source_ids={"fixture_thirdparty"},
    )

    assert result == "ready"
    assert clock.now == 0.0


def test_reading_visible_items_prefers_live_row_for_same_book(monkeypatch):
    from app.source_plugins.id_codec import encode_book_id

    book_id = encode_book_id("fixture_thirdparty", "https://example.com/book/santi")
    coordinator = _reading_coordinator(monkeypatch)
    session = _reading_session(
        coordinator,
        keyword="三体",
        live_items=[
            {
                "sourceId": "fixture_thirdparty",
                "name": "三体",
                "author": "刘慈欣",
                "bookId": book_id,
                "lastChapter": "实时章节",
                "score": 150,
            }
        ],
        cached_items=[
            {
                "sourceId": "fixture_thirdparty",
                "name": "三体",
                "author": "刘慈欣",
                "bookId": book_id,
                "lastChapter": "缓存章节",
                "score": 150,
                "freshness": "cached",
            }
        ],
    )

    items = coordinator.reading_visible_items(
        session.job_id, base_api="http://testserver"
    )

    assert len(items) == 1
    assert items[0]["lastChapter"] == "实时章节"


@pytest.mark.asyncio
async def test_reading_wait_builds_book_id_from_raw_book_url(monkeypatch):
    import app.api.subscribe as subscribe_api
    from app.source_plugins.id_codec import encode_book_id

    coordinator = _reading_coordinator(monkeypatch)
    session = _reading_session(
        coordinator,
        keyword="三体",
        live_items=[
            {
                "sourceId": "fixture_thirdparty",
                "name": "三体",
                "author": "刘慈欣",
                "rawBookUrl": "https://example.com/book/santi",
                "score": 150,
            }
        ],
    )
    _patch_reading_clock(monkeypatch)

    visible = coordinator.reading_visible_items(
        session.job_id, base_api="http://testserver"
    )
    assert visible[0]["bookId"] == encode_book_id(
        "fixture_thirdparty", "https://example.com/book/santi"
    )

    result = await subscribe_api._wait_for_legado_search(
        coordinator,
        session.job_id,
        120_000,
        stop_on_first_result=True,
        known_book_ids=set(),
        base_api="http://testserver",
        allowed_source_ids={"fixture_thirdparty"},
    )
    assert result == "ready"


@pytest.mark.asyncio
async def test_terminal_reading_page_still_returns_last_unsent_batch(monkeypatch):
    import time as _time

    import app.api.subscribe as subscribe_api
    from app.source_plugins.id_codec import encode_book_id

    previous_id = encode_book_id("fixture_thirdparty", "https://example.com/book/one")
    last_id = encode_book_id("fixture_thirdparty", "https://example.com/book/two")

    class SearchService:
        @staticmethod
        def get_session(_job_id):
            class Terminal:
                status = "completed"
                live_items: list = []

            return Terminal()

        @staticmethod
        def session_snapshot(job_id, *, base_api, include_official_sources):
            return {
                "jobId": job_id,
                "status": "completed",
                "liveSearchPending": False,
                "items": [
                    {"sourceId": "fixture_thirdparty", "name": "第一本", "bookId": previous_id},
                    {"sourceId": "fixture_thirdparty", "name": "第二本", "bookId": last_id},
                ],
            }

        @staticmethod
        def cancel_job(_job_id):
            return True

    async def terminal_wait(*_args, **_kwargs):
        return "terminal"

    monkeypatch.setattr(
        subscribe_api, "_get_legado_search_service", lambda: SearchService()
    )
    monkeypatch.setattr(
        subscribe_api,
        "_third_party_search_source_ids",
        lambda _service: ["fixture_thirdparty"],
    )
    monkeypatch.setattr(subscribe_api, "_wait_for_legado_search", terminal_wait)
    monkeypatch.setattr(
        subscribe_api, "_legado_search_owners", {"job-terminal": {"reader-last"}}
    )
    monkeypatch.setattr(
        subscribe_api,
        "_legado_search_progress",
        {
            "reader-last\n末批测试\nlan": {
                "job_id": "job-terminal",
                "started_at": _time.time(),
                "emitted_ids": {previous_id},
            }
        },
    )

    result = await subscribe_api._legado_search_response(
        keyword="末批测试",
        page=2,
        wait_ms=0,
        base_api="http://testserver",
        user_id="reader-last",
    )

    assert [item["bookId"] for item in result["items"]] == [last_id]


def test_library_book_audit_is_admin_only(client, tmp_path):
    import uuid

    from app.services.user_auth import auth_service

    book_id = "book-audit-permission"
    _insert_book(tmp_path / "test.db", book_id, "审计权限书", "作者")

    admin_response = client.get(f"/api/console/library-books/{book_id}/audit")
    assert admin_response.status_code == 200
    body = admin_response.json()
    assert body["readOnly"] is True
    assert body["found"] is True

    created = auth_service.create_access_user(f"reader-audit-{uuid.uuid4().hex[:8]}")
    anonymous = TestClient(app)
    redeemed = anonymous.post(
        "/api/auth/access/redeem",
        json={"accessCode": created["accessCode"]},
    )
    assert redeemed.status_code == 200
    token = redeemed.json()["token"]

    forbidden = anonymous.get(
        f"/api/console/library-books/{book_id}/audit",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert forbidden.status_code == 403


def _slow_search_stub(*, job_id: str, snapshot_items=(), snapshot_calls=None):
    """Minimal duck-typed search service for first-screen budget tests."""

    class Job:
        pass

    job = Job()
    job.job_id = job_id
    created: list[dict] = []

    class SearchService:
        @staticmethod
        def create_job(**kwargs):
            created.append(dict(kwargs))
            return job

        @classmethod
        def cancel_job(cls, _job_id):
            return True

        @staticmethod
        def get_session(_job_id):
            class Running:
                status = "running"
                live_items = []

            return Running()

        @staticmethod
        def session_snapshot(_job_id, **kwargs):
            if snapshot_calls is not None:
                snapshot_calls.append(dict(kwargs))
            return {
                "jobId": job_id,
                "status": "running",
                "liveSearchPending": True,
                "items": [dict(item) for item in snapshot_items],
            }

    return SearchService(), created


@pytest.mark.asyncio
async def test_page1_returns_immediately_on_local_exact_hit_without_waiting_slow_sources(
    monkeypatch,
):
    import app.api.subscribe as subscribe_api
    from app.services.aggregate_virtual_source import VIRTUAL_SOURCE_ID
    from app.source_plugins.id_codec import encode_book_id

    local_book_id = encode_book_id(VIRTUAL_SOURCE_ID, "legadohub://library/三体")
    service, created = _slow_search_stub(job_id="job-local-exact")
    wait_calls: list[int] = []

    async def record_wait(_service, _job_id, budget, **_kwargs):
        wait_calls.append(budget)
        return "deadline"

    async def no_deadline(*_args, **_kwargs):
        return None

    monkeypatch.setattr(subscribe_api, "_get_legado_search_service", lambda: service)
    monkeypatch.setattr(
        subscribe_api,
        "_third_party_search_source_ids",
        lambda _service: ["fixture_thirdparty"],
    )
    monkeypatch.setattr(subscribe_api, "_wait_for_legado_search", record_wait)
    monkeypatch.setattr(subscribe_api, "_enforce_legado_search_deadline", no_deadline)
    monkeypatch.setattr(subscribe_api, "_legado_search_owners", {})
    monkeypatch.setattr(subscribe_api, "_legado_search_progress", {})
    monkeypatch.setattr(
        subscribe_api,
        "_collect_library_search_items",
        lambda **_kwargs: [
            {
                "sourceId": VIRTUAL_SOURCE_ID,
                "sourceName": "LegadoHub",
                "name": "三体",
                "author": "刘慈欣",
                "bookId": local_book_id,
            }
        ],
    )

    result = await subscribe_api._legado_search_response(
        keyword="三体",
        page=1,
        wait_ms=0,
        base_api="http://testserver",
        user_id="reader-local-exact",
    )

    assert wait_calls == []
    assert len(created) == 1
    assert result["jobId"] == "job-local-exact"
    assert result["liveSearchPending"] is True
    assert [item["bookId"] for item in result["items"]] == [local_book_id]
    assert result["items"][0]["name"] == "三体"


@pytest.mark.asyncio
async def test_page1_returns_fresh_cached_exact_hit_without_extending_ttl(
    tmp_path, monkeypatch
):
    import sqlite3

    import app.api.subscribe as subscribe_api
    import app.services.search_coordinator as coordinator_module

    db_path = tmp_path / "app.db"
    initialize_database(db_path)
    monkeypatch.setattr(coordinator_module, "DB_PATH", db_path)

    payload = {
        "sourceId": "fixture_thirdparty",
        "sourceName": "Fixture Third Party",
        "name": "三体",
        "author": "刘慈欣",
        "rawBookUrl": "https://example.com/book/santi",
    }
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO book_search_cache (
                match_mode, normalized_name, normalized_author, source_id,
                source_name, raw_book_url, payload_json, score,
                first_seen_at, last_seen_at, expires_at
            ) VALUES ('title', '三体', '刘慈欣', 'fixture_thirdparty',
                      'Fixture Third Party', 'https://example.com/book/santi',
                      ?, 0, '2026-01-01 00:00:00', '2026-01-01 00:00:00',
                      '2099-12-31 23:59:59')
            """,
            (json.dumps(payload, ensure_ascii=False),),
        )
        conn.execute(
            """
            INSERT INTO book_search_cache (
                match_mode, normalized_name, normalized_author, source_id,
                source_name, raw_book_url, payload_json, score,
                first_seen_at, last_seen_at, expires_at
            ) VALUES ('title', '三体', '别的作者', 'fixture_thirdparty',
                      'Fixture Third Party', 'https://example.com/book/expired',
                      ?, 0, '2000-01-01 00:00:00', '2000-01-01 00:00:00',
                      '2000-01-01 00:00:00')
            """,
            (
                json.dumps(
                    {**payload, "author": "别的作者", "rawBookUrl": "https://example.com/book/expired"},
                    ensure_ascii=False,
                ),
            ),
        )
        conn.execute(
            """
            INSERT INTO book_search_cache (
                match_mode, normalized_name, normalized_author, source_id,
                source_name, raw_book_url, payload_json, score,
                first_seen_at, last_seen_at, expires_at
            ) VALUES ('title', '三体', '刘慈欣', 'qidian_com_web',
                      '起点中文网', 'https://book.qidian.com/info/1',
                      ?, 0, '2026-01-01 00:00:00', '2026-01-01 00:00:00',
                      '2099-12-31 23:59:59')
            """,
            (
                json.dumps(
                    {**payload, "sourceId": "qidian_com_web", "rawBookUrl": "https://book.qidian.com/info/1"},
                    ensure_ascii=False,
                ),
            ),
        )
        conn.commit()

    coordinator = _reading_coordinator(monkeypatch)
    service, created = _slow_search_stub(job_id="job-fresh-cache")
    service.query_fresh_cached_third_party_books = (
        coordinator.query_fresh_cached_third_party_books
    )
    wait_calls: list[int] = []

    async def record_wait(_service, _job_id, budget, **_kwargs):
        wait_calls.append(budget)
        return "deadline"

    async def no_deadline(*_args, **_kwargs):
        return None

    monkeypatch.setattr(subscribe_api, "_get_legado_search_service", lambda: service)
    monkeypatch.setattr(
        subscribe_api,
        "_third_party_search_source_ids",
        lambda _service: ["fixture_thirdparty"],
    )
    monkeypatch.setattr(subscribe_api, "_wait_for_legado_search", record_wait)
    monkeypatch.setattr(subscribe_api, "_enforce_legado_search_deadline", no_deadline)
    monkeypatch.setattr(subscribe_api, "_legado_search_owners", {})
    monkeypatch.setattr(subscribe_api, "_legado_search_progress", {})
    monkeypatch.setattr(
        subscribe_api, "_collect_library_search_items", lambda **_kwargs: []
    )

    result = await subscribe_api._legado_search_response(
        keyword="三体",
        page=1,
        wait_ms=0,
        base_api="http://testserver",
        user_id="reader-fresh-cache",
    )

    assert wait_calls == []
    assert len(created) == 1
    assert result["liveSearchPending"] is True
    assert [item["name"] for item in result["items"]] == ["三体"]
    assert [item["sourceId"] for item in result["items"]] == ["fixture_thirdparty"]
    with sqlite3.connect(db_path) as conn:
        row = conn.execute(
            """
            SELECT expires_at, last_seen_at FROM book_search_cache
            WHERE source_id = 'fixture_thirdparty'
              AND raw_book_url = 'https://example.com/book/santi'
            """
        ).fetchone()
    assert row == ("2099-12-31 23:59:59", "2026-01-01 00:00:00")


def test_third_party_snapshot_disables_duplicate_library_injection():
    import app.api.subscribe as subscribe_api
    from app.services.aggregate_virtual_source import VIRTUAL_SOURCE_ID

    calls: list[dict] = []

    class SearchService:
        @staticmethod
        def session_snapshot(job_id, **kwargs):
            calls.append({"job_id": job_id, **kwargs})
            return {
                "jobId": job_id,
                "status": "running",
                "items": [
                    {"sourceId": VIRTUAL_SOURCE_ID, "name": "本地书库项"},
                    {"sourceId": "fixture_thirdparty", "name": "远端项"},
                ],
            }

    items, snapshot = subscribe_api._third_party_snapshot_items(
        SearchService(), "job-snapshot", base_api="http://testserver"
    )

    assert len(calls) == 1
    assert calls[0]["include_library_injection"] is False
    assert calls[0]["reading_author_match"] is True
    assert calls[0]["include_official_sources"] is False
    assert [item["name"] for item in items] == ["远端项"]
    assert snapshot["jobId"] == "job-snapshot"


@pytest.mark.asyncio
async def test_page2_returns_immediately_when_unemitted_items_already_available(
    monkeypatch,
):
    import time as time_module

    import app.api.subscribe as subscribe_api
    from app.source_plugins.id_codec import encode_book_id

    first_id = encode_book_id("fixture_thirdparty", "https://example.com/book/one")
    second_id = encode_book_id("fixture_thirdparty", "https://example.com/book/two")
    service, _created = _slow_search_stub(
        job_id="job-page2-ready",
        snapshot_items=[
            {"sourceId": "fixture_thirdparty", "name": "第一本", "bookId": first_id},
            {"sourceId": "fixture_thirdparty", "name": "第二本", "bookId": second_id},
        ],
    )

    async def forbidden_wait(*_args, **_kwargs):
        raise AssertionError("page2 must not wait when unemitted items exist")

    async def no_deadline(*_args, **_kwargs):
        return None

    progress_key = subscribe_api._progress_key(
        "reader-page2-ready",
        "三体",
        lane=subscribe_api.reading_network_lane("http://testserver"),
    )
    progress = {
        progress_key: {
            "job_id": "job-page2-ready",
            "started_at": time_module.time(),
            "emitted_ids": {first_id},
        }
    }
    monkeypatch.setattr(subscribe_api, "_get_legado_search_service", lambda: service)
    monkeypatch.setattr(
        subscribe_api,
        "_third_party_search_source_ids",
        lambda _service: ["fixture_thirdparty"],
    )
    monkeypatch.setattr(subscribe_api, "_wait_for_legado_search", forbidden_wait)
    monkeypatch.setattr(subscribe_api, "_enforce_legado_search_deadline", no_deadline)
    monkeypatch.setattr(
        subscribe_api, "_legado_search_owners", {"job-page2-ready": {"reader-page2-ready"}}
    )
    monkeypatch.setattr(subscribe_api, "_legado_search_progress", progress)

    result = await subscribe_api._legado_search_response(
        keyword="三体",
        page=2,
        wait_ms=0,
        base_api="http://testserver",
        user_id="reader-page2-ready",
    )

    assert [item["bookId"] for item in result["items"]] == [second_id]
    assert progress[progress_key]["emitted_ids"] == {first_id, second_id}


@pytest.mark.asyncio
async def test_legado_search_wait_ms_only_tightens_page_budget(monkeypatch):
    import time as time_module

    import app.api.subscribe as subscribe_api

    service, _created = _slow_search_stub(job_id="job-budget")
    wait_budgets: list[int] = []

    async def record_wait(_service, _job_id, budget, **_kwargs):
        wait_budgets.append(budget)
        return "deadline"

    async def no_deadline(*_args, **_kwargs):
        return None

    monkeypatch.setattr(subscribe_api, "_get_legado_search_service", lambda: service)
    monkeypatch.setattr(
        subscribe_api,
        "_third_party_search_source_ids",
        lambda _service: ["fixture_thirdparty"],
    )
    monkeypatch.setattr(subscribe_api, "_wait_for_legado_search", record_wait)
    monkeypatch.setattr(subscribe_api, "_enforce_legado_search_deadline", no_deadline)
    monkeypatch.setattr(subscribe_api, "_legado_search_owners", {})
    monkeypatch.setattr(subscribe_api, "_legado_search_progress", {})
    monkeypatch.setattr(
        subscribe_api, "_collect_library_search_items", lambda **_kwargs: []
    )

    async def run_page1(user_id: str, wait_ms: int) -> None:
        await subscribe_api._legado_search_response(
            keyword=f"预算{user_id}",
            page=1,
            wait_ms=wait_ms,
            base_api="http://testserver",
            user_id=user_id,
        )

    await run_page1("reader-budget-wide", 120_000)
    await run_page1("reader-budget-tight", 500)

    def seed_page2(user_id: str, wait_ms: int) -> None:
        keyword = f"预算{user_id}"
        job_id = f"job-{user_id}"
        lane = subscribe_api.reading_network_lane("http://testserver")
        progress_key = subscribe_api._progress_key(user_id, keyword, lane=lane)
        monkeypatch.setattr(
            subscribe_api, "_legado_search_owners", {job_id: {user_id}}
        )
        monkeypatch.setattr(
            subscribe_api,
            "_legado_search_progress",
            {
                progress_key: {
                    "job_id": job_id,
                    "started_at": time_module.time(),
                    "emitted_ids": set(),
                }
            },
        )

    # page2 reads its job id from the recorded progress state, not from create_job.
    class Page2SearchService:
        @staticmethod
        def get_session(_job_id):
            class Running:
                status = "running"
                live_items = []

            return Running()

        @staticmethod
        def session_snapshot(job_id, **_kwargs):
            return {"jobId": job_id, "status": "running", "items": []}

    page2_service = Page2SearchService()
    monkeypatch.setattr(
        subscribe_api, "_get_legado_search_service", lambda: page2_service
    )
    for user_id, wait_ms in (("reader-follow-wide", 120_000), ("reader-follow-tight", 500)):
        seed_page2(user_id, wait_ms)
        await subscribe_api._legado_search_response(
            keyword=f"预算{user_id}",
            page=2,
            wait_ms=wait_ms,
            base_api="http://testserver",
            user_id=user_id,
        )

    assert wait_budgets == [
        subscribe_api._READING_SEARCH_PAGE1_WAIT_MS,
        500,
        subscribe_api._READING_SEARCH_FOLLOW_WAIT_MS,
        500,
    ]


# ── public catalog index (0.5.0 / phase 3.5) ─────────────────────────────────


def _catalog_db(tmp_path):
    db_path = tmp_path / "catalog.db"
    initialize_database(db_path)
    return db_path


def _catalog_rows(db_path, source_id="third_a"):
    import sqlite3

    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        return conn.execute(
            "SELECT * FROM public_book_catalog_index WHERE source_id = ? "
            "ORDER BY source_book_key",
            (source_id,),
        ).fetchall()


def test_public_catalog_index_traditional_and_original_rank(tmp_path):
    from app.services.public_catalog_index import PublicCatalogIndex

    db_path = _catalog_db(tmp_path)
    index = PublicCatalogIndex(db_path)
    assert index.upsert_public_book(
        source_id="third_simp",
        source_book_id="b1",
        raw_book_url="https://simp.example/book/1",
        name="斗破苍穹",
        author="天蚕土豆",
    )
    assert index.upsert_public_book(
        source_id="third_trad",
        source_book_id="b2",
        raw_book_url="https://trad.example/book/2",
        name="鬥破蒼穹",
        author="天蠶土豆",
    )

    items = index.search("鬥破蒼穹")

    assert [item["sourceId"] for item in items] == ["third_trad", "third_simp"]
    assert items[0]["catalogMatchBasis"] == "original"
    assert items[1]["catalogMatchBasis"] == "simplified"
    assert items[1]["name"] == "斗破苍穹"
    assert items[1]["bookId"].startswith("third_simp:")


def test_public_catalog_index_nfkc_bookmarks_and_same_name_urls(tmp_path):
    from app.services.public_catalog_index import PublicCatalogIndex

    db_path = _catalog_db(tmp_path)
    index = PublicCatalogIndex(db_path)
    assert index.upsert_public_book(
        source_id="third_a",
        raw_book_url="https://a.example/book/abc",
        name="《ＡＢＣ》",
        author="作者甲",
    )
    assert index.upsert_public_book(
        source_id="third_a",
        raw_book_url="https://a.example/book/one",
        name="同名书",
    )
    assert index.upsert_public_book(
        source_id="third_a",
        raw_book_url="https://a.example/book/two",
        name="同名书",
    )

    assert [item["name"] for item in index.search("「ABC」")] == ["《ＡＢＣ》"]
    same_name = index.search("同名书")
    assert len(same_name) == 2
    assert len({item["bookId"] for item in same_name}) == 2

    # Re-upserting the same source + URL updates one row instead of adding one.
    assert index.upsert_public_book(
        source_id="third_a",
        raw_book_url="https://a.example/book/one",
        name="同名书",
        author="修订作者",
    )
    assert len(index.search("同名书")) == 2
    assert len(_catalog_rows(db_path)) == 3


def test_public_catalog_index_escapes_like_wildcards(tmp_path):
    from app.services.public_catalog_index import PublicCatalogIndex

    db_path = _catalog_db(tmp_path)
    index = PublicCatalogIndex(db_path)
    index.upsert_public_book(
        source_id="third_a",
        raw_book_url="https://a.example/book/long",
        name="1000章",
    )
    index.upsert_public_book(
        source_id="third_a",
        raw_book_url="https://a.example/book/axb",
        name="aXb",
    )

    assert index.search("100%") == []
    assert index.search("a_b") == []

    index.upsert_public_book(
        source_id="third_a",
        raw_book_url="https://a.example/book/percent",
        name="100%完结",
    )
    index.upsert_public_book(
        source_id="third_a",
        raw_book_url="https://a.example/book/underscore",
        name="a_b",
    )

    assert [item["name"] for item in index.search("100%")] == ["100%完结"]
    assert [item["name"] for item in index.search("a_b")] == ["a_b"]


def test_public_catalog_index_rejects_untrusted_and_expires(tmp_path):
    from app.services.public_catalog_index import (
        VIRTUAL_SOURCE_ID,
        PublicCatalogIndex,
    )

    db_path = _catalog_db(tmp_path)
    index = PublicCatalogIndex(db_path)
    official = {"official_src"}

    assert not index.upsert_public_book(
        source_id="official_src",
        raw_book_url="https://official.example/book/1",
        name="官方书",
        official_source_ids=official,
    )
    assert not index.upsert_public_book(
        source_id=VIRTUAL_SOURCE_ID,
        raw_book_url="https://virtual.example/book/1",
        name="虚拟书",
    )
    assert not index.upsert_public_book(
        source_id="third_a",
        raw_book_url="https://a.example/book/1",
        name="",
    )
    assert not index.upsert_public_book(
        source_id="third_a",
        raw_book_url="ftp://a.example/book/1",
        name="非网页书",
    )
    assert (
        index.upsert_from_search_items(
            [
                {
                    "sourceId": "third_a",
                    "rawBookUrl": "https://a.example/book/cached",
                    "name": "缓存回退",
                    "freshness": "cached",
                }
            ]
        )
        == 0
    )
    assert _catalog_rows(db_path) == []

    index.upsert_public_book(
        source_id="third_a",
        raw_book_url="https://a.example/book/expired",
        name="过期书",
        verified_at="2020-01-01 00:00:00",
    )
    index.upsert_public_book(
        source_id="third_a",
        source_book_id="alive",
        raw_book_url="https://a.example/book/alive",
        name="有效书",
    )
    assert [item["name"] for item in index.search("过期书")] == []
    assert [item["name"] for item in index.search("有效书")] == ["有效书"]

    assert index.mark_unavailable("third_a", "https://a.example/book/alive") == 1
    assert index.search("有效书") == []
    assert [item["name"] for item in index.search("有效书", include_unavailable=True)] == [
        "有效书"
    ]


def test_public_catalog_index_rebuild_preserves_observation_window(tmp_path):
    import sqlite3

    from app.services.public_catalog_index import PublicCatalogIndex

    db_path = _catalog_db(tmp_path)
    payload = {
        "sourceId": "third_a",
        "sourceBookId": "b1",
        "sourceName": "站点甲",
        "name": "斗破苍穹",
        "author": "天蚕土豆",
        "rawBookUrl": "https://a.example/book/1",
        "freshness": "cached",
    }
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO book_search_cache
            (match_mode, normalized_name, normalized_author, source_id, source_name,
             raw_book_url, payload_json, score, last_seen_at, expires_at)
            VALUES ('mixed', '斗破苍穹', '天蚕土豆', 'third_a', '站点甲',
                    'https://a.example/book/1', ?, 120,
                    '2099-01-01 00:00:00', '2099-01-08 00:00:00')
            """,
            (json.dumps(payload, ensure_ascii=False),),
        )
        conn.commit()

    index = PublicCatalogIndex(db_path)
    assert index.rebuild_from_cache() == 1

    rows = _catalog_rows(db_path)
    assert len(rows) == 1
    assert rows[0]["verified_at"] == "2099-01-01 00:00:00"
    assert rows[0]["expires_at"] == "2099-01-08 00:00:00"


def test_public_catalog_index_feeds_fresh_cached_search_without_renewal(
    tmp_path, monkeypatch
):
    from types import SimpleNamespace

    import app.services.search_coordinator as coordinator_module
    from app.services.public_catalog_index import PublicCatalogIndex
    from app.services.search_coordinator import SearchCoordinator

    db_path = _catalog_db(tmp_path)
    index = PublicCatalogIndex(db_path)
    assert index.upsert_public_book(
        source_id="third_a",
        source_book_id="b1",
        raw_book_url="https://a.example/book/1",
        name="斗破苍穹",
        author="天蚕土豆",
    )
    before = _catalog_rows(db_path)[0]

    monkeypatch.setattr(coordinator_module, "DB_PATH", db_path)
    coordinator = object.__new__(SearchCoordinator)
    coordinator.scheduler = SimpleNamespace(_plugins={})

    items = coordinator.query_fresh_cached_third_party_books(
        "鬥破蒼穹",
        allowed_source_ids={"third_a"},
        base_api="http://testserver",
        limit=20,
    )

    assert len(items) == 1
    assert items[0]["name"] == "斗破苍穹"
    assert items[0]["catalogMatchBasis"] == "simplified"
    after = _catalog_rows(db_path)[0]
    assert after["verified_at"] == before["verified_at"]
    assert after["expires_at"] == before["expires_at"]
    import sqlite3

    with sqlite3.connect(db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM book_search_cache").fetchone() == (0,)



# ── Reading search unified page pool (0.5.1 / phase 4.3) ─────────────────────


def _search_third_party_item(source_id: str, slug: str, name: str) -> dict:
    from app.source_plugins.id_codec import encode_book_id

    return {
        "sourceId": source_id,
        "sourceName": "Fixture Third Party",
        "name": name,
        "author": "第三方作者",
        "bookId": encode_book_id(source_id, f"https://example.com/book/{slug}"),
    }


async def _no_deadline(*_args, **_kwargs):
    return None


@pytest.mark.asyncio
async def test_reading_search_merges_late_third_party_hits_on_page2_without_drifting_page1(
    client, monkeypatch
):
    import app.api.subscribe as subscribe_api

    service = subscribe_api.library_books_service
    for index in range(25):
        _insert_book(
            service.db_path,
            f"book-late-{index:02d}",
            f"晚到书 {index:02d}",
            "晚到作者",
            published=True,
            chapter_count=1,
            visible_chapter_count=1,
        )

    class SearchService:
        def __init__(self):
            self.snapshot_items: list[dict] = []
            self.created: list[str] = []

        def create_job(self, **_kwargs):
            job_id = f"job-late-{len(self.created) + 1}"
            self.created.append(job_id)

            class Job:
                pass

            job = Job()
            job.job_id = job_id
            return job

        @staticmethod
        def get_session(_job_id):
            class Running:
                status = "running"
                live_items: list = []

            return Running()

        def session_snapshot(self, job_id, **_kwargs):
            return {
                "jobId": job_id,
                "status": "running",
                "liveSearchPending": True,
                "items": [dict(item) for item in self.snapshot_items],
            }

        @staticmethod
        def cancel_job(_job_id):
            return True

    search = SearchService()

    async def ready_wait(*_args, **_kwargs):
        return "ready"

    monkeypatch.setattr(subscribe_api, "_get_legado_search_service", lambda: search)
    monkeypatch.setattr(
        subscribe_api,
        "_third_party_search_source_ids",
        lambda _service: ["fixture_thirdparty"],
    )
    monkeypatch.setattr(subscribe_api, "_wait_for_legado_search", ready_wait)
    monkeypatch.setattr(subscribe_api, "_enforce_legado_search_deadline", _no_deadline)
    monkeypatch.setattr(subscribe_api, "_legado_search_owners", {})
    monkeypatch.setattr(subscribe_api, "_legado_search_progress", {})

    page1 = await subscribe_api._legado_search_response(
        keyword="晚到书",
        page=1,
        wait_ms=0,
        base_api="http://testserver",
        user_id="reader-late",
    )
    page1_book_ids = [item["bookId"] for item in page1["items"]]
    assert len(page1_book_ids) == 20
    assert len(set(page1_book_ids)) == 20

    search.snapshot_items = [
        _search_third_party_item("fixture_thirdparty", "late-a", "晚到甲"),
        _search_third_party_item("fixture_thirdparty", "late-b", "晚到乙"),
        _search_third_party_item("fixture_thirdparty", "late-c", "晚到丙"),
    ]

    page2 = await subscribe_api._legado_search_response(
        keyword="晚到书",
        page=2,
        wait_ms=0,
        base_api="http://testserver",
        user_id="reader-late",
    )
    page2_book_ids = [item["bookId"] for item in page2["items"]]
    assert len(page2_book_ids) == 8
    assert len(set(page2_book_ids)) == 8
    assert not set(page1_book_ids) & set(page2_book_ids)

    page1_retry = await subscribe_api._legado_search_response(
        keyword="晚到书",
        page=1,
        wait_ms=0,
        base_api="http://testserver",
        user_id="reader-late",
    )
    assert [item["bookId"] for item in page1_retry["items"]] == page1_book_ids


@pytest.mark.asyncio
async def test_reading_search_page1_retry_window_replays_within_2s_and_restarts_after(
    client, monkeypatch
):
    import app.api.subscribe as subscribe_api
    from app.services.aggregate_virtual_source import VIRTUAL_SOURCE_ID
    from app.source_plugins.id_codec import encode_book_id

    local_book_id = encode_book_id(
        VIRTUAL_SOURCE_ID, "legadohub://library/retry-window-book"
    )
    local_item = {
        "sourceId": VIRTUAL_SOURCE_ID,
        "sourceName": "LegadoHub",
        "name": "重试窗口书",
        "author": "重试作者",
        "bookId": local_book_id,
    }

    class SearchService:
        def __init__(self):
            self.created: list[str] = []

        def create_job(self, **_kwargs):
            job_id = f"job-retry-{len(self.created) + 1}"
            self.created.append(job_id)

            class Job:
                pass

            job = Job()
            job.job_id = job_id
            return job

        @staticmethod
        def get_session(_job_id):
            class Running:
                status = "running"
                live_items: list = []

            return Running()

        @staticmethod
        def session_snapshot(job_id, **_kwargs):
            return {"jobId": job_id, "status": "running", "items": []}

        @staticmethod
        def cancel_job(_job_id):
            return True

    search = SearchService()
    clock = {"now": 1000.0}

    async def ready_wait(*_args, **_kwargs):
        return "ready"

    monkeypatch.setattr(subscribe_api, "_get_legado_search_service", lambda: search)
    monkeypatch.setattr(
        subscribe_api,
        "_third_party_search_source_ids",
        lambda _service: ["fixture_thirdparty"],
    )
    monkeypatch.setattr(subscribe_api, "_wait_for_legado_search", ready_wait)
    monkeypatch.setattr(subscribe_api, "_enforce_legado_search_deadline", _no_deadline)
    monkeypatch.setattr(subscribe_api, "_legado_search_owners", {})
    monkeypatch.setattr(subscribe_api, "_legado_search_progress", {})
    monkeypatch.setattr(subscribe_api, "_reading_search_now", lambda: clock["now"])
    monkeypatch.setattr(
        subscribe_api,
        "_collect_library_search_items",
        lambda **_kwargs: [dict(local_item)],
    )

    first = await subscribe_api._legado_search_response(
        keyword="重试窗口书",
        page=1,
        wait_ms=0,
        base_api="http://testserver",
        user_id="reader-retry-window",
    )
    assert len(search.created) == 1
    assert [item["bookId"] for item in first["items"]] == [local_book_id]

    clock["now"] = 1001.0
    retried = await subscribe_api._legado_search_response(
        keyword="重试窗口书",
        page=1,
        wait_ms=0,
        base_api="http://testserver",
        user_id="reader-retry-window",
    )
    assert len(search.created) == 1
    assert [item["bookId"] for item in retried["items"]] == [local_book_id]

    clock["now"] = 1003.0
    restarted = await subscribe_api._legado_search_response(
        keyword="重试窗口书",
        page=1,
        wait_ms=0,
        base_api="http://testserver",
        user_id="reader-retry-window",
    )
    assert len(search.created) == 2
    assert [item["bookId"] for item in restarted["items"]] == [local_book_id]


@pytest.mark.asyncio
async def test_reading_search_concurrent_same_page_shares_single_generation(
    client, monkeypatch
):
    import asyncio

    import app.api.subscribe as subscribe_api

    service = subscribe_api.library_books_service
    for index in range(20):
        _insert_book(
            service.db_path,
            f"book-concurrent-{index:02d}",
            f"并发书 {index:02d}",
            "并发作者",
            published=True,
            chapter_count=1,
            visible_chapter_count=1,
        )

    third_items = [
        _search_third_party_item("fixture_thirdparty", "concurrent-a", "并发甲"),
        _search_third_party_item("fixture_thirdparty", "concurrent-b", "并发乙"),
    ]

    class SearchService:
        def __init__(self):
            self.snapshot_items: list[dict] = []
            self.created: list[str] = []

        def create_job(self, **_kwargs):
            job_id = f"job-concurrent-{len(self.created) + 1}"
            self.created.append(job_id)

            class Job:
                pass

            job = Job()
            job.job_id = job_id
            return job

        @staticmethod
        def get_session(_job_id):
            class Running:
                status = "running"
                live_items: list = []

            return Running()

        def session_snapshot(self, job_id, **_kwargs):
            return {
                "jobId": job_id,
                "status": "running",
                "liveSearchPending": True,
                "items": [dict(item) for item in self.snapshot_items],
            }

        @staticmethod
        def cancel_job(_job_id):
            return True

    search = SearchService()
    wait_calls: list[int] = []

    async def slow_wait(*_args, **_kwargs):
        wait_calls.append(1)
        await asyncio.sleep(0.02)
        search.snapshot_items = [dict(item) for item in third_items]
        return "ready"

    monkeypatch.setattr(subscribe_api, "_get_legado_search_service", lambda: search)
    monkeypatch.setattr(
        subscribe_api,
        "_third_party_search_source_ids",
        lambda _service: ["fixture_thirdparty"],
    )
    monkeypatch.setattr(subscribe_api, "_wait_for_legado_search", slow_wait)
    monkeypatch.setattr(subscribe_api, "_enforce_legado_search_deadline", _no_deadline)
    monkeypatch.setattr(subscribe_api, "_legado_search_owners", {})
    monkeypatch.setattr(subscribe_api, "_legado_search_progress", {})

    page1 = await subscribe_api._legado_search_response(
        keyword="并发书",
        page=1,
        wait_ms=0,
        base_api="http://testserver",
        user_id="reader-concurrent",
    )
    assert len(page1["items"]) == 20

    first, second = await asyncio.gather(
        subscribe_api._legado_search_response(
            keyword="并发书",
            page=2,
            wait_ms=0,
            base_api="http://testserver",
            user_id="reader-concurrent",
        ),
        subscribe_api._legado_search_response(
            keyword="并发书",
            page=2,
            wait_ms=0,
            base_api="http://testserver",
            user_id="reader-concurrent",
        ),
    )

    assert len(wait_calls) == 1
    expected = [item["bookId"] for item in third_items]
    assert [item["bookId"] for item in first["items"]] == expected
    assert [item["bookId"] for item in second["items"]] == expected


@pytest.mark.asyncio
async def test_reading_search_replay_filters_disabled_source_and_hidden_book_without_backfill(
    client, monkeypatch
):
    import sqlite3

    import app.api.subscribe as subscribe_api
    from app.services.aggregate_virtual_source import VIRTUAL_SOURCE_ID
    from app.source_plugins.id_codec import encode_book_id

    service = subscribe_api.library_books_service
    _insert_book(
        service.db_path,
        "book-replay-hidden",
        "重放隐藏书",
        "隐藏作者",
        published=True,
        chapter_count=1,
        visible_chapter_count=1,
    )
    _insert_book(
        service.db_path,
        "book-replay-next",
        "重放下一页书",
        "下一页作者",
        published=True,
        chapter_count=1,
        visible_chapter_count=1,
    )
    with sqlite3.connect(service.db_path) as conn:
        conn.execute(
            """
            UPDATE aggregate_book_tasks
            SET search_visibility_status = 'hidden', visible_processed_chapters = 0
            WHERE aggregate_book_id = 'book-replay-hidden'
            """
        )

    hidden_id = encode_book_id(
        VIRTUAL_SOURCE_ID, "legadohub://library/book-replay-hidden"
    )
    next_id = encode_book_id(
        VIRTUAL_SOURCE_ID, "legadohub://library/book-replay-next"
    )
    third_id = encode_book_id(
        "fixture_thirdparty", "https://example.com/book/replay-disabled"
    )
    now = subscribe_api._reading_search_now()
    progress_key = subscribe_api._progress_key(
        "reader-replay",
        "重放过滤测试",
        lane=subscribe_api.reading_network_lane("http://testserver"),
    )
    monkeypatch.setattr(subscribe_api, "_third_party_search_source_ids", lambda _s: [])
    monkeypatch.setattr(
        subscribe_api,
        "_legado_search_progress",
        {
            progress_key: {
                "job_id": "",
                "started_at": now,
                "generation": 1,
                "last_page1_at": now,
                "expires_at": now + 600,
                "emitted_ids": {hidden_id, next_id, third_id},
                "pages": {1: [hidden_id, third_id], 2: [next_id]},
                "items_by_id": {
                    hidden_id: {
                        "sourceId": VIRTUAL_SOURCE_ID,
                        "name": "重放隐藏书",
                        "bookId": hidden_id,
                        "aggregateBookId": "book-replay-hidden",
                    },
                    third_id: {
                        "sourceId": "fixture_thirdparty",
                        "name": "停用来源书",
                        "bookId": third_id,
                    },
                    next_id: {
                        "sourceId": VIRTUAL_SOURCE_ID,
                        "name": "重放下一页书",
                        "bookId": next_id,
                        "aggregateBookId": "book-replay-next",
                    },
                },
                "local_pool_ids": [],
                "local_cursor": 0,
                "page_locks": {},
            }
        },
    )

    result = await subscribe_api._legado_search_response(
        keyword="重放过滤测试",
        page=1,
        wait_ms=0,
        base_api="http://testserver",
        user_id="reader-replay",
    )

    assert result["items"] == []


@pytest.mark.asyncio
async def test_reading_search_follow_page_without_prior_session_returns_empty_without_create_job(
    client, monkeypatch
):
    import app.api.subscribe as subscribe_api

    created: list[int] = []

    class SearchService:
        @staticmethod
        def create_job(**_kwargs):
            created.append(1)
            raise AssertionError("a session-less follow page must not create a job")

    monkeypatch.setattr(
        subscribe_api, "_get_legado_search_service", lambda: SearchService()
    )
    monkeypatch.setattr(
        subscribe_api,
        "_third_party_search_source_ids",
        lambda _service: ["fixture_thirdparty"],
    )
    monkeypatch.setattr(subscribe_api, "_legado_search_progress", {})
    monkeypatch.setattr(subscribe_api, "_legado_search_owners", {})

    result = await subscribe_api._legado_search_response(
        keyword="无前序会话续页",
        page=2,
        wait_ms=0,
        base_api="http://testserver",
        user_id="reader-no-session",
    )

    assert result["items"] == []
    assert result["status"] == "completed"
    assert created == []


# ── reading search four-tier matching (0.5.2 / phase 5.2) ────────────────────


def test_reading_search_four_tier_order_is_strict():
    from app.services.reading_search_ranking import (
        classify_reading_match,
        rank_reading_items,
    )

    keyword = "诡秘之主"
    items = [
        {"sourceId": "s5", "bookId": "b5", "name": "完全无关", "author": "某人"},
        {"sourceId": "s4", "bookId": "b4", "name": "无关书名", "author": "诡秘之主爱好者"},
        {"sourceId": "s3c", "bookId": "b3c", "name": "重读诡秘之主", "author": "他人"},
        {"sourceId": "s3p", "bookId": "b3p", "name": "诡秘之主外传", "author": "他人"},
        {"sourceId": "s2", "bookId": "b2", "name": "另一部作品", "author": "诡秘之主"},
        {"sourceId": "s1", "bookId": "b1", "name": "诡秘之主", "author": "爱潜水的乌贼"},
    ]

    ranked = rank_reading_items(items, keyword)

    assert [item["bookId"] for item in ranked] == [
        "b1",
        "b2",
        "b3p",
        "b3c",
        "b4",
    ]
    assert [
        classify_reading_match(item, keyword)["tier"] for item in ranked
    ] == [1, 2, 3, 3, 4]
    assert classify_reading_match(items[0], keyword)["eligible"] is False


def test_reading_search_subtiers_prefer_full_matches_then_aliases_then_prefixes():
    from app.services.reading_search_ranking import (
        classify_reading_match,
        rank_reading_items,
    )

    # tier 1: a full title in the name field beats a parsed title + author pair
    composite = "诡秘之主 爱潜水的乌贼"
    title_only = {
        "sourceId": "s1",
        "bookId": "b-title",
        "name": "诡秘之主 爱潜水的乌贼",
        "author": "某人",
    }
    pair = {
        "sourceId": "s2",
        "bookId": "b-pair",
        "name": "诡秘之主",
        "author": "爱潜水的乌贼",
    }
    reversed_pair = {
        "sourceId": "s3",
        "bookId": "b-reversed",
        "name": "爱潜水的乌贼",
        "author": "诡秘之主",
    }
    title_info = classify_reading_match(title_only, composite)
    pair_info = classify_reading_match(pair, composite)
    reversed_info = classify_reading_match(reversed_pair, composite)
    assert (title_info["tier"], title_info["subtier"], title_info["reason"]) == (
        1,
        0,
        "exact_title",
    )
    assert (pair_info["tier"], pair_info["subtier"], pair_info["reason"]) == (
        1,
        1,
        "exact_title_and_author",
    )
    assert (reversed_info["tier"], reversed_info["subtier"]) == (1, 1)
    ranked_pairs = rank_reading_items([pair, reversed_pair, title_only], composite)
    assert ranked_pairs[0]["bookId"] == "b-title"
    assert {item["bookId"] for item in ranked_pairs[1:]} == {"b-pair", "b-reversed"}

    # tier 2: the exact author name beats a trusted alias
    author_hit = {
        "sourceId": "s4",
        "bookId": "b-author",
        "name": "某书",
        "author": "爱潜水的乌贼",
    }
    alias_hit = {
        "sourceId": "s5",
        "bookId": "b-alias",
        "name": "另一书",
        "author": "某人",
        "aliases": ["爱潜水的乌贼"],
    }
    assert classify_reading_match(author_hit, "爱潜水的乌贼")["subtier"] == 0
    assert classify_reading_match(alias_hit, "爱潜水的乌贼")["subtier"] == 1
    assert [
        item["bookId"]
        for item in rank_reading_items([alias_hit, author_hit], "爱潜水的乌贼")
    ] == ["b-author", "b-alias"]

    # tier 3: a title prefix beats a title substring
    prefix = {
        "sourceId": "s6",
        "bookId": "b-prefix",
        "name": "诡秘之主外传",
        "author": "他人",
    }
    contains = {
        "sourceId": "s7",
        "bookId": "b-contains",
        "name": "重读诡秘之主",
        "author": "他人",
    }
    assert [
        item["bookId"]
        for item in rank_reading_items([contains, prefix], "诡秘之主")
    ] == ["b-prefix", "b-contains"]

    # original normalized key outranks a simplified-conversion-only hit
    traditional = {
        "sourceId": "s8",
        "bookId": "b-traditional",
        "name": "龍劍書",
        "author": "作者",
    }
    simplified = {
        "sourceId": "s9",
        "bookId": "b-simplified",
        "name": "龙剑书",
        "author": "作者",
    }
    traditional_info = classify_reading_match(traditional, "龍劍書")
    simplified_info = classify_reading_match(simplified, "龍劍書")
    assert traditional_info["matchedBySimplified"] is False
    assert simplified_info["matchedBySimplified"] is True
    assert [
        item["bookId"]
        for item in rank_reading_items([simplified, traditional], "龍劍書")
    ] == ["b-traditional", "b-simplified"]


def test_reading_search_placeholder_authors_and_tier4_limits():
    from app.services.reading_search_ranking import (
        MAX_TIER4_AUTHOR_PARTIAL_ITEMS,
        classify_reading_match,
        is_placeholder_author,
        rank_reading_items,
    )

    for author in (
        "",
        "未知",
        "未知作者",
        "佚名",
        "unknown",
        "Unknown",
        "anonymous",
        "N/A",
        "无",
    ):
        assert is_placeholder_author(author) is True, author
    for author in ("爱潜水的乌贼", "乌贼"):
        assert is_placeholder_author(author) is False, author

    # A placeholder author never becomes a tier-2 or tier-4 match.
    for keyword in ("未知", "佚名", "未知作者", "unknown"):
        info = classify_reading_match({"name": "某书", "author": keyword}, keyword)
        assert info["eligible"] is False, keyword
        assert info["tier"] == 0

    # Tier 4 needs at least two effective characters.
    author_item = {
        "sourceId": "s1",
        "bookId": "b1",
        "name": "某书",
        "author": "爱潜水的乌贼",
    }
    assert classify_reading_match(author_item, "乌")["eligible"] is False
    assert classify_reading_match(author_item, "乌贼")["tier"] == 4
    assert classify_reading_match(author_item, "爱潜水的乌贼")["tier"] == 2

    # Tier 4 is capped per pool.
    many = [
        {
            "sourceId": f"s{index}",
            "bookId": f"b{index}",
            "name": f"无关书名{index}",
            "author": f"潜水作者{index}",
        }
        for index in range(8)
    ]
    capped = rank_reading_items(many, "潜水")
    assert len(capped) == MAX_TIER4_AUTHOR_PARTIAL_ITEMS
    assert all(
        classify_reading_match(item, "潜水")["tier"] == 4 for item in capped
    )
    assert rank_reading_items(many, "潜水", max_tier4=0) == []


def test_reading_search_dedupes_and_orders_by_origin_then_freshness():
    from app.services.public_catalog_index import VIRTUAL_SOURCE_ID
    from app.services.reading_search_ranking import rank_reading_items

    keyword = "排序测试书"

    def _shared(book_id: str, verified: str, **extra) -> dict:
        return {
            "sourceId": VIRTUAL_SOURCE_ID,
            "aggregateBookId": book_id,
            "bookId": f"{VIRTUAL_SOURCE_ID}:{book_id}",
            "name": keyword,
            "author": "作者",
            "lastChapter": "第3章",
            "verifiedAt": verified,
            **extra,
        }

    subscribed = _shared(
        "subscribed", "2026-02-01T00:00:00+00:00", _readingSubscribed=True
    )
    published = _shared("published", "2026-03-01T00:00:00+00:00")
    live = {
        "sourceId": "fixture_thirdparty",
        "bookId": "third-live",
        "name": keyword,
        "author": "作者",
        "verifiedAt": "2026-04-01T00:00:00+00:00",
    }
    cached = {
        "sourceId": "fixture_thirdparty",
        "bookId": "third-cached",
        "name": keyword,
        "author": "作者",
        "fromCache": True,
        "verifiedAt": "2026-05-01T00:00:00+00:00",
    }

    ranked = rank_reading_items([cached, live, published, subscribed], keyword)
    assert [item["bookId"] for item in ranked] == [
        f"{VIRTUAL_SOURCE_ID}:subscribed",
        f"{VIRTUAL_SOURCE_ID}:published",
        "third-live",
        "third-cached",
    ]

    fresh = {
        "sourceId": "fixture_thirdparty",
        "bookId": "third-fresh",
        "name": keyword,
        "author": "作者",
        "verifiedAt": "2026-06-01T00:00:00+00:00",
    }
    stale = {
        "sourceId": "fixture_thirdparty",
        "bookId": "third-stale",
        "name": keyword,
        "author": "作者",
        "verifiedAt": "2026-01-01T00:00:00+00:00",
    }
    assert [
        item["bookId"] for item in rank_reading_items([stale, fresh], keyword)
    ] == ["third-fresh", "third-stale"]

    # One row per source + book identity, and a live row overwrites the cache.
    duplicate = [
        {
            "sourceId": "fixture_thirdparty",
            "bookId": "third-dup",
            "name": keyword,
            "author": "作者",
            "fromCache": True,
        },
        {
            "sourceId": "fixture_thirdparty",
            "bookId": "third-dup",
            "name": keyword,
            "author": "作者",
        },
    ]
    deduped = rank_reading_items(duplicate, keyword)
    assert len(deduped) == 1
    assert "fromCache" not in deduped[0]

    # Same title + different authors stays separate, and so does the same work
    # on another source (that is the Reading source-switch entry).
    variants = [
        {"sourceId": "s_a", "bookId": "same-a", "name": keyword, "author": "作者甲"},
        {"sourceId": "s_b", "bookId": "same-b", "name": keyword, "author": "作者乙"},
        {"sourceId": "s_c", "bookId": "same-c", "name": keyword, "author": "作者甲"},
    ]
    assert len(rank_reading_items(variants, keyword)) == 3


def test_reading_search_exact_hits_ignore_missing_cover_intro_and_last_chapter():
    from app.services.reading_search_ranking import classify_reading_match

    minimal_title = {"sourceId": "s1", "bookId": "b1", "name": "完整书名", "author": "作者"}
    minimal_author = {
        "sourceId": "s2",
        "bookId": "b2",
        "name": "某书",
        "author": "作者全名",
    }
    title_info = classify_reading_match(minimal_title, "完整书名")
    assert (title_info["eligible"], title_info["tier"], title_info["reason"]) == (
        True,
        1,
        "exact_title",
    )
    author_info = classify_reading_match(minimal_author, "作者全名")
    assert (author_info["eligible"], author_info["tier"], author_info["reason"]) == (
        True,
        2,
        "exact_author",
    )
    assert "coverUrl" not in minimal_title
    assert "intro" not in minimal_title
    assert "lastChapter" not in minimal_title


def test_reading_search_subscription_weight_uses_only_active_and_paused_rows(client):
    import sqlite3

    import app.api.subscribe as subscribe_api
    from app.services.public_catalog_index import VIRTUAL_SOURCE_ID
    from app.services.reading_search_ranking import rank_reading_items

    service = subscribe_api.library_books_service
    subscriptions = subscribe_api.user_subscriptions_service
    for book_id, name in (
        ("weight-active", "加权 活跃"),
        ("weight-paused", "加权 暂停"),
        ("weight-archived", "加权 归档"),
    ):
        _insert_book(
            service.db_path,
            book_id,
            name,
            "作者",
            published=True,
            chapter_count=1,
            visible_chapter_count=1,
        )

    current = client.get("/api/auth/me").json()["user"]
    other_user_id = "reader-weight-other"
    with sqlite3.connect(service.db_path) as conn:
        conn.executemany(
            """
            INSERT OR IGNORE INTO users (user_id, username, password_hash, role)
            VALUES (?, ?, 'test-hash', 'user')
            """,
            [
                (current["userId"], current["username"]),
                (other_user_id, "reader-weight-other"),
            ],
        )
        conn.commit()

    subscriptions.ensure(current["userId"], "weight-active")
    subscriptions.ensure(current["userId"], "weight-paused")
    subscriptions.ensure(current["userId"], "weight-archived")
    subscriptions.update(current["userId"], "weight-paused", {"status": "paused"})
    subscriptions.update(current["userId"], "weight-archived", {"status": "archived"})
    subscriptions.ensure(other_user_id, "weight-active")

    assert subscribe_api._user_subscribed_book_ids(current["userId"]) == {
        "weight-active",
        "weight-paused",
    }
    assert subscribe_api._user_subscribed_book_ids(other_user_id) == {"weight-active"}
    assert subscribe_api._user_subscribed_book_ids("") == set()

    def _shared(book_id: str) -> dict:
        return {
            "sourceId": VIRTUAL_SOURCE_ID,
            "aggregateBookId": book_id,
            "bookId": f"{VIRTUAL_SOURCE_ID}:{book_id}",
            "name": "共享书",
            "author": "作者",
        }

    ranked = rank_reading_items(
        [_shared("weight-archived"), _shared("weight-paused")],
        "共享书",
        subscribed_book_ids={"weight-paused"},
    )
    assert [item["aggregateBookId"] for item in ranked] == [
        "weight-paused",
        "weight-archived",
    ]


def test_public_reading_item_separates_site_tail_from_local_publish():
    import app.api.subscribe as subscribe_api
    from app.services.public_catalog_index import VIRTUAL_SOURCE_ID
    from app.source_plugins.id_codec import encode_book_id

    book_id = encode_book_id(VIRTUAL_SOURCE_ID, "aggregate-tail-book")
    base = {
        "sourceId": VIRTUAL_SOURCE_ID,
        "sourceName": "聚合",
        "name": "末章区分测试书",
        "author": "作者",
        "bookId": book_id,
        "aggregateBookId": "aggregate-tail-book",
        "lastChapter": "第 20 章 站点最新",
        "localPublishedLastChapter": "第 18 章 本地",
    }
    public = subscribe_api._public_legado_search_item(
        base, base_api="http://testserver", allowed_source_ids=set()
    )
    assert public is not None
    assert public["lastChapter"] == "第 20 章 站点最新"
    assert "本地已发布 第 18 章 本地" in public["readingLastChapter"]
    assert "站点 第 20 章 站点最新" in public["readingLastChapter"]

    same_tail = dict(
        base, lastChapter="第 18 章 本地", localPublishedLastChapter="第 18 章 本地"
    )
    public_same = subscribe_api._public_legado_search_item(
        same_tail, base_api="http://testserver", allowed_source_ids=set()
    )
    assert public_same is not None
    assert "本地已发布" not in public_same["readingLastChapter"]

    third_id = encode_book_id(
        "fixture_thirdparty", "https://example.com/book/tail-third"
    )
    third = subscribe_api._public_legado_search_item(
        {
            "sourceId": "fixture_thirdparty",
            "sourceName": "Fixture Third Party",
            "name": "末章区分测试书",
            "author": "作者",
            "bookId": third_id,
            "lastChapter": "第三章",
            "localPublishedLastChapter": "第二章",
        },
        base_api="http://testserver",
        allowed_source_ids={"fixture_thirdparty"},
    )
    assert third is not None
    assert third["readingLastChapter"] == "Fixture Third Party · 第三章"




@pytest.mark.asyncio
async def test_reading_search_tier4_budget_is_shared_across_pages(client, monkeypatch):
    import app.api.subscribe as subscribe_api
    from app.source_plugins.id_codec import encode_book_id

    def _tier4(index: int) -> dict:
        url = f"https://example.com/book/tier4-{index}"
        return {
            "sourceId": "fixture_thirdparty",
            "sourceName": "Fixture Third Party",
            "name": f"无关书名{index}",
            "author": f"潜水作者{index}",
            "bookId": encode_book_id("fixture_thirdparty", url),
            "bookUrl": url,
            "rawBookUrl": url,
        }

    class Job:
        job_id = "tier4-job"

    class SearchService:
        @staticmethod
        def create_job(**_kwargs):
            return Job()

        @staticmethod
        def session_snapshot(job_id, *, base_api=None, include_official_sources=True):
            return {
                "jobId": job_id,
                "keyword": "潜水",
                "page": 1,
                "status": "completed",
                "liveSearchPending": False,
                "items": [_tier4(index) for index in range(7)],
            }

        @staticmethod
        def get_session(_job_id):
            class Completed:
                status = "completed"
                live_items = []

            return Completed()

    async def page_one_items(**_kwargs):
        return [_tier4(index) for index in range(3)]

    async def _no_deadline(*_args, **_kwargs):
        return None

    service = SearchService()
    progress: dict = {}
    monkeypatch.setattr(subscribe_api, "_legado_search_progress", progress)
    monkeypatch.setattr(subscribe_api, "_legado_search_owners", {})
    monkeypatch.setattr(subscribe_api, "_legado_deadline_tasks", {})
    monkeypatch.setattr(subscribe_api, "_wait_for_page_one_items", page_one_items)
    monkeypatch.setattr(subscribe_api, "_enforce_legado_search_deadline", _no_deadline)
    monkeypatch.setattr(
        subscribe_api,
        "_third_party_search_source_ids",
        lambda _service: ["fixture_thirdparty"],
    )

    progress_key = subscribe_api._progress_key("reader-tier4", "潜水", lane="public")
    page_one = await subscribe_api._legado_search_page_one(
        keyword="潜水",
        base_api="http://testserver",
        user_id="reader-tier4",
        lane="public",
        progress_key=progress_key,
        search_service=service,
        source_ids=["fixture_thirdparty"],
        allowed_source_ids={"fixture_thirdparty"},
        search_mode="source",
        page1_wait=0,
    )
    assert len(page_one["items"]) == 3
    session = subscribe_api._load_reading_session(progress_key)
    assert session is not None
    assert session.emitted_tier4_count == 3

    second_ids, second_items, _hint = await subscribe_api._next_follow_page_items(
        session,
        base_api="http://testserver",
        user_id="reader-tier4",
        search_service=service,
        allowed_source_ids={"fixture_thirdparty"},
        follow_wait=0,
        keyword="潜水",
    )
    assert len(second_ids) == 2
    assert len(second_items) == 2
    # 3 rows on page one plus 2 on page two is the whole tier-4 budget, even
    # though four fresh tier-4 rows were reachable on page two.
    assert session.emitted_tier4_count == 5
    assert all(
        item["author"].startswith("潜水作者") for item in second_items
    )

    third_ids, third_items, _hint = await subscribe_api._next_follow_page_items(
        session,
        base_api="http://testserver",
        user_id="reader-tier4",
        search_service=service,
        allowed_source_ids={"fixture_thirdparty"},
        follow_wait=0,
        keyword="潜水",
    )
    assert third_ids == []
    assert third_items == []
    assert session.emitted_tier4_count == 5



def test_reading_search_sessions_evict_inactive_under_lru_ttl_and_keep_owner_isolation(
    monkeypatch,
):
    """Reading search sessions stay bounded without dropping live continuations.

    Expired entries always go; over-budget pools evict the least recently used
    *inactive* entry first, while an entry inside the retry window or backed by a
    running job is never evicted. Eviction also prunes owner/deadline bookkeeping
    that no remaining session references, and owner checks stay per-user.
    """
    from types import SimpleNamespace

    import app.api.subscribe as subscribe_api

    now_value = [10_000.0]
    monkeypatch.setattr(subscribe_api, "_reading_search_now", lambda: now_value[0])
    monkeypatch.setattr(subscribe_api, "_READING_SEARCH_SESSION_MAX_COUNT", 3)
    monkeypatch.setattr(
        subscribe_api, "_READING_SEARCH_SESSION_MAX_BYTES", 16 * 1024 * 1024
    )

    class _DeadlineTaskStub:
        def __init__(self, done: bool):
            self._done = done

        def done(self) -> bool:
            return self._done

    class _SearchServiceStub:
        def __init__(self, statuses: dict[str, str]):
            self._statuses = statuses

        def get_session(self, job_id: str):
            status = self._statuses.get(job_id)
            if status is None:
                return None
            return SimpleNamespace(status=status)

    original_progress = dict(subscribe_api._legado_search_progress)
    original_owners = dict(subscribe_api._legado_search_owners)
    original_tasks = dict(subscribe_api._legado_deadline_tasks)
    try:
        subscribe_api._legado_search_progress.clear()
        subscribe_api._legado_search_owners.clear()
        subscribe_api._legado_deadline_tasks.clear()

        def add_session(
            key: str,
            *,
            job_id: str,
            last_accessed_at: float,
            started_at: float = 0.0,
            expires_at: float = 0.0,
            last_page1_at: float = 0.0,
        ) -> None:
            session = subscribe_api.ReadingSearchSession()
            session.job_id = job_id
            session.started_at = started_at or last_accessed_at
            session.last_accessed_at = last_accessed_at
            session.expires_at = expires_at
            session.last_page1_at = last_page1_at
            session.pages = {1: ["book-1"]}
            session.items_by_id["book-1"] = {"name": "书一"}
            subscribe_api._legado_search_progress[key] = session.legacy_dict

        add_session(
            "reading-expired",
            job_id="",
            last_accessed_at=now_value[0] - 100,
            expires_at=now_value[0] - 1,
        )
        add_session("reading-running", job_id="job-running", last_accessed_at=1.0)
        add_session(
            "reading-retry",
            job_id="job-retry",
            last_accessed_at=2.0,
            last_page1_at=now_value[0] - 1.0,
        )
        add_session("reading-lru-1", job_id="", last_accessed_at=3.0)
        add_session("reading-lru-2", job_id="", last_accessed_at=4.0)
        add_session("reading-lru-3", job_id="", last_accessed_at=5.0)

        subscribe_api._legado_search_service = _SearchServiceStub(
            {"job-running": "running", "job-retry": "completed"}
        )
        subscribe_api._legado_search_owners.update(
            {
                "job-running": {"user-a"},
                "job-retry": {"user-b"},
                "job-orphan": {"user-c"},
                "job-pending-task": {"user-d"},
            }
        )
        subscribe_api._legado_deadline_tasks.update(
            {
                "job-orphan": _DeadlineTaskStub(True),
                "job-pending-task": _DeadlineTaskStub(False),
            }
        )

        evicted = subscribe_api._evict_reading_search_sessions(now=now_value[0])

        assert evicted == 3
        assert set(subscribe_api._legado_search_progress) == {
            "reading-running",
            "reading-retry",
            "reading-lru-3",
        }
        # The retry window keeps a session alive even though it looks stale.
        assert "reading-retry" in subscribe_api._legado_search_progress
        # A session backed by a running job is never evicted, even as the LRU.
        assert "reading-running" in subscribe_api._legado_search_progress

        assert set(subscribe_api._legado_search_owners) == {
            "job-running",
            "job-retry",
            "job-pending-task",
        }
        assert "job-orphan" not in subscribe_api._legado_search_owners
        assert set(subscribe_api._legado_deadline_tasks) == {"job-pending-task"}

        assert subscribe_api._owns_legado_search("job-running", "user-a") is True
        assert subscribe_api._owns_legado_search("job-running", "user-b") is False
        assert subscribe_api._owns_legado_search("missing-job", "user-a") is False

        # An expired entry is evicted even when the pool is inside its budget.
        add_session(
            "reading-already-expired",
            job_id="",
            last_accessed_at=now_value[0],
            expires_at=now_value[0] - 0.5,
        )
        assert subscribe_api._evict_reading_search_sessions(now=now_value[0]) == 1
        assert "reading-already-expired" not in subscribe_api._legado_search_progress

        # The byte budget also bounds the pool, but only by evicting inactive
        # sessions: the running job and the retry-window entry stay.
        monkeypatch.setattr(
            subscribe_api, "_READING_SEARCH_SESSION_MAX_COUNT", 100
        )
        monkeypatch.setattr(subscribe_api, "_READING_SEARCH_SESSION_MAX_BYTES", 1)
        assert subscribe_api._evict_reading_search_sessions(now=now_value[0]) == 1
        assert set(subscribe_api._legado_search_progress) == {
            "reading-running",
            "reading-retry",
        }
        assert "job-running" in subscribe_api._legado_search_owners
    finally:
        subscribe_api._legado_search_progress.clear()
        subscribe_api._legado_search_progress.update(original_progress)
        subscribe_api._legado_search_owners.clear()
        subscribe_api._legado_search_owners.update(original_owners)
        subscribe_api._legado_deadline_tasks.clear()
        subscribe_api._legado_deadline_tasks.update(original_tasks)
