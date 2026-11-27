import hmac
import hashlib
import html
import json
import os
import secrets
import time
import xml.etree.ElementTree as ET
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal
import httpx
from fastapi import FastAPI, Request, HTTPException, UploadFile, File, Form, Response, Depends, Query
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator
from .conversation import MAX_HISTORY, MAX_CONTEXT_CHARS
from sqlalchemy import select, func, delete
from .config import (ROOT, DATA, OLLAMA, CHAT_MODEL, EMBED_MODEL, LLM_MODEL, MAX_FILE,
                     SCHOOL, SCHOOL_SHORT, ASSISTANT_NAME, OFFICIAL_DOMAIN, OFFICIAL_HOME,
                     ALLOWED_HOSTS, ALLOWED_ORIGINS, runtime)
from .db import (init_db, Session, Document, Chunk, ChunkContext, DocumentSection,
                 Competition, Candidate, Audit, Feedback, timestamp)
from .ingest import ingest_url, ingest_bytes, reparse_document, uid
from .tools import search_competitions, get_competition_rules, get_school_policy, doc_dict, eligible
from .direct_answer import answer_documents
from .model import chat_backend, embeddings
from .campus_information import list_information

sessions = {}
login_attempts = {}
rate_counters = {}
password_file = ROOT / '.secrets' / 'admin-password.txt'

def initial_admin_passphrase():
    words = ('校园', '知识库', '辅导员', '资料中心', '学生服务', '金院助手',
             '学业支持', '智慧校园', '政策问答', '办事指南')
    selected = secrets.SystemRandom().sample(words, 4)
    return '-'.join(selected) + f'-{secrets.randbelow(10000):04d}'

def ensure_admin_passphrase():
    password_file.parent.mkdir(parents=True, exist_ok=True)
    migration_marker = password_file.with_name('admin-password-initialized')
    existing = password_file.read_text(encoding='utf-8').strip() if password_file.exists() else ''
    is_legacy_generated = (
        not migration_marker.exists()
        and len(existing) == 32
        and all(char.isascii() and (char.isalnum() or char in '-_') for char in existing)
    )
    if not existing or is_legacy_generated:
        temporary = password_file.with_suffix('.tmp')
        temporary.write_text(initial_admin_passphrase(), encoding='utf-8')
        os.replace(temporary, password_file)
    migration_marker.touch(exist_ok=True)

ensure_admin_passphrase()

WECHAT_TOKEN = os.environ.get('WECHAT_TOKEN', runtime.get('WECHAT_TOKEN', '')).strip()

@asynccontextmanager
async def lifespan(app):
    init_db()
    yield

app = FastAPI(title=f'{SCHOOL} · {ASSISTANT_NAME}',version='0.4.0',lifespan=lifespan)

@app.middleware('http')
async def local_boundary(request, call_next):
    host = request.headers.get('host','').split(':')[0]
    if '*' not in ALLOWED_HOSTS and host not in ALLOWED_HOSTS:
        return Response('当前域名未加入服务白名单',status_code=403)
    origin = request.headers.get('origin')
    if (request.method not in ('GET','HEAD','OPTIONS') and origin
            and '*' not in ALLOWED_ORIGINS and origin not in ALLOWED_ORIGINS):
        return Response('跨站写入被拒绝',status_code=403)
    if request.method == 'POST' and int(request.headers.get('content-length','0')) > MAX_FILE + 65536:
        return Response('请求超过20MB',status_code=413)
    if request.url.path in ('/api/chat','/api/feedback'):
        key = (request.client.host if request.client else 'local', request.url.path)
        ticks = [t for t in rate_counters.get(key,[]) if time.time()-t < 60]
        if len(ticks) >= (10 if request.url.path.endswith('chat') else 5):
            return Response('请求过于频繁，请一分钟后重试',status_code=429)
        rate_counters[key] = ticks + [time.time()]
    response = await call_next(request)
    # Windows PowerShell 5.1 依赖显式字符集正确读取中文 JSON。
    if response.headers.get('content-type')=='application/json':
        response.headers['Content-Type']='application/json; charset=utf-8'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['Referrer-Policy'] = 'no-referrer'
    response.headers['Content-Security-Policy'] = "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
    return response

