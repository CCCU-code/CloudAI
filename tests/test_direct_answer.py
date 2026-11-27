import json
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from app import direct_answer
from app.db import Base, Chunk, Document
from app.ingest import parse, preferred_document_title, uid
from tests.test_pdf_tables import table_pdf


def factory():
    engine = create_engine('sqlite://')
    Base.metadata.create_all(engine)
    return sessionmaker(engine, expire_on_commit=False)


def add_document(session):
    doc = Document(id=uid(), title='2024级学生体测安排表', sha256='a' * 64,
                   raw_name='x.pdf', mime='.pdf', visibility='public',
                   status='published', kind='policy')
    chunk = Chunk(id=uid(), document_id=doc.id,
                  text='10月24日财经与新媒体学院上午8:20—11:30；10月25日法学院上午8:20—11:30。',
                  location='第 1 页 / 表 1 / 行 2')
    session.add_all([doc, chunk])
    session.commit()
    return doc, chunk


def test_pdf_title_uses_filename_when_first_page_is_toc_or_cover_header():
    assert preferred_document_title(
        '2026版学生手册修订版（含目录）.pdf',
        '中华人民共和国教育部令第41号 .................................................',
    ) == '2026版学生手册修订版（含目录）'
    assert preferred_document_title(
        '粤金院〔2018〕59号关于印发学分认定办法的通知.pdf',
        '广 东 金 融 学 院 文 件',
    ) == '粤金院〔2018〕59号关于印发学分认定办法的通知'


def test_pdf_parse_adds_whole_page_and_structured_table_rows():
    title, _, _, blocks, warnings, _ = parse(table_pdf(), '.pdf')
    assert title == 'ID Type'
    assert warnings == []
    assert any('/ 全文 /' in location for location, _ in blocks)
    assert any('ID=A01' in text and 'Type=Innovation' in text for _, text in blocks)


def test_direct_answer_uses_uploaded_documents_and_model_schema(monkeypatch):
    with factory()() as session:
        doc, chunk = add_document(session)
        captured = {}

        def fake_generate(messages, response_schema=None):
            captured['messages'] = messages
            captured['schema'] = response_schema
            return {'message': {'content': json.dumps({
                'answer': '根据提供的资料，财经与新媒体学院在10月24日上午8:20—11:30体测 [1]。',
                'used_sources': [1],
            }, ensure_ascii=False)},
                'model': 'fixture', 'done_reason': 'stop',
                'prompt_eval_count': 100, 'eval_count': 20}

        monkeypatch.setattr(direct_answer, 'generate', fake_generate)
        result = direct_answer.answer_documents(session, '财经与新媒体学院什么时候体测？')
        assert result['mode'] == 'direct_model_answer'
        assert result['answer'].startswith('财经与新媒体学院')
        assert '[1]' not in result['answer']
        assert result['document_ids'] == [doc.id]
        assert result['sources'][0]['id'] == chunk.id
        assert result['explanation'][0]['ids'] == [chunk.id]
        assert captured['schema']['required'] == ['answer', 'used_sources']
        payload = json.loads(captured['messages'][-1]['content'])
        assert payload['documents']



def test_docx_parser_pairs_table_headers_with_each_value():
    from io import BytesIO
    from docx import Document as WordDocument
    word = WordDocument()
    word.add_paragraph('广州校区2024级学生体测安排表')
    table = word.add_table(rows=2, cols=3)
    values = [['日期', '学院', '时间'], ['10月24日', '财经与新媒体学院', '8:20—11:30']]
    for row, cells in zip(table.rows, values):
        for cell, value in zip(row.cells, cells):
            cell.text = value
    payload = BytesIO()
    word.save(payload)

    title, _, _, blocks, warnings, _ = parse(payload.getvalue(), '.docx')
    assert title == '广州校区2024级学生体测安排表'
    assert warnings == []
    table_rows = [text for location, text in blocks if 'Word 表' in location]
    assert table_rows
    assert '日期=10月24日' in table_rows[0]
    assert '学院=财经与新媒体学院' in table_rows[0]
    assert '时间=8:20—11:30' in table_rows[0]



def text_pdf():
    from io import BytesIO
    from pypdf import PdfWriter
    from pypdf.generic import DictionaryObject, NameObject, DecodedStreamObject
    writer = PdfWriter()
    page = writer.add_blank_page(width=612, height=792)
    font = DictionaryObject({NameObject('/Type'): NameObject('/Font'),
                             NameObject('/Subtype'): NameObject('/Type1'),
                             NameObject('/BaseFont'): NameObject('/Helvetica')})
    page[NameObject('/Resources')] = DictionaryObject({
        NameObject('/Font'): DictionaryObject({NameObject('/F1'): writer._add_object(font)})
    })
    stream = DecodedStreamObject()
    stream.set_data(
        b'BT /F1 12 Tf 36 720 Td (Student leave policy) Tj '
        b'0 -16 Td (Students submit an application to the counselor.) Tj '
        b'0 -16 Td (The counselor approves the request.) Tj '
        b'0 -40 Td (Scholarship policy) Tj '
        b'0 -16 Td (Applications are reviewed each semester.) Tj ET'
    )
    page[NameObject('/Contents')] = writer._add_object(stream)
    output = BytesIO(); writer.write(output); return output.getvalue()


