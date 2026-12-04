"""18.64: recorded incident inputs/receipts, scoped proof boundaries and response safety.

The replay uses the actual V1863_FINAL01 source and model responses. Any
responses to a correction which did not occur in that run are explicitly mocked.
No live model calls are made by these tests.
"""
import json
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pytest
from core.model_runtime import RecoveryBudget
from core.planning_logic import Source, TurnResult, review_segments
from core.planning_schema import CoverageTarget, IDENTITIES, ProjectState, Template, validate_state
from core.requirement_semantics import COMPLETION_AUDIT_RULE
from core.user_response import blocker_details, blocked_document_message, requirements_message, result_message
from extraction.semantic_coordinator import review_and_repair
from extraction.semantic_correction import actual_changes, build_correction_plan
from extraction.semantic_references import actual_location, candidate_aliases
from extraction.semantic_reviewer import (REVIEW_PROMPTS, merge_recheck, recheck_errors,
    retain_unproven_completion_findings, coverage_errors)
from extraction.semantic_validator import (apply_assessments, assessment_errors,
    field_audit_errors, validate_semantic_correction)
from extraction.structured_candidate import inspect_candidate
from extraction.structured_contracts import (StructuredDraft, StructuredField, StructuredPatch,
    StructuredVerdict, CoverageVerdict, IssueAuditVerdict, RecheckVerdict, issue_id)
from proposals.proposal_flow import digest, handoff_status, record_source_review
from proposals.proposal_policy import policy_manifest
from tests.test_stage3_semantic_review import recheck_response
from storage.request_state import record_failed_input

ROOT=Path(__file__).resolve().parents[1]
PATH='release_scope.features.done_criteria'
BEHAVIOR='release_scope.features.behavior_and_value'
KEYS=('교육 등록','신청자 명단 조회')
IDS=('R0005','R0006')
GOAL='goals.expected_change'


@pytest.fixture
def replay():
    data=json.loads((ROOT/'tests/fixtures/v1864_semantic_replay.json').read_text(encoding='utf8'))
    assert sha256(data['source_text'].encode()).hexdigest()==data['source_digest']
    source=Source(data['source_text']);segments=review_segments(source.text)
    template=Template(ROOT/'templates/planning-template.json');base=ProjectState()
    candidate,report=inspect_candidate(template,base,StructuredDraft.model_validate(data['draft']),source,0,len(source.text))
    assert not report.issues,report.issues
    initial=CoverageVerdict.model_validate(data['initial']);audit=IssueAuditVerdict.model_validate(data['first_audit'])
    assert not coverage_errors(initial,source.text,template,report.normalized,candidate.state)
    assert not field_audit_errors(initial,report.normalized,template,candidate.state)
    assert len(segments)==18
    assert [candidate.state.rows[r].label for r in IDS]==list(KEYS)
    return SimpleNamespace(data=data,source=source,segments=segments,template=template,base=base,
        candidate=candidate,draft=report.normalized,initial=initial,audit=audit)


def apply(r, verdict=None, audit=None, state=None, draft=None):
    return apply_assessments(audit or r.audit,verdict or r.initial,r.template,draft or r.draft,
        state or r.candidate.state,r.segments)


def one_completion(r):
    issue=r.initial.issues[2].model_copy(deep=True)
    check=r.audit.assessments[2].model_copy(deep=True)
    return StructuredVerdict(valid=False,issues=[issue]), IssueAuditVerdict(assessments=[check])


def validate(r,verdict,patch,draft=None,state=None):
    d=draft or r.draft;s=state or r.candidate.state
    plan=build_correction_plan(verdict,r.template,len(r.segments),d,s,scoped=True)
    return validate_semantic_correction(patch,template=r.template,base=r.base,draft=d,previous_state=s,
        verdict=verdict,plan=plan,source=r.source,start=0,end=len(r.source.text),segments=r.segments,
        scoped=True,field_audit_required=True,revision=1,trace=None)


