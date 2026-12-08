"""Recorded v3 failure and common source-proof safety regressions; no live API."""
from pathlib import Path
from hashlib import sha256
from copy import deepcopy
import json
import pytest
from core.planning_logic import Source, review_segments
from core.planning_schema import CoverageTarget, Template, ProjectState
from extraction.structured_contracts import (StructuredDraft, StructuredPatch, StructuredVerdict,
    SemanticIssue, SemanticTarget, CoverageVerdict, AccuracyVerdict, RecheckVerdict, issue_id, hold_issue)
from extraction.structured_candidate import inspect_candidate, apply_patch
from extraction.semantic_correction import actual_changes, build_correction_plan
from extraction.semantic_references import candidate_aliases, read_source_indices
from extraction.semantic_evidence import conditional_required_proof, automatic_input_issues, new_automatic_input_issues
from extraction.semantic_reviewer import (coverage_errors, accuracy_errors, recheck_errors, retain_disputed_false_positives,
    normalize_review_receipts, retain_unapplied_resolutions, recheck_change_scope, merge_recheck, combine_reviews)
from extraction.semantic_validator import validate_semantic_correction

ROOT=Path(__file__).resolve().parents[1]
CRITERIA='release_scope.features.done_criteria'
REQUIRED='data_rules.fields.required'

@pytest.fixture(scope='module')
def replay():
    f=json.loads((ROOT/'tests/fixtures/gpt_semantic_evidence_replay.json').read_text(encoding='utf8'))
    text=f['source']; assert sha256(text.encode()).hexdigest()==f['source_sha256']
    template=Template(ROOT/'templates/planning-template.json'); base=ProjectState(); source=Source(text); segments=review_segments(text)
    candidate,report=inspect_candidate(template,base,StructuredDraft.model_validate(f['initial']),source,0,len(text)); assert not report.issues
    draft=report.normalized; coverage=CoverageVerdict.model_validate(f['coverage']); accuracy=AccuracyVerdict.model_validate(f['accuracy'])
    previous=[]
    for row in f['previous_issues']:
        issue=SemanticIssue.model_validate(row['issue']); issue._stable_id=row['issue_id']; issue._held_targets=tuple(SemanticTarget.model_validate(t) for t in row['held_targets']); previous.append(issue)
    patch=StructuredPatch.model_validate(f['patch']); after,report=inspect_candidate(template,base,apply_patch(draft,patch),source,0,len(text)); assert not report.issues
    new=report.normalized; changes=actual_changes(draft,new); assert changes==f['changes']
    return dict(f=f,text=text,template=template,base=base,source=source,segments=segments,candidate=candidate,draft=draft,coverage=coverage,accuracy=accuracy,previous=previous,patch=patch,after=after,new=new,changes=changes)

def proof(x,issue=None,draft=None,state=None,text=None,segments=None):
    return conditional_required_proof(issue or x['coverage'].issues[0],text if text is not None else x['text'],segments if segments is not None else x['segments'],x['template'],draft if draft is not None else x['draft'],state if state is not None else x['candidate'].state)

def errors(x,v,previous=None,after=None,new=None):
    return recheck_errors(v,previous if previous is not None else x['previous'],x['changes'],x['text'],x['template'],new or x['new'],(after or x['after']).state,previous_draft=x['draft'],previous_state=x['candidate'].state)

def normalize(x,v,previous=None,after=None,new=None):
    previous=x['previous'] if previous is None else previous
    return retain_disputed_false_positives(v,previous,x['text'],x['template'],new or x['new'],(after or x['after']).state,previous_draft=x['draft'],previous_state=x['candidate'].state)

def receipt(x,n=0):
    return retain_unapplied_resolutions(normalize_review_receipts(RecheckVerdict.model_validate(x['f']['rechecks'][n])),recheck_change_scope(x['previous'],x['changes'],x['template'],x['draft'],x['new']))

def test_recorded_initial_disagreement_has_exact_independent_proof(replay):
    x=replay; assert not coverage_errors(x['coverage'],x['text'],x['template'],x['draft'],x['candidate'].state,coverage_only=True)
    assert not accuracy_errors(x['accuracy'],x['coverage'],x['text'],x['template'],x['draft'],x['candidate'].state)
    assert proof(x)[2:6]==(161,'R0005','예약 반려',48)
    original=x['coverage'].issues[0]; check=x['accuracy'].missing_checks[0]
    assert not set(original.source_indices)&read_source_indices(check.locations,x['template'],x['candidate'].state,candidate_aliases(x['draft'],x['candidate'].state),x['segments'])
    old=combine_reviews(x['coverage'],x['accuracy'],unproven_represented={issue_id(original)})
    new=combine_reviews(x['coverage'],x['accuracy'],unproven_represented=set())
    assert any(issue_id(i)==issue_id(original) for i in old.issues)
    assert not any(issue_id(i)==issue_id(original) for i in new.issues)

@pytest.mark.parametrize('n',range(4))
def test_recorded_rechecks_preserve_unchanged_fact_without_waiving_other_checks(replay,n):
    x=replay; raw=receipt(x,n); snapshot=raw.model_dump(mode='json'); result=normalize(x,raw)
    assert raw.model_dump(mode='json')==snapshot
    assert not errors(x,result)
    first=next(c for c in result.issue_checks if c.issue_id==issue_id(x['previous'][0]))
    assert first.status=='false_positive' and first.locations==[CoverageTarget(path=CRITERIA,item='R0005')]
    assert result.change_checks==raw.change_checks and result.issues==raw.issues
    assert proof(x)==proof(x,draft=x['new'],state=x['after'].state)
    # The formerly accepted incorrect change must never pass as a good candidate.
    assert new_automatic_input_issues(x['draft'],x['new'],x['text'],x['segments'])

