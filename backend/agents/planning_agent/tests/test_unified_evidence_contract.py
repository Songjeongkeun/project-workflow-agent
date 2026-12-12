# 원문 근거는 모델이 생성하지 않고 Python이 연결하는지 검사한다.
from pathlib import Path
import json

import pytest
from pydantic import ValidationError

from core.planning_logic import Source, review_segments
from core.planning_schema import ProjectState, SYSTEM_OWNED_PATHS
from extraction.structured_candidate import inspect_candidate
from extraction.structured_contracts import StructuredDraft, StructuredField
from extraction.unified_correction import (UnifiedCorrectionResponse, _materialize_patch,
    _quote_refs, _permissions)
from extraction.unified_validation import _spans, validate_initial_candidate, semantic_view
from storage.initial_parser import parse_initial_text
from storage.file_reader import read_document
from tests.test_unified_correction import Model, run, field, index_patch
from tests.test_unified_validation import template, simple, reply, target, finding, ROOT, TEXT, SUMMARY, POLICY, STORAGE

FORM = ROOT/'examples/04_internal_facility_repair_verified.txt'


def wire(path, value, refs, key=None, feature_keys=()):
    return dict(path=path, local_key=key, value=value, mode='set', source_indices=refs, feature_keys=list(feature_keys))


@pytest.mark.parametrize('refs', [[True], ['1'], [1.0], None])
def test_wire_rejects_noninteger_references(refs):
    with pytest.raises(ValidationError):
        index_patch([wire(POLICY,'직원만 이용한다.',refs)])


def test_wire_rejects_model_written_quotes():
    with pytest.raises(ValidationError):
        index_patch([dict(**wire(POLICY,'직원만 이용한다.',[1]),quotes=['직원만 이용한다.'])])
    fields=UnifiedCorrectionResponse.model_json_schema()['$defs']['CorrectionField']['properties']
    assert 'quotes' not in fields and 'source_indices' in fields


@pytest.mark.parametrize('refs,expected', [([], 'invalid_patch_source_indices'),
    ([-1], 'invalid_patch_source_indices'),([10000],'invalid_patch_source_indices'),
    ([1,1],'invalid_patch_source_indices'),([2],'out_of_scope_source_indices'),
    ([1,2],'out_of_scope_source_indices')])
def test_invalid_or_outside_refs_never_write(template,simple,refs,expected):
    m=Model([lambda p:reply(p,[finding()])],[index_patch([wire(POLICY,'직원만 이용한다.',refs)])])
    r=run(template,simple,m,max_corrections=1)
    assert not r.valid and r.draft==simple
    assert r.errors[0].startswith(expected+':')
    assert POLICY in r.errors[0] and 'allowed=[1]' in r.errors[0]


def test_new_only_reference_preserves_multiline_existing_evidence(template):
    text='업무를 관리한다.\r\n직원만 조회한다.\r\n관리자만 수정한다.\r\n모든 시각은 UTC로 저장한다.'
    segments=review_segments(text)
    old=field(POLICY,segments[1]+'\r\n'+segments[2],segments[1]+'\r\n'+segments[2])
    draft=StructuredDraft(fields=[field(SUMMARY,segments[0],segments[0]),old])
    updated=old.value+'\n'+segments[3]
    f=finding(refs=[3],reads=[1],targets=[target(POLICY)])
    m=Model([lambda p:reply(p,[f]),reply],[index_patch([wire(POLICY,updated,[3])])])
    r=run(template,draft,m,text=text)
    assert r.valid and r.attempts==1 and r.reviews==2
    assert r.draft.fields[1].quotes==[*old.quotes,segments[3]]
    assert r.draft.fields[1].value==updated
    assert r.validation.trial.state.cells[POLICY].value==updated
    evidence=r.validation.trial.state.cells[POLICY].evidence
    assert len(evidence)==2 and all(text[e.start:e.end]==e.quote for e in evidence)


def test_valid_ref_cannot_allow_loss_of_existing_value(template,simple):
    s=review_segments(TEXT); old=field(POLICY,s[1],s[1]);d=StructuredDraft(fields=[*simple.fields,old])
    m=Model([lambda p:reply(p,[finding(refs=[2],reads=[1])]),reply],[index_patch([dict(wire(POLICY,s[2],[2]),mode='append')])])
    r=run(template,d,m,max_corrections=1)
    assert r.valid and r.draft.fields[1].value==s[1]+'\n'+s[2]
    assert r.draft.fields[1].quotes==[s[1],s[2]]



def test_existing_partial_quote_does_not_replace_selected_full_segment(template):
    text='직원만 조회하고 관리자는 수정한다.'
    previous=field(POLICY,'직원만 조회','직원만 조회')
    draft=StructuredDraft(fields=[previous])
    p=index_patch([wire(POLICY,'직원만 조회하고 관리자는 수정한다.',[0])])
    materialized=_materialize_patch(p,draft,{(POLICY,None,'upsert'):{0}},text,None)
    assert materialized.upsert[0].quotes==[previous.quotes[0],text]


def test_repeated_source_position_does_not_fall_back_to_other_row(template):
    text=read_document(str(FORM)).text
    parsed=parse_initial_text(text,template);draft=parsed.draft();spans=_spans(text)
    slots=[s for s in parsed.slots if s.path=='release_scope.features.priority']
    assert len(slots)>1 and slots[0].value==slots[1].value
    a,b=slots[:2]
    refs=lambda s: [i for i,(l,r) in enumerate(spans) if l<s.end and s.start<r]
    ra,rb=refs(a),refs(b);assert ra!=rb
    key=(b.path,b.row_key,'upsert')
    patch=index_patch([wire(b.path,'P0',rb,b.row_key)])
    built=_materialize_patch(patch,draft,{key:set(rb)},text,parsed)
    assert _quote_refs(text,spans,built.upsert[0].quotes[-1],b)==set(rb)
    with pytest.raises(ValueError,match='ambiguous_patch_source_position'):
        _materialize_patch(index_patch([wire(b.path,'P0',ra,b.row_key)]),draft,{key:set(ra)},text,parsed)


