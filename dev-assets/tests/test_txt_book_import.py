"""Offline TXT acceptance. No plugins, cookies, accounts or external server."""
import hashlib
import json
from types import SimpleNamespace
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from app.core.app_config import AppConfig
from app.services.txt_book_parser import parse_txt
from app.services.txt_import_service import TxtImportService, TxtImportError
from app.services.library_books import LibraryBooksService
from app.services.shared_book_storage import SharedBookStorage
from app.source_plugins.id_codec import encode_chapter_id
from app.storage.db import initialize_database

BOOK = 'txt-offline-book'
BODIES = [
    '少年推开旧宅的大门，看见院中那棵巨大的梧桐树。清晨的阳光穿过树叶，在青石小路上投下了斑驳的影子。他沿着小路走到门前，静静等候远方归来的朋友。\n远处传来熟悉的脚步声，少年终于看到了那封等待已久的信件。',
    '商队穿越北方的群山，在暮色中抵达河边小镇。旅店门口悬挂着明亮的灯笼，老板为客人准备了温暖的饭菜。马车停在桥头，一位陌生的旅人拿出了地图。\n夜晚的河水静静流淌，镇上的人们开始讨论明天的集市。',
    '最后的战斗结束以后，将军带着战士们回到了故乡。田野里的麦子已经成熟，孩子们跑到村口迎接远道归来的亲人。漫长的旅程终于在这个温柔的黄昏画上句号。\n他们坐在屋前回忆往事，山那边的晚霞映红了每一张笑脸。',
]
TITLES = ['第一章 归来', '第二章 远行', '第三章 终章']

@pytest.fixture
def env(tmp_path, monkeypatch):
    db = tmp_path / 'app.db'
    initialize_database(db)
    cfg = AppConfig(tmp_path / 'config.json')
    cfg.set('experimental.completedBookTxtImportEnabled', True)
    cfg.set('aggregate.contentWorkflow.minReadableChaptersForDiscovery', 1)
    monkeypatch.setattr(AppConfig, 'get', classmethod(lambda cls: cfg))
    storage = SharedBookStorage(tmp_path / 'library')
    svc = TxtImportService(db, storage=storage)
    reader = LibraryBooksService(db, shared_book_storage=storage)
    users = [SimpleNamespace(user_id=u,role='user',username=u,disabled=False) for u in ['alice','bob','outsider']]
    with svc.conn() as conn:
        for user in users:
            conn.execute('INSERT INTO users(user_id,username,password_hash) VALUES (?,?,?)',(user.user_id,user.username,'unused'))
        conn.execute("INSERT INTO aggregate_book_tasks(aggregate_book_id,name,author,book_status,primary_source_id,total_chapters,aggregate_payload_json) VALUES (?,?,?,'completed','qidian_com_app',3,'{}')", (BOOK,'离线实验书','测试作者'))
        for u in users[:2]: conn.execute('INSERT INTO user_book_subscriptions(user_id,aggregate_book_id) VALUES (?,?)',(u.user_id,BOOK))
        for i,(title,body) in enumerate(zip(TITLES,BODIES),1):
            source_id = encode_chapter_id('qidian_com_app',f'https://example.invalid/book/1/{i}')
            conn.execute("INSERT INTO aggregate_chapter_tasks(chapter_id,aggregate_book_id,source_chapter_id,chapter_index,title,source_word_count,preview_only,status) VALUES (?,?,?,?,?,?,1,'fallback')", (f'chapter-{i}',BOOK,source_id,i,title,len(body.replace('\n',''))))
            conn.execute('INSERT INTO aggregate_source_snapshots(aggregate_book_id,chapter_index,source_id,source_chapter_id,clean_content,content_hash) VALUES (?,?,?,?,?,?)',(BOOK,i,'qidian_com_app',source_id,body.split('\n')[0],hashlib.sha256(body.encode()).hexdigest()))
    storage.atomic_write_json(storage.metadata_path(book_name='离线实验书',author='测试作者'),{'name':'离线实验书','author':'测试作者','candidateId':BOOK,'bookState':{'chapterCount':3,'previewChapterCount':3}})
    entries=[]
    for i,title in enumerate(TITLES,1):
        path = storage.chapters_dir(book_name='离线实验书',author='测试作者') / f'{i}.md'
        storage.write_chapter_file(path=path,title=title,body='旧正文预览',trace_payload={'previewOnly':True})
        entries.append({'index':i,'title':title,'status':'fetched','file':f'chapters/{i}.md'})
    storage.atomic_write_json(storage.chapter_index_path(book_name='离线实验书',author='测试作者'),{'chapters':entries})
    class HotCatalog:
        def __init__(self): self.calls=[]
        async def chapter_reviews(self, chapter_id):
            self.calls.append(chapter_id)
            i = next(i for i,row in enumerate(svc.official_rows(BOOK)[1]) if row['source_chapter_id']==chapter_id)
            return {'hotParagraphReviews':[{'paragraphId':987+i,'paragraphText':BODIES[i].split('\n')[1],'commentCount':2,'topReviews':[{'id':'r1','content':'离线热评'}]}]}
    return SimpleNamespace(svc=svc,reader=reader,storage=storage,cfg=cfg,users=users,catalog=HotCatalog())

