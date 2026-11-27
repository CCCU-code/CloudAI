"""Hybrid public retrieval: rules, BM25, vectors and model reranking.

Source permissions remain in the business database. Every derived-index match is
re-read and hash-checked before it can enter the evidence list.
"""
import hashlib
import logging
import math
import re
from functools import lru_cache

import httpx
from sqlalchemy import func, select

from . import config
from .bm25_index import Bm25IndexReader, query_tokens
from .db import Chunk, ChunkContext, Document
from .model_gate import model_deferred_notice
from .semantic_index import SemanticIndexReader, reciprocal_rank_fusion
from .semantic_ollama import OllamaCpuEmbedder, model_digest
from .semantic_sources import document_metadata, fetch_current_chunks
from .source_scope import eligibility


@lru_cache(maxsize=1)
def index_reader(root):
    return SemanticIndexReader(root)


@lru_cache(maxsize=1)
def bm25_reader(root):
    return Bm25IndexReader(root)


def _subject_allowed(question, title, text):
    student = '学生' in question
    staff = bool(re.search(r'教职工|教师|老师', question))
    if student == staff:
        return True
    subject_text = title + '\n' + text
    required = r'学生' if student else r'教职工|教师|老师'
    opposite = r'教职工|教师|老师' if student else r'学生'
    return bool(re.search(required, subject_text)) and not re.search(opposite, subject_text)


def _section_contexts(session, chunk_ids):
    if not chunk_ids:
        return {}
    return {row.chunk_id: row.section_path for row in session.execute(
        select(ChunkContext.chunk_id, ChunkContext.section_path).where(
            ChunkContext.chunk_id.in_(chunk_ids))) if row.section_path}


def current_semantic_rows(session, matches, question):
    """Adapt fresh indexed chunks to the existing citation contract."""
    from .campus_qa import revalidate_sources
    if not matches:
        return []
    ids = {row['document_id'] for row in matches}
    docs = {row.id: row for row in session.execute(select(
        Document.id, Document.title, Document.source_url, Document.published_at,
        Document.version, Document.status, Document.warnings, Document.sha256
    ).where(Document.id.in_(ids)))}
    evidence = []
    contexts = _section_contexts(session, [match['chunk_id'] for match in matches])
    for match in matches:
        doc = docs.get(match['document_id'])
        score = match.get('score')
        if (doc is None or not isinstance(score, (int, float)) or not math.isfinite(score)
                or score < .55 or doc.sha256 != match['source_sha256']):
            continue
        if not _subject_allowed(question, doc.title, match['text']):
            continue
        evidence.append({'id': match['chunk_id'], 'chunk_id': match['chunk_id'],
            'document_id': doc.id, 'title': doc.title, 'url': doc.source_url,
            'text': match['text'], 'quote': match['text'],
            'context': contexts.get(match['chunk_id'], ''),
            'location': match.get('location'), 'score': score,
            'published_at': doc.published_at, 'version': doc.version,
            'status': doc.status, 'warnings': doc.warnings or [], 'sha256': doc.sha256,
            'identity_score': 0, 'retrieval_method': 'semantic_pilot'})
    fresh = revalidate_sources(session, evidence)
    return [{key: value for key, value in row.items() if key != 'quote'} for row in fresh]