@pytest.mark.parametrize('mode',['unconditional_true','unconditional_false','wrong_row','wrong_ref','wrong_kind','wrong_path','extra_target','wrong_action','no_criterion','changed_criterion','no_evidence','no_link','no_identity_evidence','partial_form','mismatched_segments'])
def test_proof_never_uses_ambiguous_or_incomplete_facts(replay,mode):
    x=replay; issue=x['coverage'].issues[0].model_copy(deep=True); state=x['candidate'].state.model_copy(deep=True); text=x['text']; segments=x['segments']; p=proof(x); rid,fid=p[0],p[3]
    if mode.startswith('unconditional_'):
        from core.planning_schema import Cell
        state.cells[REQUIRED+'@'+rid]=Cell(value=mode.endswith('true'),evidence=state.cells[CRITERIA+'@'+fid].evidence)
    elif mode=='wrong_row': issue.targets[0].local_key='장비 코드'
    elif mode=='wrong_ref': issue.source_indices=[p[5]]
    elif mode=='wrong_kind': issue.kind='classification'
    elif mode=='wrong_path': issue.targets[0].path='data_rules.fields.source'
    elif mode=='extra_target': issue.targets.append(SemanticTarget(path='data_rules.fields.source',local_key=issue.targets[0].local_key,action='upsert'))
    elif mode=='wrong_action': issue.targets[0].action='remove'
    elif mode=='no_criterion': state.cells.pop(CRITERIA+'@'+fid)
    elif mode=='changed_criterion': state.cells[CRITERIA+'@'+fid].value=['반려 사유 없이 반려할 수 있다.']
    elif mode=='no_evidence': state.cells[CRITERIA+'@'+fid].evidence=[]
    elif mode=='no_link': state.cells.pop('data_rules.fields.related_features@'+rid)
    elif mode=='no_identity_evidence': state.cells['data_rules.fields.name@'+rid].evidence=[]
    elif mode=='partial_form': text=text[:len(text)//2]; segments=review_segments(text)
    elif mode=='mismatched_segments': segments=list(segments); segments[p[2]]='필수 여부: 필수'
    assert proof(x,issue=issue,state=state,text=text,segments=segments) is None

@pytest.mark.parametrize('fault',['unknown','duplicate','new_location','empty_reason','invalid_location','wrong_change_receipt'])
def test_other_receipt_failures_are_not_silently_accepted(replay,fault):
    x=replay; v=receipt(x); c=next(c for c in v.issue_checks if c.issue_id==issue_id(x['previous'][0]))
    if fault=='unknown': c.issue_id='unknown'
    elif fault=='duplicate': v.issue_checks.append(c.model_copy(deep=True))
    elif fault=='new_location': c.locations=[CoverageTarget(path=CRITERIA,item='R9999')]
    elif fault=='empty_reason': c.reason=' '
    elif fault=='invalid_location': c.locations=[CoverageTarget(path='not_a_path',item=None)]
    elif fault=='wrong_change_receipt': v.change_checks.pop()
    assert errors(x,normalize(x,v))

def test_unproven_held_finding_stays_unresolved(replay):
    x=replay; v=receipt(x); previous=deepcopy(x['previous']); held=previous[0]; held.source_indices=[0]
    # Same ID/valid existing references, but no proof of the requested fact.
    result=normalize(x,v,previous=previous)
    c=next(c for c in result.issue_checks if c.issue_id==issue_id(held))
    assert c.status=='unresolved' and not c.locations
    assert not errors(x,result,previous=previous)
    assert any(issue_id(i)==issue_id(held) for i in merge_recheck(result,previous,x['changes'],segments=x['segments']).issues)

def test_bad_actual_correction_is_rejected_or_safely_deferred(replay):
    x=replay; verdict=StructuredVerdict(valid=False,issues=x['previous']); plan=build_correction_plan(verdict,x['template'],len(x['segments']),x['draft'],x['candidate'].state,scoped=True)
    args=dict(template=x['template'],base=x['base'],draft=x['draft'],previous_state=x['candidate'].state,verdict=verdict,plan=plan,source=x['source'],start=0,end=len(x['text']),segments=x['segments'],scoped=True,field_audit_required=True,revision=1,trace=None)
    result=validate_semantic_correction(x['patch'],**args)
    assert result.errors or not new_automatic_input_issues(x['draft'],result.draft,x['text'],x['segments'])
    if result.errors: assert any(e.startswith('semantic_automatic_data_as_user_input:') for e in result.errors)
    # A hypothetical corrected response uses only the documented user inputs.
    corrected=x['patch'].model_copy(deep=True)
    for f in corrected.upsert:
        if f.path==CRITERIA and isinstance(f.value,list):
            f.value=[v.replace(' 및 신청자 사번은 필수 입력 항목이다.','은 필수 입력 항목이다.') for v in f.value]
    result=validate_semantic_correction(corrected,**args)
    assert not result.errors, result.errors
    assert not automatic_input_issues(result.draft,x['text'],x['segments'])

@pytest.mark.parametrize('wording',['신청자 사번은 필수 데이터이다.','장비 코드, 사용 시작 일시, 사용 종료 일시는 필수 입력 항목이다.','신청자 사번은 로그인 계정에서 가져온다.','장비 코드, 신청자 사번은 필수 입력 항목이 아니다.'])
def test_no_false_alarm_for_required_storage_or_valid_input(replay,wording):
    x=replay; draft=x['draft'].model_copy(deep=True); f=next(f for f in draft.fields if f.path==CRITERIA and f.local_key=='장비 예약 신청'); f.value.append(wording)
    assert not automatic_input_issues(draft,x['text'],x['segments'])
