"""Common-model classification recovery: no live API, no provider-specific policy."""
from copy import deepcopy
from pathlib import Path
import json

import pytest

from core.model_runtime import ModelError, RecoveryBudget
from core.planning_logic import review_segments
from extraction.completion_coverage import (
    CompletionAuditor, CompletionCoverageReview, CompletionInventory,
    CompletionReceipt, CriterionBinding, SourceCondition, SourceConditionSegment,
    condition_records, features, inventory_errors, receipt_errors,
    request_completion_inventory, request_completion_coverage,
    INVENTORY_PROMPT, COVERAGE_PROMPT,
)

TEXT = '작업자는 제출하면 처리 대기 상태로 저장한다. 관리자는 결과를 조회한다.'
DOC = {'release_scope': {'features': [
    {'id': 'FEAT-001', 'name': '제출', 'included_in_release': True,
     'done_criteria': ['제출하면 처리 대기 상태로 저장한다.']},
    {'id': 'FEAT-002', 'name': '조회', 'included_in_release': True,
     'done_criteria': ['관리자는 결과를 조회한다.']},
]}}


def make_inventory(text=TEXT, dispositions=('other', 'required')):
    return CompletionInventory(segments=[SourceConditionSegment(source_ref=i, facts=[SourceCondition(
        claim=segment, quotes=[segment], reason='원문에서 직접 확인',
        feature_ids=[f'FEAT-{i+1:03d}'], disposition=dispositions[i])])
        for i, segment in enumerate(review_segments(text))])


def make_receipt(fact, decision, doc=DOC):
    return CompletionReceipt(fact_id=fact['fact_id'], decision=decision,
        bindings=[CriterionBinding(feature_id=fid, criterion_index=0,
            criterion_quote=features(doc)[fid]['done_criteria'][0])
            for fid in fact['feature_ids']] if decision == 'covered' else [],
        missing_feature_ids=list(fact['feature_ids']) if decision == 'missing' else [],
        source_quotes=list(fact['quotes']), reason='원문과 실제 완료 조건을 대조한 결과')


class WireAdapter:
    """Exercise the real common transport functions with a deterministic fake SDK."""
    supports_completion_coverage = True

    def __init__(self, inv, response, *, reclassify=None, recheck=None):
        self.inv = inv
        self.response = response
        self.reclassify = reclassify
        self.recheck = recheck
        self.requests = []

    def request(self, payload, prompt, schema, review=False):
        self.requests.append((deepcopy(payload), prompt, schema, review))
        if schema is CompletionInventory:
            if 'classification_scope' in payload:
                if self.reclassify is not None:
                    return self.reclassify(payload)
                rows = deepcopy(payload['classification_scope'])
                for row in rows:
                    for n, f in enumerate(row['facts']):
                        if f"S{row['source_ref']}-F{n}" in payload['disputed_fact_ids']:
                            f['disposition'] = 'required'
                            f['reason'] = '독립 원문 재분류'
                return CompletionInventory(segments=rows)
            # Match ordinary structural-filtering transport semantics.
            allowed = {s['index'] for s in payload['source_segments']}
            return CompletionInventory(segments=[r.model_copy(deep=True) for r in self.inv.segments
                                                   if r.source_ref in allowed])
        if payload.get('classification_scope_review'):
            if self.recheck is None:
                raise AssertionError('unexpected scoped review')
            return self.recheck(payload)
        if callable(self.response):
            return self.response(payload)
        r = self.response.model_copy(deep=True)
        ids = {f['fact_id'] for f in payload['source_conditions']}
        if 'retry_fact_ids' in payload:
            ids = set(payload['retry_fact_ids'])
        r.checks = [c for c in r.checks if c.fact_id in ids]
        return r

    def completion_inventory(self, payload):
        return request_completion_inventory(self.request, payload)

    def review_completion_coverage(self, payload):
        return request_completion_coverage(self.request, payload)