def criteria_patch(r, draft=None):
    # These two new values are a simulated model repair of the recorded missing condition.
    d=draft or r.draft
    fields=[]
    for key in KEYS:
        existing=next(f for f in d.fields if f.path==PATH and f.local_key==key)
        value=f'로그인한 계정의 교육 담당자 권한을 확인한 후에만 {key}를 허용한다.'
        fields.append(StructuredField(path=PATH,local_key=key,value=[*existing.value,value],
            quotes=[*existing.quotes,r.segments[14]]))
    return StructuredPatch(upsert=fields)


def test_recorded_first_audit_accepts_all_exact_targets(replay):
    r=replay;before=r.candidate.state.model_dump()
    assert not assessment_errors(r.audit,r.initial.issues,r.source.text,r.template,r.draft,r.candidate.state)
    out=apply(r)
    assert not out.valid and [i.targets for i in out.issues]==[i.targets for i in r.initial.issues]
    plan=build_correction_plan(out,r.template,len(r.segments),r.draft,r.candidate.state,scoped=True)
    assert plan.original_allowed=={(t.path,t.local_key,t.action) for i in r.initial.issues for t in i.targets}
    assert r.candidate.state.model_dump()==before
    # The empty destination was accepted as a target location, not readable evidence.
    assert not actual_location(CoverageTarget(path=GOAL,item=None),r.template,r.candidate.state,candidate_aliases(r.draft,r.candidate.state))


@pytest.mark.parametrize('style',['labelled','unlabelled','public_id','internal_id','reverse_order'])
def test_recorded_multi_completion_claims_resolve_per_row(replay,style):
    r=replay;v,a=one_completion(r);check=a.assessments[0]
    quotes=[r.candidate.state.cells[PATH+'@'+rid].value[0] for rid in IDS]
    names={'public_id':['FEAT-005','FEAT-006'],'internal_id':list(IDS)}.get(style,list(KEYS))
    parts=[f'{name} done_criteria: {quote}' for name,quote in zip(names,quotes)]
    if style=='unlabelled':parts=quotes
    if style=='reverse_order':parts.reverse()
    check.current_claim=' / '.join(parts)
    assert apply(r,v,a).issues[0].targets==v.issues[0].targets


@pytest.mark.parametrize('fault',['one_claim','swap_rows','repeat_claim','wrong_row','fake_id','duplicate_target',
    'missing_read_location','wrong_read_location','invented_text','partial_text','wrong_source','wrong_source_index','uncertain','remove'])
def test_invalid_multi_completion_proof_never_grants_authority(replay,fault):
    r=replay;v,a=one_completion(r);i=v.issues[0];c=a.assessments[0]
    q1,q2=[r.candidate.state.cells[PATH+'@'+rid].value[0] for rid in IDS]
    if fault=='one_claim':c.current_claim=q1
    elif fault=='swap_rows':c.current_claim=f'{KEYS[0]} done_criteria: {q2} / {KEYS[1]} done_criteria: {q1}'
    elif fault=='repeat_claim':c.current_claim=q1+' / '+q1
    elif fault=='wrong_row':c.current_claim=c.current_claim.replace(KEYS[1]+' done_criteria:', '교육 신청 done_criteria:')
    elif fault=='fake_id':i.targets[1].local_key='R9999'
    elif fault=='duplicate_target':i.targets[1].local_key=i.targets[0].local_key
    elif fault=='missing_read_location':c.locations=[loc for loc in c.locations if not(loc.path==PATH and loc.item==IDS[1])]
    elif fault=='wrong_read_location':c.locations=[CoverageTarget(path=PATH,item='R0003'),CoverageTarget(path=PATH,item=IDS[0])]
    elif fault=='invented_text':c.current_claim=c.current_claim.replace(q2,'원문에 없는 확인 조건')
    elif fault=='partial_text':c.current_claim=c.current_claim.replace(q2,q2[:4])
    elif fault=='wrong_source':c.source_claim='존재하지 않는 원문'
    elif fault=='wrong_source_index':c.source_indices=[1];c.source_claim=r.segments[1]
    elif fault=='uncertain':c.decision='uncertain'
    elif fault=='remove':
        # An actual removal is not the new multi-upsert proof; use an ungrounded combined claim.
        i.targets[0].action='remove';c.current_claim='위조된 현재 값'
    c.issue_id=issue_id(i)
    result=apply(r,v,a)
    assert not result.valid and not result.issues[0].targets
    assert not build_correction_plan(result,r.template,len(r.segments),r.draft,r.candidate.state,scoped=True).allowed