def enqueue(env, text=None):
    job = env.svc.reserve(BOOK,env.users[0])
    raw = (text or '\n\n'.join(t+'\n'+b for t,b in zip(TITLES,BODIES))).encode()
    path = env.svc.asset(job,'book.txt'); path.parent.mkdir(parents=True,exist_ok=True); path.write_bytes(raw)
    env.svc.update(job,status='queued')
    return job

@pytest.mark.parametrize('encoding',['utf-8-sig','utf-16','gb18030'])
def test_parse_encoding(encoding):
    chapters, _ = parse_txt(('书名 作者\n第一卷 春天\n第一章 归来\n正文第一段。\n第二章 远行\n正文第二段。').encode(encoding))
    assert len(chapters)==2 and chapters[0].volume=='第一卷 春天'
    assert chapters[1].content=='正文第二段。'

@pytest.mark.parametrize('raw',[b'',b'no headings',b'\x00\x01'])
def test_reject_invalid_txt(raw):
    with pytest.raises(ValueError): parse_txt(raw)

def test_gate_subscription_and_one_active_job(env):
    env.cfg.set('experimental.completedBookTxtImportEnabled',False)
    assert not env.svc.eligibility(BOOK)['canUpload']
    with pytest.raises(TxtImportError): env.svc.reserve(BOOK,env.users[0])
    env.cfg.set('experimental.completedBookTxtImportEnabled',True)
    with pytest.raises(TxtImportError): env.svc.reserve(BOOK,env.users[2])
    enqueue(env)
    with pytest.raises(TxtImportError): env.svc.reserve(BOOK,env.users[1])

@pytest.mark.asyncio
@pytest.mark.parametrize('book_status', ['ongoing', 'unknown'])
async def test_shared_publish_hot_reviews_and_rollback(env,monkeypatch,book_status):
    with env.svc.conn() as conn:
        conn.execute('UPDATE aggregate_book_tasks SET book_status=? WHERE aggregate_book_id=?', (book_status, BOOK))
    assert env.svc.eligibility(BOOK)['canUpload']
    baseline=(env.storage.chapters_dir(book_name='离线实验书',author='测试作者')/'1.md').read_bytes()
    raw = '\n\n'.join(title + '\n' + body for title, body in zip(TITLES, BODIES)).encode()
    job_id = env.svc.reserve(BOOK, env.users[0])
    path = env.svc.asset(job_id, 'book.txt')
    path.parent.mkdir(parents=True)
    path.write_bytes(raw)
    assert env.svc.complete_upload(job_id, hashlib.sha256(raw).hexdigest()) == job_id
    await env.svc.run_once(env.catalog)
    result=env.svc.job(BOOK,job_id,env.users[0])
    assert result['status']=='completed',result
    assert result['report']['appliedChapters']==3 and result['report']['matchedAnchors']==3
    chapters=env.reader.list_shared_chapters(BOOK)['items']
    assert all(c['status']=='supplemented' for c in chapters)
    read_id=chapters[0]['readChapterId']
    chapter=env.reader.read_shared_chapter(read_id,published_only=False)
    assert chapter['content']==BODIES[0]
    assert chapter['txtReviews']['hotParagraphReviews'][0]['paragraphId']==987
    assert chapter['txtReviews']['hotParagraphReviews'][0]['matchedText']==BODIES[0].split('\n')[1]
    assert (env.storage.chapters_dir(book_name='离线实验书',author='测试作者')/'1.md').read_bytes()==baseline
    assert env.reader.get_shared_book_detail(BOOK)['bookState']['readableChapterCount']==3
    from app.services import chapter_review_catalog
    monkeypatch.setattr(chapter_review_catalog,'library_books_service',env.reader)
    assert (await chapter_review_catalog.chapter_reviews(None,read_id))['contentRevision']==chapter['contentRevision']
    assert 'chapters' not in env.svc.job(BOOK,job_id,env.users[1])
    with pytest.raises(TxtImportError): env.svc.request_action(BOOK,job_id,env.users[1],'rollback')
    env.cfg.set('experimental.completedBookTxtImportEnabled',False)
    env.svc.request_action(BOOK,job_id,env.users[0],'rollback'); await env.svc.run_once(env.catalog)
    assert env.svc.job(BOOK,job_id,env.users[0])['status']=='rolled_back'
    assert env.reader.read_shared_chapter(read_id,published_only=False)['content']=='旧正文预览'

