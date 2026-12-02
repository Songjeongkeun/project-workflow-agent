"""18.59: recorded negative responses plus simulated corrective responses.
No live API; the real Claude adapter is exercised through its mocked HTTP stream.
"""
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
import pytest
from core.model_runtime import ModelError, RecoveryBudget, current_recovery_budget, run_model_stage
from core.claude_runtime import ClaudeSettings
from core.planning_schema import AdvisoryDraft, CompletionReview, CompletionConflict, ProjectState, Template, REVIEW_VERSION, validate_state
from core.planning_logic import Source, TurnResult
from extraction.structured_contracts import StructuredDraft
from extraction.structured_candidate import inspect_candidate
from proposals.proposal_flow import create_proposal, digest, handoff_status, pending_batch, apply_decision, record_source_review
from tests.test_claude_runtime import Result, StatusError, runtime_for
from tests.test_stage2_slot_extraction import claude_message, decode_claude_payload
from tests.test_v1854_grammar_fallback import MESSAGE
from tests.test_required8_regression import TEMPLATE

FIXTURE = Path(__file__).parent/'fixtures'/'v1859_studyroom_recovery_replay.json'
FIXES = {
    'FEAT-001': '학생은 본인의 예약만 취소할 수 있으며 다른 학생의 예약 취소는 차단된다.',
    'FEAT-003': '동일 학생이 같은 날 이미 2건을 예약한 상태에서 추가 신청하면 차단되고, 2건 미만이면 이 횟수 제한 자체로는 차단되지 않는다. 다른 접수 조건은 별도로 적용된다.',
    'FEAT-006': '예약 시작 후 15분 이내에 이용 확인을 완료하지 않으면 해당 예약은 자동 취소된다. 15분 이내에 확인하면 이 미확인 자동 취소 규칙은 발동하지 않는다.',
}

def captured():
    data=json.loads(FIXTURE.read_text(encoding='utf-8'))
    assert sha256(data['source_text'].encode()).hexdigest()==data['source_digest']
    template=Template(TEMPLATE)
    source=Source(data['source_text'])
    result,report=inspect_candidate(template,ProjectState(),StructuredDraft.model_validate(data['extracted_draft']),source,0,len(source.text))
    assert not report.issues
    state=result.state
    assert template.export(state)==data['requirements']
    state.source_review_status='verified';state.source_review_digest=digest(data['requirements']);state.source_review_version=REVIEW_VERSION
    validate_state(template,state)
    assert [f['kind'] for f in data['failures']]==['provider_schema_complexity','candidate_validation','provider_schema_complexity']
    return template,state,AdvisoryDraft.model_validate(data['candidate']),CompletionReview.model_validate(data['verdict'])


def corrected(scope, *, bad=None):
    d=AdvisoryDraft.model_validate(scope['draft'])
    targets={(x['feature_id'],x['criterion_index']) for x in scope['repair_scope']['targets']}
    for c in d.completion:
        for i in range(len(c.criteria)):
            c.criteria[i]=FIXES[c.feature_id] if (c.feature_id,i) in targets else 'unrelated mutation must not persist'
    if bad=='missing': d.completion.pop()
    if bad=='duplicate': d.completion.append(d.completion[0].model_copy(deep=True))
    if bad=='count': d.completion[0].criteria.pop()
    if bad=='no_progress': return AdvisoryDraft.model_validate(scope['draft'])
    if bad=='structure':
        c=d.completion[0];idx=next(i for fid,i in targets if fid==c.feature_id)
        # One target duplicates its original untouched criterion.
        c.criteria[idx]=scope['draft']['completion'][0]['criteria'][0]
    return d


def expected_draft(candidate, verdict):
    d=candidate.model_copy(deep=True)
    for c in verdict.conflicts:
        next(v for v in d.completion if v.feature_id==c.feature_id).criteria[c.criterion_index]=FIXES[c.feature_id]
    return d


def grammar():
    return StatusError(400,'invalid_request_error',MESSAGE)


