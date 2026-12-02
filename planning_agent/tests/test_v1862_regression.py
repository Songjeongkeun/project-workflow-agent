"""Offline incident replay and boundary tests; model responses are not live API calls."""
import json
from pathlib import Path
from copy import deepcopy
from unittest.mock import Mock
from types import SimpleNamespace
from hashlib import sha256
import pytest
from core.planning_schema import (Template, ProjectState, Row, Cell, Evidence, TurnPlan, TurnReview,
    REVIEW_VERSION, Target, validate_state, validate_transition, AdvisoryBatch, AdvisoryDraft, SuggestedTechnology)
from core.planning_logic import coverage_issues, review_segments
from core.model_runtime import RecoveryBudget, ModelError, run_model_stage, recovery_issue_signature
from core.action_routing import slash_command_error, command_for, plan_actions
from planning_agent import build_processor, classification_prompt, ClaudeExtractor
from proposals.proposal_flow import digest
from updates.answer_flow import process_turn
from storage.request_state import record_failed_input
from main import Project

ROOT=Path(__file__).resolve().parents[1]
F='release_scope.features'
D='data_rules.fields'
P='policies.eligibility_and_permissions'
FIXTURE=json.loads((ROOT/'tests/fixtures/v1862_delete_replay.json').read_text(encoding='utf-8'))


def replay_state():
    """Reconstruct state from captured exported JSON, with synthetic historical evidence.
    The two recorded internal IDs are retained. Other IDs are fixture-local.
    This is not a claim that the original persisted State was uploaded.
    """
    t=Template(ROOT/'templates/planning-template.json');s=ProjectState()
    before=FIXTURE['requirements_before'];seq=100
    for section, fields in before.items():
        for key,value in fields.items():
            path=section+'.'+key
            if path in t.rows:
                for row in value:
                    from core.planning_schema import IDENTITIES
                    name=row[IDENTITIES[path].rpartition('.')[2]]
                    if path==F and row['id']=='FEAT-007':rid='R0021'
                    elif path==D and name=='예약 이력':rid='R0016'
                    else:seq+=1;rid=f'R{seq:04d}'
                    s.rows[rid]=Row(path=path,label=name)
                    if path==F:s.public_ids[rid]=row['id']
                    for field,val in row.items():
                        from core.planning_schema import SYSTEM_OWNED_PATHS
                        leaf=path+'.'+field
                        if leaf not in SYSTEM_OWNED_PATHS and val not in (None,[], ''):
                            s.cells[leaf+'@'+rid]=cell(val)
            elif value not in (None, [], ''):
                s.cells[path]=cell(value)
    s.next_row=seq+1
    # The export labels tech origin based on evidence sources. Preserve it for replay.
    command='/approve P0001'
    tech=[SuggestedTechnology(choice=r['choice'],area=r['area'],reason=r['reason']) for r in before['release_scope']['tech_stack']]
    s.advisory_batches=[AdvisoryBatch(id='P0001',base_digest='0'*64,draft=AdvisoryDraft(completion=[],technology=tech,project_type=None,flow=None,exceptions=[]),status='approved',selected=[f'T{i+1}' for i in range(len(tech))],decision_text=command)]
    for k,c in s.cells.items():
        if k.startswith('release_scope.tech_stack.choice@'):
            c.evidence.append(Evidence(source='사용자 제안 승인',digest=sha256(command.encode()).hexdigest(),start=0,end=len(command),quote=command))
    assert t.export(s)==before
    s.source_review_status='verified';s.source_review_version=REVIEW_VERSION
    s.source_review_digest=digest(t.export(s));validate_state(t,s)
    return t,s


def cell(value):
    quote=json.dumps(value,ensure_ascii=False) if not isinstance(value,str) else value
    return Cell(value=value,evidence=[Evidence(source='fixture',digest=sha256(quote.encode()).hexdigest(),start=0,end=len(quote),quote=quote)])