@pytest.mark.asyncio
async def test_no_official_preview_cannot_be_replaced_by_hot_quote(env):
    with env.svc.conn() as conn: conn.execute("UPDATE aggregate_source_snapshots SET clean_content='' WHERE chapter_index=2")
    job_id=enqueue(env); await env.svc.run_once(env.catalog)
    job=env.svc.job(BOOK,job_id,env.users[0])
    assert job['status']=='partial' and job['report']['appliedChapters']==2
    assert len(env.catalog.calls)==2 and any('官方正文' in c['reason'] for c in job['chapters'])
    assert env.reader.list_shared_chapters(BOOK)['items'][1]['previewOnly']

@pytest.mark.asyncio
async def test_wrong_txt_preserves_baseline(env):
    job_id=enqueue(env,'第一章 归来\n'+('完全不同的内容。'*40)); await env.svc.run_once(env.catalog)
    assert env.svc.job(BOOK,job_id,env.users[0])['status']=='failed'
    assert not env.catalog.calls and all(c['previewOnly'] for c in env.reader.list_shared_chapters(BOOK)['items'])

@pytest.mark.asyncio
async def test_hot_failure_keeps_correct_body(env):
    async def unavailable(_): raise RuntimeError('offline')
    env.catalog.chapter_reviews=unavailable
    job_id=enqueue(env); await env.svc.run_once(env.catalog)
    job=env.svc.job(BOOK,job_id,env.users[0])
    assert job['status']=='completed' and all(c['detail']['reviewState']=='unavailable' for c in job['chapters'])

@pytest.mark.asyncio
async def test_resume_and_protect_later_versions(env,monkeypatch):
    first=enqueue(env); original=env.svc.publish
    def interrupted(*args):
        original(*args)
        raise KeyboardInterrupt('simulated process stop')
    monkeypatch.setattr(env.svc,'publish',interrupted)
    with pytest.raises(KeyboardInterrupt): await env.svc.process(first,env.catalog)
    monkeypatch.setattr(env.svc,'publish',original)
    restarted=TxtImportService(env.svc.db_path,storage=env.storage); await restarted.run_once(env.catalog)
    assert restarted.job(BOOK,first,env.users[0])['status']=='completed'
    second=enqueue(env); await env.svc.run_once(env.catalog)
    assert env.svc.job(BOOK,second,env.users[0])['status']=='completed'
    assert not env.svc.job(BOOK,first,env.users[0])['canRollback']
    with pytest.raises(TxtImportError): env.svc.request_action(BOOK,first,env.users[0],'rollback')
    env.svc.request_action(BOOK,second,env.users[0],'rollback'); await env.svc.run_once(env.catalog)
    env.svc.request_action(BOOK,first,env.users[0],'rollback'); await env.svc.run_once(env.catalog)
    assert env.svc.job(BOOK,first,env.users[0])['status']=='rolled_back'

