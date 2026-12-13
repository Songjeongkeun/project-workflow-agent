# 실제 정책 근거 오류와 복구 범위를 검사하며 실제 기록과 모의 응답을 구분한다.
from copy import deepcopy
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.model_runtime import RecoveryBudget
from core.planning_logic import Source, review_segments
from core.planning_schema import (Cell, CoverageTarget, LABELS, ProjectState,
                                  SYSTEM_OWNED_PATHS, Target, Template, validate_state)
from extraction.semantic_policy_coverage import (POLICY_ACCURACY_GUIDANCE, POLICY_COVERAGE_GUIDANCE,
    policy_source_units, policy_fact_anchored, policy_coverage_errors)
from extraction.semantic_references import candidate_aliases, read_cells
from extraction.semantic_reviewer import (COVERAGE_READ_PROMPT, REVIEW_PROMPTS, SemanticReviewer,
    coverage_errors, pending_coverage_refs, merge_coverage_retry, recover_coverage_entries)
from extraction.structured_candidate import inspect_candidate
from extraction.structured_contracts import (AccuracyVerdict, AuditedCoverage, AuditedFact,
    CoverageVerdict, FieldAudit, MissingCheck, SemanticIssue, SemanticTarget,
    StructuredDraft, StructuredField, issue_id)
from extraction.structured_initial import ingest_initial
from tests.test_v4_stage01_assessment_locations import RecordedInitial, UnrecordedRequest

ROOT = Path(__file__).resolve().parents[1]
STORAGE = 'data_rules.storage_and_management'
POLICY = 'policies.eligibility_and_permissions'
OPEN = 'policies.open_considerations'
BODY = '관리자는 승인된 자료를 열람할 수 있고 외부 사용자의 열람은 차단한다.'


@pytest.fixture(scope='module')
def template():
    return Template(ROOT/'templates/planning-template.json')


@pytest.fixture(scope='module')
def recording():
    return json.loads((ROOT/'tests/fixtures/v4_stage01_initial_replay.json').read_text(encoding='utf8'))


def form(body=BODY):
    text=(ROOT/'templates/planning_initial_input.txt').read_text(encoding='utf-8-sig').strip()
    return (text.replace('프로젝트명: ', '프로젝트명: 내부 자료 관리',1)
            .replace('이용 조건 및 권한: ', '이용 조건 및 권한: '+body,1)
            .replace('추가 고려 사항: ', '추가 고려 사항: 담당자 선택 방법은 미정이다.',1)
            .replace('참고 링크:', '참고 링크: 없음.',1))


def fields_for(template):
    return {p:{'type':k,'label':LABELS[p]} for p,k in template.fields.items() if p not in SYSTEM_OWNED_PATHS}


def test_form_policy_units_keep_exact_source_numbers_and_continuations():
    text=form(BODY+'\n  승인 내역은 기록한다. 변경은 관리자만 수행한다.')
    segments=review_segments(text)
    units=policy_source_units(text,segments)
    assert units[segments.index('이용 조건 및 권한: '+BODY)]==BODY
    assert units[segments.index('승인 내역은 기록한다.')]=='승인 내역은 기록한다.'
    assert units[segments.index('변경은 관리자만 수행한다.')]=='변경은 관리자만 수행한다.'
    assert units[segments.index('추가 고려 사항: 담당자 선택 방법은 미정이다.')]=='담당자 선택 방법은 미정이다.'
    assert segments.index('참고 링크: 없음.') not in units
    assert all(segments[i].strip() for i in units)


@pytest.mark.parametrize('fault',['partial','wrong_title','wrong_segments','empty','not_form'])
def test_no_new_source_rule_on_unvalidated_or_unaligned_form(fault):
    text=form()
    if fault=='partial':text=text[text.index('[05 기능 정책 및 예외 처리]'):]
    elif fault=='wrong_title':text=text.replace('요구사항 명세서','다른 문서',1)
    elif fault=='empty':text=''
    elif fault=='not_form':text='추가 고려 사항: '+BODY
    segments=review_segments(text)
    if fault=='wrong_segments':segments=list(reversed(segments))
    assert policy_source_units(text,segments)=={}


