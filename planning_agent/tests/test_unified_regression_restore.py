# 실제 FIX01 응답과 일반 회귀를 검사하며 변경된 후보를 과거 검토로 확정하지 않는다.
import json
from pathlib import Path

import pytest

from core.planning_logic import Source, review_segments
from core.planning_schema import ProjectState
from core.technology_policy import missing_technology_areas, deferred_technology_areas
from extraction.structured_contracts import StructuredDraft, StructuredField
from extraction.structured_candidate import inspect_candidate
from extraction.unified_validation import (UnifiedReviewResponse, PriorCheck, ChangeCheck,
    validate_initial_candidate)
from extraction.unified_correction import (_permissions, _checked_response,
    UnifiedCorrectionResponse)
from storage.initial_parser import parse_initial_text
from tests.test_unified_validation import template, simple, reply, target, finding, ROOT, TEXT, SUMMARY, POLICY, STORAGE
from tests.test_unified_correction import Model, run, field, patch, index_patch, fixed


@pytest.fixture(scope='module')
def recorded():
    return json.loads((ROOT/'tests/fixtures/unified_fix01_recorded.json').read_text(encoding='utf-8'))


@pytest.mark.parametrize('reply_index,review_index,draft_key', [(1,0,'initial'),(2,0,'initial'),(4,3,'after_second')])
def test_actual_fix01_patch_provisionally_accepted(template, recorded, reply_index,review_index,draft_key):
    source=Source(recorded['source']);parsed=parse_initial_text(source.text,template)
    old=StructuredDraft.model_validate(recorded[draft_key]);base=ProjectState.model_validate(recorded['base'])
    original=recorded['responses'][review_index]
    def review(p):
        assert len(p['candidate_fields'])==len(original['reviewed_fields'])
        assert all({k:v for k,v in f.items() if k!='index'}==o.model_dump(mode='json') for f,o in zip(p['candidate_fields'],old.fields))
        # Only the receipt arrays did not exist in the historical wire schema.
        return UnifiedReviewResponse.model_validate(dict(**original,prior_checks=[],change_checks=[]))
    checked=validate_initial_candidate(Model([review]),template,base,old,source,parsed=parsed)
    response=UnifiedCorrectionResponse.model_validate(recorded['responses'][reply_index])
    candidate,unplaced=_checked_response(response,template,base,old,checked,_permissions(checked,old,template),source,0,len(source.text),parsed)
    assert not unplaced and candidate!=old and not checked.valid
    trial,report=inspect_candidate(template,base,candidate,source,0,len(source.text),parsed_slots=parsed.slots)
    assert not report.problems
    data=template.export(trial.state)
    assert '시설 및 계정 관리 화면' in data['release_scope']['out_of_scope']
    assert '한국 표준시로 표시' in data['data_rules']['storage_and_management']
    if reply_index in (1,4):
        for name,slot in parsed.conditional_rules().values():
            row=next(r for r in data['data_rules']['fields'] if r['name']==name.value)
            assert row['required'] is None and slot.raw.strip() not in row['purpose']
            assert parsed.condition_clause(name,slot) in data['data_rules']['input_validation'].splitlines()
    if reply_index==4:
        actual=next(f for f in response.upsert if f.path=='data_rules.fields.source')
        row=next(r for r in data['data_rules']['fields'] if r['name']=='시설 코드')
        assert row['source']==actual.value
    # Historical reviewer saw the old candidate. It cannot certify this one.
    assert not checked.valid


def test_current_parser_pending_tech_is_a_decision_not_confirmed_choice(template,recorded):
    source=Source(recorded['source']);parsed=parse_initial_text(source.text,template);draft=parsed.draft()
    assert len(parsed.pending_technology())==1
    key,(note,slots)=next(iter(parsed.pending_technology().items()))
    assert not any(f.local_key==key for f in draft.fields)
    assert note in next(f.value for f in draft.fields if f.path=='policies.open_considerations')
    # The historical model's exact area-only complaint, no candidate field index.
    old=recorded['responses'][3]['findings'][1]
    from extraction.unified_validation import ReviewFinding
    r=validate_initial_candidate(Model([lambda p:reply(p,[ReviewFinding.model_validate(old)])]),template,ProjectState(),draft,source,parsed=parsed)
    assert r.valid
    data=template.export(r.trial.state)
    assert 'authentication' in missing_technology_areas(data,r.trial.state)
    assert 'authentication' not in deferred_technology_areas(data,r.trial.state)
    assert len(data['release_scope']['tech_stack'])==5