def replay(*, first_grammar=True, repair_grammar=False, repair_fault=None, budget_count=5, fail_review=False, initial_review_failure=False):
    t,s,candidate,verdict=captured(); before=t.export(s); events=[];gen=[];rev=[]
    # v18.60 recognizes the recorded retention requirement as a required storage
    # role. Keep the historical fixture unchanged; simulate the additional
    # technology receipt here to isolate the original grammar/semantic faults.
    from core.planning_schema import SuggestedTechnology
    candidate.technology.append(SuggestedTechnology(choice='PostgreSQL',area='database',reason='보존 기간과 동시 예약 데이터의 지속 저장'))
    def handler(**wire):
        req=decode_claude_payload(wire)
        if wire['model']=='claude-test-reviewer':
            rev.append((wire,req))
            if initial_review_failure and len(rev)==1: raise ConnectionError('review connection')
            if fail_review and len(rev)>1: raise StatusError(401,'authentication_error','unauthorized')
            index=len(rev)-(1 if initial_review_failure else 0)
            return claude_message((verdict if index==1 else CompletionReview(conflicts=[])).model_dump_json())
        gen.append((wire,req))
        if first_grammar and len(gen)==1: raise grammar()
        if 'repair_scope' not in req:
            return claude_message(candidate.model_dump_json())
        scoped=[v for _,v in gen if 'repair_scope' in v]
        if repair_grammar and 'output_config' in wire: raise grammar()
        if repair_fault and len(scoped)==1:
            if repair_fault=='connection': raise ConnectionError('temporary')
            if repair_fault=='schema': return claude_message('invalid JSON')
            if repair_fault=='auth': raise StatusError(401,'authentication_error','unauthorized')
            return claude_message(corrected(req,bad=repair_fault).model_dump_json())
        return claude_message(corrected(req).model_dump_json())
    runtime=runtime_for(handler,settings=ClaudeSettings('claude-test-generator','claude-test-reviewer'))
    trace=lambda event,data:events.append((event,data))
    p=SimpleNamespace(template=t,suggest=lambda req:runtime.request(req,'system','task',AdvisoryDraft,trace=trace),
        review_completion=lambda req:runtime.request(req,'system','review',CompletionReview,review=True,trace=trace))
    result=TurnResult(state=s);budget=RecoveryBudget(budget_count)
    create_proposal(p,result,budget,trace=trace,force=True)
    assert t.export(result.state)==before
    validate_state(t,result.state)
    assert budget.remaining>=0
    return t,result,p,candidate,verdict,budget,gen,rev,events


def assert_success(run):
    t,r,p,original,verdict,budget,gen,rev,events=run
    assert not r.reviews, r.reviews
    batch=pending_batch(r.state);assert batch is not None
    assert batch.draft==expected_draft(original,verdict)
    assert batch.draft.technology==original.technology
    assert r.state.proposal_generation_status=='pending'
    assert handoff_status(t,r.state)['requirements'] is None
    assert current_recovery_budget() is None
    assert len(rev)>=2
    assert AdvisoryDraft.model_validate(rev[-1][1]['draft'])==batch.draft
    return batch


def test_exact_recorded_native_grammar_semantic_then_correction_uses_fallback_and_rechecks():
    # In the recorded third native call the server rejects the same grammar.
    # The corrected path must never issue that native request.
    run=replay(first_grammar=True,repair_grammar=True)
    batch=assert_success(run);t,r,p,original,v,budget,gen,rev,events=run
    assert [bool(w.get('output_config')) for w,_ in gen]==[True,False,False]
    assert len(rev)==2 and budget.remaining==2
    req=gen[-1][1]
    assert {c['feature_id'] for c in req['draft']['completion']}=={'FEAT-001','FEAT-003','FEAT-006'}
    assert len(req['repair_feedback']['issues'])==3 and 'previous_response' not in req['recovery_feedback']
    assert not req['draft']['technology']
    # The verified proposal still requires explicit approval, then uses its receipt.
    approved=apply_decision(p,r.state,'/approve P0001',budget=RecoveryBudget())
    assert not approved.reviews, approved.reviews
    record_source_review(t,r.state,approved)
    assert len(gen)==3 and len(rev)==2
    assert handoff_status(t,approved.state)['status']=='ready'
    assert len(t.export(approved.state)['release_scope']['features'])==6


@pytest.mark.parametrize('first_grammar,repair_grammar',[(False,False),(False,True),(True,False)])
def test_both_grammar_orders_and_normal_semantic_repair(first_grammar,repair_grammar):
    run=replay(first_grammar=first_grammar,repair_grammar=repair_grammar)
    assert_success(run);_,_,_,_,_,budget,gen,rev,_=run
    assert len(gen)==(3 if first_grammar or repair_grammar else 2)
    assert len(rev)==2 and budget.remaining==(2 if first_grammar or repair_grammar else 3)
    assert bool(gen[-1][0].get('output_config')) is (not(first_grammar or repair_grammar))


@pytest.mark.parametrize('fault',['connection','schema','missing','duplicate','count','no_progress','structure'])
def test_semantic_anchor_and_fallback_survive_new_correction_failure(fault):
    run=replay(repair_fault=fault)
    assert_success(run);_,_,_,_,_,budget,gen,rev,_=run
    assert [bool(w.get('output_config')) for w,_ in gen]==[True,False,False,False]
    assert len(rev)==2 and budget.remaining==1
    a,b=gen[-2][1],gen[-1][1]
    assert a['repair_scope']==b['repair_scope'] and a['draft']==b['draft'] and a['repair_feedback']==b['repair_feedback']


@pytest.mark.parametrize('remaining,expected_generations,expected_remaining',[(0,1,0),(1,2,0),(2,2,1)])
def test_insufficient_budget_does_not_start_unverifiable_correction(remaining,expected_generations,expected_remaining):
    t,r,p,c,v,budget,gen,rev,events=replay(budget_count=remaining)
    assert r.reviews and pending_batch(r.state) is None and r.state.proposal_generation_status=='failed'
    assert len(gen)==expected_generations and budget.remaining==expected_remaining
    assert handoff_status(t,r.state)['requirements'] is None