def test_text_pdf_keeps_complete_paragraphs_instead_of_line_fragments():
    _, _, _, blocks, warnings, _ = parse(text_pdf(), '.pdf')
    assert warnings == []
    paragraph_blocks = [(location, text) for location, text in blocks if '/ 段落 ' in location]
    assert len(paragraph_blocks) == 2
    assert 'Students submitan application' in paragraph_blocks[0][1].replace(' ', '') or 'Students submit an application' in paragraph_blocks[0][1]
    assert all('/ 字符 ' not in location for location, _ in paragraph_blocks)



def make_policy_docx(body):
    from io import BytesIO
    from docx import Document as WordDocument
    word = WordDocument()
    word.add_paragraph('学生请假管理办法')
    word.add_paragraph(body)
    output = BytesIO(); word.save(output); return output.getvalue()


def test_same_title_upload_supersedes_previous_policy(tmp_path, monkeypatch):
    import app.ingest as ingest_module
    monkeypatch.setattr(ingest_module, 'DATA', tmp_path)
    (tmp_path / 'raw').mkdir()
    monkeypatch.setattr(ingest_module, 'embeddings',
                        lambda texts: [[0.1, 0.2, 0.3] for _ in texts])
    with factory()() as session:
        first, first_duplicate = ingest_module.ingest_bytes(
            session, make_policy_docx('旧版：请假需提交纸质申请。'),
            '请假办法.docx', visibility='public', kind='policy', auto_publish=True)
        current, current_duplicate = ingest_module.ingest_bytes(
            session, make_policy_docx('新版：请假需在系统提交申请并由辅导员审批。'),
            '请假办法.docx', visibility='public', kind='policy', auto_publish=True)
        assert not first_duplicate and not current_duplicate
        assert first.status == 'superseded'
        assert current.status == 'published' and current.version == 2
        assert current.supersedes == first.id
        assert any('旧版本已自动下线' in warning for warning in current.warnings)



def test_unsupported_numeric_claim_is_not_shown(monkeypatch):
    with factory()() as session:
        doc, chunk = add_document(session)
        source = {'id': chunk.id, 'text': '核准信息变化后应及时办理变更。', 'quote': chunk.text,
                  'context': '', 'location': chunk.location, 'document_id': doc.id,
                  'title': doc.title, 'url': doc.source_url, 'published_at': doc.published_at,
                  'version': doc.version, 'status': doc.status, 'sha256': doc.sha256,
                  'warnings': [], 'keywords': []}
        monkeypatch.setattr(direct_answer, '_retrieve', lambda *args, **kwargs: ([source], []))

        def fake_generate(messages, response_schema=None):
            return {'message': {'content': json.dumps({
                'answer': '核准信息变化后必须在1个月内办理变更 [1]。',
                'used_sources': [1],
            }, ensure_ascii=False)}, 'model': 'fixture'}

        monkeypatch.setattr(direct_answer, 'generate', fake_generate)
        result = direct_answer.answer_documents(session, '核准信息变化后怎么办？')
        assert '1个月' not in result['answer']
        assert result['warnings'] == []


def test_unhelpful_model_retry_falls_back_without_showing_internal_warning(monkeypatch):
    with factory()() as session:
        doc, chunk = add_document(session)
        source = {'id': chunk.id, 'text': chunk.text, 'quote': chunk.text,
                  'context': '', 'location': chunk.location, 'document_id': doc.id,
                  'title': doc.title, 'url': doc.source_url, 'published_at': doc.published_at,
                  'version': doc.version, 'status': doc.status, 'sha256': doc.sha256,
                  'warnings': [], 'keywords': []}
        monkeypatch.setattr(direct_answer, '_retrieve', lambda *args, **kwargs: ([source], []))
        calls = []

        def fake_generate(messages, response_schema=None):
            calls.append(messages)
            return {'message': {'content': json.dumps({
                'answer': '现有知识库没有相关规定。', 'used_sources': [],
            }, ensure_ascii=False)}, 'model': 'fixture'}

        monkeypatch.setattr(direct_answer, 'generate', fake_generate)
        result = direct_answer.answer_documents(session, '体测时间是什么？')
        assert len(calls) == 2
        assert result['answer'].startswith('暂时无法把已检索到的条款整理成准确答复')
        assert result['warnings'] == []


def test_transfer_word_requires_scope_clarification():
    with factory()() as session:
        result = direct_answer.answer_documents(session, '什么情况下不能转学？')
        assert result['mode'] == 'clarification'
        assert '校内转专业' in result['answer']
        assert '跨学校转学' in result['answer']
        assert result['sources'] == []



def test_short_year_is_expanded_for_retrieval():
    assert direct_answer._expand_short_year('024体测安排') == '2024体测安排'
    assert direct_answer._expand_short_year('24级体测安排') == '2024级体测安排'



def test_greeting_does_not_retrieve_documents():
    with factory()() as session:
        add_document(session)
        result = direct_answer.answer_documents(session, '你好')
        assert result['mode'] == 'greeting'
        assert result['sources'] == []
        assert result['document_ids'] == []
        assert not result.get('followup_questions')