def admin(request:Request):
    token = request.cookies.get('campus_admin','')
    if sessions.get(token,0) < time.time():
        raise HTTPException(401,'请先登录管理员')
    return True

def db():
    with Session() as session:
        yield session

class Login(BaseModel):
    password: str = Field(max_length=200)

class AdminPasswordChange(BaseModel):
    current_password: str = Field(min_length=1, max_length=200)
    new_password: str = Field(min_length=8, max_length=128)

@app.post('/api/admin/login')
def login(body:Login,request:Request,response:Response):
    key = request.client.host if request.client else 'local'
    tries = [t for t in login_attempts.get(key,[]) if time.time()-t < 300]
    if len(tries) >= 8:
        raise HTTPException(429,'登录失败次数过多，请5分钟后重试')
    expected_password = password_file.read_text(encoding='utf-8').strip()
    if not hmac.compare_digest(body.password.encode('utf-8'), expected_password.encode('utf-8')):
        login_attempts[key] = tries + [time.time()]
        raise HTTPException(401,'管理员密码错误')
    token = secrets.token_urlsafe(32)
    sessions[token] = time.time()+28800
    response.set_cookie('campus_admin',token,httponly=True,samesite='strict',max_age=28800,path='/')
    return {'ok':True}

@app.post('/api/admin/logout')
def logout(request:Request,response:Response):
    sessions.pop(request.cookies.get('campus_admin',''),None)
    response.delete_cookie('campus_admin')
    return {'ok':True}

@app.get('/api/admin/session',dependencies=[Depends(admin)])
def session_state():
    return {'ok':True}

@app.post('/api/admin/password',dependencies=[Depends(admin)])
def change_admin_password(body:AdminPasswordChange,request:Request):
    current = password_file.read_text(encoding='utf-8').strip()
    if not hmac.compare_digest(body.current_password.encode('utf-8'), current.encode('utf-8')):
        raise HTTPException(401,'当前密码不正确')
    new_password = body.new_password.strip()
    if len(new_password) < 8:
        raise HTTPException(422,'新密码至少需要 8 个字符')
    temporary = password_file.with_suffix('.tmp')
    temporary.write_text(new_password, encoding='utf-8')
    os.replace(temporary, password_file)
    token = request.cookies.get('campus_admin', '')
    sessions.clear()
    if token:
        sessions[token] = time.time() + 28800
    return {'ok':True,'message':'密码已更新'}

@app.get('/api/health')
def health(session=Depends(db)):
    backend = chat_backend()
    models, error = [], None
    try:
        with httpx.Client(timeout=3,trust_env=False) as client:
            r = client.get(OLLAMA+'/api/tags')
            r.raise_for_status()
            models = [m['name'] for m in r.json()['models']]
    except Exception as exc:
        error = type(exc).__name__
    # Remote chat can remain available while local embedding is down; report
    # both capabilities independently because hybrid retrieval needs embeddings.
    chat_ready = backend == 'deepseek' or CHAT_MODEL in models
    embedding_ready = EMBED_MODEL in models
    return {'status':'ok','school':SCHOOL,'school_short':SCHOOL_SHORT,'assistant_name':ASSISTANT_NAME,'database':session.bind.dialect.name,
            'models':models,'chat_backend':backend,'chat_model':LLM_MODEL if backend == 'deepseek' else CHAT_MODEL,
            'chat_ready':chat_ready,'embedding_ready':embedding_ready,'ollama_error':error,
            'deployment':'AI辅导员；仅检索管理员上传的知识库'}