def make_case(template, *, policy_value=None, policy_quote=None, other_value='담당자 선택 방법은 미정이다.',
              other_quote=None):
    text=form(); segments=review_segments(text)
    ref=segments.index('이용 조건 및 권한: '+BODY)
    other=segments.index('추가 고려 사항: 담당자 선택 방법은 미정이다.')
    project=next(s for s in segments if s.startswith('프로젝트명:'))
    draft=StructuredDraft(fields=[
        StructuredField(path='overview.project_name',value='내부 자료 관리',quotes=[project]),
        StructuredField(path=OPEN,value=[other_value],quotes=[other_quote or segments[other]])])
    if policy_value is not None:
        draft.fields.append(StructuredField(path=POLICY,value=policy_value,quotes=[policy_quote or segments[ref]]))
    candidate,report=inspect_candidate(template,ProjectState(),draft,Source(text),0,len(text))
    assert not report.issues,report.issues
    return SimpleNamespace(text=text,segments=segments,ref=ref,other=other,template=template,
                           state=candidate.state,candidate=candidate,draft=report.normalized)


def coverage(c,*,path=OPEN,description=BODY,disposition='represented',targets=None,issue=None):
    rows=[]
    for ref,text in enumerate(c.segments):
        fact=AuditedFact(description=text,disposition='not_requirement',targets=[],reason='양식 또는 설명',issue_indices=[])
        if ref==c.ref:
            fact=AuditedFact(description=description,disposition=disposition,
                targets=([CoverageTarget(path=path)] if targets is None else targets) if disposition=='represented' else [],
                reason='원문과 저장값 대조',issue_indices=[0] if disposition=='unresolved' else [])
        rows.append(AuditedCoverage(source_ref=ref,facts=[fact]))
    return CoverageVerdict(valid=issue is None,issues=[] if issue is None else [issue],coverage=rows)


def error(c,v):
    return coverage_errors(v,c.text,c.template,c.draft,c.state,coverage_only=True)


def test_unrelated_nonempty_cell_does_not_prove_policy_and_scope_retry_keeps_other_receipts(template):
    c=make_case(template)
    v=coverage(c); old=v.model_copy(deep=True); state=c.state.model_copy(deep=True)
    marker=f'coverage_unanchored_policy_fact:source_ref={c.ref}:fact=1'
    assert error(c,v)==[marker]
    assert pending_coverage_refs(v,c.text,c.template,c.draft,c.state)==[c.ref]
    issue=SemanticIssue(kind='missing',description=BODY,source_indices=[c.ref],targets=[SemanticTarget(path=POLICY,action='upsert')])
    repaired=coverage(c,disposition='unresolved',issue=issue)
    partial=repaired.model_copy(update={'coverage':[repaired.coverage[c.ref]]})
    merged=merge_coverage_retry(v,partial,c.text,c.template,c.draft,c.state)
    assert not error(c,merged)
    assert merged.issues==[issue] and merged.coverage==repaired.coverage
    assert v==old and c.state==state
    # Removing the invalid receipt cannot resurrect it from the previous response.
    incomplete=v.model_copy(update={'coverage':[e for e in v.coverage if e.source_ref!=c.ref]})
    restored=recover_coverage_entries(v,incomplete,c.text,c.template,c.draft,c.state,coverage_only=True)
    assert not any(e.source_ref==c.ref for e in restored.coverage)
    assert error(c,restored)


@pytest.mark.parametrize('value,quote,description,expected',[
    (BODY,None,BODY,True),
    ('관리자는 승인 자료 열람 가능, 외부 사용자 열람 금지.',None,BODY,True),
    (BODY,'추가 고려 사항: 담당자 선택 방법은 미정이다.',BODY,True),
    ('외부 사용자의 열람은 차단한다.','외부 사용자의 열람은 차단한다.','외부 사용자의 열람은 차단한다.',True),
    ('담당자 선택 방법은 미정이다.','추가 고려 사항: 담당자 선택 방법은 미정이다.',BODY,False),
    ('담당자 선택 방법은 미정이다.','관리자',BODY,False),
    ('담당자 선택 방법은 미정이다.','이용 조건 및 권한:',BODY,False),
])
def test_source_anchor_exact_value_or_real_evidence_not_keyword_similarity(template,value,quote,description,expected):
    # Build a valid real state first, then use an existing read cell with the
    # exact selected evidence. The last two are adversarial partial citations.
    c=make_case(template,policy_value=value,policy_quote=quote)
    v=coverage(c,path=POLICY,description=description)
    aliases=candidate_aliases(c.draft,c.state)
    cells=read_cells(CoverageTarget(path=POLICY),c.template,c.state,aliases)
    assert policy_fact_anchored(v.coverage[c.ref].facts[0],c.segments[c.ref],BODY,cells) is expected
    assert bool(error(c,v)) is (not expected)


def test_other_field_exact_policy_is_valid_without_forcing_a_schema_placement(template):
    c=make_case(template,other_value=BODY)
    assert not error(c,coverage(c))
    assert POLICY not in c.state.cells


