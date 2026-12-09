"""18.60: replay actual review/adjudication; subsequent responses are simulated."""
import json
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
import pytest
from core.model_runtime import ModelError, RecoveryBudget, run_model_stage
from core.planning_logic import Source, review_segments
from core.planning_schema import Template, ProjectState, IDENTITIES, CoverageTarget
from extraction.structured_contracts import (StructuredDraft, StructuredPatch, StructuredField,
    StructuredVerdict, SemanticIssue, SemanticTarget, CoverageVerdict, IssueAuditVerdict, issue_id)
from extraction.structured_candidate import inspect_candidate
from extraction.semantic_validator import apply_assessments, assessment_errors, validate_semantic_correction
from extraction.semantic_correction import build_correction_plan, actual_changes
from extraction.semantic_coordinator import review_and_repair
from tests.test_stage3_semantic_review import recheck_response

ROOT=Path(__file__).resolve().parents[1]
NAME='data_rules.fields.name'; KEY='예약 이력'; STORE='data_rules.storage_and_management'

@pytest.fixture
def replay():
    data=json.loads((ROOT/'tests/fixtures/v1860_source_adjudication_replay.json').read_text(encoding='utf8'))
    assert sha256(data['source_text'].encode()).hexdigest()==data['source_digest']
    source=Source(data['source_text']); segments=review_segments(source.text)
    template=Template(ROOT/'templates/planning-template.json');base=ProjectState()
    candidate,report=inspect_candidate(template,base,StructuredDraft.model_validate(data['draft']),source,0,len(source.text))
    assert not report.issues,report.issues
    assert template.export(candidate.state)==data['requirements']
    verdict=CoverageVerdict.model_validate(data['combined']);audit=IssueAuditVerdict.model_validate(data['adjudicate'])
    assert not assessment_errors(audit,verdict.issues,source.text,template,report.normalized,candidate.state)
    return SimpleNamespace(data=data,source=source,segments=segments,template=template,base=base,
        candidate=candidate,draft=report.normalized,verdict=verdict,audit=audit)

def assess(r,audit=None,verdict=None):
    return apply_assessments(audit or r.audit,verdict or r.verdict,r.template,r.draft,r.candidate.state,r.segments)

def patch_value(r,**kwargs):
    return StructuredField(**dict(path=NAME,local_key=KEY,value=KEY,quotes=[r.segments[11]]) | kwargs)

def validate(r,verdict,patch):
    plan=build_correction_plan(verdict,r.template,len(r.segments),r.draft,r.candidate.state,scoped=True)
    return validate_semantic_correction(patch,template=r.template,base=r.base,draft=r.draft,previous_state=r.candidate.state,
        verdict=verdict,plan=plan,source=r.source,start=0,end=len(r.source.text),segments=r.segments,
        scoped=True,field_audit_required=True,revision=1,trace=None)

def expected(r):
    result=deepcopy(r.data['requirements']);result['data_rules']['fields'].append(dict(name=KEY,purpose=None,source=None,
        format_and_structure=None,required=None,related_features=[]));return result

def test_exact_recorded_confirmation_and_new_row_only(replay):
    r=replay;v=assess(r)
    assert not v.valid and v.issues[0].targets==r.verdict.issues[0].targets
    assert build_correction_plan(v,r.template,len(r.segments),r.draft,r.candidate.state,scoped=True).original_allowed=={(NAME,KEY,'upsert')}
    result=validate(r,v,StructuredPatch(upsert=[patch_value(r)]))
    assert not result.errors,result.errors
    assert r.template.export(result.candidate.state)==expected(r)
    assert r.template.export(r.candidate.state)==r.data['requirements']

@pytest.mark.parametrize('fault',['invented_source','unrelated_source','wrong_claim','no_location','wrong_location','uncertain','unsupported','remove','existing_name','fake_id','wrong_leaf','unrelated_name','extra_attribute'])
def test_proof_or_scope_mismatch_does_not_create_authority(replay,fault):
    r=replay;v=r.verdict.model_copy(deep=True);a=r.audit.model_copy(deep=True);check=a.assessments[0];i=v.issues[0];t=i.targets[0]
    if fault=='invented_source':check.source_claim+=' / 가짜 인용'
    elif fault=='unrelated_source':check.source_claim=r.segments[0];check.source_indices=[0]
    elif fault=='wrong_claim':check.current_claim='예약 이력이라는 없는 값'
    elif fault=='no_location':check.locations=[]
    elif fault=='wrong_location':check.locations=[CoverageTarget(path='overview.summary',item=None)]
    elif fault=='uncertain':check.decision='uncertain'
    elif fault=='unsupported':i.kind='unsupported'
    elif fault=='remove':t.action='remove'
    elif fault=='existing_name':t.local_key='학번'
    elif fault=='fake_id':t.local_key='R9999'
    elif fault=='wrong_leaf':t.path='data_rules.fields.purpose'
    elif fault=='unrelated_name':t.local_key='가짜 자료'
    elif fault=='extra_attribute':i.targets.append(SemanticTarget(path='data_rules.fields.required',local_key=KEY,action='upsert'))
    check.issue_id=issue_id(i)
    result=assess(r,a,v)
    assert not result.valid and not result.issues[0].targets
    assert not build_correction_plan(result,r.template,len(r.segments),r.draft,r.candidate.state,scoped=True).allowed