@app.get('/api/campus-information')
def campus_information(q:str=Query('',max_length=100),year:int|None=Query(None,ge=2000,le=2100),verified:bool=False,offset:int=Query(0,ge=0),limit:int=Query(10,ge=1,le=100),session=Depends(db)):
    return list_information(session,q,year,verified,offset,limit)

@app.get('/api/competitions')
def competitions(q:str=Query('',max_length=100),year:int|None=None,track:str|None=None,phase:str|None=None,school:str|None=None,college:str|None=None,major:str|None=None,education:str|None=None,grade:str|None=None,team_size:int|None=Query(None,ge=1,le=100),recognition:str|None=None,registration:Literal['open','closed','unknown','start_unknown','not_started','deadline_day_unknown']|None=None,before:str|None=None,after:str|None=None,verified:bool=False,offset:int=Query(0,ge=0),limit:int=Query(20,ge=1,le=100),at:str|None=None,session=Depends(db)):
    try:
        return search_competitions(session,**{k:v for k,v in locals().copy().items() if k not in ('session',)})
    except ValueError:
        raise HTTPException(422,'日期或查询时间格式不正确')

@app.get('/api/competitions/{competition_id}')
def rules(competition_id:str,year:int|None=None,track:str|None=None,phase:str|None=None,at:str|None=None,session=Depends(db)):
    result = get_competition_rules(session,competition_id,year,track,phase,at)
    if result is None:
        raise HTTPException(404,'未收录、无权限或资料已撤回')
    return result

class Student(BaseModel):
    college: str|None = Field(None,max_length=100)
    major: str|None = Field(None,max_length=100)
    education: str|None = Field(None,max_length=100)
    grade: str|None = Field(None,max_length=100)
    team_size: int|None = Field(None,ge=1,le=100)

@app.post('/api/competitions/{competition_id}/eligibility')
def eligibility(competition_id:str,body:Student,session=Depends(db)):
    result = get_competition_rules(session,competition_id)
    if result is None:
        raise HTTPException(404,'未收录或无权限')
    return eligible(result['fields'],body.model_dump())

@app.get('/api/policies')
def policies(topic:str=Query('',max_length=100),year:int|None=None,session=Depends(db)):
    return get_school_policy(session,topic,year)

class Chat(BaseModel):
    question:str=Field(min_length=1,max_length=1000)
    competition_id:str|None=None
    year:int|None=None
    history:list[dict]=Field(default_factory=list,max_length=MAX_HISTORY)
    web_search:bool=False
    at:str|None=None

    @field_validator('history')
    @classmethod
    def bounded_history(cls, rows):
        clean = []
        for row in rows:
            value = row.get('resolved_question') or row.get('question', '')
            if not isinstance(value, str) or len(value) > MAX_CONTEXT_CHARS:
                raise ValueError('历史问题超出语境长度限制')
            ids = row.get('document_ids') or []
            if not isinstance(ids, list) or len(ids) > 100 or any(not isinstance(v, str) or len(v) > 100 for v in ids):
                raise ValueError('历史来源标识不正确')
            competition = row.get('competition_id')
            if competition is not None and (not isinstance(competition, str) or len(competition) > 100):
                raise ValueError('历史赛事标识不正确')
            clean.append({'question': value, 'document_ids': ids, 'competition_id': competition})
        return clean

@app.post('/api/chat')
def chat(body:Chat,session=Depends(db)):
    from .answer_view import build_answer_view
    result = answer_documents(session, body.question, body.history)
    effective = result.get('resolved_question') or body.question
    result['answer_view'] = build_answer_view(session, effective, result)
    if result.get('context_note'):
        result['answer_view']['context_note'] = result['context_note']
    result['context_window'] = MAX_HISTORY
    return result