@pytest.mark.asyncio
async def test_disable_stops_job(env):
    job_id=enqueue(env); env.cfg.set('experimental.completedBookTxtImportEnabled',False)
    await env.svc.run_once(env.catalog)
    assert env.svc.job(BOOK,job_id,env.users[0])['status']=='cancelled' and not env.catalog.calls

@pytest.mark.asyncio
async def test_changed_toc_stops_job(env):
    job_id=enqueue(env)
    with env.svc.conn() as conn: conn.execute("UPDATE aggregate_chapter_tasks SET title='新目录' WHERE chapter_index=1")
    await env.svc.run_once(env.catalog)
    assert env.svc.job(BOOK,job_id,env.users[0])['status']=='failed' and not env.catalog.calls

def test_upload_api_permissions_and_limits(env,monkeypatch):
    from app.api import txt_imports
    monkeypatch.setattr(txt_imports,'service',lambda:env.svc)
    monkeypatch.setattr(txt_imports.auth_service,'require_user',lambda _:env.users[0])
    app=FastAPI(); app.include_router(txt_imports.router); client=TestClient(app)
    base=f'/api/subscribe/books/{BOOK}/txt-imports'
    assert client.post(base+'?filename=book.zip',content=b'text',headers={'content-type':'text/plain'}).status_code==422
    assert client.post(base+'?filename=book.txt',content=b'text',headers={'content-type':'text/plain','content-length':str(101*1024**2)}).status_code==413
    response=client.post(base+'?filename=book.txt',content=('第一章 归来\n'+BODIES[0]).encode(),headers={'content-type':'text/plain'})
    assert response.status_code==200,response.text
    job_id=response.json()['jobId']; assert env.svc.asset(job_id,'book.txt').is_file()
    monkeypatch.setattr(txt_imports.auth_service,'require_user',lambda _:env.users[1])
    assert client.get(base+'/'+job_id).status_code==200
    assert client.post(base+'/'+job_id+'/cancel').status_code==404
    monkeypatch.setattr(txt_imports.auth_service,'require_user',lambda _:env.users[2])
    assert client.get(base+'/eligibility').status_code==404
    assert client.post(base+'?filename=book.txt',content=b'txt',headers={'content-type':'text/plain'}).status_code==403

def test_chunked_upload_resumes_and_retries_without_duplicating_bytes(env, monkeypatch):
    from app.api import txt_imports

    monkeypatch.setattr(txt_imports, 'service', lambda: env.svc)
    monkeypatch.setattr(txt_imports.auth_service, 'require_user', lambda _: env.users[0])
    app = FastAPI()
    app.include_router(txt_imports.router)
    client = TestClient(app)
    job_id = 'e' * 32
    base = f'/api/subscribe/books/{BOOK}/txt-imports/{job_id}/upload'
    raw = '\n\n'.join(f'{title}\n{body}' for title, body in zip(TITLES, BODIES)).encode()
    params = {'filename': 'book.txt', 'size': len(raw)}
    headers = {'content-type': 'application/octet-stream'}

    assert client.put(base, params=params).json()['receivedBytes'] == 0
    assert client.put(base + '/chunk?offset=0', content=b'x' * (256 * 1024 + 1), headers=headers).status_code == 413
    assert client.put(base + '/chunk?offset=16', content=raw[16:], headers=headers).status_code == 409
    assert client.post(base + '/finish').status_code == 409
    assert client.put(base + '/chunk?offset=0', content=raw[:64], headers=headers).json() == {'receivedBytes': 64}
    assert client.put(base + '/chunk?offset=0', content=raw[:32], headers=headers).json() == {'receivedBytes': 64}
    assert client.put(base + '/chunk?offset=0', content=b'x' * 32, headers=headers).status_code == 409
    assert client.put(base, params=params).json()['receivedBytes'] == 64
    monkeypatch.setattr(txt_imports.auth_service, 'require_user', lambda _: env.users[1])
    assert client.put(base + '/chunk?offset=64', content=raw[64:], headers=headers).status_code == 404
    assert client.post(base + '/finish').status_code == 404
    monkeypatch.setattr(txt_imports.auth_service, 'require_user', lambda _: env.users[0])
    assert client.put(base + '/chunk?offset=64', content=raw[64:], headers=headers).json() == {'receivedBytes': len(raw)}
    assert client.post(base + '/finish').json()['status'] == 'queued'
    assert client.post(base + '/finish').json()['jobId'] == job_id
    assert client.put(base, params=params).json()['finished'] is True
    assert env.svc.asset(job_id, 'book.txt').read_bytes() == raw

