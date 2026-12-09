"""Recorded V18.64 split findings and structural variations; no live API calls."""
import json
from pathlib import Path
from hashlib import sha256
from types import SimpleNamespace
import pytest
from core.planning_logic import Source, review_segments
from core.planning_schema import ProjectState, Template, CoverageTarget
from extraction.structured_candidate import inspect_candidate
from extraction.structured_contracts import StructuredDraft, StructuredVerdict, CoverageVerdict, IssueAuditVerdict, CurrentEvidence, issue_id
from extraction.semantic_validator import apply_assessments, assessment_errors
from extraction.semantic_reviewer import REVIEW_PROMPTS
from tests.test_v1864_regression import replay, one_completion, apply, criteria_patch, validate

PATH='release_scope.features.done_criteria'
ROOT=Path(__file__).resolve().parents[1]

@pytest.fixture
def split():
    d=json.loads((ROOT/'tests/fixtures/v1865_semantic_replay.json').read_text(encoding='utf-8'))
    assert sha256(d['source_text'].encode()).hexdigest()==d['source_digest']
    source=Source(d['source_text']); template=Template(ROOT/'templates/planning-template.json');base=ProjectState()
    candidate,report=inspect_candidate(template,base,StructuredDraft.model_validate(d['draft']),source,0,len(source.text))
    assert not report.issues
    assert template.export(candidate.state)==d['recorded_requirements']
    return SimpleNamespace(data=d,source=source,segments=review_segments(source.text),template=template,base=base,candidate=candidate,draft=report.normalized,initial=CoverageVerdict.model_validate(d['initial']),audit=IssueAuditVerdict.model_validate(d['first_audit']))

def proof(r, rid):
    return CurrentEvidence(path=PATH,item=rid,quote=r.candidate.state.cells[PATH+'@'+rid].value[0])

@pytest.mark.parametrize('receipt',['first_audit','retry_audit'])
def test_actual_split_receipts(split,receipt):
    r=split;a=IssueAuditVerdict.model_validate(r.data[receipt]);before=r.candidate.state.model_dump()
    assert not assessment_errors(a,r.initial.issues,r.source.text,r.template,r.draft,r.candidate.state)
    out=apply(r,audit=a)
    assert [i.targets for i in out.issues]==[i.targets for i in r.initial.issues]
    assert r.candidate.state.model_dump()==before
    p=validate(r,out,criteria_patch(r))
    assert not p.errors,p.errors
    expected=r.template.export(r.candidate.state)
    for i,f in zip((4,5),criteria_patch(r).upsert): expected['release_scope']['features'][i]['done_criteria']=f.value
    assert r.template.export(p.candidate.state)==expected

@pytest.mark.parametrize('style',['raw','label','public_id','internal_id','structured','structured_prose','structured_empty_claim'])
def test_single_variations(split,style):
    r=split;i=r.initial.issues[0];c=r.audit.assessments[0];p=proof(r,'R0005')
    if style=='raw':c.current_claim=p.quote
    elif style=='public_id':c.current_claim='FEAT-005 done_criteria: '+p.quote
    elif style=='internal_id':c.current_claim='R0005 done_criteria: '+p.quote
    elif style.startswith('structured'):
        c.current_evidence=[p]
        if style=='structured_prose':c.current_claim='설명은 검증 근거가 아니다 / arbitrary prose'
        elif style=='structured_empty_claim':c.current_claim=''
    v=StructuredVerdict(valid=False,issues=[i]);a=IssueAuditVerdict(assessments=[c])
    assert not assessment_errors(a,v.issues,r.source.text,r.template,r.draft,r.candidate.state)
    assert apply(r,v,a).issues[0].targets==i.targets

@pytest.mark.parametrize('fault',['wrong_row','fake_id','bad_quote','partial_quote','wrong_path','duplicate','missing_location','wrong_source','wrong_index','null','empty_string','mixed_extra'])
def test_structured_single_invalid_never_falls_back(split,fault):
    r=split;i=r.initial.issues[0];c=r.audit.assessments[0];p=proof(r,'R0005');c.current_evidence=[p]
    if fault=='wrong_row':p.item='R0006'
    elif fault=='fake_id':p.item='R9999'
    elif fault=='bad_quote':p.quote='없는 조건'
    elif fault=='partial_quote':p.quote=p.quote[:4]
    elif fault=='wrong_path':p.path='release_scope.features.behavior_and_value'
    elif fault=='duplicate':c.current_evidence.append(p.model_copy())
    elif fault=='missing_location':c.locations=[l for l in c.locations if l.path!=PATH]
    elif fault=='wrong_source':c.source_claim='없는 원문'
    elif fault=='wrong_index':c.source_indices=[0]
    elif fault=='null':p.quote=None
    elif fault=='empty_string':p.quote=''
    elif fault=='mixed_extra':c.current_evidence.append(proof(r,'R0006'))
    out=apply(r,StructuredVerdict(valid=False,issues=[i]),IssueAuditVerdict(assessments=[c]))
    assert not out.valid and not out.issues[0].targets

@pytest.mark.parametrize('style',['normal','reverse','public','empty_one','empty_both','swap','missing','duplicate','wrong_quote','missing_empty_read'])
def test_structured_grouped_receipts(replay,style):
    r=replay;v,a=one_completion(r);c=a.assessments[0];s=r.candidate.state.model_copy(deep=True)
    c.current_evidence=[proof(r,'R0005'),proof(r,'R0006')];c.current_claim='unstructured explanation ignored'
    if style=='reverse':c.current_evidence.reverse()
    elif style=='public':
        for idx,p in enumerate(c.current_evidence,5):p.item=f'FEAT-00{idx}'
    elif style in ('empty_one','empty_both','missing_empty_read'):
        for p in c.current_evidence[-(2 if style=='empty_both' else 1):]:
            s.cells.pop(PATH+'@'+p.item);p.quote=None
        if style=='missing_empty_read':c.locations=[l for l in c.locations if l.item!='R0006']
    elif style=='swap':c.current_evidence[0].quote,c.current_evidence[1].quote=c.current_evidence[1].quote,c.current_evidence[0].quote
    elif style=='missing':c.current_evidence.pop()
    elif style=='duplicate':c.current_evidence.append(c.current_evidence[0].model_copy())
    elif style=='wrong_quote':c.current_evidence[1].quote='없는 조건'
    out=apply(r,v,a,state=s)
    assert bool(out.issues[0].targets)==(style in ('normal','reverse','public','empty_one','empty_both'))

@pytest.mark.parametrize('fault',['wrong_label','bad_quote','missing_location'])
def test_legacy_single_rejects_wrong_evidence(split,fault):
    r=split;i=r.initial.issues[0];c=r.audit.assessments[0]
    if fault=='wrong_label':c.current_claim=c.current_claim.replace('교육 등록 done_criteria:', '신청자 명단 조회 done_criteria:')
    elif fault=='bad_quote':c.current_claim='교육 등록 done_criteria: 없는 조건'
    elif fault=='missing_location':c.locations=[l for l in c.locations if l.path!=PATH]
    assert not apply(r,StructuredVerdict(valid=False,issues=[i]),IssueAuditVerdict(assessments=[c])).issues[0].targets

def test_prompt_and_contract():
    assert 'current_evidence 배열' in REVIEW_PROMPTS['adjudicate']
    schema=IssueAuditVerdict.model_json_schema()
    assert 'current_evidence' in schema['$defs']['IssueAssessment']['properties']
    assert 'current_evidence' not in schema['$defs']['IssueAssessment']['required']