def test_recorded_delete_candidate_is_committed_without_repair():
    t,s=replay_state();source=FIXTURE['source_text'];before=t.export(s);events=[]
    plan=TurnPlan.model_validate(FIXTURE['plan']);calls=[]
    def review(req):
        calls.append(req)
        return TurnReview.model_validate({**FIXTURE['review'],'reviewed_targets':req['required_review_targets']})
    processor=build_processor(t,lambda _:None,plan_turn=lambda _:plan,review_turn=review,require_semantic_audits=True,require_quality_audits=False)
    processor.repair_turn=Mock(side_effect=AssertionError('normal candidate must not be repaired'))
    processor._enable_turn_repair=True;processor._explicit_repair_for_tests=True
    budget=RecoveryBudget()
    result=process_turn(processor,s,source,budget=budget,trace=lambda e,d:events.append((e,d)))
    assert not result.input_rejected,events[-5:]
    assert result.source_review_verified and result.request_verified
    expected=deepcopy(before);expected['release_scope']['features']=[f for f in expected['release_scope']['features'] if f['id']!='FEAT-007']
    expected['policies']['eligibility_and_permissions']=plan.operations[1].value
    assert t.export(result.state)==expected
    assert 'FEAT-007' in result.state.retired_public_ids and 'R0021' not in result.state.rows
    assert t.export(s)==before and len(calls)==1 and budget.remaining==5
    processor.repair_turn.assert_not_called();validate_transition(t,s,result.state,source)


def receipt(path,item=None):
    return TurnReview(valid=True,issues=[],coverage=[{'source_ref':0,'facts':[{'description':'Preserve existing rows','disposition':'represented','targets':[{'path':path,'item':item}],'reason':'Read-only preservation'}]}])


@pytest.mark.parametrize('mutation', ['changed_value','changed_label','changed_id','unverified_deletion','new_row','wrong_collection','unknown_item','empty_collection'])
def test_preservation_rejects_actual_mutation(mutation):
    t,s=replay_state();c=s.model_copy(deep=True);path=F;item=None
    rid=next(r for r,v in s.rows.items() if v.path==F and r!='R0021')
    if mutation=='changed_value':c.cells[F+'.behavior_and_value@'+rid].value='unauthorized'
    if mutation=='changed_label':c.rows[rid].label='unauthorized'
    if mutation=='changed_id':c.public_ids[rid]='FEAT-999'
    if mutation=='unverified_deletion':c.rows.pop(rid)
    if mutation=='new_row':c.rows['R9999']=Row(path=F,label='new')
    if mutation=='wrong_collection':item='R0016'
    if mutation=='unknown_item':item='R9999'
    if mutation=='empty_collection':path='goals.metrics'
    errors=coverage_issues(receipt(path,item),'Preserve existing rows.',t,c,previous_state=s,required=True)
    assert errors and errors[0].startswith('coverage_preservation_mismatch:')


@pytest.mark.parametrize('path,item',[(F,None),(F,'FEAT-007'),(D,'R0016'),(D,'예약 이력')])
def test_preserved_collection_and_row_are_read_only(path,item):
    t,s=replay_state();assert not coverage_issues(receipt(path,item),'Preserve existing rows.',t,s,previous_state=s,required=True)


def test_initial_coverage_cannot_use_edit_preservation_contract():
    t,s=replay_state();assert coverage_issues(receipt(D,'R0016'),'Preserve existing rows.',t,s,required=True)


@pytest.mark.parametrize('cmd',['/pending-inputs\\','/pending-inputs x','/questions.','/question-history extra','/source DOC-1','/resume Q1','/retry-input I0001\\','/approve P0001 C1,','/reject P0001 extra','/propose x','/unknown foo','/questions\n/approve P0001','/edit','/new','/handoff\\','/approve-document extra'])
def test_bad_slash_commands_do_not_call_graph_or_persist(tmp_path,cmd):
    t,s=replay_state();p=Project(tmp_path,'BAD',t,Mock(),diagnostics=True)
    p._commit=Mock(side_effect=AssertionError('must not persist'))
    p.read=Mock(side_effect=AssertionError('must not read'))
    assert slash_command_error(cmd)
    assert command_for(cmd) is None
    assert '명령' in p.turn(cmd)
    p._commit.assert_not_called();p.read.assert_not_called()
    assert p.last_diagnostic is None and not p.state_path.exists()


@pytest.mark.parametrize('cmd',['/questions','/pending-inputs','/handoff','/source DOC-000001','/approve P0001 C1,T2','/reject P0001','/resume Q0001','/resume platform','/resume done:FEAT-001','/resume decision:Q0001','/retry-input I0001','/withdraw-input I0002','/edit 변경해 줘','/new 첫 줄\n두 번째 줄','  /STATE  '])
def test_valid_commands_are_not_blocked(cmd):
    assert slash_command_error(cmd) is None
    assert len(plan_actions(cmd))==1