@app.get('/api/coverage')
def coverage(session=Depends(db)):
    counts = dict(session.execute(select(Document.status,func.count()).where(Document.visibility=='public').group_by(Document.status)).all())
    total = sum(counts.values())
    docs = session.scalars(select(Document).where(Document.visibility=='public').order_by(Document.imported_at.desc()).limit(20)).all()
    progress = DATA / 'school-archive/progress.json'
    archive = None
    if progress.exists():
        try:
            state = json.loads(progress.read_text(encoding='utf-8'))
            archive = {k:state.get(k) for k in ('checked_at','states','unique_blobs','discovered_school_hosts','frontier_exhausted','full_school_coverage_proven')}
        except (OSError, ValueError):
            pass
    return {'documents':total,'searchable':counts.get('published',0)+counts.get('partial_parse',0)+counts.get('pending_review',0),
            'published':counts.get('published',0),'pending':0,
            'failed':counts.get('parse_failed',0)+counts.get('partial_parse',0),
            'competitions':session.scalar(select(func.count(Competition.id)).join(Document).where(Document.visibility=='public',Document.kind.in_(['notice','catalog']),Document.status.in_(['pending_review','published']))),
            'scope':'学校政策、通知和办事流程会自动解析并进入 AI 辅导员知识库。',
            'catalog_review':'同标题的新文件会自动替代旧版本，学生问答优先使用现行资料。',
            'archive':archive,'sources':[doc_dict(d) for d in docs],'sources_truncated':total>20}

@app.get('/api/documents/{document_id}/chunks')
def chunks(document_id:str,request:Request,session=Depends(db)):
    doc = session.get(Document,document_id)
    if doc is None:
        raise HTTPException(404,'无此资料')
    if doc.visibility!='public' or doc.status not in ('pending_review','published'):
        admin(request)
    return {'document':doc_dict(doc),'chunks':[{'id':c.id,'text':c.text,'location':c.location,'indexed':bool(c.vector)} for c in session.scalars(select(Chunk).where(Chunk.document_id==doc.id))]}

@app.get('/api/documents/{document_id}/download')
def download(document_id:str,request:Request,session=Depends(db)):
    doc = session.get(Document,document_id)
    if doc is None:
        raise HTTPException(404,'无此资料')
    if doc.visibility!='public' or doc.status not in ('pending_review','published'):
        admin(request)
    safe_name = ''.join(ch for ch in (doc.title or '').strip() if ch not in '\\/:*?"<>|')
    if not safe_name:
        safe_name = doc.raw_name
    if not Path(safe_name).suffix:
        safe_name += doc.mime or ''
    return FileResponse(DATA/'raw'/doc.raw_name,filename=safe_name,media_type='application/octet-stream')

class FeedbackBody(BaseModel):
    message:str=Field(min_length=3,max_length=1000)

@app.post('/api/feedback')
def feedback(body:FeedbackBody,session=Depends(db)):
    item = Feedback(id=uid(),message=body.message)
    session.add(item)
    session.commit()
    return {'id':item.id,'status':'saved'}

@app.get('/api/admin/documents',dependencies=[Depends(admin)])
def admin_documents(q:str=Query('',max_length=100),parent_id:str|None=Query(None,max_length=200),offset:int=Query(0,ge=0),limit:int=Query(50,ge=1,le=100),session=Depends(db)):
    conditions = []
    if q.strip():
        conditions.append(Document.title.icontains(q.strip(),autoescape=True))
    if parent_id is not None:
        conditions.append(Document.parent_id==parent_id)
    total = session.scalar(select(func.count(Document.id)).where(*conditions))
    rows = session.scalars(select(Document).where(*conditions).order_by(Document.imported_at.desc(),Document.id).offset(offset).limit(limit))
    return {'items':[doc_dict(d) for d in rows],'total':total,'offset':offset,'limit':limit}