@pytest.mark.parametrize('choice', ['', '미정', '추후 결정', 'TBD'])
def test_other_named_unselected_technology_preserved_without_invention(template,choice):
    form=(ROOT/'templates/planning_initial_input.txt').read_text(encoding='utf-8')
    parsed=parse_initial_text(form.replace('기술 영역:', '기술 영역: 로그 수집').replace('사용 기술:', '사용 기술: '+choice).replace('선택 이유:', '선택 이유: 운영 오류 확인'),template)
    draft=parsed.draft();note,slots=next(iter(parsed.pending_technology().values()))
    assert '로그 수집' in note and '운영 오류 확인' in note
    assert not any(f.path.startswith('release_scope.tech_stack.') for f in draft.fields)
    source=Source(parsed.source);r=validate_initial_candidate(Model([reply]),template,ProjectState(),draft,source,parsed=parsed)
    assert r.valid
    assert note in template.export(r.trial.state)['policies']['open_considerations']


def test_unselected_technology_note_cannot_disappear_or_authorize_invented_choice(template,recorded):
    source=Source(recorded['source']);parsed=parse_initial_text(source.text,template);d=parsed.draft()
    key,(note,slots)=next(iter(parsed.pending_technology().items()))
    src=next(i for i,s in enumerate(review_segments(source.text)) if slots[0].raw.strip() in s and '기술 영역:' in s)
    fake=finding(refs=[src],targets=[target('release_scope.tech_stack.choice','new:made-up')])
    r=validate_initial_candidate(Model([lambda p:reply(p,[fake])]),template,ProjectState(),d,source,parsed=parsed)
    assert not r.valid and not r.repairable_issues
    d.fields=[f for f in d.fields if f.path!='policies.open_considerations']
    r=validate_initial_candidate(Model([reply]),template,ProjectState(),d,source,parsed=parsed)
    assert not r.valid and any(t.path=='policies.open_considerations' for f in r.repairable_issues for t in f.targets)


@pytest.mark.parametrize('status', ['supported','unsupported','uncertain','missing','duplicate'])
def test_rephrased_missing_text_requires_actual_change_receipt(template,status):
    text='직원이 사전 등록 목록에서 선택한다.\n관리자가 목록을 등록한다.'
    old=field(POLICY,review_segments(text)[0],review_segments(text)[0]);draft=StructuredDraft(fields=[old])
    f=finding(refs=[1],reads=[0],targets=[target(POLICY)])
    value='관리자가 등록한 목록에서 직원이 선택한다.' if status=='supported' else '관리자가 목록을 등록한다.'
    def reviewed(p):
        change=p['previous_review']['previous_changes'][0]
        assert change['preserve_old_meaning'] and change['before']['value']==old.value and change['after']['value']==value
        assert change['before_source_indices']==[0] and change['after_source_indices']==[0,1]
        checks=[ChangeCheck(index=0,status='supported' if status in ('missing','duplicate') else status,reason='원문과 이전 값의 의미를 확인한 모의 판정')]
        if status=='missing':checks=[]
        if status=='duplicate':checks=checks*2
        return reply(p,change_checks=checks)
    m=Model([lambda p:reply(p,[f]),reviewed],[patch(field(POLICY,value,review_segments(text)[1]))])
    result=run(template,draft,m,text=text,max_corrections=1)
    if status=='supported':
        assert result.valid and result.draft.fields[0].value==value and result.draft.fields[0].quotes==review_segments(text)
    else:
        assert not result.valid and result.draft==draft


