"""Recorded queries and append patch; reconstruct State, never call provider."""
import json
from hashlib import sha256
from pathlib import Path
from unittest.mock import Mock
import pytest
from core.action_routing import plan_actions
from core.read_queries import query_spec,read_message
from core.planning_schema import (Template, ProjectState, Row, Question, Target, IDENTITIES,
    SYSTEM_OWNED_PATHS, REVIEW_VERSION, validate_state, TurnPlan)
from core.user_response import requirements_message
from extraction.structured_contracts import StructuredDraft, StructuredPatch, StructuredVerdict
from extraction.semantic_correction import preserve_missing_values
from extraction.structured_candidate import apply_patch
from proposals.proposal_flow import digest
from planning_agent import build_processor
from updates.answer_flow import process_turn
from tests.test_v1862_regression import cell

ROOT=Path(__file__).resolve().parents[1]
FIX=json.loads((ROOT/'tests/fixtures/v1866_read_replay.json').read_text(encoding='utf-8'))


def incident_state():
    t=Template(ROOT/'templates/planning-template.json');s=ProjectState();seq=0
    for section,fields in FIX['requirements'].items():
        for key,value in fields.items():
            path=section+'.'+key
            if path in t.rows:
                for row in value:
                    seq+=1;rid=f'R{seq:04d}'
                    s.rows[rid]=Row(path=path,label=row[IDENTITIES[path].rsplit('.',1)[-1]])
                    if path=='release_scope.features':s.public_ids[rid]=row['id']
                    for field,val in row.items():
                        leaf=path+'.'+field
                        if leaf not in SYSTEM_OWNED_PATHS and val not in (None,[], ''):s.cells[leaf+'@'+rid]=cell(val)
            elif value not in (None,[], ''):s.cells[path]=cell(value)
    s.next_row=seq+1;s.next_feature_id=7
    s.deferred_questions=[Question(id='Q0001',kind='clarify',text=FIX['deferred_question'],answer_hint=Target(path='policies.eligibility_and_permissions'))]
    s.next_question=2;s.question_priorities['Q0001']=40
    s.source_review_status='verified';s.source_review_version=REVIEW_VERSION;s.source_review_digest=digest(t.export(s))
    validate_state(t,s)
    assert t.export(s)==FIX['requirements']
    return t,s

@pytest.mark.parametrize('query',FIX['queries'])
def test_recorded_read_routes_without_extraction(query):
    assert sha256(query['text'].encode()).hexdigest()==query['source_digest']
    assert query['old_route']=='interpret'
    assert plan_actions(query['text'])[0]['command']=='@read'
    t,s=incident_state();before=s.model_dump()
    answer,status=read_message(t,s,query['text'])
    assert status=='success' and s.model_dump()==before
    if '완료 조건' in query['text']:
        assert all(c in answer for c in FIX['requirements']['release_scope']['features'][2]['done_criteria'])
        assert '신청 취소 완료 기준' not in answer
    elif '보관' in query['text']:
        assert FIX['requirements']['data_rules']['storage_and_management'] in answer
    else:
        assert all(d['name'] in answer for d in FIX['requirements']['data_rules']['fields'])

def test_compound_five_reads_in_order():
    assert [a['command'] for a in plan_actions(FIX['compound'])]==['/questions','/question-history','/suggestions','/document-status','/handoff']

@pytest.mark.parametrize('text,kind',[('데이터 항목 보여줘','data'),('화면 구성 보여줘','screens'),('기술 스택 알려줘','technology'),('요구사항 요약해 줘','summary'),('기존 삭제 정책을 알려줘','retention'),('신청 취소 기능의 완료 기준 알려줘','criteria'),('이전에 보류한 질문 보여줘.','deferred'),('권한 정책 보여줘','permissions'),('예외 처리 보여줘','exceptions')])
def test_schema_read_categories(text,kind):
    assert query_spec(text)['kind']==kind

@pytest.mark.parametrize('text', ['로그인 화면에 데이터 항목을 보여줘.', '신청 시 완료 조건을 보여줘.', '직원은 신청 내역을 보여줘야 해.', '교육 신청 내역을 90일 뒤 삭제하도록 변경해 줘.', '/edit 보관 정책을 알려줘.', 'Q0001: 교육 담당자는 인사팀으로 정해줘.'])
def test_service_requirements_and_explicit_edits_not_reads(text):
    assert query_spec(text) is None
    assert plan_actions(text)==[{'text':text,'command':None}]