@app.delete('/api/admin/documents/{document_id}',dependencies=[Depends(admin)])
def delete_admin_document(document_id:str,session=Depends(db)):
    doc = session.get(Document, document_id)
    if doc is None:
        raise HTTPException(404,'没有这份资料')
    raw_name = doc.raw_name
    raw_root = (DATA / 'raw').resolve()
    raw_path = (raw_root / raw_name).resolve()
    remove_raw = (raw_path.parent == raw_root and session.scalar(
        select(func.count(Document.id)).where(
            Document.raw_name == raw_name, Document.id != document_id,
        )) == 0)
    chunk_ids = list(session.scalars(select(Chunk.id).where(Chunk.document_id == document_id)))
    competition_ids = list(session.scalars(select(Competition.id).where(
        Competition.document_id == document_id)))
    session.add(Audit(id=uid(), action='document_deleted', entity_id=document_id,
                      changes={'title':doc.title,'sha256':doc.sha256}))
    if competition_ids:
        session.execute(delete(Candidate).where(Candidate.competition_id.in_(competition_ids)))
    if chunk_ids:
        session.execute(delete(Candidate).where(Candidate.chunk_id.in_(chunk_ids)))
        session.execute(delete(ChunkContext).where(ChunkContext.chunk_id.in_(chunk_ids)))
        session.execute(delete(Chunk).where(Chunk.id.in_(chunk_ids)))
    session.execute(delete(Competition).where(Competition.document_id == document_id))
    session.execute(delete(DocumentSection).where(DocumentSection.document_id == document_id))
    session.delete(doc)
    session.commit()
    if remove_raw:
        try:
            raw_path.unlink(missing_ok=True)
        except OSError:
            pass
    return {'ok':True,'document_id':document_id,'message':'资料已删除'}

@app.get('/api/admin/wechat/status',dependencies=[Depends(admin)])
def admin_wechat_status(request:Request):
    base = str(request.base_url).rstrip('/')
    return {'enabled':bool(WECHAT_TOKEN),
            'callback_url':base + '/api/wechat/callback',
            'h5_url':base + '/',
            'mode':'明文模式；需在公众号后台配置服务器地址、Token 并启用 HTTPS'}

def _wechat_signature_matches(signature, timestamp_value, nonce):
    if not WECHAT_TOKEN or not signature or not timestamp_value or not nonce:
        return False
    expected = hashlib.sha1(''.join(sorted(
        (WECHAT_TOKEN, timestamp_value, nonce))).encode('utf-8')).hexdigest()
    return hmac.compare_digest(expected, signature)

@app.get('/api/wechat/callback')
def verify_wechat_callback(signature:str='',timestamp_value:str=Query('',alias='timestamp'),
                            nonce:str='',echostr:str=''):
    if not WECHAT_TOKEN:
        raise HTTPException(503,'公众号回调尚未配置 Token')
    if not _wechat_signature_matches(signature,timestamp_value,nonce):
        raise HTTPException(403,'公众号签名校验失败')
    return PlainTextResponse(echostr)

@app.post('/api/wechat/callback')
async def receive_wechat_message(request:Request):
    if not WECHAT_TOKEN:
        raise HTTPException(503,'公众号回调尚未配置 Token')
    query = request.query_params
    if not _wechat_signature_matches(query.get('signature',''),
                                     query.get('timestamp',''),query.get('nonce','')):
        raise HTTPException(403,'公众号签名校验失败')
    body = await request.body()
    if len(body) > 64 * 1024:
        raise HTTPException(413,'公众号消息超过大小限制')
    try:
        message = ET.fromstring(body)
    except ET.ParseError:
        raise HTTPException(400,'公众号消息格式不正确')
    values = {node.tag:node.text or '' for node in message}
    sender, recipient = values.get('FromUserName',''), values.get('ToUserName','')
    content = values.get('Content','').strip()
    if values.get('MsgType') != 'text' or not content:
        reply = '目前支持文字提问，请发送你的校园问题。'
    else:
        with Session() as session:
            result = answer_documents(session, content)
        reply = result.get('answer') or '暂时无法回答，请稍后再试。'
    response_xml = ET.Element('xml')
    for tag, value in (
        ('ToUserName',sender),('FromUserName',recipient),
        ('CreateTime',str(int(time.time()))),('MsgType','text'),('Content',reply),
    ):
        ET.SubElement(response_xml,tag).text = value
    return Response(ET.tostring(response_xml,encoding='utf-8'),
                    media_type='application/xml; charset=utf-8')

