import os
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA = Path(os.environ.get('CAMPUS_DATA', str(ROOT / 'data'))).resolve()
for directory in (DATA, DATA / 'raw', DATA / 'inbox', ROOT / 'reports', ROOT / '.secrets'):
    directory.mkdir(parents=True, exist_ok=True)
# Explicit environment wins for isolated tests/recovery. Local runtime settings
# keep the selected database consistent across the web process and import tools.
runtime_file = ROOT / '.secrets/runtime.json'
runtime = json.loads(runtime_file.read_text(encoding='utf-8')) if runtime_file.exists() else {}
DATABASE_URL = os.environ.get('DATABASE_URL', runtime.get('DATABASE_URL', f'sqlite:///{(DATA / "campus.db").as_posix()}'))
OLLAMA = os.environ.get('OLLAMA_URL', 'http://127.0.0.1:11434')
CHAT_MODEL = os.environ.get('CHAT_MODEL', runtime.get('CHAT_MODEL', 'qwen3:1.7b'))
EMBED_MODEL = os.environ.get('EMBED_MODEL', runtime.get('EMBED_MODEL', 'qwen3-embedding:0.6b'))
LLM_API_BASE = os.environ.get('LLM_API_BASE', runtime.get('LLM_API_BASE', 'https://api.deepseek.com')).rstrip('/')
LLM_API_KEY = os.environ.get('LLM_API_KEY', os.environ.get('DEEPSEEK_API_KEY', runtime.get('LLM_API_KEY', '')))
LLM_MODEL = os.environ.get('LLM_MODEL', runtime.get('LLM_MODEL', 'deepseek-chat'))
LLM_TIMEOUT = float(os.environ.get('LLM_TIMEOUT', runtime.get('LLM_TIMEOUT', '35')))
def _setting(name, default):
    return os.environ.get(name, default).strip() or default


def _setting_list(name, default):
    raw = os.environ.get(name, default)
    values = [value.strip() for value in raw.split(',') if value.strip()]
    return tuple(dict.fromkeys(values))


SCHOOL = _setting('CAMPUS_SCHOOL_NAME', '广东金融学院')
SCHOOL_SHORT = _setting('CAMPUS_SCHOOL_SHORT_NAME', '广金')
ASSISTANT_NAME = _setting('CAMPUS_ASSISTANT_NAME', f'{SCHOOL_SHORT} AI 辅导员')
OFFICIAL_DOMAIN = _setting('CAMPUS_OFFICIAL_DOMAIN', 'gduf.edu.cn').lower().lstrip('.')
OFFICIAL_HOME = _setting('CAMPUS_OFFICIAL_HOME', f'https://www.{OFFICIAL_DOMAIN}/')
OFFICIAL_DOMAINS = _setting_list('CAMPUS_OFFICIAL_DOMAINS', OFFICIAL_DOMAIN)
DOCUMENT_PREFIXES = _setting_list('CAMPUS_DOCUMENT_PREFIXES', '粤金院,广金')
WEB_SEEDS = _setting_list('CAMPUS_WEB_SEEDS', f'{OFFICIAL_HOME},https://jwc.{OFFICIAL_DOMAIN}/')
ALLOWED_HOSTS = frozenset(_setting_list(
    'CAMPUS_ALLOWED_HOSTS', '127.0.0.1,localhost,host.docker.internal,testserver'))
ALLOWED_ORIGINS = frozenset(_setting_list(
    'CAMPUS_ALLOWED_ORIGINS', 'http://127.0.0.1:8008,http://localhost:8008'))
MAX_FILE = 20 * 1024 * 1024


def is_official_host(host):
    host = (host or '').lower().rstrip('.')
    return any(host == domain or host.endswith('.' + domain) for domain in OFFICIAL_DOMAINS)

# Pilot stays off until real coverage and question-level quality acceptance.
SEMANTIC_SEARCH_ENABLED = os.environ.get('CAMPUS_SEMANTIC_SEARCH', '1') == '1'

def _integer_setting(name, default, minimum, maximum):
    try:
        value = int(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        value = default
    return min(maximum, max(minimum, value))


def _float_setting(name, default, minimum, maximum):
    try:
        value = float(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        value = default
    return min(maximum, max(minimum, value))


# The retrieval stack degrades independently: BM25 needs only a local derived
# index, vectors need the embedding model, and reranking uses the chat model or
# an explicit rerank endpoint.
BM25_SEARCH_ENABLED = os.environ.get('CAMPUS_BM25_SEARCH', '1') == '1'
RERANK_ENABLED = os.environ.get('CAMPUS_RERANK_ENABLED', '1') == '1'
RERANK_API_BASE = os.environ.get('CAMPUS_RERANK_API_BASE', '').rstrip('/')
RERANK_API_KEY = os.environ.get('CAMPUS_RERANK_API_KEY', '')
RERANK_MODEL = os.environ.get('CAMPUS_RERANK_MODEL', '')
RERANK_TIMEOUT = _float_setting('CAMPUS_RERANK_TIMEOUT', 20.0, 1.0, 120.0)
RERANK_CANDIDATES = _integer_setting('CAMPUS_RERANK_CANDIDATES', 12, 2, 30)
RERANK_CONTEXT_BYTES = _integer_setting('CAMPUS_RERANK_CONTEXT_BYTES', 9000, 2000, 11000)
RERANK_WEIGHT = _float_setting('CAMPUS_RERANK_WEIGHT', 0.7, 0.0, 1.0)


RERANK_MIN_SCORE = _float_setting('CAMPUS_RERANK_MIN_SCORE', 0.1, 0.0, 1.0)