def current_bm25_rows(session, matches, question, document_ids=None):
    """Turn FTS matches into fresh, permission-checked evidence rows."""
    from .campus_qa import requested_years, revalidate_sources
    if not matches:
        return []
    metadata = document_metadata(session)
    ids = {row['document_id'] for row in matches}
    docs = {row.id: row for row in session.execute(select(
        Document.id, Document.title, Document.source_url, Document.published_at,
        Document.version, Document.status, Document.warnings, Document.sha256
    ).where(Document.id.in_(ids)))}
    chunks = fetch_current_chunks(session, [row['chunk_id'] for row in matches])
    contexts = _section_contexts(session, [row['chunk_id'] for row in matches])
    years = requested_years(question)
    evidence = []
    for match in matches:
        doc = docs.get(match['document_id'])
        chunk = chunks.get(match['chunk_id'])
        if doc is None or chunk is None or chunk.get('document_id') != doc.id:
            continue
        if document_ids is not None and doc.id not in document_ids:
            continue
        decision = eligibility(doc.id, metadata)
        if not decision['eligible'] or metadata[doc.id].get('kind') not in ('knowledge', 'policy', 'notice'):
            continue
        if years and not years.intersection(decision['effective_years']):
            continue
        text = chunk.get('text')
        section_path = contexts.get(match['chunk_id'], '')
        indexed_title = doc.title + ('\n' + section_path if section_path else '')
        if (not isinstance(text, str) or doc.sha256 != match.get('source_sha256')
                or hashlib.sha256(indexed_title.encode('utf-8')).hexdigest() != match.get('title_sha256')
                or hashlib.sha256(text.encode('utf-8')).hexdigest() != match.get('text_sha256')):
            continue
        if not _subject_allowed(question, doc.title, text):
            continue
        evidence.append({'id': match['chunk_id'], 'chunk_id': match['chunk_id'],
            'document_id': doc.id, 'title': doc.title, 'url': doc.source_url,
            'text': text, 'quote': text, 'context': section_path,
            'location': chunk.get('location'),
            'score': float(match.get('score') or 0), 'bm25_score': float(match.get('score') or 0),
            'published_at': doc.published_at, 'version': doc.version,
            'status': doc.status, 'warnings': doc.warnings or [], 'sha256': doc.sha256,
            'identity_score': 0, 'retrieval_method': 'bm25'})
    fresh = revalidate_sources(session, evidence)
    return [{key: value for key, value in row.items() if key != 'quote'} for row in fresh]


def bm25_candidates(session, question, limit, document_ids=None, *, reader=None):
    if not config.BM25_SEARCH_ENABLED:
        return [], ''
    try:
        from .rag import query_terms_for_retrieval
        reader = reader or bm25_reader(str(config.DATA / 'bm25-index'))
        description = reader.describe()
        if not description['rows']:
            logging.getLogger(__name__).warning('BM25 index has no rows')
            return [], ''
        expanded = question + ' ' + ' '.join(sorted(query_terms_for_retrieval(question)))
        matches = reader.search(query_tokens(expanded), limit=max(limit * 5, 60))
        return current_bm25_rows(session, matches, question, document_ids), ''
    except Exception as error:
        logging.getLogger(__name__).warning(
            'BM25 retrieval unavailable (%s)', type(error).__name__)
        return [], ''


def semantic_candidates(session, question, limit, document_ids=None, *, reader=None,
                        embedder=None, digest_provider=None, allow_inference=True,
                        enabled=None):
    from .campus_qa import requested_years
    enabled = config.SEMANTIC_SEARCH_ENABLED if enabled is None else enabled
    if not enabled or not allow_inference or session is None:
        return [], []
    warnings = []
    try:
        reader = reader or index_reader(str(config.DATA / 'semantic-index'))
        description = reader.describe()
        source_count = session.scalar(select(func.count(Chunk.id)).join(
            Document, Chunk.document_id == Document.id
        ).where(
            Document.visibility == 'public',
            Document.status.in_(('pending_review', 'published')),
            Document.kind.in_(('knowledge', 'policy', 'notice')),
        )) or 0
        if description['rows'] < source_count:
            logging.getLogger(__name__).info(
                'Semantic index coverage: %s/%s chunks',
                description['rows'], source_count)
        if not description['rows']:
            logging.getLogger(__name__).warning('Semantic index has no rows')
            return [], []
        if digest_provider is None:
            with httpx.Client(timeout=5, trust_env=False) as client:
                digest = model_digest(client, config.OLLAMA, config.EMBED_MODEL)
        else:
            digest = digest_provider()
        if digest != description['model_digest']:
            logging.getLogger(__name__).warning('Semantic index model digest mismatch')
            return [], []
        embedder = embedder or OllamaCpuEmbedder(config.OLLAMA, config.EMBED_MODEL, digest)
        vector = embedder(['Instruct: 检索回答校园问题的公开通知条款\nQuery: ' + question])[0]
        metadata = document_metadata(session)
        result = reader.search(vector, model_digest=digest, metadata_by_id=metadata,
            fetch_chunks=lambda ids: fetch_current_chunks(session, ids),
            allowed_document_ids=set(document_ids) if document_ids is not None else None,
            kinds=('knowledge', 'policy', 'notice'), years=requested_years(question) or None,
            limit=max(limit * 2, 12), max_candidates=256)
        if not result['available']:
            logging.getLogger(__name__).warning('Semantic index reader unavailable')
            return [], []
        return current_semantic_rows(session, result['matches'], question), []
    except Exception as error:
        logging.getLogger(__name__).warning(
            'Semantic retrieval unavailable (%s)', type(error).__name__)
        return [], []


