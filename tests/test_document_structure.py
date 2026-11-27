from app import ingest
from app.db import Base, Chunk, ChunkContext, Document, DocumentSection
from app.document_structure import (
    PageLine, Section, StructuredBlock, _replacement_count, _split_windows,
    parse_toc, toc_page_offset,
)
from app.semantic_sources import document_metadata, source_chunks
from sqlalchemy import create_engine
from sqlalchemy.orm import Session


def page(number, *texts):
    return [PageLine(number, text, index * 20, 10, 0) for index, text in enumerate(texts, 1)]


def test_toc_parser_handles_wrapped_titles_and_computes_physical_offset():
    records = [
        page(1, '中华人民共和国教育部令第41号 .....................', '1',
             '教育部关于印发《国家学生体质健康标准》的',
             '通知.................................18',
             '广东金融学院学生管理规定 .............42'),
        page(2, '附件'),
        page(3, '中华人民共和国教育部令第41号', '第一章 总则'),
        page(4, '广东金融学院学生管理规定', '第一章 总则'),
    ]
    entries, toc_pages = parse_toc(records)
    assert toc_pages == {1}
    assert entries == [('中华人民共和国教育部令第41号', 1),
                       ('教育部关于印发《国家学生体质健康标准》的 通知', 18),
                       ('广东金融学院学生管理规定', 42)]
    assert toc_page_offset(records, entries, toc_pages) == 2


def test_overlap_windows_keep_context_at_both_edges():
    text = '第一段。' * 80 + '关键条件。' + '最后一段。' * 80
    windows = _split_windows(text, target=300, overlap=80)
    assert len(windows) >= 3
    assert all(windows[index][0] < windows[index - 1][1]
               for index in range(1, len(windows)))
    assert all(before == 80 for _, _, before, _ in windows[1:])
    assert all(after == 80 for _, _, _, after in windows[:-1])


def test_admin_ingest_persists_section_tree_and_separates_title_from_body(tmp_path, monkeypatch):
    engine = create_engine('sqlite:///' + str(tmp_path / 'business.db'))
    Base.metadata.create_all(engine)
    monkeypatch.setattr(ingest, 'DATA', tmp_path)
    (tmp_path / 'raw').mkdir()
    root = Section('示范管理办法', '示范管理办法', None, 0, 1, 2, 0)
    chapter = Section('第一章 总则', '示范管理办法 > 第一章 总则', root.path, 1, 1, 2, 1)
    article = Section('第一条 适用范围', '示范管理办法 > 第一章 总则 > 第一条 适用范围',
                      chapter.path, 2, 1, 1, 2)
    blocks = [
        StructuredBlock('第 1 页 / 第一条 / 窗口 1', '本办法适用于全体在校学生。',
                        article.path, article.title, 1, 1, 0, 0, 0),
        StructuredBlock('第 2 页 / 第一条 / 窗口 2', '申请材料须提交原件。',
                        article.path, article.title, 2, 2, 1, 80, 0),
    ]
    structure = {'sections': [root, chapter, article], 'blocks': blocks, 'warnings': []}
    monkeypatch.setattr(ingest, 'parse_with_structure', lambda *args, **kwargs: (
        None, None, None, blocks, [], [], structure))
    with Session(engine) as session:
        doc, duplicate = ingest.ingest_bytes(
            session, b'%PDF-fixture', '示范管理办法.pdf', visibility='public',
            kind='policy', embed=False, auto_publish=True)
        assert not duplicate and doc.status == 'published'
        chunks = session.query(Chunk).filter_by(document_id=doc.id).all()
        assert [chunk.text for chunk in chunks] == ['本办法适用于全体在校学生。', '申请材料须提交原件。']
        assert all('第一条' not in chunk.text for chunk in chunks)
        sections = session.query(DocumentSection).filter_by(document_id=doc.id).order_by(
            DocumentSection.ordinal).all()
        assert [section.level for section in sections] == [0, 1, 2]
        assert sections[2].path == article.path
        contexts = session.query(ChunkContext).order_by(ChunkContext.chunk_id).all()
        assert len(contexts) == 2
        assert all(context.section_path == article.path for context in contexts)
        indexed = list(source_chunks(session.connection(), kinds=('policy',)))
        created = [item for item in indexed if item.document_id == doc.id]
        assert len(created) == 2
        assert all(article.path in item.title for item in created)
        assert all('第一条' not in item.text for item in created)
    engine.dispose()

def test_long_comma_separated_clause_is_not_treated_as_chapter_heading():
    from app.document_structure import _heading
    line = PageLine(1, '一、二等奖，参加省级艺术展演获得一等奖；艺术类学生获得国家级奖项。', 100, 10, 0)
    assert _heading(line, 10, []) is None


def test_pdf_text_quality_detects_unicode_replacement_characters():
    records = [page(1, '正常文字'), page(2, '乱码\ufffd')]
    assert _replacement_count(records) == 1