@pytest.mark.parametrize('both_empty',[False,True])
def test_empty_and_populated_completion_targets_are_distinguished(replay,both_empty):
    r=replay;v,a=one_completion(r);s=r.candidate.state.model_copy(deep=True);c=a.assessments[0]
    s.cells.pop(PATH+'@'+IDS[1]);q1=s.cells[PATH+'@'+IDS[0]].value[0]
    if both_empty:s.cells.pop(PATH+'@'+IDS[0])
    c.current_claim='없음' if both_empty else f'{KEYS[0]} done_criteria: {q1} / {KEYS[1]} done_criteria: 없음'
    assert not assessment_errors(a,v.issues,r.source.text,r.template,r.draft,s)
    assert apply(r,v,a,state=s).issues[0].targets==v.issues[0].targets
    c.locations=[loc for loc in c.locations if loc.item!=IDS[1]]
    assert not apply(r,v,a,state=s).issues[0].targets


@pytest.mark.parametrize('fault',['unrelated_empty','unknown_leaf','wrong_row','rejected_empty','absence_basis'])
def test_empty_destination_exception_does_not_create_read_authority(replay,fault):
    r=replay;i=r.initial.issues[-1].model_copy(deep=True);c=r.audit.assessments[-1].model_copy(deep=True)
    if fault=='unrelated_empty':c.locations[0].path='user_problem.usage_context'
    elif fault=='unknown_leaf':c.locations[0].path='goals.nonexistent'
    elif fault=='wrong_row':c.locations[0].item='R0005'
    elif fault=='rejected_empty':c.decision='rejected'
    elif fault=='absence_basis':c.basis='absence'
    a=IssueAuditVerdict(assessments=[c])
    assert 'semantic_assessment_invalid_read_location' in assessment_errors(a,[i],r.source.text,r.template,r.draft,r.candidate.state)


def test_actual_partial_patch_recheck_does_not_discard_unresolved_completion(replay):
    r=replay;v=apply(r);p=validate(r,v,StructuredPatch.model_validate(r.data['relation_patch']))
    assert not p.errors,p.errors
    changes=actual_changes(r.draft,p.draft)
    assert len(changes)==2
    assert r.template.export(p.candidate.state)==r.data['recorded_requirements']
    raw=RecheckVerdict.model_validate(r.data['recheck'])
    assert not recheck_errors(raw,v.issues,changes,r.source.text,r.template,p.draft,p.candidate.state,
                             previous_draft=r.draft,previous_state=r.candidate.state)
    checked=retain_unproven_completion_findings(raw,v.issues,r.template,p.draft,p.candidate.state)
    assert raw.issue_checks[2].status=='false_positive'
    assert checked.issue_checks[2].status=='unresolved' and checked.issue_checks[3].status=='false_positive'
    result=merge_recheck(checked,v.issues,changes,segments=r.segments)
    assert not result.valid and len(result.issues)==1
    assert result.issues[0].targets==r.initial.issues[2].targets
    assert issue_id(result.issues[0])==issue_id(r.initial.issues[2])
    # Replay the later actual independent finding against the actual partial candidate.
    later=CoverageVerdict.model_validate(r.data['final_review']);audit=IssueAuditVerdict.model_validate(r.data['final_audit'])
    assert not assessment_errors(audit,later.issues,r.source.text,r.template,p.draft,p.candidate.state)
    result=apply(r,later,audit,state=p.candidate.state,draft=p.draft)
    assert result.issues[0].targets==later.issues[0].targets


