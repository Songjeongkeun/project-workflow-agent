"""v9.1: preserve verification scheduling and the managed turn contract.

All model replies are controlled. The auditor and process_turn are real; the
original graph/persistence test separately requires the real LangGraph package.
"""
from copy import deepcopy

import pytest

from core.model_runtime import ModelError, RecoveryBudget
from core.planning_logic import review_segments
from core.planning_schema import ProjectState
from extraction.completion_coverage import (
    CompletionAuditor, CompletionInventory, CompletionCoverageReview,
    CompletionReceipt, CriterionBinding, SourceCondition, SourceConditionSegment,
    features,
)
from tests.test_completion_binding_v9 import Adapter, document, TEXT, FID
from tests.test_v1883_request_and_receipts import _basic_six_steps_case
from updates.answer_flow import process_turn
from storage.request_state import record_failed_input


class ReclassifyingAdapter(Adapter):
    """Retain a covered fact after a separate fact's classification dispute."""
    def __init__(self, direction='forward', *, resolve=True):
        super().__init__()
        self.direction = direction
        self.resolve = resolve
        self.text = TEXT + '\n' + ('자료는 30일 보관한다.' if direction == 'forward'
                                   else '저장 결과를 사용자에게 표시한다.')
        self.segments = review_segments(self.text)
        assert len(self.segments) == 2

    def completion_inventory(self, p):
        self.calls.append('inventory')
        second = 'required' if self.direction == 'forward' else 'other'
        if 'classification_disputes' in p and self.resolve:
            second = 'other' if self.direction == 'forward' else 'required'
        rows = [SourceConditionSegment(source_ref=s['index'], facts=[SourceCondition(
            claim=s['text'], quotes=[s['text']], feature_ids=[FID],
            disposition='required' if s['index'] == 0 else second, reason='검토 대상의 원문 조건')])
            for s in p['source_segments']]
        return CompletionInventory(segments=rows)

    def review_completion_coverage(self, p):
        self.calls.append('coverage')
        criteria = features(p['candidate_requirements'])[FID]['done_criteria']
        return CompletionCoverageReview(checks=[CompletionReceipt(
            fact_id=f['fact_id'], decision=('not_required' if f['source_ref'] == 1 and self.direction == 'forward' else 'covered'),
            bindings=[] if f['source_ref'] == 1 and self.direction == 'forward' else [
                CriterionBinding(feature_id=FID, criterion_index=0, criterion_quote=criteria[0])],
            missing_feature_ids=[], source_quotes=f['quotes'], reason='독립 완료 조건 검토')
            for f in p['source_conditions']])


@pytest.mark.parametrize('direction,classification_calls', [('forward', 4), ('reverse', 3)])
@pytest.mark.parametrize('verify_first', [False, True])
def test_reclassification_preserves_binding_verification_schedule(direction, classification_calls, verify_first):
    model = ReclassifyingAdapter(direction)
    budget = RecoveryBudget(5)
    events = []
    auditor = CompletionAuditor(model, budget=budget, trace=lambda e,v:events.append((e,v)))
    d = document('신청을 저장하고 결과 목록과 처리 결과를 표시한다.')
    original = deepcopy(d)
    # For forward reclassification the old v9 recursive call used the default
    # True and spent a binding review even though the caller explicitly deferred it.
    assert auditor.audit(model.text, d, verify_bindings=verify_first) == []
    assert model.calls[:classification_calls] == ['inventory','coverage','inventory'] + (['coverage'] if direction == 'forward' else [])
    assert len(model.binding_calls) == int(verify_first)
    assert budget.remaining == 4
    assert auditor.audit(model.text, d, verify_bindings=False) == []
    assert len(model.binding_calls) == int(verify_first)
    assert auditor.audit(model.text, d, verify_bindings=True) == []
    assert auditor.audit(model.text, d, verify_bindings=True) == []
    assert len(model.binding_calls) == 1
    assert len(model.calls) == classification_calls + 1
    assert len(model.binding_calls[0]['bindings']) == (1 if direction == 'forward' else 2)
    assert sum(e == 'completion_binding_review_scope' for e,_ in events) == 1
    assert budget.remaining == 4 and d == original