def test_source_with_slash_prefix_not_treated_as_command():
    assert plan_actions('/pending-inputs\\',source_name='requirements.txt')==[{'text':'/pending-inputs\\','command':None}]


def test_legacy_malformed_pending_input_retry_blocked(tmp_path):
    t,s=replay_state();p=Project(tmp_path,'OLD',t,Mock(),diagnostics=True)
    record_failed_input(s,'/pending-inputs\\','legacy invalid command')
    p.read=Mock(return_value=s);p._commit=Mock(side_effect=AssertionError('must not persist'))
    assert '철회' in p.turn('/retry-input I0001')
    assert s.input_requests[0].status=='pending'
    p._commit.assert_not_called()


def test_same_machine_address_with_rephrased_description_does_not_repeat():
    errors=iter([['turn_coverage:coverage_unrepresented_target:release_scope.features:보존 필요'],['turn_coverage:coverage_unrepresented_target:release_scope.features:기존 기능 유지해야 함']]);budget=RecoveryBudget();calls=[]
    with pytest.raises(ModelError):
        run_model_stage(lambda req:(calls.append(req) or TurnReview(valid=True,issues=[])),{},TurnReview,'review_turn',budget=budget,check=lambda _:next(errors))
    assert len(calls)==2 and budget.remaining==4
    assert recovery_issue_signature(['coverage_unrepresented_target:policies.exceptions@R1:missing'])!=recovery_issue_signature(['coverage_unrepresented_target:policies.exceptions@R2:missing'])


def test_semantic_prompt_guards_on_both_independent_stages():
    from questions.simple_questions import PLAN_PROMPT,REVIEW_PROMPT
    from extraction.semantic_reviewer import REVIEW_PROMPTS
    assert '로그인 기능과 다른 기능이 함께 나열' in classification_prompt()
    assert '조회 화면/응답' in classification_prompt()
    assert '로그인 필수' in REVIEW_PROMPTS['accuracy']
    assert '권한 주체가 미정' in REVIEW_PROMPT and '허용/차단 조건' in PLAN_PROMPT
    assert '등록/구현 세부사항은 P1' in REVIEW_PROMPT


def test_bad_receipt_is_re_reviewed_not_repaired():
    t,s=replay_state();source=FIXTURE['source_text'];plan=TurnPlan.model_validate(FIXTURE['plan']);calls=[]
    def review(req):
        calls.append(deepcopy(req))
        value=deepcopy(FIXTURE['review']);value['reviewed_targets']=req['required_review_targets']
        if len(calls)==1:
            for segment in value['coverage']:
                for fact in segment['facts']:
                    for target in fact['targets']:
                        if target['path']==D and target.get('item')=='R0016':target['item']='R9999'
        return TurnReview.model_validate(value)
    p=build_processor(t,lambda _:None,plan_turn=lambda _:plan,review_turn=review,require_semantic_audits=True,require_quality_audits=False)
    p.repair_turn=Mock(side_effect=AssertionError('receipt error must not trigger write repair'))
    p._enable_turn_repair=True;p._explicit_repair_for_tests=True
    b=RecoveryBudget();result=process_turn(p,s,source,budget=b)
    assert not result.input_rejected and result.request_verified
    assert len(calls)==2 and b.remaining==4
    p.repair_turn.assert_not_called()
    assert t.export(result.state)['release_scope']['features']==[f for f in t.export(s)['release_scope']['features'] if f['id']!='FEAT-007']


def test_replayed_pending_input_resolution_preserves_other_history():
    from storage.request_state import resolve_retried_input
    t,s=replay_state();source=FIXTURE['source_text'];plan=TurnPlan.model_validate(FIXTURE['plan'])
    record_failed_input(s,source,'previous coverage failure');record_failed_input(s,'other request','unrelated failure')
    p=build_processor(t,lambda _:None,plan_turn=lambda _:plan,review_turn=lambda req:TurnReview.model_validate({**FIXTURE['review'],'reviewed_targets':req['required_review_targets']}),require_semantic_audits=True,require_quality_audits=False)
    result=process_turn(p,s,source,budget=RecoveryBudget())
    assert result.request_verified and not result.input_rejected
    resolve_retried_input(result.state,source)
    assert [(r.id,r.status) for r in result.state.input_requests]==[('I0001','resolved'),('I0002','pending')]
    assert all(r.status=='pending' for r in s.input_requests)