def test_valid_rejection_of_existing_or_empty_criteria_not_globally_blocked(replay):
    r=replay;v=apply(r);p=validate(r,v,StructuredPatch.model_validate(r.data['relation_patch']))
    assert not p.errors,p.errors
    raw=RecheckVerdict.model_validate(r.data['recheck']);check=raw.issue_checks[2]
    # Existing-criterion locations can support a legitimate false-positive verdict.
    check.locations.extend(CoverageTarget(path=PATH,item=rid) for rid in IDS)
    result=retain_unproven_completion_findings(raw,v.issues,r.template,p.draft,p.candidate.state)
    assert result.issue_checks[2].status=='false_positive'
    # Empty fields cannot be read; do not require fictitious evidence to reject a mistaken classification.
    s=p.candidate.state.model_copy(deep=True)
    for rid in IDS:s.cells.pop(PATH+'@'+rid)
    raw=RecheckVerdict.model_validate(r.data['recheck'])
    result=retain_unproven_completion_findings(raw,v.issues,r.template,p.draft,s)
    assert result.issue_checks[2].status=='false_positive'


def test_correction_scope_and_existing_criteria_preserved(replay):
    r=replay;v,a=one_completion(r);v=apply(r,v,a);patch=criteria_patch(r)
    patch.upsert.append(StructuredField(path='data_rules.storage_and_management',value='보관 기간 999일',quotes=[r.segments[15]]))
    p=validate(r,v,patch)
    assert not p.errors,p.errors
    before=r.template.export(r.candidate.state);expected=deepcopy(before)
    for k,f in zip(KEYS,patch.upsert[:2]):
        next(row for row in expected['release_scope']['features'] if row['name']==k)['done_criteria']=f.value
    assert r.template.export(p.candidate.state)==expected
    assert r.template.export(r.candidate.state)==before
    validate_state(r.template,p.candidate.state)
    assert not policy_manifest(expected,p.candidate.state)['missing_completion_feature_ids']
    assert not policy_manifest(expected,p.candidate.state)['missing_technology_areas']


def test_recorded_failure_path_reaches_final_review_with_simulated_corrected_responses(replay):
    r=replay;events=[];calls=[];count=0
    def review(request):
        phase=request['review_phase'];calls.append(phase)
        if phase=='combined' and request['verification_kind']=='initial':return r.initial
        if phase=='adjudicate':return r.audit
        if phase=='recheck':
            if count==1:return RecheckVerdict.model_validate(r.data['recheck'])
            return recheck_response(request)
        if phase=='combined' and request['verification_kind']=='final':
            result=CoverageVerdict.model_validate(r.data['final_review']);result.valid=True;result.issues=[]
            result.field_audit.supported=list(range(len(request['current_draft'])))
            result.field_audit.problems=[];result.field_audit.uncertain=[]
            return result
        raise AssertionError(phase)
    def correct(request):
        nonlocal count
        count+=1;calls.append('correct')
        if count==1:return StructuredPatch.model_validate(r.data['relation_patch'])
        assert {(t['path'],t['local_key'],t['action']) for t in request['repair_targets']}=={(PATH,k,'upsert') for k in KEYS}
        return criteria_patch(r)
    model=SimpleNamespace(supports_scoped_semantic_review=True,supports_field_semantic_audit=True,
                          structured_review=review,structured_correct=correct)
    processor=SimpleNamespace(model=model,template=r.template,fields=r.template.fields)
    payload={'source_text':r.source.text,'previous_context':'','fields':r.template.fields,'identities':IDENTITIES,'existing':r.template.export(r.base)}
    budget=RecoveryBudget(5)
    candidate,notes=review_and_repair(processor,r.base,r.draft,r.candidate,r.source,0,len(r.source.text),payload,budget,lambda n,d:events.append((n,d)))
    assert not notes,notes
    assert calls==['combined','adjudicate','correct','recheck','correct','recheck','combined']
    assert budget.remaining==3
    expected=deepcopy(r.data['recorded_requirements'])
    for k,f in zip(KEYS,criteria_patch(r).upsert):
        next(row for row in expected['release_scope']['features'] if row['name']==k)['done_criteria']=f.value
    assert r.template.export(candidate.state)==expected
    # Simulated successful assessment. No live API or document rendering is asserted here.
    record_source_review(r.template,r.base,TurnResult(state=candidate.state,saved=1,source_review_verified=True,reviewed_project=True))
    assert handoff_status(r.template,candidate.state)['status']=='ready'
    assert not candidate.state.advisory_batches
    assert not any(n=='structured_semantic_adjudication_retry' for n,_ in events)


