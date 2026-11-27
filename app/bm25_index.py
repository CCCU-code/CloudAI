"""Persistent BM25 keyword index backed by SQLite FTS5.

The index is a rebuildable derived artifact. Business data remains the source
of truth, and every candidate is re-read from the database before it can become
answer evidence.
"""
import hashlib
import json
import re
import sqlite3
import threading
import uuid
from collections import Counter
from pathlib import Path

from .model_gate import FileMutex
from .semantic_index import SourceChunk, atomic_json, inside, now, replace_path, sha_file
from .source_scope import eligibility


SCHEMA = 1
TOKENIZER = 'cjk-bigram-title-v1'
GENERATION_NAME = re.compile(r'^gen-[0-9a-f]{32}$')
QUERY_STOP_TERMS = frozenset({
    '什么', '怎么', '如何', '哪些', '哪个', '哪里', '多少', '是否', '可以',
    '请问', '告诉', '一下', '相关', '规定', '学校', '我校', '学生', '需要',
})


def normalized_text(value):
    if not isinstance(value, str):
        return ''
    return re.sub(r'\s+', ' ', value.lower()).strip()


def lexical_tokens(value):
    """Return CJK bigrams plus Latin/number terms in document order."""
    text = normalized_text(value)
    tokens = []
    for match in re.finditer(r'[a-z0-9]+|[\u3400-\u9fff]+', text):
        part = match.group(0)
        if part.isascii():
            if len(part) > 1 or part.isdigit():
                tokens.append(part)
            continue
        if len(part) == 1:
            tokens.append(part)
            continue
        tokens.extend(part[index:index + 2] for index in range(len(part) - 1))
        # Exact short terms help titles, codes and abbreviations. Long full
        # sequences are not emitted because they would dominate the index.
        if len(part) <= 8:
            tokens.append(part)
    return tokens


def query_tokens(value, *, limit=32):
    seen, result = set(), []
    for token in lexical_tokens(value):
        if token in QUERY_STOP_TERMS or token in seen:
            continue
        seen.add(token)
        result.append(token)
        if len(result) == limit:
            break
    return result


def fts_query(tokens):
    if not tokens:
        return ''
    escaped = []
    for token in tokens:
        token = re.sub(r'[^a-z0-9\u3400-\u9fff]', '', str(token).lower())
        if token:
            escaped.append('"' + token + '"')
    return ' OR '.join(escaped)


class Bm25IndexBuilder:
    """Rebuild a new immutable generation, then atomically publish it."""

    def __init__(self, root):
        self.root = Path(root).resolve()
        self.lock = FileMutex(inside(self.root, 'builder.lock'), timeout=0)

    def __enter__(self):
        self.lock.acquire()
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            return self
        except BaseException:
            self.lock.release()
            raise

    def __exit__(self, *_):
        self.lock.release()

    def rebuild(self, sources, metadata_by_id, *, keep_generations=2):
        if type(keep_generations) is not int or keep_generations < 1:
            raise ValueError('At least one BM25 generation must be retained.')
        name = 'gen-' + uuid.uuid4().hex
        stage = inside(self.root, '.staging-' + uuid.uuid4().hex)
        stage.mkdir()
        database = stage / 'index.sqlite3'
        connection = sqlite3.connect(database)
        counts, seen, inventory = Counter(), set(), hashlib.sha256()
        try:
            connection.execute('PRAGMA journal_mode=OFF')
            connection.execute('PRAGMA synchronous=OFF')
            connection.executescript('''
                CREATE TABLE chunks (
                    chunk_id TEXT PRIMARY KEY,
                    document_id TEXT NOT NULL,
                    source_sha256 TEXT NOT NULL,
                    title_sha256 TEXT NOT NULL,
                    text_sha256 TEXT NOT NULL
                );
                CREATE VIRTUAL TABLE chunks_fts USING fts5(
                    chunk_id UNINDEXED,
                    document_id UNINDEXED,
                    title_tokens,
                    text_tokens,
                    tokenize='unicode61 remove_diacritics 0'
                );
            ''')
            for source in sources:
                if not isinstance(source, SourceChunk):
                    raise ValueError('BM25 inventory requires SourceChunk values.')
                if source.chunk_id in seen:
                    raise ValueError('Duplicate chunk ID in the current inventory.')
                seen.add(source.chunk_id)
                decision = eligibility(source.document_id, metadata_by_id)
                metadata = metadata_by_id.get(source.document_id, {})
                if not decision['eligible']:
                    counts['excluded'] += 1
                    continue
                if (metadata.get('sha256') != source.source_sha256
                        or metadata.get('title') != (source.document_title or source.title)):
                    raise ValueError('Source metadata changed within the inventory snapshot.')
                title_tokens = ' '.join(lexical_tokens(source.title))
                text_tokens = ' '.join(lexical_tokens(source.text))
                if not title_tokens and not text_tokens:
                    counts['empty'] += 1
                    continue
                connection.execute('INSERT INTO chunks VALUES (?,?,?,?,?)',
                                   (source.chunk_id, source.document_id, source.source_sha256,
                                    hashlib.sha256(source.title.encode('utf-8')).hexdigest(),
                                    hashlib.sha256(source.text.encode('utf-8')).hexdigest()))
                connection.execute('INSERT INTO chunks_fts VALUES (?,?,?,?)',
                                   (source.chunk_id, source.document_id, title_tokens, text_tokens))
                for value in (source.chunk_id.encode('utf-8'), b'\0',
                              source.source_sha256.encode('ascii'), b'\0'):
                    inventory.update(value)
                counts['indexed'] += 1
            connection.commit()
            integrity = connection.execute('PRAGMA integrity_check').fetchone()[0]
            if integrity != 'ok':
                raise ValueError('BM25 index integrity check failed.')
            connection.close()
            connection = None
            manifest = {
                'schema': SCHEMA,
                'generation': name,
                'created_at': now(),
                'tokenizer': TOKENIZER,
                'rows': counts['indexed'],
                'inventory_sha256': inventory.hexdigest(),
                'database_sha256': sha_file(database),
            }
            atomic_json(stage / 'manifest.json', manifest)
            replace_path(stage, inside(self.root, name))
            atomic_json(inside(self.root, 'current.json'),
                        {'schema': SCHEMA, 'generation': name})
        finally:
            if connection is not None:
                connection.close()
            if stage.exists():
                for path in stage.iterdir():
                    path.unlink(missing_ok=True)
                stage.rmdir()
        result = dict(counts)
        result.update(published=True, generation=name)
        result['generations_deleted'] = self._collect(keep_generations)
        return result

    def _collect(self, keep):
        pointer = json.loads(inside(self.root, 'current.json').read_text(encoding='utf-8'))
        current = pointer.get('generation')
        if not isinstance(current, str) or not GENERATION_NAME.fullmatch(current):
            raise ValueError('Invalid BM25 generation pointer.')
        directories = sorted(
            (path for path in self.root.iterdir()
             if GENERATION_NAME.fullmatch(path.name) and path.is_dir() and not path.is_symlink()),
            key=lambda path: path.stat().st_mtime_ns, reverse=True)
        retained = {path.name for path in directories[:keep]} | {current}
        deleted = []
        for directory in directories:
            if directory.name in retained:
                continue
            try:
                inside(self.root, directory.name, 'manifest.json').unlink()
                inside(self.root, directory.name, 'index.sqlite3').unlink()
                directory.rmdir()
                deleted.append(directory.name)
            except OSError:
                # A live Windows reader may keep the generation open.
                pass
        return deleted