@pytest.mark.parametrize('verify_bindings', [False, True])
@pytest.mark.parametrize('remaining,resolve', [(0, True), (5, False)])
def test_unresolved_reclassification_never_runs_binding_review(verify_bindings, remaining, resolve):
    model = ReclassifyingAdapter(resolve=resolve)
    budget = RecoveryBudget(remaining)
    d = document()
    with pytest.raises(ModelError) as err:
        CompletionAuditor(model, budget=budget).audit(model.text, d, verify_bindings=verify_bindings)
    assert 'completion_classification_disagreement' in err.value.issues
    assert not model.binding_calls
    assert budget.remaining == max(0, remaining-1)


def _turn(case, state, kind, *, budget=None, trace=None):
    t, before, key, criteria, added, texts, current, calls, processor = case
    current['kind'] = kind
    return process_turn(processor, state, texts[kind], budget=budget if budget is not None else RecoveryBudget(5),
                        trace=trace, request_plan_verified=True)


def test_managed_turn_contract_add_delete_and_state_roundtrip(tmp_path):
    case = _basic_six_steps_case(enable_optional_binding_audit=True)
    t, state, key, criteria, added, texts, current, calls, processor = case
    expected = t.export(state)
    for kind in ('retention','addition','deletion'):
        budget = RecoveryBudget(5)
        result = _turn(case, state, kind, budget=budget)
        assert result.request_verified and not result.input_rejected, result.reviews
        assert budget.remaining == 5
        state = result.state
        assert state.cells[key].value == (criteria+[added] if kind == 'addition' else criteria)
        path = tmp_path/'state.json'
        path.write_text(state.model_dump_json(), encoding='utf-8')
        state = ProjectState.model_validate_json(path.read_text(encoding='utf-8'))
        assert t.export(state) == t.export(result.state)
    expected['data_rules']['storage_and_management'] = expected['data_rules']['storage_and_management'].replace('90일','60일')
    assert t.export(state) == expected
    assert [(kind, name) for kind,name,_ in calls if name == 'CompletionBindingReview'] == [('addition','CompletionBindingReview')]


@pytest.mark.parametrize('status', ['insufficient','uncertain'])
def test_managed_turn_disagreement_preserves_state_and_explicit_retry(status):
    case = _basic_six_steps_case(enable_optional_binding_audit=True)
    t, state, key, criteria, added, texts, current, calls, processor = case
    current['binding_status'] = status
    original = state.model_dump(mode='json')
    events = []
    budget = RecoveryBudget(5)
    rejected = _turn(case, state, 'addition', budget=budget, trace=lambda e,v:events.append((e,v)))
    assert rejected.input_rejected and not rejected.request_verified
    assert rejected.state.model_dump(mode='json') == original
    assert state.model_dump(mode='json') == original
    assert budget.remaining == 5
    assert any(e=='turn_rejected' and v['failed_stage']=='completion_binding_semantics' for e,v in events)
    # The real graph normally records the rejected request. Exercise the actual
    # storage helper explicitly in this graph-independent turn test.
    record_failed_input(rejected.state, texts['addition'], '독립 근거 검토 불일치')
    pending = ProjectState.model_validate_json(rejected.state.model_dump_json())
    assert len(pending.input_requests)==1 and pending.input_requests[0].status=='pending'
    current['binding_status'] = 'supported'
    accepted = _turn(case, pending, 'addition')
    assert accepted.request_verified and not accepted.input_rejected, accepted.reviews
    assert accepted.state.cells[key].value == criteria+[added]
    assert accepted.state.input_requests[0].status == 'resolved'
    assert pending.input_requests[0].status == 'pending'
    assert [(kind, name) for kind,name,_ in calls if name=='CompletionBindingReview']==[('addition','CompletionBindingReview')]*2


def test_default_managed_turn_restores_original_add_delete_without_extra_model_call():
    case = _basic_six_steps_case()
    t, state, key, criteria, added, texts, current, calls, processor = case
    expected = t.export(state)
    for kind in ('retention','addition','deletion'):
        budget = RecoveryBudget(5)
        result = _turn(case, state, kind, budget=budget)
        assert result.request_verified and not result.input_rejected, result.reviews
        assert budget.remaining == 5
        state = ProjectState.model_validate_json(result.state.model_dump_json())
        assert state.cells[key].value == (criteria+[added] if kind == 'addition' else criteria)
    expected['data_rules']['storage_and_management'] = expected['data_rules']['storage_and_management'].replace('90일','60일')
    assert t.export(state) == expected
    assert not any(name == 'CompletionBindingReview' for _,name,_ in calls)