@pytest.mark.parametrize('fault',['auth','review'])
def test_terminal_failure_preserves_confirmed_data_and_unresolved_semantic_diagnostics(fault):
    t,r,p,c,v,budget,gen,rev,events=replay(repair_fault='auth' if fault=='auth' else None,fail_review=fault=='review')
    assert r.reviews and pending_batch(r.state) is None
    assert r.state.proposal_generation_status=='failed'
    assert 'request_rejected' in r.state.proposal_error_codes
    assert any(x.startswith('completion[FEAT-001]') for x in r.state.proposal_error_codes)
    assert handoff_status(t,r.state)['requirements'] is None
    assert current_recovery_budget() is None


def test_review_transport_retry_does_not_restart_generation():
    run=replay(initial_review_failure=True)
    assert_success(run);_,_,_,_,_,budget,gen,rev,_=run
    assert len(gen)==3 and len(rev)==3 and budget.remaining==1


def test_fallback_is_scoped_to_model_contract_and_turn():
    calls=[]
    def handler(**kw):
        calls.append(kw)
        if len(calls)==1:raise grammar()
        if len(calls) in (2,3,5):return claude_message('{"count":1,"text":"ok"}')
        return claude_message(CompletionReview(conflicts=[]).model_dump_json())
    rt=runtime_for(handler);budget=RecoveryBudget()
    call=lambda p:rt.request(p,'system','task',Result)
    run_model_stage(call,{},Result,'first',budget=budget)
    run_model_stage(call,{},Result,'second',budget=budget)
    run_model_stage(lambda p:rt.request(p,'system','task',CompletionReview),{},CompletionReview,'different_contract',budget=budget)
    run_model_stage(call,{},Result,'new_turn',budget=RecoveryBudget())
    assert [bool(c.get('output_config')) for c in calls]==[True,False,False,True,True]
    assert budget.remaining==4 and current_recovery_budget() is None


def test_same_contract_different_model_is_not_forced_to_fallback():
    calls=[]
    def handler(**kw):
        calls.append(kw)
        if len(calls)==1:raise grammar()
        return claude_message('{"count":1,"text":"ok"}')
    rt=runtime_for(handler);budget=RecoveryBudget()
    for review in (False,True):
        run_model_stage(lambda p:rt.request(p,'system','task',Result,review=review),{},Result,'task',budget=budget)
    assert [bool(c.get('output_config')) for c in calls]==[True,False,True]


@pytest.mark.parametrize('stage',['advisory_proposal','structured_extract','simple_question_review'])
def test_mixed_transport_failures_in_either_order(stage):
    for kinds in [('provider_schema_complexity','response_schema'),('response_schema','provider_schema_complexity'),('connection','server_transient')]:
        calls=[];budget=RecoveryBudget();draft=Result(count=1,text='ok')
        def model(req):
            calls.append(req)
            if len(calls)<=2:raise ModelError('mock',kind=kinds[len(calls)-1])
            return draft
        assert run_model_stage(model,{},Result,stage,budget=budget)==draft
        assert len(calls)==3 and budget.remaining==3


def test_output_length_recovery_survives_later_schema_error():
    calls=[]
    def handler(**kw):
        calls.append(kw)
        if len(calls)==1:
            msg=claude_message('{"count":1');msg.stop_reason='max_tokens';return msg
        if len(calls)==2:return claude_message('not json')
        return claude_message('{"count":1,"text":"ok"}')
    rt=runtime_for(handler);budget=RecoveryBudget()
    run_model_stage(lambda p:rt.request(p,'system','task',Result),{},Result,'task',budget=budget)
    assert calls[1]['max_tokens']>calls[0]['max_tokens'] and calls[2]['max_tokens']==calls[1]['max_tokens']
    assert budget.remaining==3


def test_budget_cap_across_different_failures_and_repeated_nonprogress():
    draft=Result(count=1,text='ok');kinds=['connection','server_transient','response_length','response_schema','provider_schema_complexity','rate_limited_transient']
    calls=[];budget=RecoveryBudget()
    def model(req):
        calls.append(req);raise ModelError('mock',kind=kinds[len(calls)-1])
    with pytest.raises(ModelError):run_model_stage(model,{},Result,'task',budget=budget)
    assert len(calls)==6 and budget.remaining==0
    calls=[];budget=RecoveryBudget()
    with pytest.raises(ModelError):run_model_stage(lambda req:calls.append(req) or draft,{},Result,'advisory_proposal',budget=budget,check=lambda _:['same error'])
    assert len(calls)==2 and budget.remaining==4


def test_nested_failed_stage_does_not_trigger_outer_retry():
    calls=[];budget=RecoveryBudget();draft=Result(count=1,text='ok')
    def outer(req): calls.append('generate');return draft
    def inner(req): calls.append('review');raise ModelError('connection',kind='connection')
    with pytest.raises(ModelError) as err:
        run_model_stage(outer,{},Result,'outer',budget=budget,check=lambda _:run_model_stage(inner,{},Result,'inner',budget=budget))
    assert err.value.failed_stage=='inner' and calls==['generate','review','review'] and budget.remaining==4
