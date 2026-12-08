"""Semantic request contract and real graph boundaries; no live API calls."""
from unittest.mock import Mock, patch
from hashlib import sha256
import pytest
from pydantic import ValidationError
from core.request_planning import RequestAction as A, RequestPlan as P, RequestReview as R, structural_issues
from core.planning_schema import (TurnPlan,TurnOperation,TurnReview,PendingInput,Cell,AdvisoryBatch,AdvisoryDraft,SuggestedException)
from core.model_runtime import ModelError
from proposals.proposal_flow import digest
from experiment import ExperimentPlanningProcessor
from planning_agent import build_processor
from providers.claude.adapter import ClaudeExtractor
from providers.gpt.adapter import GPTExtractor
from tests.test_v1867_regression import ready_project


def semantic(p,actions,clarification=None):
 p.processor.plan_request=Mock(return_value=P(actions=actions,clarification=clarification))
 p.processor.review_request=Mock(side_effect=lambda x:R(valid=True,issues=[],reviewed_action_indices=list(range(len(x['plan']['actions']))),clarification_reviewed=bool(x['plan']['clarification'])))
 return p.processor.plan_request,p.processor.review_request

@pytest.mark.parametrize('text',[
 '보관 정책과 출시 제외 항목과 기술 스택을 보여줘.',
 '저장 기간이랑 이번에 안 만드는 것들이랑 개발에 쓰기로 한 기술을 한꺼번에 알려 줘.',
 '이번 출시에서 뺀 것부터, 데이터 보관 기준, 선택한 개발 기술까지 정리 부탁해.',
 '출시 제외 항목 / 보관 규칙 / 확정 기술을 각각 확인하고 싶어.',
 '기술과 보관과 범위를 알고 싶어.\n내가 정해 둔 내용만 설명해 줘.',
])
def test_unrestricted_natural_reads_use_reviewed_structure_not_regex(tmp_path,text):
 p,m=ready_project(tmp_path);old=p.state_path.read_bytes()
 planner,review=semantic(p,[A(action='read',source_text=text,query_kind=k) for k in ('retention','excluded','technology')])
 with patch('planning_graph.plan_actions',side_effect=AssertionError('regex planning bypassed')),patch('core.read_queries.query_spec',side_effect=AssertionError('no second text parse')):
  out=p.chat(text)
 assert len(out['actions'])==3 and all(a['status']=='success' for a in out['actions'])
 assert 'React' in out['message'] and '출시 제외' in out['message']
 assert p.state_path.read_bytes()==old
 assert planner.call_count==review.call_count==1;m.assert_not_called()


@pytest.mark.parametrize('processor_factory,adapter', [
 (build_processor, GPTExtractor),
 (lambda template: ExperimentPlanningProcessor(template, provider='claude'), ClaudeExtractor),
])
def test_standard_adapter_uses_two_request_roles(tmp_path,processor_factory,adapter):
 p,_=ready_project(tmp_path);p.processor=processor_factory(p.template)
 text='이번에 제외하기로 한 기능들을 알려 줄래?'
 calls=[]
 def request(payload,prompt,schema,**kwargs):
  calls.append((schema.__name__,kwargs.get('review',False)))
  if schema is P:return P(actions=[A(action='read',source_text=text,query_kind='excluded')])
  if schema is R:return R(valid=True,issues=[],reviewed_action_indices=[0])
  raise AssertionError(schema)
 with patch.object(adapter,'request',side_effect=request),patch('planning_graph.plan_actions',side_effect=AssertionError('no production regex fallback')):
  out=p.chat(text)
 assert out['actions'][0]['status']=='success'
 assert calls==[('RequestPlan',False),('RequestReview',True)]

@pytest.mark.parametrize('command',['/questions','/state','/suggestions','/document-status','/pending-inputs'])
def test_cli_bypasses_semantic_planner(tmp_path,command):
 p,m=ready_project(tmp_path);planner,review=semantic(p,[])
 out=p.chat(command)
 assert out['actions'][0]['status']=='success'
 planner.assert_not_called();review.assert_not_called();m.assert_not_called()
 if command=='/questions':assert '보류' in out['message']


def test_long_requirement_is_not_split_into_business_approval_commands(tmp_path):
 from core.planning_logic import TurnResult
 p,m=ready_project(tmp_path)
 text=('사용자는 신청하고 관리자는 승인한다. 상태와 기록을 유지해야 한다. '*40).strip()
 semantic(p,[A(action='requirements',source_text=text)])
 s=p.read()
 with patch('planning_graph.process_turn',return_value=TurnResult(state=s,source_review_verified=True,request_verified=True)) as process:
  out=p.chat(text)
 assert process.call_args.kwargs['request_plan_verified'] is True
 assert process.call_args.args[2]==text
 assert not any(a['request'].startswith('/approve') for a in out['actions'])


def test_unknown_read_does_not_block_independent_read_or_write_state(tmp_path):
 p,m=ready_project(tmp_path);old=p.state_path.read_bytes();text='없는 기능의 완료 기준과 기술을 알려줘.'
 semantic(p,[A(action='read',source_text=text,query_kind='criteria',subject='없는 기능'),A(action='read',source_text=text,query_kind='technology')])
 out=p.chat(text)
 assert [a['status'] for a in out['actions']]==['blocked','success']
 assert 'React' in out['message'] and p.state_path.read_bytes()==old;m.assert_not_called()