class Bm25IndexReader:
    """Read-only FTS5 reader that refreshes after a generation swap."""

    def __init__(self, root):
        self.root = Path(root).resolve()
        self._lock = threading.RLock()
        self._connection = None
        self._generation = None
        self._manifest = None

    def close(self):
        with self._lock:
            if self._connection is not None:
                self._connection.close()
            self._connection = None
            self._generation = None
            self._manifest = None

    def _refresh(self):
        pointer = json.loads(inside(self.root, 'current.json').read_text(encoding='utf-8'))
        generation = pointer.get('generation') if isinstance(pointer, dict) else None
        if self._connection is not None and generation == self._generation:
            return
        if not isinstance(generation, str) or not GENERATION_NAME.fullmatch(generation):
            raise ValueError('Invalid BM25 generation pointer.')
        directory = inside(self.root, generation)
        manifest = json.loads(inside(self.root, generation, 'manifest.json').read_text(encoding='utf-8'))
        if (not isinstance(manifest, dict) or manifest.get('schema') != SCHEMA
                or manifest.get('generation') != generation or manifest.get('tokenizer') != TOKENIZER
                or type(manifest.get('rows')) is not int or manifest['rows'] < 0):
            raise ValueError('Invalid BM25 generation manifest.')
        # The cached reader is shared by FastAPI's worker threads. Its RLock
        # serializes access, so disable SQLite's creator-thread restriction.
        connection = sqlite3.connect((directory / 'index.sqlite3').as_uri() + '?mode=ro',
                                     uri=True, check_same_thread=False)
        connection.row_factory = sqlite3.Row
        count = connection.execute('SELECT count(*) FROM chunks').fetchone()[0]
        if count != manifest['rows']:
            connection.close()
            raise ValueError('BM25 index row count mismatch.')
        if self._connection is not None:
            self._connection.close()
        self._connection, self._generation, self._manifest = connection, generation, manifest

    def describe(self):
        with self._lock:
            self._refresh()
            return {'generation': self._generation, 'rows': self._manifest['rows'],
                    'tokenizer': self._manifest['tokenizer'],
                    'created_at': self._manifest['created_at']}

    def search(self, tokens, *, limit=60):
        if type(limit) is not int or not 1 <= limit <= 500:
            raise ValueError('BM25 limit must be between 1 and 500.')
        query = fts_query(tokens)
        if not query:
            return []
        with self._lock:
            self._refresh()
            rows = self._connection.execute('''
                SELECT f.chunk_id, f.document_id, c.source_sha256, c.title_sha256, c.text_sha256,
                       -bm25(chunks_fts, 0.0, 0.0, 4.0, 1.0) AS score
                FROM chunks_fts f
                JOIN chunks c ON c.chunk_id = f.chunk_id
                WHERE chunks_fts MATCH ?
                ORDER BY score DESC, f.chunk_id
                LIMIT ?
            ''', (query, limit)).fetchall()
            return [dict(row) for row in rows]