def test_chunked_upload_releases_book_on_cancel_or_expiry(env):
    first, second = 'a' * 32, 'b' * 32
    user = env.users[0]
    env.svc.start_chunked_upload(BOOK, first, user, 100, '')
    env.svc.request_action(BOOK, first, user, 'cancel')
    assert env.svc.eligibility(BOOK)['canUpload']
    env.svc.start_chunked_upload(BOOK, second, user, 100, '')
    env.svc.append_upload_chunk(BOOK, second, user, 0, b'data')
    with env.svc.conn() as conn:
        conn.execute("UPDATE txt_import_jobs SET updated_at=datetime('now','-31 minutes') WHERE job_id=?", (second,))
    assert env.svc.expire_uploads() == 1
    env.svc.cleanup_unused_files()
    assert not env.svc.asset(second, 'upload.tmp').exists()
    assert env.svc.eligibility(BOOK)['canUpload']

@pytest.mark.asyncio
async def test_hot_refresh_and_click_use_existing_host_hot_path(env,monkeypatch):
    job_id=enqueue(env); await env.svc.run_once(env.catalog)
    read_id=env.reader.list_shared_chapters(BOOK)['items'][0]['readChapterId']
    from app.services import chapter_review_catalog
    monkeypatch.setattr(chapter_review_catalog,'library_books_service',env.reader)
    calls=[]
    async def operation(scheduler,operation,source_id,url,*args,**kwargs):
        calls.append(operation)
        if operation=='chapter_reviews':
            return {'hotParagraphReviews':[{'paragraphId':999,'paragraphText':BODIES[0].split('\n')[1],'commentCount':3}]},source_id,'offline_refresh'
        assert operation=='page_hot_reviews'
        return {'comments':[{'content':'离线详情'}]},source_id,'offline_hot'
    monkeypatch.setattr(chapter_review_catalog,'_review_operation',operation)
    refreshed=await chapter_review_catalog.chapter_reviews(None,read_id)
    assert refreshed['hotParagraphReviews'][0]['paragraphId']==999
    assert refreshed['contentRevision']==env.reader.chapter_content_revision(read_id)
    detail=await chapter_review_catalog.paragraph_reviews(None,read_id,999)
    assert detail['comments'][0]['content']=='离线详情' and calls==['chapter_reviews','page_hot_reviews']

@pytest.mark.asyncio
async def test_reordered_txt_is_never_published(env):
    raw='\n'.join(TITLES[i]+'\n'+BODIES[i] for i in [2,1,0])
    job_id=enqueue(env,raw); await env.svc.run_once(env.catalog)
    job=env.svc.job(BOOK,job_id,env.users[0])
    assert job['status']=='failed' and '顺序' in job['error']
    assert job['report']['appliedChapters']==0 and not env.catalog.calls

@pytest.mark.asyncio
async def test_snapshot_changed_between_analysis_and_publish_preserves_original(env):
    async def changed(_):
        with env.svc.conn() as conn:
            conn.execute("UPDATE aggregate_source_snapshots SET clean_content='被替换的正文' WHERE chapter_index=1")
        return {}
    env.catalog.chapter_reviews=changed
    job_id=enqueue(env); await env.svc.run_once(env.catalog)
    report = env.svc.job(BOOK,job_id,env.users[0])['report']
    assert report['appliedChapters']==2 and report['skippedChapters']==1

