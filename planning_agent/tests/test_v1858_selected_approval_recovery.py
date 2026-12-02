"""Real archived state and verdicts; correction/positive verdicts are simulated offline.

Domain-specific expected text belongs in tests only, not production logic.
"""
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
import pytest

from core.model_runtime import ModelError, RecoveryBudget
from core.planning_logic import context
from core.planning_schema import AdvisoryDraft, CompletionReview, ProjectState, Template, validate_state, validate_transition
from proposals.proposal_flow import (active_items, apply_decision, effective_items, handoff_status,
    migrate_legacy_partial, pending_batch, proposal_text, record_source_review)
from tests.test_required8_regression import TEMPLATE

FIXTURE = Path(__file__).parent/'fixtures'/'claude_required05_approval_replay.json'
REPAIRS = {
    'FEAT-001': '계정이 잠금 상태가 아니고 등록된 사내 이메일과 올바른 비밀번호를 입력한 경우 인증 세션을 생성한다. 잠금 기간 중에는 올바른 비밀번호로도 로그인을 차단하며, 미로그인 사용자는 장비 목록과 예약 정보에 접근할 수 없다.',
    'FEAT-005': '취소된 예약이 점유했던 기간을 해제하고, 동일 기간의 새 신청은 권한, 입력 검증, 장비 상태, 중복 및 기간 겹침 등 확정된 모든 예약 조건을 통과한 경우에만 접수한다.',
    'FEAT-010': '일반 직원의 신청에 필수 입력이 모두 있고, 대여 시작일이 신청일 이후 또는 당일이며, 반납 예정일이 대여 시작일 이후 또는 당일이고, 예약 기간이 최대 14일이며, 대여 가능한 점검 중이 아닌 장비에 대해 승인 완료 예약과 기간이 겹치지 않고 동일 사용자·장비·기간 중복 신청도 아닌 경우에만 승인 대기 상태로 접수한다.',
}


def captured():
    raw=json.loads(FIXTURE.read_text(encoding='utf-8'))
    t=Template(TEMPLATE); state=ProjectState.model_validate(raw['state'])
    validate_state(t,state); before=t.export(state)
    assert migrate_legacy_partial(t,state)
    assert t.export(state)==before
    validate_state(t,state)
    return t,state,[CompletionReview.model_validate(v) for v in raw['recorded_verdicts']]


def verdict_for(verdict,*features):
    return CompletionReview(conflicts=[c for c in verdict.conflicts if c.feature_id in features])


def repair(payload):
    draft=AdvisoryDraft.model_validate(payload['draft'])
    assert payload['repair_feedback']['issues']
    for feature in draft.completion:
        targeted={x['criterion_index'] for x in payload['repair_scope']['targets'] if x['feature_id']==feature.feature_id}
        feature.criteria=[REPAIRS[feature.feature_id] if i in targeted else '생성기가 정상 문장까지 잘못 수정한 경우' for i,_ in enumerate(feature.criteria)]
    return draft


def assert_transition(t,before,result,command):
    record_source_review(t,before,result)
    validate_transition(t,before,result.state,command)
    validate_state(t,result.state)


@pytest.mark.parametrize('item,fid', [('C1','FEAT-001'),('C5','FEAT-005'),('C10','FEAT-010')])
def test_actual_negative_verdict_selected_repair_reapproval(item,fid):
    t,s,verdicts=captured(); doc=t.export(s); original=pending_batch(s).draft.model_copy(deep=True)
    before_items=dict((i,v) for i,_,v in active_items(pending_batch(s)))
    reviewer=Mock(side_effect=[verdict_for(verdicts[1],fid),CompletionReview(conflicts=[])])
    generator=Mock(side_effect=repair); p=SimpleNamespace(template=t,suggest=generator,review_completion=reviewer)
    cmd=f'/approve P0001 {item}'; budget=RecoveryBudget(); events=[]
    r=apply_decision(p,s,cmd,budget=budget,trace=lambda stage,data:events.append((stage,data)))
    assert r.saved==1 and r.advisory_reviews and not r.blocking_reviews
    assert_transition(t,s,r,cmd)
    assert t.export(r.state)==doc and pending_batch(r.state).draft==original
    assert pending_batch(r.state).selected==['C2','C6','C7']
    after_items=dict((i,v) for i,_,v in active_items(pending_batch(r.state)))
    assert list(after_items)==list(before_items)
    assert all(after_items[i]==v for i,v in before_items.items() if i!=item)
    idx=next(c.criterion_index for c in verdicts[1].conflicts if c.feature_id==fid)
    assert after_items[item].criteria[idx]==REPAIRS[fid]
    assert all(after_items[item].criteria[i]==v for i,v in enumerate(before_items[item].criteria) if i!=idx)
    assert reviewer.call_count==2 and generator.call_count==1 and budget.remaining==3
    assert all([x['feature_id'] for x in call.args[0]['draft']['completion']]==[fid] for call in reviewer.call_args_list)
    assert all('existing_cells' not in call.args[0] for call in reviewer.call_args_list)
    assert '교정됨' in proposal_text(r.state) and handoff_status(t,r.state)['status']!='ready'
    assert ('proposal_selected_repair' in [stage for stage,_ in events])
    # Simulate closing the program and loading the on-disk state.
    restored=ProjectState.model_validate_json(r.state.model_dump_json());validate_state(t,restored)
    assert proposal_text(restored)==proposal_text(r.state)
    r2=apply_decision(p,restored,cmd,budget=RecoveryBudget())
    assert not r2.reviews and r2.saved==1
    assert_transition(t,restored,r2,cmd)
    assert reviewer.call_count==2 and generator.call_count==1  # exact receipt reused
    expected=json.loads(json.dumps(doc)); next(f for f in expected['release_scope']['features'] if f['id']==fid)['done_criteria']=after_items[item].criteria
    assert t.export(r2.state)==expected
    assert pending_batch(r2.state).id=='P0001' and item in pending_batch(r2.state).selected
    assert len(active_items(pending_batch(r2.state)))==9
    assert apply_decision(p,r2.state,cmd).reviews