def test_normal_path_payload_prompt_and_calls_remain_unchanged():
    inv = make_inventory(dispositions=('required', 'other'))
    facts = condition_records(inv)
    response = CompletionCoverageReview(checks=[make_receipt(facts[0], 'covered'),
                                                make_receipt(facts[1], 'not_required')])
    m = WireAdapter(inv, response)
    budget = RecoveryBudget(5)
    a = CompletionAuditor(m, budget=budget)
    original = deepcopy(DOC)
    assert a.audit(TEXT, DOC) == []
    assert a.audit(TEXT, DOC) == []
    assert DOC == original
    assert len(m.requests) == 2 and budget.remaining == 5
    p0, prompt0, schema0, review0 = m.requests[0]
    p1, prompt1, schema1, review1 = m.requests[1]
    assert prompt0 == INVENTORY_PROMPT and prompt1 == COVERAGE_PROMPT
    assert schema0 is CompletionInventory and schema1 is CompletionCoverageReview
    assert review0 and review1
    assert set(p0) == {'source_text', 'source_segments', 'active_features', 'before_features'}
    assert p1 == {**p0, 'source_conditions': facts, 'candidate_requirements': DOC}


@pytest.mark.parametrize('disposition', ['required', 'other', 'undecided', 'withdrawn'])
@pytest.mark.parametrize('decision', ['covered', 'missing', 'not_required', 'uncertain'])
def test_all_16_receipt_combinations_keep_strict_contract(disposition, decision):
    inv = make_inventory(dispositions=(disposition, 'required'))
    facts = condition_records(inv)
    r = CompletionCoverageReview(checks=[make_receipt(facts[0], decision), make_receipt(facts[1], 'covered')])
    strict = receipt_errors(r, facts, review_segments(TEXT), features(DOC))
    provisional = receipt_errors(r, facts, review_segments(TEXT), features(DOC), allow_classification_disputes=True)
    assert bool(strict) == (disposition != 'required' and decision in {'covered', 'missing'})
    assert bool(provisional) == (disposition in {'undecided', 'withdrawn'} and decision in {'covered', 'missing'})


@pytest.mark.parametrize('decision', ['covered', 'missing'])
def test_reverse_dispute_requires_independent_classification_and_preserves_other_receipts(decision):
    inv = make_inventory()
    facts = condition_records(inv)
    r = CompletionCoverageReview(checks=[make_receipt(facts[0], decision), make_receipt(facts[1], 'covered')])
    m = WireAdapter(inv, r)
    trace = []
    b = RecoveryBudget(5)
    a = CompletionAuditor(m, budget=b, trace=lambda s, p: trace.append((s, deepcopy(p))))
    expected = a.audit(TEXT, DOC)
    if decision == 'covered':
        assert expected == []
    else:
        assert len(expected) == 1 and expected[0]['feature_ids'] == ['FEAT-001'] and expected[0]['decision'] == 'missing'
    assert len(m.requests) == 3 and b.remaining == 4
    scope = m.requests[2][0]
    assert scope['disputed_fact_ids'] == ['S0-F0']
    assert 'candidate_requirements' not in scope and 'done_criteria' not in str(scope)
    assert scope['source_segments'] == [{'index': 0, 'text': review_segments(TEXT)[0]}]
    assert a.audit(TEXT, DOC) == expected and len(m.requests) == 3
    verified = next(p for s,p in trace if s == 'completion_coverage_verified')
    assert verified['review']['checks'][1] == r.checks[1].model_dump(mode='json')
    assert verified['facts'][0]['disposition'] == 'required'
    assert verified['facts'][1] == facts[1]


def unchanged_classification(p):
    return CompletionInventory(segments=p['classification_scope'])


def test_independent_other_requires_fresh_targeted_review_not_silent_acceptance():
    inv = make_inventory(); facts = condition_records(inv)
    r = CompletionCoverageReview(checks=[make_receipt(facts[0], 'covered'), make_receipt(facts[1], 'covered')])
    def recheck(p):
        assert [f['fact_id'] for f in p['source_conditions']] == ['S0-F0']
        return CompletionCoverageReview(checks=[make_receipt(facts[0], 'not_required')])
    m = WireAdapter(inv, r, reclassify=unchanged_classification, recheck=recheck)
    b = RecoveryBudget(5)
    a = CompletionAuditor(m, budget=b)
    assert a.audit(TEXT, DOC) == []
    assert len(m.requests) == 4 and b.remaining == 3
    assert a.audit(TEXT, DOC) == [] and len(m.requests) == 4


