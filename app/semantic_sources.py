"""Selective read-only business DB adapter. Never selects Chunk.vector."""
from contextlib import contextmanager
import sys

from sqlalchemy import inspect, literal, select
from sqlalchemy.exc import OperationalError

from .semantic_index import SourceChunk


@contextmanager
def readonly_connection(engine, *, snapshot=False):
    connection = engine.connect()
    try:
        if snapshot:
            connection = connection.execution_options(isolation_level='REPEATABLE READ' if engine.dialect.name == 'postgresql' else 'SERIALIZABLE')
        with connection.begin():
            if engine.dialect.name == 'postgresql':
                connection.exec_driver_sql('SET TRANSACTION READ ONLY')
            yield connection
    finally:
        connection.close()


def document_metadata(connection):
    from .db import Document
    fields = (Document.id, Document.parent_id, Document.title, Document.sha256,
              Document.status, Document.visibility, Document.kind, Document.published_at)
    from .source_versions import enrich_metadata
    from .config import DATA
    metadata = {row['id']: dict(row) for row in connection.execute(select(*fields)).mappings()}
    return enrich_metadata(metadata, DATA/'source-versions'/'evidence.sqlite3')


def _db_module():
    module = sys.modules.get('app.db')
    if module is None:
        from . import db as module
    return module


def _context_model(connection, module):
    model = getattr(module, 'ChunkContext', None)
    if model is None:
        return None
    try:
        return model if inspect(connection).has_table('chunk_contexts') else None
    except Exception:
        return None


def source_chunks(connection, *, kinds=('knowledge', 'policy', 'notice')):
    module = _db_module()
    Chunk, Document = module.Chunk, module.Document
    ChunkContext = _context_model(connection, module)
    fields = [Chunk.id, Chunk.document_id, Chunk.text, Document.title, Document.sha256]
    base = select(*fields, literal(None).label('section_path')).join(
        Document, Chunk.document_id == Document.id).where(
        Document.visibility == 'public',
        Document.status.in_(('pending_review', 'published')),
        Document.kind.in_(kinds),
    ).order_by(Chunk.id)
    statement = base
    if ChunkContext is not None:
        statement = select(*fields, ChunkContext.section_path).join(
            Document, Chunk.document_id == Document.id,
        ).outerjoin(ChunkContext, ChunkContext.chunk_id == Chunk.id).where(
            Document.visibility == 'public',
            Document.status.in_(('pending_review', 'published')),
            Document.kind.in_(kinds),
        ).order_by(Chunk.id)
    try:
        result = connection.execution_options(stream_results=True).execute(statement).mappings()
    except OperationalError as error:
        if 'chunk_contexts' not in str(error).lower():
            raise
        result = connection.execution_options(stream_results=True).execute(base).mappings()
    for row in result.yield_per(500):
        title = row['title'] or ''
        if row.get('section_path'):
            title += '\n' + row['section_path']
        yield SourceChunk(row['id'], row['document_id'], row['sha256'], title, row['text'],
                          row['title'])


def fetch_current_chunks(connection, chunk_ids):
    module = _db_module()
    Chunk = module.Chunk
    ChunkContext = _context_model(connection, module)
    fields = [Chunk.id, Chunk.document_id, Chunk.text, Chunk.location]
    fallback = select(
        *fields, literal(None).label('section_path'),
        literal(0).label('overlap_before'), literal(0).label('overlap_after'),
    ).where(Chunk.id.in_(chunk_ids))
    statement = fallback
    if ChunkContext is not None:
        statement = select(
            *fields, ChunkContext.section_path, ChunkContext.overlap_before,
            ChunkContext.overlap_after,
        ).outerjoin(ChunkContext, ChunkContext.chunk_id == Chunk.id).where(
            Chunk.id.in_(chunk_ids))
    try:
        rows = connection.execute(statement).mappings()
    except OperationalError as error:
        if 'chunk_contexts' not in str(error).lower():
            raise
        rows = connection.execute(fallback).mappings()
    return {row['id']: dict(row) for row in rows}


def search_current(reader, engine, query_vector, *, model_digest, **scope):
    # PostgreSQL default READ COMMITTED: each candidate SELECT is fresh. The
    # caller still rechecks metadata after answer generation before displaying.
    with readonly_connection(engine) as connection:
        metadata = document_metadata(connection)
        return reader.search(query_vector, model_digest=model_digest, metadata_by_id=metadata,
                             fetch_chunks=lambda ids: fetch_current_chunks(connection, ids), **scope)