@pytest.mark.parametrize('fault',['empty','none','no_evidence','wrong_path','wrong_item','system'])
def test_existing_location_protection_not_bypassed(template,fault):
    c=make_case(template,policy_value=BODY)
    target=CoverageTarget(path=POLICY)
    if fault=='empty':c.state.cells[POLICY].value=''
    elif fault=='none':c.state.cells[POLICY].value=None
    elif fault=='no_evidence':c.state.cells[POLICY].evidence=[]
    elif fault=='wrong_path':target=CoverageTarget(path='not.a.path')
    elif fault=='wrong_item':target=CoverageTarget(path=POLICY,item='R9999')
    elif fault=='system':target=CoverageTarget(path='release_scope.features.id',item='R0001')
    assert error(c,coverage(c,targets=[target]))


@pytest.mark.parametrize('disposition',['not_requirement','undecided'])
def test_read_anchor_guard_does_not_decide_uncertain_or_nonrequirement(template,disposition):
    c=make_case(template)
    assert not error(c,coverage(c,disposition=disposition))


def test_partial_policy_with_shared_evidence_requires_independent_semantic_judgment(template):
    c=make_case(template,policy_value='관리자는 승인된 자료를 열람할 수 있다.')
    # A shared source quote is not a proof of all meaning. Existing accuracy
    # is instructed to audit even positive receipts and may add a new omission.
    covered=coverage(c,path=POLICY,description=BODY)
    assert not error(c,covered)
    missed=SemanticIssue(kind='missing',description='외부 사용자의 열람 차단 조건 누락',source_indices=[c.ref],
        targets=[SemanticTarget(path=POLICY,action='upsert')])
    calls=[]
    class Model:
        supports_scoped_semantic_review=True
        def structured_review(self,payload):
            calls.append(payload)
            if payload['review_phase']=='coverage':return covered.model_copy(deep=True)
            assert payload['review_phase']=='accuracy'
            return AccuracyVerdict(valid=False,issues=[missed],missing_checks=[])
    reviewer=SemanticReviewer(Model(),template,fields_for(template),c.text,0,
        {'previous_context':'','identities':{},'existing':{}},RecoveryBudget(),None)
    verdict=reviewer.review(c.candidate,c.draft)
    assert not verdict.valid and verdict.issues==[missed]
    assert [p['review_phase'] for p in calls]==['coverage','accuracy']
    assert all(c.ref in p['policy_source_refs'] for p in calls)
    assert POLICY_COVERAGE_GUIDANCE in COVERAGE_READ_PROMPT
    assert POLICY_ACCURACY_GUIDANCE in REVIEW_PROMPTS['accuracy']
    assert POLICY_ACCURACY_GUIDANCE in REVIEW_PROMPTS['combined']


def initial_context(template,recording,model):
    rec=recording['recordings']['failure']
    base=ProjectState(initial_input_status='accepted',initial_document_id='DOC-000001',
        initial_document_digest=recording['source_raw_sha256'],initial_template_version='1.0',
        initial_registered_at=rec['registered_at'],initial_analysis_status='pending')
    processor=SimpleNamespace(template=template,fields=fields_for(template),model=model)
    return processor,base


def test_actual_raw_failure_is_blocked_at_missing_policy_not_assumed_repaired(template,recording):
    rec=recording['recordings']['failure']; model=RecordedInitial(rec)
    processor,base=initial_context(template,recording,model); before=base.model_copy(deep=True); events=[]
    # The raw log lacks the new scoped retry response. Stop there, never use
    # later historical accuracy or correction as if the input were unchanged.
    with pytest.raises(UnrecordedRequest,match='^coverage$'):
        ingest_initial(processor,base,recording['source_text'],recording['source_name'],
                       budget=RecoveryBudget(),trace=lambda e,d:events.append((e,d)))
    assert model.calls==['extract_core','extract_dependent','coverage','coverage','coverage']
    assert model.pending[0]['phase']=='accuracy' and base==before
    assert 176 in model.requests[0]['policy_source_refs']
    assert set(model.requests[1]['retry_source_refs'])=={124,176}
    assert model.requests[-1]['retry_source_refs']==[176]
    errors=[i for e,d in events if e=='model_stage_failure' for i in d.get('issues',[])]
    assert 'coverage_unanchored_policy_fact:source_ref=176:fact=1' in errors
    assert any('coverage_explicit_empty_unrelated_evidence:source_ref=124' in i for i in errors)