@pytest.mark.parametrize('proof,expected', [([0],True),([],False),([1],False)])
def test_false_positive_can_clear_unchanged_grounded_issue(template,simple,proof,expected):
    draft=StructuredDraft(fields=[*simple.fields,field(POLICY,review_segments(TEXT)[1],review_segments(TEXT)[1])])
    u=finding('uncertain',refs=[0],targets=[],description='원문 목적의 반영 위치 확인 필요')
    def reviewed(p):
        return reply(p,prior_checks=[PriorCheck(index=0,status='false_positive',field_indices=proof,reason='기존 원문 목적과 후보 개요 대조')])
    result=run(template,draft,Model([lambda p:reply(p,[u]),reviewed]),max_corrections=1)
    assert result.valid is expected and result.draft==draft and result.attempts==0


def test_independent_repair_group_can_survive_invalid_group(template,simple):
    storage=finding(refs=[2],targets=[target(STORAGE)])
    bad=field(STORAGE,'허용 근거가 다른 값',review_segments(TEXT)[1])
    good=field(STORAGE,review_segments(TEXT)[2],review_segments(TEXT)[2])
    m=Model([lambda p:reply(p,[finding(),storage]),lambda p:reply(p,[storage]),reply],
            [patch(fixed(),bad),patch(good)])
    r=run(template,simple,m,max_corrections=2)
    assert r.valid and r.attempts==2 and r.reviews==3
    assert fixed() in r.draft.fields and good in r.draft.fields


def test_dependent_multi_target_move_is_not_split_by_independent_salvage(template,simple):
    wrong=field(POLICY,review_segments(TEXT)[2],review_segments(TEXT)[2])
    d=StructuredDraft(fields=[*simple.fields,wrong])
    move=finding('classification',refs=[2],reads=[1],targets=[target(POLICY,action='remove'),target(STORAGE)])
    other=finding(refs=[1],targets=[target('overview.team_name')])
    bad=field(STORAGE,'잘못된 값',review_segments(TEXT)[1])
    good=field('overview.team_name',review_segments(TEXT)[1],review_segments(TEXT)[1])
    m=Model([lambda p:reply(p,[move,other]),lambda p:reply(p,[move])],
            [patch(bad,good,remove=[(POLICY,None)])])
    r=run(template,d,m,max_corrections=1)
    assert not r.valid and good in r.draft.fields and wrong in r.draft.fields
    assert not any(f.path==STORAGE for f in r.draft.fields)


def test_explicit_absence_can_be_grounded_as_new_empty_list(template):
    text='별도의 디자인 링크는 없다.';path='user_experience.design_links';draft=StructuredDraft(fields=[])
    f=finding(refs=[0],targets=[target(path)])
    r=run(template,draft,Model([lambda p:reply(p,[f]),reply],[patch(field(path,[],text))]),text=text,max_corrections=1)
    assert r.valid and r.draft.fields[0].value==[] and r.draft.fields[0].quotes==[text]


def test_new_empty_list_cannot_erase_existing_list(template):
    text='배포는 PC 웹에서 한다.\n모바일 웹을 추가로 지원한다.';path='release_scope.supported_platforms'
    d=StructuredDraft(fields=[field(path,['PC 웹'],review_segments(text)[0])])
    f=finding(refs=[1],reads=[0],targets=[target(path)])
    r=run(template,d,Model([lambda p:reply(p,[f])],[patch(field(path,[],review_segments(text)[1]))]),text=text,max_corrections=1)
    assert not r.valid and r.draft==d


def test_explicit_pending_area_uses_existing_technology_policy():
    from core.technology_policy import pending_technology_areas
    doc={'policies':{'open_considerations':['기술 영역: 인증·인가 / 사용 기술: 미정(원문 공란)']},'release_scope':{'tech_stack':[]}}
    assert pending_technology_areas(doc)=={'authentication'}
    assert 'authentication' in missing_technology_areas(doc)
    doc['release_scope']['tech_stack']=[{'area':'인증·인가','choice':'OIDC'}]
    assert 'authentication' not in missing_technology_areas(doc)
    doc['release_scope']['tech_stack']=[]
    doc['policies']['open_considerations'].append('인증 구현 기술은 개발 단계에서 결정한다.')
    assert 'authentication' not in missing_technology_areas(doc)
    doc['policies']['open_considerations']=['기술 영역: 인증·인가 / 사용 기술: OIDC']
    assert not pending_technology_areas(doc)
