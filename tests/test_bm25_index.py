import hashlib
from concurrent.futures import ThreadPoolExecutor

from app.bm25_index import Bm25IndexBuilder, Bm25IndexReader, query_tokens
from app.semantic_index import SourceChunk


def metadata(ident, title, *, visibility='public', status='published'):
    return {'id': ident, 'title': title, 'sha256': hashlib.sha256(ident.encode()).hexdigest(),
            'visibility': visibility, 'status': status, 'kind': 'policy', 'parent_id': None,
            'published_at': '2026-09-01'}


def source(ident, title, text):
    return SourceChunk('chunk-' + ident, ident, metadata(ident, title)['sha256'], title, text)


def test_cjk_bm25_ranks_exact_policy_above_keyword_noise(tmp_path):
    exact = source('award', '国家奖学金评审实施细则', '申请国家奖学金须提交成绩排名和证明材料。')
    noise = source('activity', '学生活动通知', '本周活动材料领取时间为周五。')
    hidden = source('private', '国家奖学金内部名单', '申请国家奖学金的学生名单。')
    data = {exact.document_id: metadata(exact.document_id, exact.title),
            noise.document_id: metadata(noise.document_id, noise.title),
            hidden.document_id: metadata(hidden.document_id, hidden.title, visibility='private')}
    with Bm25IndexBuilder(tmp_path / 'index') as builder:
        result = builder.rebuild([exact, noise, hidden], data)
    assert result['indexed'] == 2 and result['excluded'] == 1
    reader = Bm25IndexReader(tmp_path / 'index')
    try:
        matches = reader.search(query_tokens('国家奖学金申请条件'), limit=10)
        assert matches[0]['chunk_id'] == exact.chunk_id
        assert hidden.chunk_id not in {row['chunk_id'] for row in matches}
        assert matches[0]['score'] > 0
    finally:
        reader.close()


def test_text_hash_detects_candidate_change_without_source_sha_change(tmp_path):
    item = source('one', '材料办理通知', '日常提供纸制材料。')
    with Bm25IndexBuilder(tmp_path / 'index') as builder:
        builder.rebuild([item], {item.document_id: metadata(item.document_id, item.title)})
    reader = Bm25IndexReader(tmp_path / 'index')
    try:
        match = reader.search(query_tokens('纸制材料'), limit=1)[0]
        assert match['text_sha256'] == hashlib.sha256(item.text.encode('utf-8')).hexdigest()
        assert match['text_sha256'] != hashlib.sha256('改变后的正文'.encode('utf-8')).hexdigest()
    finally:
        reader.close()


def test_cached_reader_can_serve_multiple_fastapi_worker_threads(tmp_path):
    item = source('threaded', '国家奖学金评审实施细则', '申请须提交成绩排名和证明材料。')
    with Bm25IndexBuilder(tmp_path / 'index') as builder:
        builder.rebuild([item], {item.document_id: metadata(item.document_id, item.title)})
    reader = Bm25IndexReader(tmp_path / 'index')
    try:
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(
                lambda _: reader.search(query_tokens('国家奖学金申请'), limit=5),
                range(12),
            ))
        assert all(rows and rows[0]['chunk_id'] == item.chunk_id for rows in results)
    finally:
        reader.close()


def test_bm25_is_corpus_wide_and_not_bound_to_specific_documents(tmp_path):
    topics = [
        ('exam', '考试安排', '本学期期末考试安排在第十周进行。'),
        ('library', '图书馆开放', '图书馆节假日开放时间另行通知。'),
        ('dorm', '宿舍维修', '宿舍水电维修可通过线上平台报修。'),
        ('scholarship', '奖学金评审', '国家奖学金申请须提交成绩排名和证明材料。'),
        ('network', '校园网络', '校园网账号可通过服务大厅重置密码。'),
    ]
    sources, data = [], {}
    for index in range(80):
        key, title, body = topics[index % len(topics)]
        ident = f'doc-{index:03d}'
        item = SourceChunk('chunk-' + ident, ident, metadata(ident, f'{title}{index}')['sha256'],
                           f'{title}{index}', body)
        sources.append(item)
        data[ident] = metadata(ident, item.title)
    with Bm25IndexBuilder(tmp_path / 'index') as builder:
        assert builder.rebuild(sources, data)['indexed'] == 80
    reader = Bm25IndexReader(tmp_path / 'index')
    try:
        matches = reader.search(query_tokens('国家奖学金需要哪些证明材料'), limit=10)
        assert matches
        top_id = matches[0]['document_id']
        assert data[top_id]['title'].startswith('奖学金评审')
    finally:
        reader.close()