def test_recorded_failure_with_explicitly_mocked_repair_and_final_review(template,recording):
    # 실제 오류 기록과 신규 모의 응답을 구분해 전체 교정·재검토 경로를 검사한다.
    rec=recording['recordings']['failure']; segments=review_segments(recording['source_text'])
    source=segments[176]; body=source.partition(':')[2].strip()
    missing=SemanticIssue(kind='missing',description=body,source_indices=[176],targets=[SemanticTarget(path=STORAGE,action='upsert')])
    iid=issue_id(missing)
    original=deepcopy(rec)
    class Repaired(RecordedInitial):
        def pop(self,phase,payload,schema):
            if phase=='coverage' and payload.get('verification_kind')=='final':
                self.calls.append(phase);self.requests.append(deepcopy(payload))
                # Mock final response constructed from the recorded source
                # facts, after checking that actual candidate values changed.
                assert body in payload['candidate_json']['data_rules']['storage_and_management']
                assert '시설 목록은 시설운영팀이 사전에 등록한다.' in payload['candidate_json']['policies']['open_considerations']
                rows=deepcopy(rec['replies'][0]['response']['coverage'])
                rows=[deepcopy(rec['replies'][1]['response']['coverage'][0]) if row['source_ref']==124 else row for row in rows]
                for row in rows:
                    if row['source_ref']==176:
                        row['facts']=[dict(description=body,disposition='represented',targets=[dict(path=STORAGE,item=None)],reason='실제 후보 값 확인',issue_indices=[])]
                    if row['source_ref']==177:
                        for fact in row['facts']:
                            if fact['disposition']=='unresolved':fact.update(disposition='represented',targets=[dict(path=OPEN,item=None)],issue_indices=[],reason='실제 후보 값 확인')
                    if row['source_ref']==273:
                        row['facts']=[dict(description=segments[273],disposition='not_requirement',targets=[],reason='보조 문서의 명시적 부재',issue_indices=[])]
                return schema.model_validate(dict(valid=True,issues=[],coverage=rows,field_audit=None))
            if phase=='accuracy' and payload.get('verification_kind')=='final':
                self.calls.append(phase);self.requests.append(deepcopy(payload))
                assert payload['missing_issues']==[]
                return AccuracyVerdict(valid=True,issues=[],missing_checks=[],field_audit=FieldAudit(
                    supported=list(range(len(payload['current_draft']))),problems=[],uncertain=[]))
            assert self.pending and self.pending[0]['phase']==phase
            response=self.pending[0]['response']
            if phase=='coverage' and payload.get('retry_source_refs'):
                assert set(payload['retry_source_refs'])=={124,176}
                response['valid']=False
                response['issues']=[missing.model_dump(mode='json')]
                response['coverage'].append(dict(source_ref=176,facts=[dict(description=body,disposition='unresolved',
                    targets=[],reason='원문 정책이 실제 후보에 없음',issue_indices=[0])]))
            elif phase=='accuracy':
                assert iid in {i['issue_id'] for i in payload['missing_issues']}
                response['missing_checks'].append(dict(issue_id=iid,status='confirmed',locations=[],reason='정책 전체 누락'))
            elif phase=='correct':
                # Submit ONLY new text; the real correction must preserve all old values/evidence.
                response['upsert'].append(dict(path=STORAGE,local_key=None,mode='append',value=body,quotes=[source],feature_keys=[]))
            elif phase=='recheck':
                expected={i['issue_id'] for i in payload['previous_issues']}
                response['issue_checks']=[c for c in response['issue_checks'] if c['issue_id'] in expected]
                response['issue_checks'].append(dict(issue_id=iid,status='resolved',locations=[dict(path=STORAGE,item=None)],reason='실제 변경값에 정책 추가'))
                response['change_checks'].append(dict(path=STORAGE,local_key=None,status='supported',source_indices=[176],reason='원문 정책 추가, 기존 보관 조건 유지'))
            return super().pop(phase,payload,schema)
    model=Repaired(rec);processor,base=initial_context(template,recording,model); before=base.model_copy(deep=True);events=[]
    result=ingest_initial(processor,base,recording['source_text'],recording['source_name'],
                         budget=RecoveryBudget(),trace=lambda e,d:events.append((e,d)))
    assert result.source_review_verified, result.reviews
    assert base==before and rec==original and not model.pending
    validate_state(template,result.state)
    actual=template.export(result.state); expected=deepcopy(rec['expected']['json'])
    old=expected['data_rules']['storage_and_management']
    new=actual['data_rules']['storage_and_management']
    assert new.startswith(old) and body in new and new.count(body)==1
    expected['data_rules']['storage_and_management']=new
    assert actual==expected
    original_quotes=next(f['quotes'] for f in rec['initial']['fields'] if f['path']==STORAGE)
    assert set(original_quotes+[source])<={e.quote for e in result.state.cells[STORAGE].evidence}
    assert model.calls==['extract_core','extract_dependent']+[r['phase'] for r in rec['replies']]+['coverage','accuracy']