def test_out_of_scope_correction_preserves_original(replay):
    r=replay;v=assess(r)
    p=StructuredPatch(upsert=[patch_value(r),patch_value(r,path=STORE,local_key=None,value='90일이 아니라 900일 보관'),
         patch_value(r,path='data_rules.fields.required',value=True)])
    result=validate(r,v,p)
    assert not result.errors,result.errors
    assert r.template.export(result.candidate.state)==expected(r)

@pytest.mark.parametrize('bad_recheck',[False,True])
def test_real_replay_through_coordinator_and_independent_final_review(replay,bad_recheck):
    r=replay;calls=[];events=[]
    def review(request):
        phase=request['review_phase'];calls.append(phase)
        if phase=='adjudicate':return r.audit
        if phase=='combined':
            if request['verification_kind']=='initial':return r.verdict
            # The historical execution stopped before a patch. Final responses are mocked.
            v=r.verdict.model_copy(deep=True);v.issues=[];v.valid=True
            v.field_audit.supported=list(range(len(request['current_draft'])))
            return v
        if phase=='recheck':
            return recheck_response(request,bad=[(NAME,KEY)] if bad_recheck else [])
        raise AssertionError(phase)
    def correct(request):
        calls.append('correct');assert [(t['path'],t['local_key'],t['action']) for t in request['repair_targets']]==[(NAME,KEY,'upsert')]
        return StructuredPatch(upsert=[patch_value(r)])
    model=SimpleNamespace(supports_scoped_semantic_review=True,supports_field_semantic_audit=True,structured_review=review,structured_correct=correct)
    processor=SimpleNamespace(model=model,template=r.template,fields=r.template.fields)
    payload={'source_text':r.source.text,'previous_context':'','fields':r.template.fields,'identities':IDENTITIES,'existing':r.template.export(r.base)}
    budget=RecoveryBudget(1)
    candidate,notes=review_and_repair(processor,r.base,r.draft,r.candidate,r.source,0,len(r.source.text),payload,budget,lambda n,d:events.append((n,d)))
    assert budget.remaining==0
    if bad_recheck:
        assert notes and r.template.export(candidate.state)==r.data['requirements']
    else:
        assert not notes,notes
        assert r.template.export(candidate.state)==expected(r)
        assert calls==['combined','adjudicate','correct','recheck','combined']
    assert r.template.export(r.candidate.state)==r.data['requirements']

@pytest.mark.parametrize('stage',['structured_extract','structured_correct','structured_review_adjudicate','turn_review','advisory_proposal'])
def test_distinct_candidate_errors_use_same_recovery_policy(stage):
    errors=iter([['a'],['b'],[]]);calls=[];budget=RecoveryBudget(2)
    def invoke(req):calls.append(req);return StructuredVerdict(valid=True,issues=[])
    run_model_stage(invoke,{},StructuredVerdict,stage,budget=budget,check=lambda _:next(errors))
    assert len(calls)==3 and budget.remaining==0
    assert calls[-1]['recovery_feedback']['candidate_issues']==['b']

@pytest.mark.parametrize('stage',['structured_extract','structured_correct','advisory_proposal'])
def test_same_error_set_stops_without_spending_full_budget(stage):
    errors=iter([['a','b'],['b','a','a']]);budget=RecoveryBudget()
    with pytest.raises(ModelError):
        run_model_stage(lambda _:StructuredVerdict(valid=True,issues=[]),{},StructuredVerdict,stage,budget=budget,check=lambda _:next(errors))
    assert budget.remaining==4

@pytest.mark.parametrize('wrong_value',['가짜 데이터','스터디룸 이름','학번'])
def test_new_row_identity_value_cannot_be_swapped(replay,wrong_value):
    r=replay; v=assess(r)
    result=validate(r,v,StructuredPatch(upsert=[patch_value(r,value=wrong_value)]))
    assert result.errors and result.candidate is None
    assert result.errors[0].startswith('semantic_new_identity_value_mismatch:')