def test_grammar_fallback_keeps_semantic_feedback_and_scope():
    t,s,verdicts=captured(); calls=[]
    def suggest(payload):
        calls.append(payload)
        if len(calls)==1:
            raise ModelError('The compiled grammar is too large',kind='provider_schema_complexity')
        return repair(payload)
    p=SimpleNamespace(template=t,suggest=suggest,review_completion=Mock(side_effect=[verdict_for(verdicts[1],'FEAT-001'),CompletionReview(conflicts=[])]))
    budget=RecoveryBudget();r=apply_decision(p,s,'/approve P0001 C1',budget=budget)
    assert r.saved==1 and r.advisory_reviews and budget.remaining==2
    assert calls[1]['recovery_feedback']['kind']=='provider_schema_complexity'
    assert calls[0]['repair_feedback']==calls[1]['repair_feedback']
    assert calls[0]['repair_scope']==calls[1]['repair_scope']
    assert p.review_completion.call_count==2 and len(calls)==2
    assert t.export(r.state)==t.export(s)
    assert_transition(t,s,r,'/approve P0001 C1')


def test_grammar_then_bad_repair_then_valid_within_shared_budget():
    t,s,verdicts=captured(); calls=[]
    def suggest(payload):
        calls.append(payload)
        if len(calls)==1: raise ModelError('grammar',kind='provider_schema_complexity')
        if len(calls)==2: return AdvisoryDraft.model_validate(payload['draft'])  # no progress
        return repair(payload)
    p=SimpleNamespace(template=t,suggest=suggest,review_completion=Mock(side_effect=[verdict_for(verdicts[1],'FEAT-001'),CompletionReview(conflicts=[])]))
    budget=RecoveryBudget();r=apply_decision(p,s,'/approve P0001 C1',budget=budget)
    assert r.saved and r.advisory_reviews and budget.remaining==1
    assert len(calls)==3 and p.review_completion.call_count==2
    assert calls[2]['repair_feedback']==calls[0]['repair_feedback']
    assert calls[2]['recovery_feedback']['issues']==['proposal_repair_no_progress']
    assert_transition(t,s,r,'/approve P0001 C1')


def test_repeated_negative_verdict_stops_without_repeating_generation():
    t,s,verdicts=captured(); bad=verdict_for(verdicts[1],'FEAT-001')
    p=SimpleNamespace(template=t,suggest=Mock(side_effect=repair),review_completion=Mock(return_value=bad))
    budget=RecoveryBudget();r=apply_decision(p,s,'/approve P0001 C1',budget=budget)
    assert not r.saved and r.blocking_reviews and r.state==s
    assert p.suggest.call_count==1 and p.review_completion.call_count==2 and budget.remaining==3


@pytest.mark.parametrize('remaining',[0,1])
def test_insufficient_budget_never_commits_unverified_repair(remaining):
    t,s,verdicts=captured();p=SimpleNamespace(template=t,suggest=Mock(side_effect=repair),review_completion=Mock(return_value=verdict_for(verdicts[1],'FEAT-001')))
    budget=RecoveryBudget(remaining);r=apply_decision(p,s,'/approve P0001 C1',budget=budget)
    assert not r.saved and r.blocking_reviews and r.state==s
    assert p.suggest.call_count==0 and p.review_completion.call_count==1 and budget.remaining==remaining


