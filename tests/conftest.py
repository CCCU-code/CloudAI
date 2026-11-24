"""Legacy test fixtures use the previous university identity."""
import json
import os

os.environ.setdefault('CAMPUS_BM25_SEARCH', '1')
os.environ.setdefault('CAMPUS_SEMANTIC_SEARCH', '0')
os.environ.setdefault('CAMPUS_RERANK_ENABLED', '0')
os.environ.setdefault('CAMPUS_SCHOOL_NAME', '南京晓庄学院')
os.environ.setdefault('CAMPUS_SCHOOL_SHORT_NAME', '晓庄')
os.environ.setdefault('CAMPUS_ASSISTANT_NAME', '晓庄 AI 辅导员')
os.environ.setdefault('CAMPUS_OFFICIAL_DOMAIN', 'njxzc.edu.cn')
os.environ.setdefault('CAMPUS_OFFICIAL_DOMAINS', 'njxzc.edu.cn')
os.environ.setdefault('CAMPUS_OFFICIAL_HOME', 'https://www.njxzc.edu.cn/main.htm')
os.environ.setdefault('CAMPUS_DOCUMENT_PREFIXES', '南晓院,晓院')
os.environ.setdefault('CAMPUS_WEB_SEEDS', 'https://jwc.njxzc.edu.cn/')
os.environ.setdefault('CAMPUS_SITE_DIRECTORIES', json.dumps({
    'https://www.njxzc.edu.cn/7240/list.htm': '二级学院',
    'https://www.njxzc.edu.cn/7239/list.htm': '党政部门',
    'https://www.njxzc.edu.cn/7241/list.htm': '直属（附属）单位',
}, ensure_ascii=False))


