"""Direct document-grounded Q&A for administrator-uploaded files."""
import json
import logging
import math
import re
import time
from collections import Counter

from sqlalchemy import select

from .config import SCHOOL, ASSISTANT_NAME
from .db import Chunk, Document
from .model import generate
from .model_gate import model_deferred_notice
from .rag import cosine, terms
from .tools import query_time

SEARCHABLE_STATUSES = ('published', 'partial_parse', 'pending_review')
MAX_EVIDENCE_CHARS = 3000
GENERIC_QUERY_TERMS = {
    '什么', '哪些', '怎么', '如何', '是否', '可以', '能否', '请问',
    '一下', '这个', '那个', '还有', '相关', '有关', '告诉', '查询',
    '时候', '时间', '内容', '文件', '资料',
}
logger = logging.getLogger(__name__)


def _clip(text, limit):
    text = re.sub(r'\s+', ' ', text or '').strip()
    return text if len(text) <= limit else text[:limit].rstrip()


def _retrieve(session, question, limit=4):
    """Use the same hybrid retrieval stack as the main campus QA path."""
    from .campus_search import retrieve_public
    rows, warnings = retrieve_public(session, question, limit=limit, allow_inference=True)
    sources = []
    for row in rows:
        sources.append({
            'id': row['id'],
            'text': row.get('text') or '',
            'quote': row.get('quote') or row.get('text') or '',
            'context': row.get('context') or '',
            'location': row.get('location'),
            'score': row.get('hybrid_score', row.get('score', 0)),
            'document_id': row.get('document_id'),
            'title': row.get('title') or '',
            'url': row.get('url'),
            'published_at': row.get('published_at'),
            'version': row.get('version'),
            'status': row.get('status'),
            'sha256': row.get('sha256'),
            'warnings': row.get('warnings') or [],
            'context_chunks': row.get('context_chunks') or [],
            'supporting_chunks': row.get('supporting_chunks') or [],
            'keywords': row.get('retrieval_sources') or [],
            'retrieval_sources': row.get('retrieval_sources') or [],
            'rerank_score': row.get('rerank_score'),
        })
    if not sources and re.search(
            r'(?:这|该|当前|刚才|这份).{0,8}(?:文件|资料|通知|手册).{0,8}(?:说|讲|内容|什么|概况)',
            question):
        from .db import Chunk, Document
        from sqlalchemy import select
        rows = session.execute(
            select(Chunk, Document).join(Document).where(
                Document.visibility == 'public', Document.status.in_(
                    ('published', 'partial_parse', 'pending_review'))
            ).order_by(Document.imported_at.desc(), Chunk.id).limit(8)
        ).all()
        if len({doc.id for _, doc in rows}) == 1:
            for chunk, doc in rows[:limit]:
                sources.append({
                    'id': chunk.id, 'text': chunk.text, 'quote': chunk.text,
                    'context': '', 'location': chunk.location, 'score': 0,
                    'document_id': doc.id, 'title': doc.title, 'url': doc.source_url,
                    'published_at': doc.published_at, 'version': doc.version,
                    'status': doc.status, 'sha256': doc.sha256, 'warnings': [],
                    'context_chunks': [], 'supporting_chunks': [], 'keywords': [],
                    'retrieval_sources': [],
                })
            if sources:
                warnings.append('问题未指向具体事项，已使用唯一已上传资料作为上下文。')
    return sources, list(dict.fromkeys(warnings))


UNIT_NUMBER = re.compile(
    r'(?<![0-9])('
    r'\d{1,2}\s*月\s*\d{1,2}\s*日|'
    r'(?:\d+(?:\.\d+)?|[一二三四五六七八九十两]+)\s*(?:个工作日|工作日|个月|月|日|天|年|小时|分钟|周|%|元|次)'
    r')(?![0-9])'
)


def _numeric_claims(text):
    return {re.sub(r'\s+', '', value) for value in UNIT_NUMBER.findall(text or '')}


def _unsupported_numeric(answer, sources):
    evidence = re.sub(r'\s+', '', ''.join(source.get('text') or '' for source in sources))
    return [value for value in _numeric_claims(answer) if value not in evidence]