def test_shared_completion_policy_without_strengthening_coverage():
    for phase in ('combined','accuracy','adjudicate','recheck'):
        assert COMPLETION_AUDIT_RULE in REVIEW_PROMPTS[phase]
    assert COMPLETION_AUDIT_RULE not in REVIEW_PROMPTS['coverage']
    assert '선택 필드의 공란' in COMPLETION_AUDIT_RULE


@pytest.mark.parametrize('pending',[False,True])
def test_failed_review_response_distinguishes_draft_and_actual_pending_input(replay,pending):
    r=replay;s=r.candidate.state.model_copy(deep=True);s.source_review_status='failed'
    s.source_review_issues=['내부 의미 검증 실패'];s.assessment_pending=True
    if pending:record_failed_input(s,'이전 요청','검증 실패')
    result=TurnResult(state=s,saved=1,review_blocked=True,reviews=['검증 실패'])
    message,status=result_message(r.template,r.base,result)
    assert status=='failed' and '확정된 내용' not in message and '검증 완료로 확정할 수 없' in message
    assert ('철회' in message)==pending
    detail=blocker_details(r.template,s)
    assert [d['code'] for d in detail]==(['pending_input','verification_failed'] if pending else ['verification_failed'])
    assert '다시 입력' not in blocked_document_message(r.template,s)
    assert '/handoff' not in blocked_document_message(r.template,s)
    from core.action_routing import command_for
    assert '지금까지 정리한 요구사항 보여줘' in blocked_document_message(r.template,s)
    assert command_for('지금까지 정리한 요구사항 보여줘')=='/state'
    assert '검증 미완료' in requirements_message(r.template,s)
    assert handoff_status(r.template,s)['status']==('pending_input' if pending else 'verification_failed')


@pytest.mark.parametrize('chat',[False,True])
@pytest.mark.parametrize('source_kind',['text','file','error'])
def test_cli_chat_hides_paths_but_developer_mode_keeps_them(monkeypatch,tmp_path,capsys,chat,source_kind):
    import main as cli
    path=tmp_path/'secret-output.json';log=tmp_path/'secret-diagnostic.jsonl'
    class StubProject:
        def __init__(self,*a,**kw):self.output_path=path;self.last_diagnostic=None
        def turn(self,source):
            self.last_diagnostic=log
            if source_kind=='error':raise OSError(str(path))
            return '개발자 결과'
        def chat(self,source):
            self.turn(source)
            return {'message':'사용자 결과'}
    monkeypatch.setattr(cli,'Project',StubProject)
    monkeypatch.setattr(cli,'build_processor',lambda *_:None)
    args=['--once','--diagnostics','--data-dir',str(tmp_path)]
    if source_kind=='file':
        source=tmp_path/'source.txt';source.write_text('요구사항',encoding='utf8')
        args.extend(['--file',str(source)])
    else:args.extend(['--text','요구사항'])
    if chat:args.append('--chat')
    assert cli.main(args)==(1 if source_kind=='error' else 0)
    out=capsys.readouterr();message=out.out+out.err
    if chat:
        assert str(path) not in message and str(log) not in message
        assert '요청을 처리하지 못했어요' in message if source_kind=='error' else '사용자 결과' in message
    else:
        assert str(path) in message and str(log) in message