def _fusion_rows(lexical, bm25, semantic):
    rankings = [
        ('rules', [{**row, 'chunk_id': row['id']} for row in lexical]),
        ('bm25', [{**row, 'chunk_id': row['id']} for row in bm25]),
        ('vector', [{**row, 'chunk_id': row['id']} for row in semantic]),
    ]
    sources = {}
    for label, rows in rankings:
        for row in rows:
            sources.setdefault(row['id'], [])
            if label not in sources[row['id']]:
                sources[row['id']].append(label)
    fused = reciprocal_rank_fusion([rows for _, rows in rankings],
                                   limit=max(len(lexical) + len(bm25) + len(semantic), 12))
    return [{**row, 'retrieval_sources': sources.get(row['id'], [])} for row in fused]


def retrieve_public(session, question, limit=6, document_ids=None, *,
                    allow_inference=True, enabled=None, reader=None,
                    embedder=None, digest_provider=None, bm25=None,
                    reranker=None):
    from .campus_qa import campus_retrieve
    if document_ids is not None and not document_ids:
        return [], []
    candidate_limit = max(limit * 4, 24)
    lexical = campus_retrieve(session, question, limit=candidate_limit,
                              document_ids=document_ids)
    warnings = []
    try:
        from .image_row_index import retrieve_image_rows
        image_rows = retrieve_image_rows(session, question, lexical, document_ids, limit)
        if image_rows:
            lexical = (image_rows + lexical)[:candidate_limit]
    except Exception:
        warnings.append('图片行核验索引暂不可用，已使用独立原文片段；不能推定跨框关系。')
    try:
        from .table_index import retrieve_tables
        tables = retrieve_tables(session, question, document_ids=document_ids, limit=limit)
        if tables:
            lexical = (tables + lexical)[:candidate_limit]
            warnings.append('仅按完整编号检索已核验表格行；表格索引覆盖不完整，不能据此列出全部项目。')
    except Exception:
        warnings.append('表格索引暂不可用，已使用正文检索。')

    bm25_rows, bm25_warning = bm25_candidates(
        session, question, candidate_limit, document_ids, reader=bm25)
    if bm25_warning:
        warnings.append(bm25_warning)
    semantic_rows, semantic_warnings = semantic_candidates(
        session, question, candidate_limit, document_ids, reader=reader,
        embedder=embedder, digest_provider=digest_provider,
        allow_inference=allow_inference, enabled=enabled)
    warnings.extend(semantic_warnings)

    fused = _fusion_rows(lexical, bm25_rows, semantic_rows)
    if allow_inference and config.RERANK_ENABLED and len(fused) > 1:
        try:
            if reranker is None:
                from .reranker import rerank as reranker
            fused, _ = reranker(question, fused)
        except Exception as error:
            notice = model_deferred_notice(error)
            warnings.append(notice or '重排模型暂不可用，已按混合召回排序。')

    combined, seen_ids, seen_text = [], set(), set()
    for row in fused:
        identity = row['id']
        text = re.sub(r'\s+', '', row.get('text', ''))
        if identity in seen_ids or text in seen_text:
            continue
        combined.append(row)
        seen_ids.add(identity)
        seen_text.add(text)
        if len(combined) == limit:
            break
    # The rules path carries domain-specific comparison and identity evidence.
    # Keep its top candidates only when the reranker would otherwise omit them.
    for row in lexical[:2]:
        if len(combined) == limit:
            break
        if row['id'] not in seen_ids:
            combined.append({**row, 'retrieval_sources': ['rules']})
            seen_ids.add(row['id'])
    if session is not None and combined:
        from .campus_qa import revalidate_sources
        checkable = [{**row, 'quote': row.get('quote') or row.get('text', '')}
                     for row in combined]
        fresh_ids = {row['id'] for row in revalidate_sources(session, checkable)}
        combined = [row for row in combined if row['id'] in fresh_ids]
    return combined, list(dict.fromkeys(warnings))