EXPLANATION_PREFIX = re.compile(
    r'^(?:根据|依据|按照|结合)(?:您|你)?(?:提供|上传|现有)?的?(?:资料|文件|通知|规定|内容|材料)[，,：:\s]*'
)


def _expand_short_year(question):
    value = question or ''
    value = re.sub(r'(?<!\d)0(\d{2})(?=\s*(?:级|年|学生|体测|安排|通知|政策|文件|考试|比赛))', r'20\1', value)
    value = re.sub(r'(?<!\d)(\d{2})(?=\s*级)', lambda match: '20' + match.group(1), value)
    return value


def _unhelpful_answer(answer):
    return bool(re.search(r'没有(?:这项|相关)?(?:规定|内容|资料)|现有知识库没有|无法回答|未找到相关', answer or ''))


def _social_reply(question):
    value = re.sub(r'\s+', '', question or '').lower()
    if re.fullmatch(r'(?:你好|您好|嗨|哈喽|hi|hello|在吗|早上好|下午好|晚上好)[!！。,.，?？~～]*', value):
        return 'greeting', f'你好，我是{ASSISTANT_NAME}。你可以直接问我学校政策、办事流程、奖助学金、学籍考试、请假销假、证明办理、就业毕业等问题。'
    if re.fullmatch(r'(?:谢谢|感谢|多谢)[!！。,.，?？~～]*', value):
        return 'thanks', '不客气。如果还有学校政策或办事流程方面的问题，可以直接问我。'
    if re.fullmatch(r'(?:再见|拜拜|bye)[!！。,.，?？~～]*', value):
        return 'goodbye', '再见，祝你学习顺利。'
    if re.fullmatch(r'(?:你能做什么|你会什么|怎么用|如何使用)[!！。?？]*', value):
        return 'capability', '我可以回答学校政策、奖助学金、学籍考试、请假销假、证明办理、就业毕业等事项。直接输入你的问题即可。'
    return None


def _clean_answer_style(text):
    value = (text or '').strip()
    value = re.sub(r'\*\*(.*?)\*\*', r'\1', value, flags=re.S)
    value = re.sub(r'\s*\[\d+\]', '', value)
    lines = []
    for line in value.splitlines():
        line = EXPLANATION_PREFIX.sub('', line.strip())
        line = re.sub(r'^(?:资料显示|资料中显示|原文显示)[，,：:\s]*', '', line)
        if line or lines:
            lines.append(line)
    return '\n'.join(lines).strip() or value


def _parse_json_answer(raw):
    text = (raw or '').strip()
    if not text:
        return None
    fenced = re.fullmatch(r'```(?:json)?\s*(.*?)\s*```', text, re.S | re.I)
    if fenced:
        text = fenced.group(1)
    try:
        value = json.loads(text)
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _fallback_answer(sources):
    if not sources:
        return '已上传的资料中没有找到与这个问题相关的内容。'
    return (
        '暂时无法把已检索到的条款整理成准确答复。'
        '我已为你找到相关文档，请先查看“相关文档”；'
        '如需结合个人情况判断，建议联系辅导员或相关业务老师。'
    )


def _transfer_scope_reply(question):
    value = re.sub(r'\s+', '', question or '')
    if '转学' not in value:
        return None
    internal = bool(re.search(r'转专业|校内转|本校.*专业|专业.*调整', value))
    external = bool(re.search(r'跨校|转入|转出|其他学校|外校|异地转学', value))
    if internal or external:
        return None
    return (
        '你提到的“转学”可能有两种情况：一是校内转专业，二是跨学校转学。'
        '目前已上传资料主要涉及校内转专业；请说明你想咨询“校内转专业”还是“跨校转学”，'
        '我再按对应规定回答。'
    )