def test_review_view_does_not_expose_generated_metadata(template):
    text=read_document(str(FORM)).text;parsed=parse_initial_text(text,template);draft=parsed.draft()
    def check(p):
        candidate=p['candidate_json']
        for path in SYSTEM_OWNED_PATHS:
            section,group,leaf=path.split('.')
            assert all(leaf not in row for row in candidate[section][group])
        assert all(not str(x).startswith('FEAT-') for row in candidate['user_experience']['screens'] for x in row['related_features'])
        assert set(candidate['user_experience']['screens'][0]['related_features'])=={'수리 요청 조회','수리 요청 등록'}
        assert all(f['path'] not in SYSTEM_OWNED_PATHS for f in p['candidate_fields'])
        return reply(p)
    r=validate_initial_candidate(Model([check]),template,ProjectState(),draft,Source(text),parsed=parsed)
    assert r.valid
    exported=template.export(r.trial.state)
    assert all(row['id'].startswith('FEAT-') for row in exported['release_scope']['features'])
    assert all(x.startswith('FEAT-') for row in exported['user_experience']['screens'] for x in row['related_features'])
    assert all(row['origin']=='explicit' for row in exported['release_scope']['tech_stack'])


@pytest.mark.parametrize('value,expected', [('사진 첨부, 문자 및 메일 알림', ['사진 첨부','문자 및 메일 알림']),
    ('파일 첨부 및 공유', ['파일 첨부 및 공유']), ('사진 또는 영상', None),
    ('사진, 알림은 추후 결정', None), ('사진, 사진', None)])
def test_explicit_exclusion_conjunction_only_preserves_safe_list(template,value,expected):
    text=(ROOT/'templates/planning_initial_input.txt').read_text(encoding="utf-8").replace('제외할 범위:', '제외할 범위: '+value)
    parsed=parse_initial_text(text,template)
    got=next((f.value for f in parsed.draft().fields if f.path=='release_scope.out_of_scope'),None)
    assert got==expected


def test_other_enum_conjunction_remains_conservative(template):
    text=(ROOT/'templates/planning_initial_input.txt').read_text(encoding="utf-8").replace('지원 플랫폼:', '지원 플랫폼: PC 웹 및 모바일 웹')
    parsed=parse_initial_text(text,template)
    assert next(s for s in parsed.slots if s.path=='release_scope.supported_platforms').status=='review'


@pytest.mark.parametrize('filename,count', [('01-equipment-reservation.txt',1),('02-inspection-issue-tracker.txt',2),
    ('03-archive-delivery-request.txt',2),('04-training-material-review.txt',2),
    ('04_internal_facility_repair_verified.txt',4),('05-lost-property-report.txt',1),('05-office-supply-request-demo.txt',0)])
def test_conditional_fact_retains_exact_row_evidence(template,filename,count):
    text=read_document(str(ROOT/'examples'/filename)).text;parsed=parse_initial_text(text,template);draft=parsed.draft()
    trial,report=inspect_candidate(template,ProjectState(),draft,Source(text),0,len(text),parsed_slots=parsed.slots)
    assert not report.problems and len(parsed.conditional_requirements())==count
    for key,(name,slot) in parsed.conditional_rules().items():
        f=next(f for f in draft.fields if f.path=='data_rules.input_validation')
        row=next(i for i,r in trial.state.rows.items() if r.path=='data_rules.fields' and r.label==name.value)
        c=trial.state.cells['data_rules.input_validation']
        clause=parsed.condition_clause(name,slot)
        assert clause in f.value.splitlines() and clause in c.value.splitlines()
        assert any(e.start<=name.start and e.end>=slot.end and e.quote==text[e.start:e.end] for e in c.evidence)
        assert 'data_rules.fields.required@'+row not in trial.state.cells
        assert slot.raw.strip() not in trial.state.cells['data_rules.fields.purpose@'+row].value


@pytest.mark.parametrize('bad', [True,False,'drop_condition'])
def test_false_pass_cannot_lose_conditional_fact(template,bad):
    text=read_document(str(FORM)).text;parsed=parse_initial_text(text,template);d=parsed.draft()
    key,slot=next(iter(parsed.conditional_requirements().items()))
    if bad=='drop_condition':
        name,cond=parsed.conditional_rules()[key]
        f=next(f for f in d.fields if f.path=='data_rules.input_validation')
        f.value=f.value.replace('\n'+parsed.condition_clause(name,cond),'')
    else:
        d.fields.append(StructuredField(path=slot.path,local_key=key,value=bad,quotes=[slot.raw.strip()]))
    r=validate_initial_candidate(Model([reply]),template,ProjectState(),d,Source(text),parsed=parsed)
    assert not r.valid and any((t.local_key==key or t.path=='data_rules.input_validation') for f in r.repairable_issues for t in f.targets)


def test_false_pass_cannot_erase_explicit_exclusion(template):
    text=read_document(str(FORM)).text;parsed=parse_initial_text(text,template);d=parsed.draft()
    f=next(f for f in d.fields if f.path=='release_scope.out_of_scope');f.value=f.value[1:]
    r=validate_initial_candidate(Model([reply]),template,ProjectState(),d,Source(text),parsed=parsed)
    assert not r.valid and any(t.path==f.path for i in r.repairable_issues for t in i.targets)