@pytest.mark.asyncio
async def test_cancel_after_first_publish_keeps_checkpoint_then_allows_rollback(env,monkeypatch):
    job_id=enqueue(env); original=env.svc.publish
    def cancel_after_apply(*args):
        version=original(*args)
        env.svc.request_action(BOOK,job_id,env.users[0],'cancel')
        return version
    monkeypatch.setattr(env.svc,'publish',cancel_after_apply)
    await env.svc.run_once(env.catalog)
    job=env.svc.job(BOOK,job_id,env.users[0])
    assert job['status']=='cancelled' and job['report']['appliedChapters']==1 and job['canRollback']
    env.svc.request_action(BOOK,job_id,env.users[0],'rollback'); await env.svc.run_once(env.catalog)
    assert env.svc.job(BOOK,job_id,env.users[0])['status']=='rolled_back'

@pytest.mark.asyncio
async def test_late_manual_write_is_protected_and_orphan_files_are_reclaimed(env):
    job_id=enqueue(env); await env.svc.run_once(env.catalog)
    from app.services.aggregate_processor import AggregateProcessor
    with pytest.raises(ValueError,match='txt_import_protected'):
        AggregateProcessor(env.svc.db_path)._write_chapter_result(chapter_id='chapter-1',aggregate_book_id=BOOK,title=TITLES[0],chapter_index=1,status='processed',content='后来的手动选源',alignment_json={})
    orphan=env.svc.asset(job_id,'orphan.md'); orphan.write_text('unused',encoding='utf-8')
    env.svc.cleanup_unused_files()
    assert not orphan.exists() and not env.svc.asset(job_id,'book.txt').exists()
    read_id=env.reader.list_shared_chapters(BOOK)['items'][0]['readChapterId']
    assert env.reader.read_shared_chapter(read_id,published_only=False)['content']==BODIES[0]

@pytest.mark.asyncio
async def test_unchanged_completed_upload_reuses_current_result(env):
    first=enqueue(env)
    raw=env.svc.asset(first,'book.txt').read_bytes()
    env.svc.update(first,file_hash=hashlib.sha256(raw).hexdigest())
    await env.svc.run_once(env.catalog)
    duplicate=env.svc.reserve(BOOK,env.users[0])
    assert env.svc.complete_upload(duplicate,hashlib.sha256(raw).hexdigest())==first
    assert env.svc.job(BOOK,duplicate,env.users[0])['status']=='reused'

def test_v14_upgrade_preserves_shared_content_and_login(tmp_path):
    import sqlite3
    db=tmp_path/'legacy.db'; initialize_database(db)
    with sqlite3.connect(db) as conn:
        conn.execute("INSERT INTO users(user_id,username,password_hash) VALUES ('u','reader','hash')")
        conn.execute("INSERT INTO user_sessions(session_id,user_id,expires_at) VALUES ('hashed-session','u','2099-01-01')")
        conn.execute("INSERT INTO aggregate_book_tasks(aggregate_book_id,name) VALUES ('b','旧书')")
        conn.execute("INSERT INTO aggregate_chapter_tasks(chapter_id,aggregate_book_id,title) VALUES ('c','b','旧章')")
        for table in ['txt_chapter_current','txt_chapter_versions','txt_import_chapters','txt_import_jobs','txt_toc_generations']:
            conn.execute('DROP TABLE '+table)
        for name in ['insert','update','delete']: conn.execute('DROP TRIGGER txt_toc_'+name)
        conn.execute("UPDATE schema_meta SET value='14' WHERE key='version'")
    initialize_database(db)
    with sqlite3.connect(db) as conn:
        assert conn.execute('SELECT session_id FROM user_sessions').fetchone()[0]=='hashed-session'
        assert conn.execute('SELECT title FROM aggregate_chapter_tasks').fetchone()[0]=='旧章'
        assert conn.execute('SELECT count(*) FROM txt_import_jobs').fetchone()[0]==0
        conn.execute("UPDATE aggregate_chapter_tasks SET title='更新目录' WHERE chapter_id='c'")
        assert conn.execute('SELECT generation FROM txt_toc_generations').fetchone()[0]==1

@pytest.mark.asyncio
async def test_long_book_requires_distributed_official_anchors(env):
    with env.svc.conn() as conn:
        conn.execute('UPDATE aggregate_book_tasks SET total_chapters=12')
        for i in range(4,13):
            conn.execute('INSERT INTO aggregate_chapter_tasks(chapter_id,aggregate_book_id,chapter_index,title,source_chapter_id) VALUES (?,?,?,?,?)',(f'chapter-{i}',BOOK,i,f'第{i}章 后续',encode_chapter_id('qidian_com_app',f'https://example.invalid/{i}')))
    job_id=enqueue(env); await env.svc.run_once(env.catalog)
    result=env.svc.job(BOOK,job_id,env.users[0])
    assert result['status']=='failed' and '前、中、后' in result['error']
    assert result['report']['appliedChapters']==0 and not env.catalog.calls