def test_grounded_identity_internal_only(replay):
    r=replay; v=assess(r)
    assert v.issues[0]._grounded_identity_targets==((NAME,KEY),)
    assert '_grounded_identity_targets' not in v.model_dump_json()
    assert '_grounded_identity_targets' not in type(v.issues[0]).model_json_schema()['properties']

@pytest.mark.parametrize('budget_count,mode,expected_calls,expected_remaining,expected_permission',[
    (5,'repair',2,4,True),(2,'repair',2,1,True),(1,'repair',1,1,False),(0,'repair',1,0,False),
    (5,'uncertain',1,5,False),(5,'same',2,4,False),(5,'terminal',2,4,False),
    (3,'connection',3,1,True),(2,'connection',2,1,False),
])
def test_scoped_proof_retry_budget_and_terminal_cases(replay,budget_count,mode,expected_calls,expected_remaining,expected_permission):
    from extraction.semantic_reviewer import SemanticReviewer
    r=replay;calls=[];events=[];first=r.audit.model_copy(deep=True)
    first.assessments[0].current_claim='기존 저장값을 정확히 인용하지 못한 답변'
    if mode=='uncertain':first.assessments[0].decision='uncertain'
    def review(req):
        calls.append(req)
        if len(calls)==1:return first
        if mode=='terminal':raise ModelError('denied',kind='request_rejected')
        if mode=='connection' and len(calls)==2:raise ConnectionError('mock transient')
        if mode=='same':return first
        return r.audit
    budget=RecoveryBudget(budget_count)
    reviewer=SemanticReviewer(SimpleNamespace(structured_review=review),r.template,r.template.fields,r.source.text,0,
        {},budget,lambda e,d:events.append((e,d)))
    verdict=StructuredVerdict(valid=False,issues=r.verdict.issues)
    result=reviewer.adjudicate(verdict,verdict.issues,{},r.candidate,r.draft)
    assert len(calls)==expected_calls and budget.remaining==expected_remaining
    assert bool(result.issues[0].targets)==expected_permission
    if len(calls)>1:
        assert calls[1]['recovery_feedback']['issues']==['semantic_assessment_proof_not_established:'+issue_id(verdict.issues[0])]
        assert len(calls[1]['proposed_issues'])==1
    assert r.template.export(r.candidate.state)==r.data['requirements']


def test_reassessment_keeps_other_confirmed_issue_and_only_reasks_held(replay):
    from extraction.semantic_reviewer import SemanticReviewer
    r=replay;calls=[]
    i=r.verdict.issues[0]; second=i.model_copy(deep=True); second.description='별도의 모의 검토 오류'
    first=r.audit.model_copy(deep=True);first.assessments[0].current_claim='현재 값의 부정확한 인용'
    good=r.audit.assessments[0].model_copy(update={'issue_id':issue_id(second)})
    first.assessments.append(good)
    def review(req):
        calls.append(req)
        return first if len(calls)==1 else r.audit
    budget=RecoveryBudget()
    reviewer=SemanticReviewer(SimpleNamespace(structured_review=review),r.template,r.template.fields,r.source.text,0,{},budget,None)
    v=StructuredVerdict(valid=False,issues=[i,second]);out=reviewer.adjudicate(v,v.issues,{},r.candidate,r.draft)
    assert [issue_id(x) for x in out.issues]==[issue_id(i),issue_id(second)]
    assert all(x.targets for x in out.issues)
    assert [x['issue_id'] for x in calls[1]['proposed_issues']]==[issue_id(i)]
    assert budget.remaining==4


