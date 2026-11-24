import json

import pytest

from app import reranker


def test_model_scores_reorder_fused_candidates_and_record_hybrid_score(monkeypatch):
    monkeypatch.setattr(reranker.config, 'RERANK_ENABLED', True)
    monkeypatch.setattr(reranker.config, 'RERANK_API_BASE', '')
    monkeypatch.setattr(reranker.config, 'RERANK_WEIGHT', 0.7)
    rows = [
        {'id': 'rules', 'text': '日常纸制材料。', 'title': '材料通知', 'rrf_score': 0.03},
        {'id': 'semantic', 'text': '学生可通过电子邮件申请历史材料。', 'title': '学生服务', 'rrf_score': 0.02},
    ]

    def generate(messages, response_schema=None):
        assert response_schema['required'] == ['scores']
        return {'model': 'fake-reranker', 'message': {'content': json.dumps(
            {'scores': [{'id': 'E1', 'score': 10}, {'id': 'E2', 'score': 95}]})}}

    monkeypatch.setattr(reranker, 'generate', generate)
    ranked, info = reranker.rerank('学生如何申请材料？', rows)
    assert [row['id'] for row in ranked] == ['semantic', 'rules']
    assert ranked[0]['rerank_score'] == pytest.approx(0.95)
    assert ranked[0]['hybrid_score'] > ranked[1]['hybrid_score']
    assert info == {'enabled': True, 'used': True, 'backend': 'llm',
                    'model': 'fake-reranker', 'candidates': 2, 'accepted': 2}


def test_all_zero_scores_are_filtered_as_insufficient_evidence(monkeypatch):
    monkeypatch.setattr(reranker.config, 'RERANK_ENABLED', True)
    monkeypatch.setattr(reranker.config, 'RERANK_API_BASE', '')
    monkeypatch.setattr(reranker.config, 'RERANK_MIN_SCORE', 0.1)
    rows = [
        {'id': 'a', 'text': '体测安排。', 'title': '体测', 'rrf_score': 0.03},
        {'id': 'b', 'text': 'ICP承诺书。', 'title': 'ICP', 'rrf_score': 0.02},
    ]
    monkeypatch.setattr(reranker, 'generate', lambda messages, response_schema=None: {
        'model': 'fake-reranker', 'message': {'content': json.dumps(
            {'scores': [{'id': 'E1', 'score': 0}, {'id': 'E2', 'score': 0}]})}})
    ranked, info = reranker.rerank('国家奖学金需要什么材料？', rows)
    assert ranked == [] and info['accepted'] == 0

