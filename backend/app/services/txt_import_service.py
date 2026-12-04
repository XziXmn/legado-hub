"""Durable TXT imports. Official TOC and preview gates are mandatory.

Version files are immutable; txt_chapter_current is the transactional manifest.
The existing shared files remain the baseline, so rollback never rewrites them.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import sqlite3
import uuid
from contextlib import contextmanager
from pathlib import Path

from app import config
from app.core.app_config import AppConfig
from app.services.aggregate_alignment import align_candidate_chapter
from app.services.aggregate_settings import WORD_COUNT_TOLERANCE_LOWER, WORD_COUNT_TOLERANCE_UPPER
from app.services.aggregate_reviews import align_hot_paragraph_reviews, normalize_hot_paragraph_reviews, summarize_reviews
from app.services.audit import AuditService
from app.services.shared_book_lock import SharedBookLockService
from app.services.shared_book_storage import SharedBookStorage
from app.services.txt_book_parser import MAX_FILE_BYTES, parse_txt, match_toc, toc_revision

logger = logging.getLogger(__name__)
ACTIVE = ('receiving', 'queued', 'parsing', 'matching', 'publishing', 'waiting', 'rolling_back')
TERMINAL = ('completed', 'partial', 'failed', 'cancelled', 'rolled_back')

class TxtImportError(ValueError):
    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.status = status

class TxtImportService:
    def __init__(self, db_path=None, root=None, *, storage=None, locks=None):
        self.db_path = Path(db_path or config.DB_PATH)
        self.root = Path(root or config.txt_import_dir(self.db_path))
        self.storage = storage or SharedBookStorage(root=self.db_path.parent / "library")
        self.locks = locks or SharedBookLockService(storage=self.storage)

    @contextmanager
    def conn(self):
        conn = sqlite3.connect(self.db_path, timeout=5)
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA foreign_keys=ON')
        try:
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def asset(self, job_id: str, name: str) -> Path:
        # Upload IDs are restricted to lowercase hex and names are supplied by the server.
        if len(job_id) != 32 or any(c not in '0123456789abcdef' for c in job_id):
            raise TxtImportError('任务不存在', 404)
        return self.root / job_id / name

    def official_rows(self, book_id: str) -> tuple[dict, list[dict]]:
        with self.conn() as conn:
            book = conn.execute('SELECT * FROM aggregate_book_tasks WHERE aggregate_book_id=?', (book_id,)).fetchone()
            rows = conn.execute('SELECT * FROM aggregate_chapter_tasks WHERE aggregate_book_id=? ORDER BY chapter_index', (book_id,)).fetchall()
        if not book:
            raise TxtImportError('书籍不存在', 404)
        return dict(book), [dict(r) for r in rows]

    def eligibility(self, book_id: str) -> dict:
        book, rows = self.official_rows(book_id)
        enabled = AppConfig.get().completed_book_txt_import_enabled
        with self.conn() as conn:
            history = [dict(r) for r in conn.execute("SELECT job_id,status FROM txt_import_jobs WHERE aggregate_book_id=? AND status!='reused' ORDER BY rowid DESC LIMIT 10", (book_id,))]
            active_job = conn.execute("SELECT job_id,status FROM txt_import_jobs WHERE aggregate_book_id=? AND status IN ('receiving','queued','parsing','matching','publishing','waiting','rolling_back')", (book_id,)).fetchone()
            job = dict(active_job) if active_job else history[0] if history else None
        total = int(book['total_chapters'] or 0)
        ready = (total > 0 and len(rows) == total
                 and all(r['source_chapter_id'] and r['chapter_index'] == i for i,r in enumerate(rows,1))
                 and len({r['source_chapter_id'] for r in rows}) == total)
        reason = ''
        if not enabled:
            reason = '请管理员先在设置中开启 TXT 实验功能'
        elif not ready:
            reason = '官方目录准备完成后可上传'
        elif book['primary_source_id'] not in {'qidian_com_app', 'qidian_com_web'}:
            reason = '当前书源暂不支持 TXT 与热评匹配'
        elif job and job['status'] in ACTIVE:
            reason = '本书已有导入任务正在处理'
        return dict(enabled=enabled, canUpload=not reason, reasonMessage=reason,
                    tocRevision=toc_revision(rows), latestJobId=job['job_id'] if job else '',
                    history=history, activeJob=dict(job) if job and job['status'] in ACTIVE else None)

    def cleanup_unused_files(self):
        """Keep every referenced version; reclaim terminal uploads and orphan files."""
        if not self.root.exists():
            return
        folders = list(self.root.iterdir())
        with self.conn() as conn:
            active_jobs = {r[0] for r in conn.execute("SELECT job_id FROM txt_import_jobs WHERE status IN ('receiving','queued','parsing','matching','publishing','waiting','rolling_back')")}
            versions = {(r[0], r[1]+'.md') for r in conn.execute('SELECT job_id,version_id FROM txt_chapter_versions')}
        root = self.root.resolve()
        for folder in folders:
            if folder.is_symlink() or not folder.is_dir() or folder.name in active_jobs:
                continue
            for path in folder.iterdir():
                if path.is_symlink() or not path.is_file() or root not in path.resolve().parents:
                    continue
                if path.name in {'book.txt', 'upload.tmp'} or (path.suffix == '.md' and (folder.name,path.name) not in versions):
                    path.unlink(missing_ok=True)

    def reserve(self, book_id: str, user, encoding: str = '', *, upload_id: str = '', upload_size: int = 0) -> str:
        with self.conn() as conn:
            if not conn.execute('SELECT 1 FROM user_book_subscriptions WHERE user_id=? AND aggregate_book_id=?', (user.user_id, book_id)).fetchone():
                raise TxtImportError('请先订阅本书', 403)
        if encoding not in {'', 'utf-8-sig', 'utf-16', 'gb18030'}:
            raise TxtImportError('不支持的文本编码', 422)
        self.cleanup_unused_files()
        eligibility = self.eligibility(book_id)
        if not eligibility['canUpload']:
            raise TxtImportError(eligibility['reasonMessage'])
        job_id = upload_id or uuid.uuid4().hex
        try:
            with self.conn() as conn:
                conn.execute('BEGIN IMMEDIATE')
                daily = conn.execute("SELECT count(*) FROM txt_import_jobs WHERE user_id=? AND created_at>=datetime('now','-1 day')", (user.user_id,)).fetchone()[0]
                if daily >= 10:
                    raise TxtImportError('每日最多上传 10 次 TXT', 429)
                retained = sum(p.stat().st_size for p in self.root.glob('*/*') if p.is_file()) if self.root.exists() else 0
                reservations = conn.execute("SELECT count(*) FROM txt_import_jobs WHERE status IN ('receiving','queued','parsing','matching','publishing','waiting')").fetchone()[0]
                if retained + (reservations+1) * 300 * 1024**2 > 2 * 1024**3:
                    raise TxtImportError('TXT 导入存储已达到 2 GiB 配额，请管理员清理未引用的历史文件', 413)
                current_generation = conn.execute('SELECT generation FROM txt_toc_generations WHERE aggregate_book_id=?', (book_id,)).fetchone()
                # Recompute the TOC inside the reservation transaction so generation and digest agree.
                rows = [dict(r) for r in conn.execute('SELECT * FROM aggregate_chapter_tasks WHERE aggregate_book_id=? ORDER BY chapter_index', (book_id,))]
                report = json.dumps({'uploadSize': upload_size}) if upload_id else '{}'
                conn.execute('INSERT INTO txt_import_jobs(job_id,aggregate_book_id,user_id,actor_role,toc_revision,toc_generation,encoding,report_json) VALUES (?,?,?,?,?,?,?,?)',
                             (job_id, book_id, user.user_id, user.role, toc_revision(rows), current_generation[0] if current_generation else 0, encoding, report))
                self.audit(conn, user.user_id, user.role, job_id, 'txt_import.create')
        except sqlite3.IntegrityError as exc:
            raise TxtImportError('本书已有导入任务正在处理') from exc
        return job_id

    def complete_upload(self, job_id: str, file_hash: str) -> str:
        job, _, _ = self.check_job(job_id)
        with self.conn() as conn:
            conn.execute('BEGIN IMMEDIATE')
            self.check_job(job_id)
            return self._queue_upload(conn, job, file_hash)

    def _queue_upload(self, conn, job, file_hash):
        job_id = job['job_id']
        previous = conn.execute("""SELECT j.job_id FROM txt_import_jobs j
                WHERE j.aggregate_book_id=? AND j.user_id=? AND j.file_hash=?
                  AND j.toc_generation=? AND j.status='completed' AND (?='' OR j.encoding=?)
                  AND EXISTS(SELECT 1 FROM txt_import_chapters i WHERE i.job_id=j.job_id AND i.status='applied')
                  AND NOT EXISTS(SELECT 1 FROM txt_import_chapters i LEFT JOIN txt_chapter_current c ON i.chapter_id=c.chapter_id
                    WHERE i.job_id=j.job_id AND i.status='applied' AND (c.version_id IS NULL OR c.version_id!=i.version_id))
                ORDER BY j.rowid DESC LIMIT 1""",
                (job['aggregate_book_id'],job['user_id'],file_hash,job['toc_generation'],job['encoding'],job['encoding'])).fetchone()
        if previous:
            conn.execute("""UPDATE txt_import_jobs SET status='reused',
                error='相同文件已应用，已复用之前的结果',file_hash=?,
                report_json=json_set(report_json,'$.reusedJobId',?) WHERE job_id=?""", (file_hash,previous[0],job_id))
            self.audit(conn,job['user_id'],job['actor_role'],job_id,'txt_import.reuse')
            return previous[0]
        conn.execute("UPDATE txt_import_jobs SET status='queued',file_hash=?,updated_at=datetime('now') WHERE job_id=?", (file_hash,job_id))
        return job_id

    def _chunked_job(self, conn, book_id, job_id, user):
        row = conn.execute('SELECT * FROM txt_import_jobs WHERE job_id=? AND aggregate_book_id=? AND user_id=?',
                           (job_id, book_id, user.user_id)).fetchone()
        if not row:
            raise TxtImportError('上传任务不存在', 404)
        return row

    def _upload_progress(self, job):
        if job['status'] != 'receiving':
            raise TxtImportError(job['error'] or '上传已停止，请重新上传')
        self.check_job(job['job_id'])
        path = self.asset(job['job_id'], 'upload.tmp')
        if not path.exists():
            # Recover if the process stopped between renaming the file and committing the job.
            path = self.asset(job['job_id'], 'book.txt')
        return {'jobId': job['job_id'], 'receivedBytes': path.stat().st_size if path.exists() else 0}

    def start_chunked_upload(self, book_id, job_id, user, size, encoding):
        self.asset(job_id, 'upload.tmp')  # Validate the browser-generated upload ID.
        if not 0 < size <= MAX_FILE_BYTES:
            raise TxtImportError('请选择不超过 100 MiB 的非空 TXT 文件', 413)
        failure = None
        try:
            self.reserve(book_id, user, encoding, upload_id=job_id, upload_size=size)
        except TxtImportError as exc:
            failure = exc
        # A retried start should recover the original job after a lost response.
        with self.conn() as conn:
            conn.execute('BEGIN IMMEDIATE')
            try:
                job = self._chunked_job(conn, book_id, job_id, user)
            except TxtImportError:
                if failure is not None:
                    raise failure from None
                raise
            if job['file_hash']:
                return {'jobId': job_id, 'finished': True}
            if job['encoding'] != encoding or json.loads(job['report_json']).get('uploadSize') != size:
                raise TxtImportError('续传文件或编码不一致')
            return self._upload_progress(job)

    def append_upload_chunk(self, book_id, job_id, user, offset, data):
        with self.conn() as conn:
            conn.execute('BEGIN IMMEDIATE')
            job = self._chunked_job(conn, book_id, job_id, user)
            size = json.loads(job['report_json']).get('uploadSize', 0)
            if not size or offset < 0 or offset + len(data) > size or not data:
                raise TxtImportError('上传分片超出文件范围', 422)
            progress = self._upload_progress(job)
            received = progress['receivedBytes']
            if offset > received or offset < received < offset + len(data):
                raise TxtImportError('上传位置已变化，请从服务器确认的位置继续')
            path = self.asset(job_id, 'upload.tmp')
            path.parent.mkdir(parents=True, exist_ok=True)
            if offset < received:
                if not path.exists():
                    path = self.asset(job_id, 'book.txt')
                with path.open('rb') as handle:
                    handle.seek(offset)
                    if handle.read(len(data)) != data:
                        raise TxtImportError('重试分片与已收到的内容不一致')
            else:
                try:
                    with path.open('ab') as handle:
                        handle.write(data)
                except OSError:
                    if path.exists():
                        with path.open('r+b') as handle:
                            handle.truncate(received)
                    raise
                received += len(data)
            conn.execute("UPDATE txt_import_jobs SET updated_at=datetime('now') WHERE job_id=?", (job_id,))
            return {'receivedBytes': received}

    def finish_chunked_upload(self, book_id, job_id, user):
        with self.conn() as conn:
            conn.execute('BEGIN IMMEDIATE')
            job = self._chunked_job(conn, book_id, job_id, user)
            report = json.loads(job['report_json'])
            if job['file_hash']:
                return report.get('reusedJobId', job_id)
            size = report.get('uploadSize', 0)
            if not size or self._upload_progress(job)['receivedBytes'] != size:
                raise TxtImportError('TXT 尚未上传完整')
            temporary = self.asset(job_id, 'upload.tmp')
            complete = self.asset(job_id, 'book.txt')
            source = temporary if temporary.exists() else complete
            with source.open('rb') as handle:
                digest = hashlib.file_digest(handle, 'sha256').hexdigest()
            if source == temporary:
                temporary.replace(complete)
            try:
                selected_job = self._queue_upload(conn, job, digest)
                conn.commit()
            except BaseException:
                complete.replace(temporary)
                raise
        if selected_job != job_id:
            complete.unlink(missing_ok=True)
        return selected_job

    def audit(self, conn, user_id, role, job_id, action, **summary):
        AuditService(self.db_path).record(conn=conn, action=action, actor_user_id=user_id,
            actor_role=role, target_type='txt_import', target_id=job_id, summary=summary)

    def update(self, job_id, **values):
        allowed = {'status', 'file_hash', 'encoding', 'error', 'report_json', 'cancel_requested'}
        if not values or set(values) - allowed:
            raise ValueError('invalid job fields')
        with self.conn() as conn:
            conn.execute('UPDATE txt_import_jobs SET '+','.join(f'{k}=?' for k in values)+",updated_at=datetime('now') WHERE job_id=?", (*values.values(), job_id))

    def job(self, book_id, job_id, user, *, private=True):
        with self.conn() as conn:
            job = conn.execute('SELECT * FROM txt_import_jobs WHERE job_id=? AND aggregate_book_id=?', (job_id, book_id)).fetchone()
            if not job:
                raise TxtImportError('任务不存在', 404)
            own = user.user_id == job['user_id'] or user.role == 'admin'
            result = dict(jobId=job_id, status=job['status'], encoding=job['encoding'],
                          report=json.loads(job['report_json']), error=job['error'],
                          cancelRequested=bool(job['cancel_requested']), createdAt=job['created_at'])
            counts = conn.execute("SELECT sum(status='applied'),sum(status='skipped') FROM txt_import_chapters WHERE job_id=?", (job_id,)).fetchone()
            result['report'].update(appliedChapters=counts[0] or 0, skippedChapters=counts[1] or 0)
            versions = conn.execute('SELECT count(*) FROM txt_chapter_current c JOIN txt_chapter_versions v ON c.version_id=v.version_id WHERE v.job_id=?', (job_id,)).fetchone()[0]
            expected = conn.execute("SELECT count(*) FROM txt_import_chapters WHERE job_id=? AND status='applied'", (job_id,)).fetchone()[0]
            result['canRollback'] = own and bool(versions) and versions == expected and job['status'] in TERMINAL
            result['canCancel'] = own and job['status'] in ACTIVE and job['status'] != 'rolling_back'
            if own and private:
                result['chapters'] = [dict(chapterIndex=r[0],title=r[1],status=r[2],reason=r[3],detail=json.loads(r[4]))
                    for r in conn.execute("SELECT chapter_index,title,status,reason,detail_json FROM txt_import_chapters WHERE job_id=? ORDER BY CASE WHEN status='skipped' THEN 0 ELSE 1 END, chapter_index LIMIT 200", (job_id,))]
            return result

    def request_action(self, book_id, job_id, user, action):
        with self.conn() as conn:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute('SELECT * FROM txt_import_jobs WHERE job_id=? AND aggregate_book_id=?', (job_id, book_id)).fetchone()
            if not row or (user.role != 'admin' and row['user_id'] != user.user_id):
                raise TxtImportError('任务不存在', 404)
            if action == 'cancel':
                if row['status'] not in ACTIVE or row['status'] == 'rolling_back':
                    raise TxtImportError('当前任务无法取消')
                if row['status'] == 'receiving' and json.loads(row['report_json']).get('uploadSize'):
                    conn.execute("UPDATE txt_import_jobs SET cancel_requested=1,status='cancelled',error='上传已取消' WHERE job_id=?", (job_id,))
                else:
                    conn.execute('UPDATE txt_import_jobs SET cancel_requested=1 WHERE job_id=?', (job_id,))
            elif action == 'rollback':
                if not conn.execute("SELECT 1 FROM txt_import_chapters WHERE job_id=? AND status='applied'", (job_id,)).fetchone():
                    raise TxtImportError('没有可以回退的章节')
                if row['status'] not in TERMINAL:
                    raise TxtImportError('请等待导入停止后再回退')
                stale = conn.execute('SELECT 1 FROM txt_import_chapters i LEFT JOIN txt_chapter_current c ON i.chapter_id=c.chapter_id WHERE i.job_id=? AND i.status=\'applied\' AND (c.version_id IS NULL OR c.version_id!=i.version_id)', (job_id,)).fetchone()
                if stale:
                    raise TxtImportError('章节已有后续修改，不能回退旧导入')
                try:
                    conn.execute("UPDATE txt_import_jobs SET status='rolling_back' WHERE job_id=?", (job_id,))
                except sqlite3.IntegrityError as exc:
                    raise TxtImportError('本书有其他任务正在处理') from exc
            else:
                raise TxtImportError('不支持的任务操作', 422)
            self.audit(conn, user.user_id, user.role, job_id, 'txt_import.'+action)
        return {'ok': True}

    def check_job(self, job_id, *, load_rows=False):
        with self.conn() as conn:
            row = conn.execute('SELECT j.*,u.disabled FROM txt_import_jobs j JOIN users u ON j.user_id=u.user_id WHERE j.job_id=?', (job_id,)).fetchone()
            if not row:
                raise TxtImportError('任务或用户已删除')
            job = dict(row)
            subscription = conn.execute('SELECT 1 FROM user_book_subscriptions WHERE user_id=? AND aggregate_book_id=?', (job['user_id'], job['aggregate_book_id'])).fetchone()
            book = conn.execute('SELECT * FROM aggregate_book_tasks WHERE aggregate_book_id=?', (job['aggregate_book_id'],)).fetchone()
            generation = conn.execute('SELECT generation FROM txt_toc_generations WHERE aggregate_book_id=?', (job['aggregate_book_id'],)).fetchone()
        if job['disabled'] or not subscription:
            raise TxtImportError('上传者已禁用或已移除订阅')
        if job['cancel_requested'] or not AppConfig.get().completed_book_txt_import_enabled:
            raise TxtImportError('任务已取消或实验开关已关闭')
        if not book:
            raise TxtImportError('书籍不存在', 404)
        if (generation[0] if generation else 0) != job['toc_generation']:
            raise TxtImportError('官方目录已变化，请重新上传')
        rows = self.official_rows(job['aggregate_book_id'])[1] if load_rows else []
        if load_rows and toc_revision(rows) != job['toc_revision']:
            raise TxtImportError('官方目录已变化，请重新上传')
        return job, dict(book), rows

    def snapshot(self, row, source_id):
        with self.conn() as conn:
            result = conn.execute('SELECT clean_content,content_hash,source_chapter_id FROM aggregate_source_snapshots WHERE aggregate_book_id=? AND chapter_index=? AND source_id=?',
                                  (row['aggregate_book_id'], row['chapter_index'], source_id)).fetchone()
        if not result or result['source_chapter_id'] != row['source_chapter_id']:
            return '', ''
        text = result['clean_content'] or ''
        return (text, hashlib.sha256(text.encode()).hexdigest()) if '\ufffd' not in text and '\x00' not in text else ('', '')

    def record_chapter(self, job_id, row, status, reason='', detail=None, version_id=''):
        with self.conn() as conn:
            conn.execute('INSERT INTO txt_import_chapters(job_id,chapter_id,chapter_index,title,status,reason,detail_json,version_id) VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(job_id,chapter_id) DO UPDATE SET status=excluded.status,reason=excluded.reason,detail_json=excluded.detail_json,version_id=excluded.version_id',
                (job_id,row['chapter_id'],row['chapter_index'],row['title'],status,reason,json.dumps(detail or {},ensure_ascii=False),version_id))

    def publish(self, job, row, body, reviews, snapshot_hash, lease, detail=None):
        # Called while holding the same per-book write lease as normal processing.
        _, book, _ = self.check_job(job['job_id'])
        if not lease.renew():
            raise TxtImportError('书籍写租约已失效')
        lease.assert_writable()
        _, current_hash = self.snapshot(row, book['primary_source_id'])
        if not current_hash or current_hash != snapshot_hash:
            raise TxtImportError('官方快照已变化，请重新匹配')
        version = uuid.uuid4().hex
        trace = dict(chapterStatus='supplemented', status='fallback', previewOnly=False,
            contentRevision=version, txtImport={'jobId':job['job_id']}, sourceWordCount=row['source_word_count'],
            primarySource={'sourceId':book['primary_source_id'], 'chapterId':row['source_chapter_id']})
        path = self.asset(job['job_id'], version+'.md')
        self.storage.write_chapter_file(path=path,title=row['title'],body=body,trace_payload=trace)
        with self.conn() as conn:
            conn.execute('BEGIN IMMEDIATE')
            self.check_job(job['job_id'])
            current_row = conn.execute('SELECT * FROM aggregate_chapter_tasks WHERE chapter_id=?', (row['chapter_id'],)).fetchone()
            if not current_row or dict(current_row) != row:
                raise TxtImportError('章节已经被其他任务修改，请重试')
            previous = conn.execute('SELECT version_id FROM txt_chapter_current WHERE chapter_id=?', (row['chapter_id'],)).fetchone()
            conn.execute('INSERT INTO txt_chapter_versions(version_id,job_id,chapter_id,previous_version,content_hash,length,reviews_json,previous_row_json) VALUES (?,?,?,?,?,?,?,?)',
                (version,job['job_id'],row['chapter_id'],previous[0] if previous else '', hashlib.sha256(body.encode()).hexdigest(),len(body),json.dumps(reviews,ensure_ascii=False),json.dumps(dict(current_row),ensure_ascii=False)))
            conn.execute('INSERT INTO txt_chapter_current VALUES (?,?) ON CONFLICT(chapter_id) DO UPDATE SET version_id=excluded.version_id',(row['chapter_id'],version))
            conn.execute("UPDATE aggregate_chapter_tasks SET status='fallback',preview_only=0,placeholder=0,content_length=?,content_file_path=?,manual_supplement=1,manual_supplement_json=?,error='',last_error_code='',next_retry_time=NULL,last_processed_at=datetime('now'),updated_at=datetime('now') WHERE chapter_id=?",
                         (len(body),str(path),json.dumps({'sourceId':'uploaded_txt','sourceName':'用户上传 TXT','jobId':job['job_id']}),row['chapter_id']))
            conn.execute("UPDATE txt_import_chapters SET status='applied',version_id=?,detail_json=? WHERE job_id=? AND chapter_id=?",(version,json.dumps(detail or {}),job['job_id'],row['chapter_id']))
            published = conn.execute('SELECT * FROM aggregate_chapter_tasks WHERE chapter_id=?', (row['chapter_id'],)).fetchone()
            conn.execute('UPDATE txt_chapter_versions SET published_row_json=? WHERE version_id=?', (json.dumps(dict(published)), version))
            if not lease.renew():
                raise TxtImportError('书籍写租约已失效')
            self.refresh_counts(conn, job['aggregate_book_id'])
            self.audit(conn,job['user_id'],job['actor_role'],job['job_id'],'txt_import.apply',affectedCount=1)
        return version

    @staticmethod
    def refresh_counts(conn, book_id):
        # Discovery threshold is computed from the current application workflow.
        threshold = max(0, int(AppConfig.get().aggregate.content_workflow.get('minReadableChaptersForDiscovery', 50) or 50))
        book = conn.execute('SELECT total_chapters,start_chapter_index FROM aggregate_book_tasks WHERE aggregate_book_id=?', (book_id,)).fetchone()
        required = max(0, book[0] - (book[1] or 1) + 1)
        visible = conn.execute("SELECT count(*) FROM aggregate_chapter_tasks WHERE aggregate_book_id=? AND chapter_index>=? AND status IN ('processed','fallback') AND preview_only=0", (book_id, book[1] or 1)).fetchone()[0]
        conn.execute("""UPDATE aggregate_book_tasks SET
            processed_chapters=(SELECT count(*) FROM aggregate_chapter_tasks WHERE aggregate_book_id=? AND status IN ('processed','fallback')),
            failed_chapters=(SELECT count(*) FROM aggregate_chapter_tasks WHERE aggregate_book_id=? AND status IN ('error','failed')),
            visible_processed_chapters=?, search_visibility_status=?,
            updated_at=datetime('now') WHERE aggregate_book_id=?""",
            (book_id, book_id, visible, 'visible' if required and visible>=min(int(threshold),required) else 'hidden', book_id))

    async def rollback(self, job):
        await asyncio.to_thread(self._rollback_sync, job)

    def _rollback_sync(self, job):
        lease = self.locks.acquire(aggregate_book_id=job['aggregate_book_id'])
        if not lease:
            return
        try:
            with self.conn() as conn:
                conn.execute('BEGIN IMMEDIATE')
                rows = conn.execute("SELECT v.* FROM txt_import_chapters i JOIN txt_chapter_versions v ON i.version_id=v.version_id WHERE i.job_id=? AND i.status='applied'", (job['job_id'],)).fetchall()
                # Validate all expected versions before changing any chapter.
                for version in rows:
                    current = conn.execute('SELECT version_id FROM txt_chapter_current WHERE chapter_id=?',(version['chapter_id'],)).fetchone()
                    chapter = conn.execute('SELECT * FROM aggregate_chapter_tasks WHERE chapter_id=?',(version['chapter_id'],)).fetchone()
                    if not current or current[0] != version['version_id'] or not chapter or dict(chapter) != json.loads(version['published_row_json']):
                        raise TxtImportError('章节已有后续修改，回退已停止')
                if not lease.renew():
                    raise TxtImportError('书籍写租约已失效')
                for version in rows:
                    if not lease.renew():
                        raise TxtImportError('书籍写租约已失效')
                    old = json.loads(version['previous_row_json'])
                    fields = [k for k in old if k not in {'chapter_id','aggregate_book_id','source_chapter_id','chapter_index','title'}]
                    conn.execute('UPDATE aggregate_chapter_tasks SET '+','.join(f'{k}=?' for k in fields)+' WHERE chapter_id=?',(*[old[k] for k in fields],version['chapter_id']))
                    if version['previous_version']:
                        conn.execute('UPDATE txt_chapter_current SET version_id=? WHERE chapter_id=?',(version['previous_version'],version['chapter_id']))
                    else:
                        conn.execute('DELETE FROM txt_chapter_current WHERE chapter_id=?',(version['chapter_id'],))
                conn.execute("UPDATE txt_import_chapters SET status='rolled_back' WHERE job_id=? AND status='applied'",(job['job_id'],))
                conn.execute("UPDATE txt_import_jobs SET status='rolled_back',updated_at=datetime('now') WHERE job_id=?",(job['job_id'],))
                self.refresh_counts(conn, job['aggregate_book_id'])
                self.audit(conn,'','system',job['job_id'],'txt_import.rollback_complete',affectedCount=len(rows))
        finally:
            lease.release()

    async def process(self, job_id, catalog):
        job, book, rows = await asyncio.to_thread(self.check_job, job_id, load_rows=True)
        self.update(job_id,status='parsing')
        raw = await asyncio.to_thread(self.asset(job_id,'book.txt').read_bytes)
        chapters, codec = await asyncio.to_thread(parse_txt,raw,job['encoding'])
        del raw
        self.update(job_id,encoding=codec,status='matching',report_json=json.dumps({'txtChapters':len(chapters),'officialChapters':len(rows)}))
        matches = await asyncio.to_thread(match_toc,chapters,rows)
        # Analyse the entire book first; each proposed chapter needs an official preview.
        proposals = []
        ordered = []
        applied_count = 0
        for row in rows:
            await asyncio.sleep(0)
            self.check_job(job_id)
            with self.conn() as conn:
                done = conn.execute("SELECT status,detail_json FROM txt_import_chapters WHERE job_id=? AND chapter_id=?",(job_id,row['chapter_id'])).fetchone()
            if done and done[0] == 'applied':
                applied_count += 1
                ordered.append((row['chapter_index'], json.loads(done[1])['txtOrdinal']))
                continue
            official, snapshot_hash = self.snapshot(row,book['primary_source_id'])
            candidates = matches[row['chapter_id']]
            if not official:
                self.record_chapter(job_id,row,'skipped','缺少有效官方正文 / 预览')
                continue
            accepted = []
            for candidate in candidates:
                alignment = await asyncio.to_thread(align_candidate_chapter, official_preview=official,candidate_title=candidate.title,candidate_content=candidate.content,expected_title=row['title'])
                expected = int(row['source_word_count'] or 0)
                actual = len(candidate.content.replace('\n', '').replace(' ', '').replace('\r', ''))
                word_ok = not expected or WORD_COUNT_TOLERANCE_LOWER <= actual/expected <= WORD_COUNT_TOLERANCE_UPPER
                if alignment['alignmentPassed'] and word_ok:
                    accepted.append((candidate,alignment))
            if len(accepted) != 1:
                self.record_chapter(job_id,row,'skipped','缺章、预览对齐失败、字数异常或存在多个候选')
                continue
            candidate,alignment = accepted[0]
            alignment['txtOrdinal'] = candidate.ordinal
            self.record_chapter(job_id,row,'matched',detail=alignment)
            proposals.append((row,candidate,alignment,snapshot_hash,official))
            ordered.append((row['chapter_index'],candidate.ordinal))
        # Reject crossing/reused chapters; never publish a reordered whole book.
        if len({o[1] for o in ordered}) != len(ordered) or any(a[1]>=b[1] for a,b in zip(ordered,ordered[1:])):
            raise TxtImportError('TXT 章节顺序冲突或同一章节被重复匹配')
        if not proposals and not applied_count:
            self.finish(job_id,len(chapters),len(rows))
            self.update(job_id,status='failed',error='没有章节通过官方正文 / 预览校验')
            return
        positions = {r['chapter_index']: i for i,r in enumerate(rows)}
        if len(rows) >= 10 and (len(ordered) < 3 or len({min(2, positions[o[0]]*3//len(rows)) for o in ordered}) < 3):
            raise TxtImportError('全书前、中、后部未能分别通过官方预览校验，请检查是否为完整且对应版本的 TXT')
        self.update(job_id,status='publishing')
        for row,candidate,alignment,snapshot_hash,official in proposals:
            self.check_job(job_id)
            # Comments are requested through the host catalog, never direct HTTP.
            try:
                result = await catalog.chapter_reviews(row['source_chapter_id'])
                result = result if isinstance(result, dict) else {}
                hot = await asyncio.to_thread(align_hot_paragraph_reviews, normalize_hot_paragraph_reviews(result), official_content=official, aggregate_content=candidate.content)
                review_state = 'unavailable' if (result.get('debug') or {}).get('error') else 'checked'
            except Exception:
                logger.warning('TXT hot reviews unavailable: chapter=%s', row['chapter_id'])
                hot, review_state = [], 'unavailable'
            reviews = {'implemented': True, 'paragraphs': {}, 'hotParagraphReviews': hot,
                       'chapterEndHot': [], 'chapterEnd': [], 'authorReviews': []}
            reviews['summary'] = summarize_reviews(reviews)
            while True:
                self.check_job(job_id)
                lease = self.locks.acquire(aggregate_book_id=job['aggregate_book_id'])
                if lease:
                    break
                self.update(job_id,status='waiting')
                await asyncio.sleep(1)
            try:
                self.update(job_id,status='publishing')
                detail = {**alignment,'reviewState':review_state,'hotAnchors':len(hot),'matchedAnchors':sum(bool(r.get('matchedText')) for r in hot)}
                try:
                    self.publish(job,row,candidate.content,reviews,snapshot_hash,lease,detail)
                except TxtImportError as exc:
                    if str(exc) not in {'官方快照已变化，请重新匹配', '章节已经被其他任务修改，请重试'}:
                        raise
                    self.record_chapter(job_id,row,'skipped',str(exc),detail=alignment)
            finally:
                lease.release()
            await asyncio.sleep(0)
        self.finish(job_id,len(chapters),len(rows))

    def finish(self, job_id, txt_total=0, total=0):
        with self.conn() as conn:
            results = conn.execute('SELECT status,detail_json FROM txt_import_chapters WHERE job_id=?',(job_id,)).fetchall()
        applied = sum(r[0]=='applied' for r in results)
        with self.conn() as conn:
            old = json.loads(conn.execute('SELECT report_json FROM txt_import_jobs WHERE job_id=?',(job_id,)).fetchone()[0])
        txt_total = txt_total or old.get('txtChapters',0)
        total = total or old.get('officialChapters',0)
        report = dict(txtChapters=txt_total,officialChapters=total,appliedChapters=applied,skippedChapters=sum(r[0]=='skipped' for r in results),hotAnchors=sum(json.loads(r[1]).get('hotAnchors',0) for r in results),matchedAnchors=sum(json.loads(r[1]).get('matchedAnchors',0) for r in results))
        self.update(job_id,status='completed' if applied==total and total else 'partial' if applied else 'failed',report_json=json.dumps(report))

    async def run_once(self, catalog=None):
        with self.conn() as conn:
            row = conn.execute("SELECT * FROM txt_import_jobs WHERE status IN ('queued','parsing','matching','publishing','waiting','rolling_back') ORDER BY CASE WHEN status='rolling_back' THEN 0 ELSE 1 END, rowid LIMIT 1").fetchone()
        if not row:
            return False
        job = dict(row)
        try:
            if job['status'] == 'rolling_back':
                await self.rollback(job)
            else:
                if catalog is None:
                    from app.services.book_catalog import BookCatalog
                    catalog = BookCatalog()
                await self.process(job['job_id'],catalog)
        except TxtImportError as exc:
            self.finish(job['job_id'])
            self.update(job['job_id'],status='cancelled' if '取消' in str(exc) or '关闭' in str(exc) else 'failed',error=str(exc))
        except ValueError as exc:
            self.finish(job['job_id'])
            self.update(job['job_id'],status='failed',error=str(exc)[:300])
        except Exception:
            logger.exception('TXT import failed: job=%s', job['job_id'])
            self.finish(job['job_id'])
            self.update(job['job_id'],status='failed',error='处理失败，可查看已应用章节或重新上传')
        return True

    async def run_forever(self, stop_event):
        # Legacy single requests cannot survive restart. Chunked uploads keep their offset.
        with self.conn() as conn:
            conn.execute("""UPDATE txt_import_jobs SET status='failed',error='上传被中断，请重新上传'
                WHERE status='receiving' AND json_extract(report_json,'$.uploadSize') IS NULL""")
        while not stop_event.is_set():
            try:
                expired = await asyncio.to_thread(self.expire_uploads)
                if (await self.run_once()) or expired:
                    await asyncio.to_thread(self.cleanup_unused_files)
            except Exception:
                logger.exception('TXT worker iteration failed')
            try:
                await asyncio.wait_for(stop_event.wait(),timeout=2)
            except asyncio.TimeoutError:
                pass

    def expire_uploads(self):
        with self.conn() as conn:
            expired = "status='receiving' AND updated_at<=datetime('now','-30 minutes')"
            if not conn.execute(f'SELECT 1 FROM txt_import_jobs WHERE {expired} LIMIT 1').fetchone():
                return 0
            return conn.execute(f"""UPDATE txt_import_jobs SET status='failed',error='上传已过期，请重新上传',
                updated_at=datetime('now') WHERE {expired}""").rowcount