@pytest.mark.parametrize('mode', ['separate', 'uncertain', 'other_location', 'remove'])
def test_adjudication_isolates_independent_text_findings(mode):
    from extraction.semantic_reviewer import SemanticReviewer

    quote = '검토 결과를 표시한다.'
    overview = 'overview.summary'
    policy = 'policies.behavior_and_state_changes'
    added_claim = '팀장에게 검토 결과를 표시한다.'
    source = Source(quote)
    template = Template(ROOT / 'templates/planning-template.json')
    base = ProjectState()
    draft = StructuredDraft(fields=[
        StructuredField(path=overview, value=quote, quotes=[quote]),
        StructuredField(path=policy, value=added_claim, quotes=[quote]),
    ])
    candidate, report = inspect_candidate(template, base, draft, source, 0, len(source.text))
    assert not report.issues
    issue = SemanticIssue(kind='unsupported', description='원문에 없는 표시 대상을 추가했다.',
        source_indices=[0], targets=[
            SemanticTarget(path=overview, action='upsert'),
            SemanticTarget(path=policy, action='remove' if mode == 'remove' else 'upsert'),
        ])
    verdict = StructuredVerdict(valid=False, issues=[issue])
    reviewer = SemanticReviewer(SimpleNamespace(), template, template.fields, source.text, 0, {},
                                RecoveryBudget(0), None)
    requests = []

    def review(phase, request, check, **kwargs):
        assert phase == 'adjudicate'
        requests.append(request)
        proposed = request['proposed_issues']
        if mode == 'remove':
            assert 'independent_text_targets' not in request
            assert proposed[0]['targets'] == [t.model_dump() for t in issue.targets]
        else:
            assert [len(record['targets']) for record in proposed] == [1, 1]
            assert request['independent_text_targets']['issue_ids'] == [r['issue_id'] for r in proposed]
        judgments = []
        for record in proposed:
            path = record['targets'][0]['path']
            accepted = path == policy
            uncertain = mode == 'remove' or (accepted and mode == 'uncertain')
            location = overview if mode == 'other_location' else path
            judgments.append(dict(
                issue_id=record['issue_id'],
                decision='uncertain' if uncertain else 'confirmed' if accepted else 'rejected',
                basis='unclear' if uncertain else 'absence' if accepted else 'explicit',
                source_indices=[0],
                source_claim='' if accepted else quote,
                current_claim=added_claim if accepted else quote,
                locations=[dict(path=location)],
                reason='원문과 대조한 결과',
            ))
        response = IssueAuditVerdict.model_validate(dict(assessments=judgments))
        errors = check(response)
        if mode == 'other_location':
            assert errors == ['semantic_assessment_target_scope_mismatch:' + proposed[1]['issue_id']]
            raise ModelError('wrong location', kind='candidate_validation', issues=errors)
        assert not errors
        return response

    reviewer.call_review = review
    if mode == 'other_location':
        with pytest.raises(ModelError, match='wrong location'):
            reviewer.adjudicate(verdict, verdict.issues, {}, candidate, report.normalized)
    else:
        result = reviewer.adjudicate(verdict, verdict.issues, {}, candidate, report.normalized)
        assert len(result.issues) == 1
        if mode == 'separate':
            assert result.issues[0].targets == [issue.targets[1]]
            assert result.issues[0].source_indices == [0]
        else:
            assert not result.issues[0].targets
    assert len(requests) == 1
    assert len(verdict.issues[0].targets) == 2


def test_recorded_storage_policy_requires_storage_capability(replay):
    from core.technology_policy import missing_technology_areas
    from proposals.proposal_policy import policy_issues
    from core.planning_schema import AdvisoryDraft, SuggestedTechnology
    r=replay;doc=r.template.export(r.candidate.state)
    historical=json.loads((ROOT/'tests/fixtures/v1859_studyroom_recovery_replay.json').read_text(encoding='utf8'))
    original=AdvisoryDraft.model_validate(historical['candidate'])
    assert 'database' in missing_technology_areas(doc)
    assert 'technology_area_missing:database' in policy_issues(original,doc,r.candidate.state)
    original.technology.append(SuggestedTechnology(choice='PostgreSQL',area='database',reason='지속 데이터 저장'))
    assert not any(x.startswith('technology_') for x in policy_issues(original,doc,r.candidate.state))

@pytest.mark.parametrize('policy,required',[
    ('작업 이력은 종료일로부터 30일 후 삭제한다.',True),
    ('결제 내역은 5년간 보관한다.',True),
    ('프로필은 2개월 경과 후 파기한다.',True),
    ('Retain logs for 30 days.',True),
    ('After 6 months delete completed records.',True),
    ('개인정보는 보관하지 않는다.',False),
    ('입력은 처리 즉시 삭제한다.',False),
    ('로그를 0일 후 삭제한다.',False),
    ('30일 후 삭제하지 않는다.',False),
    ('입력은 30분 동안 메모리에만 유지한다.',False),
    ('Never retain records for 90 days.',False),
    ('30일 후 검토한다.',False),
    (None,False),
])
def test_timed_retention_role_not_hardcoded_to_domain(policy,required):
    from core.technology_policy import required_technology_areas
    doc={'release_scope':{'project_type':'정적 웹사이트','supported_platforms':['PC 브라우저']},
         'data_rules':{'storage_and_management':policy}}
    assert ('database' in required_technology_areas(doc)) is required