@pytest.mark.parametrize('fault',['rejection','missing_receipt','transport'])
def test_unverified_request_never_falls_back_or_mutates(tmp_path,fault):
 p,m=ready_project(tmp_path);old=p.state_path.read_bytes();text='기획서 생성 조건을 확인해 줘.'
 planner,review=semantic(p,[A(action='generate-document',source_text=text)])
 if fault=='rejection':review.side_effect=lambda _:R(valid=False,issues=['문서 생성은 요청하지 않았다.'],reviewed_action_indices=[0])
 elif fault=='missing_receipt':review.side_effect=lambda _:R(valid=True,issues=[],reviewed_action_indices=[])
 else:planner.side_effect=ModelError('전송 실패',kind='connection')
 with patch('document.document_flow.generate_document') as generate,patch('planning_graph.plan_actions',side_effect=AssertionError('never fallback')):
  out=p.chat(text)
 assert out['actions'][0]['status']=='blocked'
 assert p.state_path.read_bytes()==old
 generate.assert_not_called();m.assert_not_called()


def test_reviewer_rejection_returns_to_request_planner(tmp_path):
 p,m=ready_project(tmp_path);text='제외 범위를 알려 줘.'
 planner,review=semantic(p,[A(action='read',source_text=text,query_kind='excluded')])
 planner.side_effect=[P(actions=[A(action='read',source_text=text,query_kind='technology')]),P(actions=[A(action='read',source_text=text,query_kind='excluded')])]
 review.side_effect=[R(valid=False,issues=['제외 범위다. 기술이 아니다.'],reviewed_action_indices=[0]),R(valid=True,issues=[],reviewed_action_indices=[0])]
 out=p.chat(text)
 assert out['actions'][0]['status']=='success' and planner.call_count==2
 assert '제외 범위다' in str(planner.call_args.args[0]['recovery_feedback'])
 m.assert_not_called()


def test_ambiguous_request_asks_question_without_persistence(tmp_path):
 p,m=ready_project(tmp_path);old=p.state_path.read_bytes();text='그걸 바꿔 줘.'
 semantic(p,[],clarification='어떤 항목을 어떻게 바꿀까요?')
 out=p.chat(text)
 assert '어떤 항목' in out['message'] and out['actions'][0]['status']=='blocked'
 assert p.state_path.read_bytes()==old;m.assert_not_called()

@pytest.mark.parametrize('attrs',[
 {'source_text':'원문에 없는 내용'},
 {'depends_on':[0]},
 {'action':'state','subject':'무관한 대상'},
 {'action':'read','item_ids':['E1']},
 {'action':'approve','target_id':'P0001','item_ids':['E1'],'all_items':True},
 {'action':'approve','target_id':'../../x','item_ids':['E1']},
 {'action':'withdraw-input','target_id':'I1'},
 {'action':'state','optional_recommendation':True},
 {'action':'propose','technology_areas':['arbitrary']},
])
def test_invalid_structured_action_is_rejected(attrs):
 values={'action':'read','source_text':'원문'};values.update(attrs)
 assert structural_issues(P(actions=[A(**values)]),'원문')


def test_boolean_dependency_is_not_integer_index():
 with pytest.raises(ValidationError):A(action='read',source_text='원문',depends_on=[True])


def test_named_proposal_decision_uses_stable_ids(tmp_path):
 p,m=ready_project(tmp_path);s=p.read();s.questions=[];s.deferred_questions=[]
 ex=lambda v:SuggestedException(condition=v,system_response='상태 유지',user_guidance=None,recovery=None,related_features=['FEAT-001'])
 s.advisory_batches=[AdvisoryBatch(id='P0001',base_digest=digest(p.template.export(s)),draft=AdvisoryDraft(completion=[],technology=[],exceptions=[ex('첫 조건'),ex('둘째 조건')],project_type=None,flow=None))];p._commit(s)
 text='둘째 조건에 대한 제안은 거절할게.'
 semantic(p,[A(action='reject',source_text=text,target_id='P0001',item_ids=['E2'])])
 out=p.chat(text)
 assert out['actions'][0]['status']=='success' and p.read().advisory_batches[0].rejected_items==['E2']
 assert '[P0001 E1]' in out['message'];m.assert_not_called()


def test_optional_scope_is_passed_without_reparsing_user_words(tmp_path):
 from proposals.proposal_policy import recommendation_scope
 p,m=ready_project(tmp_path);text='로그인 구현에 쓸 수 있는 선택지를 추천해 줄래?'
 semantic(p,[A(action='propose',source_text=text,optional_recommendation=True,recommendation_kinds=['T'],technology_areas=['authentication'])])
 captured=[]
 def propose(proc,result,budget,trace,force,**kwargs):captured.append(kwargs['recommendation_request'])
 with patch('planning_graph.create_proposal',side_effect=propose):p.chat(text)
 scope=recommendation_scope(captured[0],p.template.export(p.read()))
 assert scope.technology_areas==frozenset(['authentication']) and 'T' in scope.kinds
 m.assert_not_called()


def test_selected_patch_scope_does_not_expand_to_other_fields(tmp_path):
 from proposals.proposal_policy import recommendation_scope
 from core.request_planning import compile_actions
 p,_=ready_project(tmp_path);text='데이터 항목만 개선안을 제안해 줘.'
 plan=P(actions=[A(action='propose',source_text=text,optional_recommendation=True,recommendation_kinds=['S'],patch_areas=['data'])])
 assert not structural_issues(plan,text)
 actions=compile_actions(plan,p.read(),p.processor)
 scope=recommendation_scope(actions[0]['recommendation_request'],p.template.export(p.read()))
 assert scope.patch_prefixes==('data_rules.',) and 'T' not in scope.kinds and 'P' not in scope.kinds


def test_injected_production_adapter_also_uses_semantic_planner(tmp_path):
 p,_=ready_project(tmp_path);adapter=ClaudeExtractor()
 proc=build_processor(p.template,adapter)
 assert proc.plan_request.__self__ is adapter and proc.review_request.__self__ is adapter