def test_unrelated_negative_reference_is_not_accepted_or_repaired():
    t,s,verdicts=captured();p=SimpleNamespace(template=t,suggest=Mock(side_effect=repair),review_completion=Mock(return_value=verdicts[0]))
    r=apply_decision(p,s,'/approve P0001 C1',budget=RecoveryBudget())
    assert not r.saved and r.state==s and r.blocking_reviews
    assert p.suggest.call_count==0 and p.review_completion.call_count==2


def test_correction_of_selected_multiple_preserves_other_items_and_requires_reapproval():
    t,s,verdicts=captured();p=SimpleNamespace(template=t,suggest=Mock(side_effect=repair),review_completion=Mock(side_effect=[verdicts[1],CompletionReview(conflicts=[])]))
    cmd='/approve P0001 C1,C3,C5,C10';r=apply_decision(p,s,cmd)
    assert_transition(t,s,r,cmd)
    assert r.saved and r.advisory_reviews and t.export(r.state)==t.export(s)
    b=pending_batch(r.state);assert {x.item_id for x in b.completion_repairs}=={'C1','C5','C10'}
    assert b.selected==['C2','C6','C7']
    assert [x['feature_id'] for x in p.suggest.call_args.args[0]['draft']['completion']]==['FEAT-001','FEAT-005','FEAT-010']
    assert dict((i,v) for i,_,v in active_items(b))['C3']==dict((i,v) for i,_,v in active_items(pending_batch(s)))['C3']
    r2=apply_decision(p,r.state,cmd);assert not r2.reviews
    assert_transition(t,r.state,r2,cmd)
    assert set(pending_batch(r2.state).selected)=={'C1','C2','C3','C5','C6','C7','C10'}
    assert p.review_completion.call_count==2 and p.suggest.call_count==1


def test_approved_correction_history_is_used_in_later_model_context():
    t,s,verdicts=captured();p=SimpleNamespace(template=t,suggest=Mock(side_effect=repair),review_completion=Mock(side_effect=[verdict_for(verdicts[1],'FEAT-001'),CompletionReview(conflicts=[]),CompletionReview(conflicts=[])]))
    r=apply_decision(p,s,'/approve P0001 C1');assert_transition(t,s,r,'/approve P0001 C1')
    r2=apply_decision(p,r.state,'/approve P0001 C1');assert_transition(t,r.state,r2,'/approve P0001 C1')
    # The remaining review is simulated positive; no claim that this is live semantic validation.
    r3=apply_decision(p,r2.state,'/approve P0001');assert not r3.reviews
    assert_transition(t,r2.state,r3,'/approve P0001')
    assert pending_batch(r3.state) is None
    # Archived source review predates the new acceptance-role audit. Proposal
    # approval must preserve history without promoting that old attestation.
    assert handoff_status(t,r3.state)['status']=='semantic_review_required'
    assert context(r3.state)['approved_proposals'][0]['items']['C1']['criteria'][0]==REPAIRS['FEAT-001']


def test_explicit_rejection_after_repair_is_api_free_and_does_not_change_json():
    t,s,verdicts=captured();p=SimpleNamespace(template=t,suggest=Mock(side_effect=repair),review_completion=Mock(side_effect=[verdict_for(verdicts[1],'FEAT-001'),CompletionReview(conflicts=[])]))
    r=apply_decision(p,s,'/approve P0001 C1');assert_transition(t,s,r,'/approve P0001 C1')
    r2=apply_decision(p,r.state,'/reject P0001 C1');assert not r2.reviews
    assert_transition(t,r.state,r2,'/reject P0001 C1')
    assert t.export(r2.state)==t.export(s) and '[C1]' not in proposal_text(r2.state)
    assert apply_decision(p,r2.state,'/approve P0001 C1').reviews
    assert p.review_completion.call_count==2 and p.suggest.call_count==1


def test_changed_confirmed_policy_invalidates_correction_receipt():
    t,s,verdicts=captured();p=SimpleNamespace(template=t,suggest=Mock(side_effect=repair),review_completion=Mock(side_effect=[verdict_for(verdicts[1],'FEAT-001'),CompletionReview(conflicts=[]),CompletionReview(conflicts=[],issues=['변경된 권한 정책과 충돌'])]))
    r=apply_decision(p,s,'/approve P0001 C1');assert_transition(t,s,r,'/approve P0001 C1')
    changed=r.state.model_copy(deep=True)
    changed.cells['policies.eligibility_and_permissions'].value+='\n잠긴 계정은 관리자의 별도 확인을 받아야 한다.'
    from proposals.proposal_flow import digest
    changed.source_review_digest=digest(t.export(changed))
    r2=apply_decision(p,changed,'/approve P0001 C1')
    assert r2.blocking_reviews and r2.state==changed and not r2.saved
    assert p.review_completion.call_count==3 and p.suggest.call_count==1