@app.post('/api/admin/upload',dependencies=[Depends(admin)])
def upload(file:UploadFile=File(...),session=Depends(db)):
    filename = Path(file.filename or 'upload.docx').name
    suffix = Path(filename).suffix.lower()
    if suffix not in ('.pdf', '.docx'):
        raise HTTPException(422,'仅支持上传 PDF 或 Word（.docx）文件；旧版 .doc 请先另存为 .docx')
    content = file.file.read(MAX_FILE+1)
    if len(content)>MAX_FILE:
        raise HTTPException(413,'文件超过20MB')
    doc,duplicate = ingest_bytes(
        session,content,filename,visibility='public',kind='policy',auto_publish=True,
    )
    chunk_count = session.scalar(select(func.count(Chunk.id)).where(Chunk.document_id==doc.id))
    if doc.status != 'published':
        raise HTTPException(422, f"文件解析失败：{doc.error or '未提取到可检索文本'}")
    return {
        'document':doc_dict(doc),
        'duplicate':duplicate,
        'chunks':chunk_count,
        'answer_ready':True,
        'message':'上传成功，内容已解析、公开并建立索引，学生现在可以直接提问。',
    }

@app.post('/api/admin/documents/{document_id}/reparse',dependencies=[Depends(admin)])
def reparse(document_id:str,session=Depends(db)):
    doc=session.get(Document,document_id)
    if not doc:
        raise HTTPException(404,'没有这份资料')
    try:
        doc,chunk_count=reparse_document(session,doc)
    except Exception as exc:
        raise HTTPException(422,f'重新解析失败：{type(exc).__name__}: {str(exc)[:200]}')
    if doc.status != 'published':
        raise HTTPException(422,f"解析失败：{doc.error or '未提取到可检索文本'}")
    return {'document':doc_dict(doc),'chunks':chunk_count,'answer_ready':True,
            'message':'重新解析和索引完成，学生现在可以直接提问。'}

@app.get('/api/admin/reports',dependencies=[Depends(admin)])
def admin_reports(session=Depends(db)):
    return {'feedback':[{'id':f.id,'at':f.at,'message':f.message} for f in session.scalars(select(Feedback))],'audit':[{'at':a.at,'action':a.action,'entity_id':a.entity_id,'changes':a.changes} for a in session.scalars(select(Audit).order_by(Audit.at.desc()).limit(100))]}

app.mount('/static',StaticFiles(directory=ROOT/'app'/'static'),name='static')

def render_static_page(filename):
    source = (ROOT / 'app' / 'static' / filename).read_text(encoding='utf-8')
    values = {
        'SCHOOL_NAME': SCHOOL,
        'SCHOOL_SHORT': SCHOOL_SHORT,
        'ASSISTANT_NAME': ASSISTANT_NAME,
        'OFFICIAL_HOME': OFFICIAL_HOME,
    }
    for key, value in values.items():
        source = source.replace('{{' + key + '}}', html.escape(value))
    return HTMLResponse(source)


@app.get('/api/site-config')
def site_config():
    return {
        'school': SCHOOL,
        'school_short': SCHOOL_SHORT,
        'assistant_name': ASSISTANT_NAME,
        'official_domain': OFFICIAL_DOMAIN,
        'official_home': OFFICIAL_HOME,
    }


@app.get('/')
def index():
    return render_static_page('index.html')


@app.get('/admin')
def admin_page():
    return render_static_page('admin.html')