def test_file_input_not_routed_as_command():
    text=FIX['queries'][0]['text'];assert plan_actions(text,source_name='input.txt')==[{'text':text,'command':None}]

def test_mixed_edit_then_read_keeps_edit():
    plan=plan_actions('보관 기간을 90일로 변경하고 수정된 정책을 보여줘.')
    assert len(plan)==2 and plan[0]['command'] is None and plan[1]['command']=='@read'

def test_full_output_includes_screens_and_fields():
    t,s=incident_state();answer=requirements_message(t,s)
    assert all(d['name'] in answer for d in FIX['requirements']['data_rules']['fields'])
    assert all(d['screen_or_step'] in answer for d in FIX['requirements']['user_experience']['screens'])

def test_unknown_target_does_not_substitute():
    t,s=incident_state();answer,status=read_message(t,s,'택배 배송 기능의 완료 조건만 보여줘.')
    assert status=='blocked' and '찾지 못했어요' in answer and '신청 가능 인원이 한 명 감소한다' not in answer

def test_deferred_only_not_active():
    t,s=incident_state();s.questions=[Question(id='Q0002',kind='clarify',text='별도의 실제 질문')]
    answer,status=read_message(t,s,'이전에 보류한 질문 보여줘.')
    assert status=='success' and FIX['deferred_question'] in answer and '별도의 실제 질문' not in answer

def test_direct_process_read_does_not_call_model():
    t,s=incident_state();model=Mock(side_effect=AssertionError('read must never call model'))
    p=build_processor(t,model,plan_turn=model,review_turn=model)
    result=process_turn(p,s,FIX['queries'][0]['text']);assert result.conversation_only and result.state==s
    model.assert_not_called()

def test_information_only_is_not_a_persistent_question():
    t,s=incident_state();model=Mock(return_value=TurnPlan(intent='information',operations=[]));review=Mock(side_effect=AssertionError('no semantic review for information'))
    p=build_processor(t,lambda _:None,plan_turn=model,review_turn=review)
    result=process_turn(p,s,'그동안 어떤 내용으로 합의했었지?')
    assert result.conversation_only and result.state==s and not result.reviews and not result.saved
    review.assert_not_called()

@pytest.mark.parametrize('text,name',[('/edit 교육 범위 수정',None),('Q0001: 서비스 안에서 처리',None),('이 내용을 기록', 'source.txt')])
def test_information_cannot_discard_explicit_writes(text,name):
    t,s=incident_state();p=build_processor(t,lambda _:None,plan_turn=lambda _:TurnPlan(intent='information',operations=[]))
    result=process_turn(p,s,text,source_name=name)
    assert result.input_rejected and not result.conversation_only and result.state==s


def append_case(kind='classification'):
    t,_=incident_state();data=FIX['append'];draft=StructuredDraft(fields=[c['before'] for c in data['changes']]);patch=StructuredPatch.model_validate(data['patch'])
    verdict=StructuredVerdict.model_validate({'valid':False,'issues':[{'kind':kind,'description':'완료 조건 교정','source_indices':[0],'targets':[{'path':f.path,'local_key':f.local_key,'action':'upsert'} for f in patch.upsert]}]})
    return t,draft,patch,verdict


def test_actual_append_patch_preserves_existing_criteria_and_quotes():
    t,d,p,v=append_case();old=d.model_dump();raw=p.model_dump()
    updated=apply_patch(d,preserve_missing_values(d,p,v,t,1))
    for field,before,added in zip(updated.fields,d.fields,p.upsert):
        assert field.value==before.value+added.value
        assert field.quotes==before.quotes+added.quotes
        assert field.mode==before.mode
    assert d.model_dump()==old and p.model_dump()==raw

@pytest.mark.parametrize('kind,mode',[('classification','set'),('distorted','append'),('unsupported','append')])
def test_explicit_replacement_or_nonadditive_errors_keep_existing_contract(kind,mode):
    t,d,p,v=append_case(kind)
    for f in p.upsert:f.mode=mode
    assert preserve_missing_values(d,p,v,t,1)==p


def test_duplicate_append_idempotent():
    t,d,p,v=append_case();first=apply_patch(d,preserve_missing_values(d,p,v,t,1));second=apply_patch(first,preserve_missing_values(first,p,v,t,1));assert first==second
