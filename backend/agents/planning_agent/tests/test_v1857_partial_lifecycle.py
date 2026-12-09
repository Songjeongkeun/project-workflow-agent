"""18.57 offline regression: durable item decisions and bounded recovery."""
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
import pytest
from core.model_runtime import ModelError, RecoveryBudget, run_model_stage
from core.planning_schema import AdvisoryDraft, CompletionReview, ProjectState, Template, validate_state, validate_transition
from core.planning_logic import TurnResult
from proposals.proposal_flow import (active_items, apply_decision, create_proposal, migrate_legacy_partial,
    pending_batch, proposal_text, record_source_review, invalidate_stale, handoff_status)
from tests.test_required8_regression import TEMPLATE, ready_state, draft_for, F


def fixture():
    t=Template(TEMPLATE); s=ready_state(t)
    p=SimpleNamespace(template=t,suggest=Mock(side_effect=lambda x:draft_for(s,x['requirements'])),review_completion=Mock(return_value=CompletionReview(conflicts=[])))
    r=TurnResult(state=s); create_proposal(p,r,RecoveryBudget()); assert not r.reviews
    return t,p,r.state


def decision(t,p,s,cmd):
    r=apply_decision(p,s,cmd); assert not r.reviews,r.reviews
    record_source_review(t,s,r);validate_transition(t,s,r.state,cmd)
    return r.state


def test_consecutive_partial_and_persistence():
    t,p,s=fixture(); original=pending_batch(s).draft.model_copy(deep=True)
    s=decision(t,p,s,'/approve P0001 C1')
    assert p.suggest.call_count==1 and p.review_completion.call_count==1
    s=ProjectState.model_validate_json(s.model_dump_json());validate_state(t,s)
    assert pending_batch(s).draft==original
    assert [i for i,_,_ in active_items(pending_batch(s))]==['T1','T2']
    r=TurnResult(state=s);create_proposal(p,r,RecoveryBudget(),force=True)
    assert p.suggest.call_count==1
    s=decision(t,p,s,'/approve P0001 T1');s=decision(t,p,s,'/approve P0001 T2')
    assert pending_batch(s) is None and handoff_status(t,s)['status']=='ready'
    assert s.advisory_batches[0].draft==original
    assert len(s.advisory_batches[0].decision_history)==3
    assert p.suggest.call_count==1


def test_reject_and_invalid_ids_no_calls():
    t,p,s=fixture();before=t.export(s); calls=(p.suggest.call_count,p.review_completion.call_count)
    s=decision(t,p,s,'/reject P0001 T1')
    assert t.export(s)==before
    assert '[T1]' not in proposal_text(s)
    for cmd in ('/approve P0001 T1','/approve P0001 C99','/approve P0001 C1,C1','/approve P9999'):
        r=apply_decision(p,s,cmd);assert r.reviews and t.export(r.state)==before
    assert (p.suggest.call_count,p.review_completion.call_count)==calls
    s=decision(t,p,s,'/approve P0001 C1')
    assert handoff_status(t,s)['status']!='ready'


def test_excluded_feature_invalidates_only_related():
    t,p,s=fixture();s.cells[F+'included_in_release@R0001'].value=False
    invalidate_stale(t,s)
    assert 'C1' in pending_batch(s).invalidated_items
    assert apply_decision(p,s,'/approve P0001 C1').reviews


FIXTURES = Path(__file__).parent / 'fixtures'


def archived_state():
    raw = json.loads((FIXTURES / 'claude_required05_approval_replay.json').read_text(encoding='utf-8'))
    return ProjectState.model_validate(raw['state'])


def regeneration_replay():
    return json.loads((FIXTURES / 'claude_required05_regeneration_replay.json').read_text(encoding='utf-8'))


def test_legacy_partial_recovery_real_state():
    t=Template(TEMPLATE);s=archived_state()
    assert not s.advisory_batches[0].decision_history
    validate_state(t,s);before=t.export(s)
    assert migrate_legacy_partial(t,s);validate_state(t,s)
    assert before==t.export(s)
    b=pending_batch(s); assert b.id=='P0001' and b.selected==['C2','C6','C7']
    assert len(active_items(b))==10 and b.active_review_digest is None
    assert not migrate_legacy_partial(t,s)


def test_recorded_grammar_then_semantic_error_recovery():
    errors=regeneration_replay()['failures']
    assert [e['kind'] for e in errors[:2]]==['provider_schema_complexity','candidate_validation']
    t,p,s=fixture(); draft=pending_batch(s).draft
    model=Mock(side_effect=[ModelError('recorded grammar failure',kind=errors[0]['kind']),draft,draft])
    check=Mock(side_effect=[errors[1]['issues'],[]]);budget=RecoveryBudget()
    assert run_model_stage(model,{},AdvisoryDraft,'advisory_proposal',check=check,budget=budget)==draft
    assert model.call_count==3 and budget.remaining==3
    assert model.call_args.args[0]['recovery_feedback']['issues']==errors[1]['issues']


def test_repeated_failure_stops_and_budget_bound():
    t,p,s=fixture();draft=pending_batch(s).draft
    model=Mock(return_value=draft);budget=RecoveryBudget()
    with pytest.raises(ModelError):
        run_model_stage(model,{},AdvisoryDraft,'advisory_proposal',budget=budget,check=lambda _:['same'])
    assert model.call_count==2 and budget.remaining==4
    model.reset_mock();budget=RecoveryBudget(0)
    with pytest.raises(ModelError):
        run_model_stage(model,{},AdvisoryDraft,'advisory_proposal',budget=budget,check=lambda _:['same'])
    assert model.call_count==1 and budget.remaining==0


def test_real_candidate_selective_repair_preserves_other_features():
    t=Template(TEMPLATE);s=archived_state()
    assert pending_batch(s) is None
    replay=regeneration_replay()
    captured=AdvisoryDraft.model_validate(replay['candidate'])
    verdict=CompletionReview.model_validate(replay['verdict'])
    # The model's corrected answer is simulated, not a live semantic verdict.
    corrected=captured.model_copy(deep=True)
    conflict=verdict.conflicts[0]
    target=next(c for c in corrected.completion if c.feature_id==conflict.feature_id)
    target.criteria[conflict.criterion_index]='확정된 입력 검증, 권한, 중복 방지와 예약 가능 조건을 모두 충족한 경우에만 신청이 정상 접수된다.'
    other=next(c for c in corrected.completion if c.feature_id!=conflict.feature_id)
    other.criteria=['unrelated changed content']
    # Recreate old regeneration path, rather than the new migration path.
    before=t.export(s); r=TurnResult(state=s)
    model=Mock(side_effect=[ModelError('grammar',kind='provider_schema_complexity'),captured,corrected])
    reviewer=Mock(side_effect=[verdict,CompletionReview(conflicts=[])])
    p=SimpleNamespace(template=t,suggest=model,review_completion=reviewer)
    budget=RecoveryBudget();create_proposal(p,r,budget,force=True)
    assert not r.reviews,r.reviews
    assert model.call_count==3 and reviewer.call_count==2 and budget.remaining==2
    assert t.export(r.state)==before
    draft=pending_batch(r.state).draft
    assert next(c for c in draft.completion if c.feature_id==other.feature_id)==next(c for c in captured.completion if c.feature_id==other.feature_id)
    assert next(c for c in draft.completion if c.feature_id==conflict.feature_id)==target