def answer_documents(session, question, history=None):
    started = time.perf_counter()
    now = query_time()
    social = _social_reply(question)
    if social:
        mode, reply = social
        return {
            'answer': reply, 'mode': mode, 'sources': [], 'warnings': [],
            'explanation': [], 'document_ids': [],
            'competition_id': None, 'model': {},
            'query_time': now.isoformat(),
            'elapsed_seconds': round(time.perf_counter() - started, 3),
            'context_question': question, 'resolved_question': question,
        }
    transfer_scope = _transfer_scope_reply(question)
    if transfer_scope:
        return {
            'answer': transfer_scope, 'mode': 'clarification', 'sources': [],
            'warnings': [], 'explanation': [], 'document_ids': [],
            'competition_id': None, 'model': {},
            'query_time': now.isoformat(),
            'elapsed_seconds': round(time.perf_counter() - started, 3),
            'context_question': question, 'resolved_question': question,
        }
    search_question = _expand_short_year(question)
    sources, warnings = _retrieve(session, search_question)
    if not sources:
        return {
            'answer': '已上传的资料中没有找到与这个问题相关的内容。请换一种问法，或请管理员补充资料。',
            'mode': 'insufficient_evidence', 'sources': [], 'warnings': warnings,
            'explanation': [], 'document_ids': [], 'competition_id': None,
            'query_time': now.isoformat(), 'elapsed_seconds': round(time.perf_counter() - started, 3),
            'context_question': question, 'resolved_question': question,
        }

    remaining = MAX_EVIDENCE_CHARS
    evidence = []
    for index, source in enumerate(sources, 1):
        if remaining <= 0:
            break
        text = re.sub(r'\s+', ' ', source['text'] or '').strip()
        if len(text) > remaining:
            if evidence:
                break
            text = text[:remaining]
        remaining -= len(text)
        evidence.append({'ref': index, 'title': source['title'],
                         'context': source.get('context') or '',
                         'location': source['location'], 'text': text,
                         'keywords': source.get('keywords', [])})

    recent_history = []
    for row in (history or [])[-4:]:
        if isinstance(row, dict):
            value = row.get('resolved_question') or row.get('question')
            if isinstance(value, str) and value.strip():
                recent_history.append(_clip(value, 200))

    schema = {
        'type': 'object',
        'properties': {
            'answer': {'type': 'string'},
            'used_sources': {'type': 'array', 'items': {'type': 'integer'}},
        },
        'required': ['answer', 'used_sources'],
    }
    messages = [
        {'role': 'system', 'content': (
            f'你是{SCHOOL}的AI辅导员。回答学生问题时只给最终结论和可执行信息。'
            '不要说明你如何检索、依据什么文件或资料、如何推断，不要写“根据资料”“依据规定”“资料显示”“推算”等过程性话语。'
            '直接说明条件、时间、材料、步骤和注意事项；资料不足时直接回答“现有知识库没有这项规定”。'
            '不能补充资料中没有的信息，也不能推荐资料中未出现的文件名或咨询部门、办理窗口。'
            '用户说“转学”时，必须先区分校内转专业与跨校转学；没有明确范围时先追问，'
            '不得把“转学”直接回答成“转专业”。'
            '不同文件、不同版本、不同校区或不同表格的内容不得混用。'
            '只输出JSON对象，字段为 answer 和 used_sources。'
        )},
        {'role': 'user', 'content': json.dumps({
            'question': search_question,
            'recent_history': recent_history,
            'documents': evidence,
        }, ensure_ascii=False)},
    ]

    model_info = {}
    used_indices = []
    answer = ''
    try:
        response = generate(messages, response_schema=schema)
        model_info = {
            'model': response.get('model'),
            'total_seconds': round(response.get('total_duration', 0) / 1e9, 3),
            'load_seconds': round(response.get('load_duration', 0) / 1e9, 3),
            'output_tokens': response.get('eval_count'),
        }
        parsed = _parse_json_answer(response.get('message', {}).get('content'))
        if parsed:
            answer = str(parsed.get('answer') or '').strip()
            used_indices = [i for i in parsed.get('used_sources', [])
                            if type(i) is int and 1 <= i <= len(sources)]
        else:
            answer = (response.get('message', {}).get('content') or '').strip()
        if not answer:
            raise ValueError('模型返回空回答')
        unsupported = _unsupported_numeric(answer, sources)
        if unsupported:
            retry_messages = messages + [
                {'role': 'assistant', 'content': response.get('message', {}).get('content') or answer},
                {'role': 'user', 'content': (
                    '以下数字或期限在提供的资料中找不到：' + '、'.join(unsupported) +
                    '。请只依据资料重新生成JSON。资料没有明确写出的期限必须删除，'
                    '不能把其他条款的时间套用到当前问题。'
                )},
            ]
            retry = generate(retry_messages, response_schema=schema)
            retry_parsed = _parse_json_answer(retry.get('message', {}).get('content'))
            if retry_parsed:
                retry_answer = str(retry_parsed.get('answer') or '').strip()
                retry_indices = [i for i in retry_parsed.get('used_sources', [])
                                 if type(i) is int and 1 <= i <= len(sources)]
            else:
                retry_answer = (retry.get('message', {}).get('content') or '').strip()
                retry_indices = []
            if retry_answer and not _unsupported_numeric(retry_answer, sources):
                answer, used_indices = retry_answer, retry_indices
                model_info = {
                    'model': retry.get('model'),
                    'total_seconds': round(retry.get('total_duration', 0) / 1e9, 3),
                    'load_seconds': round(retry.get('load_duration', 0) / 1e9, 3),
                    'output_tokens': retry.get('eval_count'),
                    'numeric_repair_attempted': True,
                }
            else:
                raise ValueError('模型回答包含资料中不存在的数字或期限')
        if _unhelpful_answer(answer):
            retry_messages = messages + [
                {'role': 'assistant', 'content': response.get('message', {}).get('content') or answer},
                {'role': 'user', 'content': (
                    '检索结果包含与问题主题直接相关的资料。请直接概括资料中关于该主题的日期、对象、'
                    '地点、流程或时间，不要回答“现有知识库没有这项规定”。只输出JSON。'
                )},
            ]
            retry = generate(retry_messages, response_schema=schema)
            retry_parsed = _parse_json_answer(retry.get('message', {}).get('content'))
            if retry_parsed:
                retry_answer = str(retry_parsed.get('answer') or '').strip()
                retry_indices = [i for i in retry_parsed.get('used_sources', [])
                                 if type(i) is int and 1 <= i <= len(sources)]
            else:
                retry_answer = (retry.get('message', {}).get('content') or '').strip()
                retry_indices = []
            if retry_answer and not _unhelpful_answer(retry_answer) and not _unsupported_numeric(retry_answer, sources):
                answer, used_indices = retry_answer, retry_indices
                model_info = {
                    'model': retry.get('model'),
                    'total_seconds': round(retry.get('total_duration', 0) / 1e9, 3),
                    'load_seconds': round(retry.get('load_duration', 0) / 1e9, 3),
                    'output_tokens': retry.get('eval_count'),
                    'relevance_repair_attempted': True,
                }
            else:
                logger.warning('Document answer generation remained unhelpful after retry')
                answer = _fallback_answer(sources)
                used_indices = list(range(1, min(2, len(sources)) + 1))
    except Exception as exc:
        if '数字或期限' in str(exc):
            logger.warning('Document answer rejected unsupported numeric claims')
        else:
            logger.warning('Document answer generation failed (%s)', type(exc).__name__)
        answer = _fallback_answer(sources)
        used_indices = list(range(1, min(2, len(sources)) + 1))

    if not used_indices:
        used_indices = sorted({int(value) for value in re.findall(r'\[(\d+)\]', answer)
                               if 1 <= int(value) <= len(sources)}) or [1]
    answer = _clean_answer_style(answer)
    selected = [sources[index - 1] for index in used_indices]
    clean_answer = re.sub(r'\s*\[\d+\]', '', answer).strip() or answer
    explanation = [{'text': clean_answer, 'ids': [source['id'] for source in selected]}]
    return {
        'answer': answer,
        'mode': 'direct_model_answer',
        'model': model_info,
        'sources': sources,
        'warnings': list(dict.fromkeys(warnings)),
        'explanation': explanation,
        'document_ids': list(dict.fromkeys(source['document_id'] for source in selected)),
        'competition_id': None,
        'query_time': now.isoformat(),
        'elapsed_seconds': round(time.perf_counter() - started, 3),
        'context_question': question,
        'resolved_question': search_question,
    }