def test_unresolved_repeat_fails_closed_and_does_not_cache_provisional_receipt():
    inv = make_inventory(); facts = condition_records(inv)
    r = CompletionCoverageReview(checks=[make_receipt(facts[0], 'covered'), make_receipt(facts[1], 'covered')])
    m = WireAdapter(inv, r, reclassify=unchanged_classification,
                    recheck=lambda p: CompletionCoverageReview(checks=[make_receipt(facts[0], 'covered')]))
    b = RecoveryBudget(3)
    a = CompletionAuditor(m, budget=b)
    with pytest.raises(ModelError):
        a.audit(TEXT, DOC)
    assert b.remaining == 0 and len(m.requests) == 5
    assert not a.reviews
    assert next(iter(a.inventories.values())) == inv


@pytest.mark.parametrize('mutation', ['fake_quote','wrong_index','wrong_feature','bad_source','missing_target','duplicate_binding','no_original_feature','inactive_original_feature'])
def test_provisional_recovery_never_bypasses_structural_guards(mutation):
    inv = make_inventory(); facts = condition_records(inv)
    r = CompletionCoverageReview(checks=[make_receipt(facts[0], 'covered'), make_receipt(facts[1], 'covered')])
    c = r.checks[0]
    if mutation == 'fake_quote': c.bindings[0].criterion_quote = '없는 완료 기준'
    elif mutation == 'wrong_index': c.bindings[0].criterion_index = 10
    elif mutation == 'wrong_feature': c.bindings[0].feature_id = 'FEAT-002'
    elif mutation == 'bad_source': c.source_quotes = ['원문에 없는 내용']
    elif mutation == 'missing_target': c.bindings = []
    elif mutation == 'duplicate_binding': c.bindings.append(c.bindings[0].model_copy())
    elif mutation == 'no_original_feature': facts[0]['feature_ids'] = []; c.bindings = []
    elif mutation == 'inactive_original_feature': facts[0]['feature_ids'] = ['FEAT-999']; c.bindings[0].feature_id = 'FEAT-999'
    assert receipt_errors(r, facts, review_segments(TEXT), features(DOC), allow_classification_disputes=True)


@pytest.mark.parametrize('mutation', ['claim','quotes','feature_ids','withdrawn','undecided','count','scope','duplicate','unrelated'])
def test_scoped_classification_cannot_modify_protected_identity_or_unrelated_facts(mutation):
    inv = make_inventory(); inv.segments[0].facts.append(SourceCondition(
        claim='같은 구간의 다른 조건', disposition='withdrawn', feature_ids=[],
        quotes=[review_segments(TEXT)[0]], reason='철회 유지'))
    facts = condition_records(inv)
    r = CompletionCoverageReview(checks=[make_receipt(facts[0], 'covered'),
        make_receipt(facts[1], 'not_required'), make_receipt(facts[2], 'covered')])
    def bad(p):
        rows = deepcopy(p['classification_scope'])
        f = rows[0]['facts'][0]; f['disposition'] = 'required'
        if mutation == 'claim': f['claim'] += ' 새 조건'
        elif mutation == 'quotes': f['quotes'] = ['작업자']
        elif mutation == 'feature_ids': f['feature_ids'] = ['FEAT-002']
        elif mutation in ('withdrawn', 'undecided'): f['disposition'] = mutation
        elif mutation == 'count': rows[0]['facts'].pop()
        elif mutation == 'scope': rows[0]['source_ref'] = 1
        elif mutation == 'duplicate': rows.append(deepcopy(rows[0]))
        elif mutation == 'unrelated': rows[0]['facts'][1]['disposition'] = 'required'
        return CompletionInventory(segments=rows)
    m = WireAdapter(inv, r, reclassify=bad)
    b = RecoveryBudget(1); a = CompletionAuditor(m, budget=b)
    with pytest.raises(ModelError): a.audit(TEXT, DOC)
    assert len(m.requests) == 3 and b.remaining == 0
    assert not a.reviews and next(iter(a.inventories.values())) == inv


