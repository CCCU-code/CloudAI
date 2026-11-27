import hashlib
import time
import xml.etree.ElementTree as ET

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import main
from app.db import Base, Chunk, ChunkContext, Document, DocumentSection
from app.main import app, db


def client_factory(monkeypatch, tmp_path):
    engine = create_engine(
        'sqlite://',
        connect_args={'check_same_thread': False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine, expire_on_commit=False)

    def dependency():
        with factory() as session:
            yield session

    monkeypatch.setattr(main, 'DATA', tmp_path)
    monkeypatch.setattr(main, 'password_file', tmp_path / 'admin-password.txt')
    monkeypatch.setattr(main, 'Session', factory)
    monkeypatch.setattr(main, 'WECHAT_TOKEN', '')
    app.dependency_overrides[db] = dependency
    (tmp_path / 'raw').mkdir()
    return TestClient(app), factory, engine


def authenticated(client):
    token = 'test-admin-session'
    main.sessions[token] = time.time() + 3600
    client.cookies.set('campus_admin', token)
    return token


def test_delete_document_removes_only_its_database_and_raw_records(monkeypatch, tmp_path):
    client, factory, engine = client_factory(monkeypatch, tmp_path)
    token = authenticated(client)
    raw_path = tmp_path / 'raw' / 'document.pdf'
    raw_path.write_bytes(b'%PDF fixture')
    with factory() as session:
        doc = Document(id='doc-one', title='删除测试', sha256=hashlib.sha256(b'x').hexdigest(),
                       raw_name='document.pdf', mime='.pdf', visibility='public',
                       status='published', kind='policy')
        section = DocumentSection(id='section-one', document_id=doc.id, ordinal=0,
                                  level=0, title='第一章', path='第一章')
        chunk = Chunk(id='chunk-one', document_id=doc.id, text='测试原文', location='第 1 页')
        session.add_all([doc, section, chunk])
        session.flush()
        session.add(ChunkContext(chunk_id=chunk.id, section_id=section.id,
                                 section_path=section.path))
        session.commit()
    try:
        response = client.delete('/api/admin/documents/doc-one')
        assert response.status_code == 200
        assert response.json()['ok'] is True
        assert not raw_path.exists()
        with factory() as session:
            assert session.get(Document, 'doc-one') is None
            assert session.get(Chunk, 'chunk-one') is None
            assert session.get(ChunkContext, 'chunk-one') is None
            assert session.get(DocumentSection, 'section-one') is None
        assert client.delete('/api/admin/documents/doc-one').status_code == 404
    finally:
        main.sessions.pop(token, None)
        app.dependency_overrides.clear()
        engine.dispose()


def test_admin_can_change_to_a_custom_chinese_password(monkeypatch, tmp_path):
    client, _, engine = client_factory(monkeypatch, tmp_path)
    token = authenticated(client)
    password_file = tmp_path / 'admin-password.txt'
    password_file.write_text('旧的中文口令', encoding='utf-8')
    try:
        response = client.post('/api/admin/password', json={
            'current_password': '旧的中文口令',
            'new_password': '校园助手2026新口令',
        })
        assert response.status_code == 200
        assert password_file.read_text(encoding='utf-8') == '校园助手2026新口令'
        assert client.get('/api/admin/session').status_code == 200
    finally:
        main.sessions.pop(token, None)
        app.dependency_overrides.clear()
        engine.dispose()


def test_login_accepts_readable_chinese_admin_passphrase(monkeypatch, tmp_path):
    client, _, engine = client_factory(monkeypatch, tmp_path)
    password_file = tmp_path / 'admin-password.txt'
    password_file.write_text('校园-知识库-助手-2026', encoding='utf-8')
    try:
        response = client.post('/api/admin/login', json={
            'password': '校园-知识库-助手-2026',
        })
        assert response.status_code == 200
        assert client.get('/api/admin/session').status_code == 200
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def test_generated_first_password_uses_readable_chinese_words():
    value = main.initial_admin_passphrase()
    assert len(value) >= 8
    assert all('\u4e00' <= char <= '\u9fff' or char in '-0123456789' for char in value)


def test_legacy_generated_password_is_migrated_once(monkeypatch, tmp_path):
    password_file = tmp_path / 'admin-password.txt'
    password_file.write_text('a' * 32, encoding='utf-8')
    monkeypatch.setattr(main, 'password_file', password_file)

    main.ensure_admin_passphrase()
    migrated = password_file.read_text(encoding='utf-8')
    assert any('\u4e00' <= char <= '\u9fff' for char in migrated)
    assert all('\u4e00' <= char <= '\u9fff' or char in '-0123456789' for char in migrated)

    custom = 'B' * 32
    password_file.write_text(custom, encoding='utf-8')
    main.ensure_admin_passphrase()
    assert password_file.read_text(encoding='utf-8') == custom


def test_wechat_text_callback_validates_signature_and_uses_document_qa(monkeypatch, tmp_path):
    client, factory, engine = client_factory(monkeypatch, tmp_path)
    token = 'test-wechat-token'
    monkeypatch.setattr(main, 'WECHAT_TOKEN', token)
    timestamp_value, nonce, echo = '123456', 'nonce-abc', 'verified'
    signature = hashlib.sha1(''.join(sorted((token, timestamp_value, nonce))).encode()).hexdigest()
    try:
        verify = client.get('/api/wechat/callback', params={
            'signature': signature, 'timestamp': timestamp_value, 'nonce': nonce,
            'echostr': echo,
        })
        assert verify.status_code == 200 and verify.text == echo
        monkeypatch.setattr(main, 'answer_documents', lambda session, question: {
            'answer': f'答复：{question}',
        })
        body = (
            '<xml><ToUserName>gh_account</ToUserName><FromUserName>student</FromUserName>'
            '<MsgType>text</MsgType><Content>如何办理休学？</Content></xml>'
        )
        response = client.post(
            '/api/wechat/callback',
            params={'signature': signature, 'timestamp': timestamp_value, 'nonce': nonce},
            content=body,
            headers={'Content-Type': 'application/xml'},
        )
        assert response.status_code == 200
        root = ET.fromstring(response.content)
        assert root.findtext('ToUserName') == 'student'
        assert root.findtext('FromUserName') == 'gh_account'
        assert root.findtext('Content') == '答复：如何办理休学？'
    finally:
        app.dependency_overrides.clear()
        engine.dispose()