def test_setting_defaults_off_and_rejects_non_boolean(env,monkeypatch):
    from fastapi import HTTPException
    from app.api import console
    assert not AppConfig(env.cfg.path.parent/'defaults.json').completed_book_txt_import_enabled
    with pytest.raises(HTTPException) as exc:
        console.update_settings({'experimental':{'completedBookTxtImportEnabled':'true'}})
    assert exc.value.status_code==422

@pytest.mark.asyncio
async def test_older_job_rollback_blocks_new_upload_even_with_newer_history(env):
    first=enqueue(env); await env.svc.run_once(env.catalog)
    second=enqueue(env); await env.svc.run_once(env.catalog)
    env.svc.request_action(BOOK,second,env.users[0],'rollback'); await env.svc.run_once(env.catalog)
    env.svc.request_action(BOOK,first,env.users[0],'rollback')
    eligibility=env.svc.eligibility(BOOK)
    assert not eligibility['canUpload'] and eligibility['latestJobId']==first

def test_catalogue_gaps_and_duplicate_source_ids_block_upload(env):
    with env.svc.conn() as conn: conn.execute('UPDATE aggregate_chapter_tasks SET chapter_index=4 WHERE chapter_index=3')
    assert not env.svc.eligibility(BOOK)['canUpload']
    with env.svc.conn() as conn:
        conn.execute('UPDATE aggregate_chapter_tasks SET chapter_index=3 WHERE chapter_index=4')
        conn.execute("UPDATE aggregate_chapter_tasks SET source_chapter_id=(SELECT source_chapter_id FROM aggregate_chapter_tasks WHERE chapter_index=1) WHERE chapter_index=2")
    assert not env.svc.eligibility(BOOK)['canUpload']

@pytest.mark.asyncio
async def test_admin_list_and_progress_read_the_current_txt_version(env,monkeypatch):
    from app.api import console
    monkeypatch.setattr('app.services.library_books.library_books_service',env.reader)
    monkeypatch.setattr('app.config.DB_PATH',env.svc.db_path)
    job_id=enqueue(env); await env.svc.run_once(env.catalog)
    admin_list=console._list_shared_library_book_chapters(BOOK)
    assert all(c['status']=='supplemented' and not c['previewOnly'] for c in admin_list['items'])
    assert all(c['manualSourceName']=='用户上传 TXT' and c['contentRevision'] for c in admin_list['items'])
    assert admin_list['items'][0]['readChapterId']==env.reader.list_shared_chapters(BOOK)['items'][0]['readChapterId']
    progress=console._load_library_book_chapter_progress(BOOK,'1')
    assert not progress['previewOnly'] and progress['contentLength']==len(BODIES[0])

@pytest.mark.asyncio
async def test_parse_failure_reports_actionable_reason(env):
    job_id=enqueue(env,'这是没有章节标题的文本')
    await env.svc.run_once(env.catalog)
    job=env.svc.job(BOOK,job_id,env.users[0])
    assert job['status']=='failed' and '未识别' in job['error']

def test_setting_persists_strict_boolean(env,monkeypatch):
    from app.api import console
    scheduler=SimpleNamespace(refresh_config=lambda: None)
    monkeypatch.setattr(console,'_plugin_scheduler',scheduler)
    monkeypatch.setattr(console,'_search_service',SimpleNamespace(scheduler=scheduler))
    saved=console.update_settings({'experimental':{'completedBookTxtImportEnabled':True}})
    assert saved['experimental']['completedBookTxtImportEnabled'] is True
    assert AppConfig(env.cfg.path).completed_book_txt_import_enabled
    console.update_settings({'experimental':{'completedBookTxtImportEnabled':False}})
    assert not AppConfig(env.cfg.path).completed_book_txt_import_enabled