def test_mixed_forward_and_reverse_conflict_is_independently_resolved():
    inv = make_inventory(); facts = condition_records(inv)
    r = CompletionCoverageReview(checks=[make_receipt(facts[0], 'covered'), make_receipt(facts[1], 'not_required')])
    def reclassify(p):
        rows = deepcopy(p['classification_scope'])
        for row in rows:
            row['facts'][0]['disposition'] = 'required' if row['source_ref'] == 0 else 'other'
        return CompletionInventory(segments=rows)
    m = WireAdapter(inv, r, reclassify=reclassify)
    assert CompletionAuditor(m).audit(TEXT, DOC) == []
    assert m.requests[2][0]['disputed_fact_ids'] == ['S0-F0', 'S1-F0']


def test_budget_exhaustion_does_not_call_reclassification():
    inv = make_inventory(); facts = condition_records(inv)
    r = CompletionCoverageReview(checks=[make_receipt(facts[0], 'covered'), make_receipt(facts[1], 'covered')])
    m = WireAdapter(inv, r); a = CompletionAuditor(m, budget=RecoveryBudget(0))
    with pytest.raises(ModelError, match='독립 판단'): a.audit(TEXT, DOC)
    assert len(m.requests) == 2 and not a.reviews


def test_real_gpt_v2_179_receipt_failure_replay():
    fixture = json.loads((Path(__file__).parent/'fixtures'/'gpt_completion_conflict_replay.json').read_text(encoding='utf-8'))
    text = fixture['source_text']; inv = CompletionInventory.model_validate(fixture['inventory'])
    doc = fixture['candidate_requirements']; r = CompletionCoverageReview.model_validate(fixture['review'])
    facts = condition_records(inv); segments = review_segments(text)
    assert not inventory_errors(inv, segments, features(doc), {})
    assert receipt_errors(r, facts, segments, features(doc)) == ['completion_coverage_incomplete_covered_binding'] * 5
    assert not receipt_errors(r, facts, segments, features(doc), allow_classification_disputes=True)
    # This historical response also contains a forward dispute on an exception label.
    # New independent classifications below are simulated, not historical API output.
    def simulated_reclassification(p):
        rows = deepcopy(p['classification_scope'])
        for row in rows:
            for n, fact in enumerate(row['facts']):
                fid = f"S{row['source_ref']}-F{n}"
                if fid in p['disputed_fact_ids']:
                    fact['disposition'] = 'other' if fid == 'S100-F0' else 'required'
                    fact['reason'] = '독립 재분류 응답 모의'
        return CompletionInventory(segments=rows)
    m = WireAdapter(inv, r, reclassify=simulated_reclassification); trace = []; b = RecoveryBudget(3)
    a = CompletionAuditor(m, budget=b, trace=lambda s,p: trace.append((s,deepcopy(p))))
    original = deepcopy(doc)
    problems = a.audit(text, doc)
    # The recorded candidate may still contain genuine missing/uncertain conditions.
    assert doc == original and len(m.requests) == 3 and b.remaining == 2
    ids = m.requests[-1][0]['disputed_fact_ids']
    assert ids == ['S100-F0','S23-F0','S30-F0','S37-F0','S44-F0','S51-F0']
    verified = next(p for s,p in trace if s == 'completion_coverage_verified')
    merged = CompletionCoverageReview.model_validate(verified['review'])
    assert len(merged.checks) == 179
    assert not receipt_errors(merged, verified['facts'], segments, features(doc))
    assert problems == a.audit(text, doc) and len(m.requests) == 3
    # All original non-conflicting receipts survived unchanged, regardless of their order.
    assert {c.fact_id:c for c in r.checks if c.fact_id not in ids} == {
        c.fact_id:c for c in merged.checks if c.fact_id not in ids}


def test_partial_retry_preserves_good_receipts_and_routes_reverse_conflict_once():
    inv = make_inventory(); facts = condition_records(inv)
    r = CompletionCoverageReview(checks=[make_receipt(facts[0], 'covered'), make_receipt(facts[1], 'covered')])
    def respond(p):
        result = r.model_copy(deep=True)
        if 'retry_fact_ids' not in p:
            # First response has a genuinely invalid binding plus a structurally valid conflict.
            result.checks[0].bindings[0].criterion_index = 999
        else:
            assert p['retry_fact_ids'] == ['S0-F0']
            result.checks = [result.checks[0]]
        return result
    m = WireAdapter(inv, respond); b = RecoveryBudget(5)
    a = CompletionAuditor(m, budget=b)
    assert a.audit(TEXT, DOC) == []
    assert len(m.requests) == 4 and b.remaining == 3
