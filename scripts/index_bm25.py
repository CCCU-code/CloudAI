"""Build the persistent BM25/FTS5 retrieval index without model inference."""
import argparse
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def parser():
    result = argparse.ArgumentParser(description=__doc__)
    result.add_argument('--index-root', type=Path)
    result.add_argument('--keep-generations', type=int, default=2)
    return result


def main(argv=None):
    argument_parser = parser()
    args = argument_parser.parse_args(argv)
    if args.keep_generations < 1:
        argument_parser.error('keep-generations must be positive.')
    from app.bm25_index import Bm25IndexBuilder, atomic_json, now
    from app.config import DATA, ROOT
    from app.db import engine
    from app.semantic_sources import document_metadata, readonly_connection, source_chunks

    index_root = (args.index_root or DATA / 'bm25-index').resolve()
    if not index_root.is_relative_to(DATA.resolve()) or index_root == DATA.resolve():
        argument_parser.error('index-root must be a child directory inside the configured data directory.')
    report = ROOT / 'reports' / 'bm25-index-state.json'
    state = {'run_id': uuid.uuid4().hex, 'started_at': now(), 'state': 'starting',
             'index_root': str(index_root), 'business_data_modified': False,
             'model_calls': 0}
    try:
        with readonly_connection(engine, snapshot=True) as connection:
            metadata = document_metadata(connection)
            with Bm25IndexBuilder(index_root) as builder:
                state['state'] = 'building'
                state['result'] = builder.rebuild(
                    source_chunks(connection), metadata,
                    keep_generations=args.keep_generations)
        state['state'] = 'completed'
        state['updated_at'] = now()
        atomic_json(report, state)
        print('BM25 index:', state['state'], '| rows:', state['result']['indexed'],
              '| report:', report)
        return 0
    except KeyboardInterrupt:
        state.update(state='interrupted', error_type='KeyboardInterrupt', updated_at=now())
        atomic_json(report, state)
        return 130
    except Exception as error:
        state.update(state='failed', error_type=type(error).__name__, updated_at=now())
        atomic_json(report, state)
        raise

if __name__ == '__main__':
    raise SystemExit(main())
