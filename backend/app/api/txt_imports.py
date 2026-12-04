"""Authenticated, bounded streaming uploads for the experimental TXT source."""
from __future__ import annotations

import asyncio
import hashlib
from fastapi import APIRouter, HTTPException, Request
from starlette.requests import ClientDisconnect
from app.services.user_auth import auth_service
from app.services.txt_import_service import TxtImportService, TxtImportError
from app.services.txt_book_parser import MAX_FILE_BYTES

router = APIRouter(prefix='/api/subscribe/books/{book_id}/txt-imports')
MAX_CHUNK_BYTES = 256 * 1024


def service() -> TxtImportService:
    return TxtImportService()


def access(request: Request, book_id: str, *, uploading=False):
    user = auth_service.require_user(request)
    svc = service()
    with svc.conn() as conn:
        subscription = conn.execute('SELECT 1 FROM user_book_subscriptions WHERE user_id=? AND aggregate_book_id=?', (user.user_id, book_id)).fetchone()
    if not subscription and (uploading or user.role != 'admin'):
        raise HTTPException(403 if uploading else 404, '请先订阅本书' if uploading else '书籍不存在')
    return user, svc, bool(subscription)


def error(exc: TxtImportError):
    return HTTPException(exc.status, str(exc))


@router.get('/eligibility')
def eligibility(request: Request, book_id: str):
    _, svc, subscribed = access(request, book_id)
    try:
        result = svc.eligibility(book_id)
        if not subscribed:
            result.update(canUpload=False, reasonMessage='请先订阅本书')
        return result
    except TxtImportError as exc:
        raise error(exc) from exc


@router.post('')
async def upload(request: Request, book_id: str, filename: str = '', encoding: str = ''):
    user, svc, _ = access(request, book_id, uploading=True)
    if not filename.lower().endswith('.txt') or len(filename) > 255:
        raise HTTPException(422, '请选择整本书的 TXT 文件')
    if request.headers.get('content-type', '').split(';')[0] not in {'text/plain', 'application/octet-stream'}:
        raise HTTPException(415, '请上传原始 TXT 文件')
    try:
        declared = int(request.headers.get('content-length', '0'))
    except ValueError as exc:
        raise HTTPException(422, '无效的文件长度') from exc
    if declared > MAX_FILE_BYTES or declared < 0:
        raise HTTPException(413, 'TXT 超过 100 MiB')
    try:
        job_id = await asyncio.to_thread(svc.reserve, book_id, user, encoding)
    except TxtImportError as exc:
        raise error(exc) from exc
    temporary = svc.asset(job_id, 'upload.tmp')
    temporary.parent.mkdir(parents=True, exist_ok=True)
    total, digest = 0, hashlib.sha256()
    try:
        async with asyncio.timeout(180):
            with temporary.open('wb') as handle:
                async for chunk in request.stream():
                    total += len(chunk)
                    if total > MAX_FILE_BYTES:
                        raise HTTPException(413, 'TXT 超过 100 MiB')
                    digest.update(chunk)
                    await asyncio.to_thread(handle.write, chunk)
        if not total:
            raise HTTPException(422, 'TXT 文件为空')
        temporary.replace(svc.asset(job_id, 'book.txt'))
        selected_job = svc.complete_upload(job_id, digest.hexdigest())
        return svc.job(book_id, selected_job, user)
    except TxtImportError as exc:
        svc.update(job_id, status='failed', error=str(exc))
        raise error(exc) from exc
    except TimeoutError as exc:
        svc.update(job_id, status='failed', error='上传超时，请重新上传')
        raise HTTPException(408, '上传超时，请重新上传') from exc
    except BaseException:
        svc.update(job_id, status='failed', error='上传未完成，请重新上传')
        raise
    finally:
        temporary.unlink(missing_ok=True)
        with svc.conn() as conn:
            state = conn.execute('SELECT status FROM txt_import_jobs WHERE job_id=?',(job_id,)).fetchone()
        if state and state[0] in {'failed','cancelled','reused'}:
            svc.asset(job_id,'book.txt').unlink(missing_ok=True)


@router.put('/{job_id}/upload')
def start_upload(request: Request, book_id: str, job_id: str, size: int, filename: str = '', encoding: str = ''):
    user, svc, _ = access(request, book_id, uploading=True)
    if not filename.lower().endswith('.txt') or len(filename) > 255:
        raise HTTPException(422, '请选择整本书的 TXT 文件')
    try:
        return svc.start_chunked_upload(book_id, job_id, user, size, encoding)
    except TxtImportError as exc:
        raise error(exc) from exc


@router.put('/{job_id}/upload/chunk')
async def upload_chunk(request: Request, book_id: str, job_id: str, offset: int):
    user, svc, _ = await asyncio.to_thread(access, request, book_id, uploading=True)
    if request.headers.get('content-type', '').split(';')[0] != 'application/octet-stream':
        raise HTTPException(415, '请上传原始 TXT 分片')
    data = bytearray()
    try:
        async with asyncio.timeout(45):
            async for chunk in request.stream():
                if len(data) + len(chunk) > MAX_CHUNK_BYTES:
                    raise HTTPException(413, '上传分片超过 256 KiB')
                data.extend(chunk)
    except TimeoutError as exc:
        raise HTTPException(408, '分片上传超时') from exc
    except ClientDisconnect as exc:
        raise HTTPException(408, '分片上传中断') from exc
    try:
        return await asyncio.to_thread(svc.append_upload_chunk, book_id, job_id, user, offset, data)
    except TxtImportError as exc:
        raise error(exc) from exc


@router.post('/{job_id}/upload/finish')
def finish_upload(request: Request, book_id: str, job_id: str):
    user, svc, _ = access(request, book_id, uploading=True)
    try:
        selected_job = svc.finish_chunked_upload(book_id, job_id, user)
        return svc.job(book_id, selected_job, user)
    except TxtImportError as exc:
        raise error(exc) from exc


@router.get('/{job_id}')
def get_job(request: Request, book_id: str, job_id: str):
    user, svc, _ = access(request, book_id)
    try:
        return svc.job(book_id, job_id, user)
    except TxtImportError as exc:
        raise error(exc) from exc


@router.post('/{job_id}/{action}')
def action(request: Request, book_id: str, job_id: str, action: str):
    user, svc, _ = access(request, book_id)
    try:
        return svc.request_action(book_id, job_id, user, action)
    except TxtImportError as exc:
        raise error(exc) from exc
