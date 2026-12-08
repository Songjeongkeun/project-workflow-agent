from copy import deepcopy

import pytest

from core.planning_logic import review_segments
from extraction.completion_coverage import CompletionCoverageReview, receipt_errors
from providers.gemini.review_response import normalize_explicit_undecided


def case():
    source = '야간 운영 정책은 미정이다.\n직원은 접수번호를 확인한다.'
    facts = [
        {'fact_id': 'S0-F0', 'source_ref': 0, 'disposition': 'undecided', 'feature_ids': [],
         'claim': '야간 운영 정책은 미정이다', 'quotes': ['야간 운영 정책은 미정이다.']},
        {'fact_id': 'S1-F0', 'source_ref': 1, 'disposition': 'required', 'feature_ids': ['FEAT-001'],
         'claim': '직원은 접수번호를 확인한다', 'quotes': ['직원은 접수번호를 확인한다.']},
    ]
    review = CompletionCoverageReview.model_validate({'checks': [
        {'fact_id': fact['fact_id'], 'source_quotes': fact['quotes'], 'decision': 'uncertain',
         'reason': '검토 보류', 'bindings': [], 'missing_feature_ids': []} for fact in facts
    ]})
    return {'source_text': source, 'source_conditions': facts}, review


def test_explicit_decision_stays_undecided_without_hiding_actual_uncertainty():
    payload, review = case()
    original = deepcopy(payload)
    events = []
    result = normalize_explicit_undecided(review, payload, trace=lambda *event: events.append(event))
    assert [check.decision for check in result.checks] == ['not_required', 'uncertain']
    assert [check.decision for check in review.checks] == ['uncertain', 'uncertain']
    assert payload == original
    assert not receipt_errors(result, payload['source_conditions'], review_segments(payload['source_text']),
                              {'FEAT-001': {'done_criteria': []}})
    assert events == [('gemini_completion_explicit_undecided', {'fact_ids': ['S0-F0']})]


@pytest.mark.parametrize('line', [
    '야간에는 직원이 전화로 문의하며 운영 정책은 미정이다.',
    '계약이 성사되면 야간 운영 정책은 미정이다.',
    '야간 운영 정책은 미정이다?',
    '야간 운영 정책은 미정이다. 다만 관리자는 신청을 확인한다.',
    '야간 운영 정책은 미정 여부를 확인한다.',
])
def test_compound_conditional_or_ambiguous_source_keeps_review_open(line):
    payload, review = case()
    payload['source_text'] = line
    payload['source_conditions'][0]['quotes'] = [line]
    review.checks[0].source_quotes = [line]
    assert normalize_explicit_undecided(review, payload) is review


@pytest.mark.parametrize('fault', ['inventory_required', 'partial_quote', 'wrong_quote', 'wrong_ref',
                                   'duplicate', 'multiple_facts', 'missing', 'scoped', 'no_reason'])
def test_inconsistent_receipts_and_evidence_are_never_normalized(fault):
    payload, review = case()
    fact, check = payload['source_conditions'][0], review.checks[0]
    if fault == 'inventory_required':
        fact['disposition'] = 'required'
    elif fault == 'partial_quote':
        fact['quotes'] = ['정책은 미정이다.']
    elif fault == 'wrong_quote':
        check.source_quotes = ['접수번호']
    elif fault == 'wrong_ref':
        fact['source_ref'] = -1
    elif fault == 'duplicate':
        review.checks.append(check.model_copy())
    elif fault == 'multiple_facts':
        payload['source_conditions'].append(dict(fact, fact_id='S0-F1'))
    elif fault == 'missing':
        check.decision = 'missing'
        check.missing_feature_ids = ['FEAT-001']
    elif fault == 'scoped':
        payload['classification_scope_review'] = True
    else:
        check.reason = ''
    assert normalize_explicit_undecided(review, payload) is review
