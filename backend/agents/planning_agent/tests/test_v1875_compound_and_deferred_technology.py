"""Agent task routing and explicit later-stage technology decisions."""
from copy import deepcopy
from unittest.mock import Mock, patch
import pytest
from core.action_routing import plan_actions, command_for
from core.natural_commands import resolve_natural, proposal_snapshot
from core.planning_logic import TurnResult
from core.planning_schema import (AdvisoryBatch, AdvisoryDraft, SuggestedTechnology,
    Cell, TurnPlan, TurnOperation, TurnReview)
from core.technology_policy import (missing_technology_areas, required_technology_areas,
    covered_technology_areas, deferred_technology_areas)
from planning_graph import action_dependencies
from proposals.proposal_flow import digest, handoff_status
from tests.test_v1867_regression import ready_project
from updates.answer_flow import process_turn

DEFER='구체적인 인증·인가 구현 방식은 개발 단계에서 결정하며 현재 기획에서는 미정이다.'
REJECT='JWT 기반 인증 제안은 반려해 줘.'
CONDITIONS='회사 계정 로그인과 기존 역할별 권한 정책은 유지해. 구체적인 인증·인가 구현 방식은 개발 단계에서 결정할 것이므로 현재 기획에서 미정 사항으로 남겨 줘.'
GENERATE='현재 확정된 요구사항으로 기획서를 생성해 줘.'

def doc():
 return {'release_scope':{'supported_platforms':['PC 웹'],'features':[{'id':'FEAT-001','name':'로그인 후 기록','included_in_release':True,'behavior_and_value':'직원이 로그인하고 관리자가 기록을 저장한다.'}], 'tech_stack':[{'choice':c,'area':a} for c,a in [('React','frontend'),('FastAPI','backend'),('PostgreSQL','database')]]},'policies':{'open_considerations':[]}}

def batch(state,template,choices=('JWT 기반 인증과 역할 기반 접근 제어',)):
 return AdvisoryBatch(id='P0001',base_digest=digest(template.export(state)),draft=AdvisoryDraft(completion=[],technology=[SuggestedTechnology(choice=c,area='authentication',reason='인증 구현') for c in choices],project_type=None,flow=None,exceptions=[]))

def test_compound_reject_preserves_all_following_conditions():
 text=REJECT+' '+CONDITIONS
 a=action_dependencies(plan_actions(text))
 assert [x['command'] for x in a]==['@resolve',None]
 assert a[1]['text']==CONDITIONS and a[1]['depends_on']==['A1']

@pytest.mark.parametrize('head',[GENERATE,'기획서를 생성해 줘.','기획서 초안을 만들어 줘.'])
def test_generation_conditions_run_before_generation(head):
 a=action_dependencies(plan_actions(head+' '+CONDITIONS))
 assert [x['command'] for x in a]==[None,'/generate-document']
 assert a[0]['text']==CONDITIONS and a[1]['text']==head
 assert a[1]['depends_on']==['A1']

@pytest.mark.parametrize('text',[
 '직원이 신청을 반려해 줘. 기존 기록은 유지해.',
 '기획서 생성 기능에서는 직원이 제목을 입력해. 기존 문서를 유지해.',
 '방문 서비스를 만들고 싶어. 직원은 로그인하고 신청을 승인해. 담당자는 기록을 조회해.',
])
def test_business_prose_is_not_executed_as_agent_task(text):
 assert plan_actions(text)==[{'text':text,'command':None}]

@pytest.mark.parametrize('name',['JWT 기반 인증','SAML 기반 회사 로그인'])
def test_unique_exact_leading_proposal_title_resolves(tmp_path,name):
 p,_=ready_project(tmp_path);s=p.read();s.advisory_batches=[batch(s,p.template,(name+'과 역할 기반 접근 제어',))]
 command,error=resolve_natural(name+' 제안은 반려해 줘.',s,p.template)
 assert error is None and command=='/reject P0001 T1'

@pytest.mark.parametrize('name',['JWT','인증','알 수 없는 인증','JWT 기반 인중'])
def test_inexact_proposal_name_never_substitutes(tmp_path,name):
 p,_=ready_project(tmp_path);s=p.read();s.advisory_batches=[batch(s,p.template)]
 command,error=resolve_natural(name+' 제안은 반려해 줘.',s,p.template)
 assert command is None and error


def test_ambiguous_title_and_changed_approval_fail_closed(tmp_path):
 p,_=ready_project(tmp_path);s=p.read();s.advisory_batches=[batch(s,p.template,('JWT 기반 인증과 역할 검사','JWT 기반 인증과 별도 세션'))]
 assert resolve_natural(REJECT,s,p.template)[0] is None
 s.advisory_batches=[batch(s,p.template)];snapshot=proposal_snapshot(s)
 s.advisory_batches[0].draft.technology[0].choice+=' 수정'
 assert resolve_natural('JWT 기반 인증 제안을 승인해 줘.',s,p.template,initial_proposals=snapshot)[0] is None

@pytest.mark.parametrize('note',[
 DEFER,
 '인증 방식은 추후 구현 단계에서 선정하기로 하고 미정으로 남긴다.',
 'DB 구현 기술은 개발 단계에서 결정하므로 미정으로 유지한다.',
 '배포 플랫폼은 후속 개발 단계에서 선택하기로 확정한다.',
])
def test_explicit_deferral_is_open_decision_not_selected_technology(note):
 d=doc();d['policies']['open_considerations']=[note];old=deepcopy(d)
 roles=deferred_technology_areas(d)
 assert roles
 if 'authentication' in roles:assert missing_technology_areas(d)==[]
 assert 'authentication' not in covered_technology_areas(d['release_scope']['tech_stack'])
 assert 'authentication' in required_technology_areas(d)
 assert d==old

@pytest.mark.parametrize('note',[
 '인증 방식은 미정이다.',
 '인증 기술을 예시로 개발 단계에서 결정한다.',
 '인증 구현 방식은 개발 단계에서 결정할지 아직 모른다.',
 '인증 구현 방식은 개발 단계에서 결정하지 않고 지금 확정한다.',
 '인증 구현 방식은 미정으로 두지 않고 개발 단계 전에 확정한다.',
 '개발 단계에서 결정한다. 인증 구현 방식은 미정이다.',
])
def test_unknown_rejected_or_ambiguous_technology_still_blocks(note):
 d=doc();d['policies']['open_considerations']=[note]
 assert 'authentication' in missing_technology_areas(d)


def test_deferral_is_scoped_and_removal_restores_gate():
 d=doc();d['policies']['open_considerations']=[DEFER]
 d['release_scope']['tech_stack']=[{'choice':'React','area':'frontend'}]
 assert set(missing_technology_areas(d))=={'backend','database'}
 d['policies']['open_considerations']=[]
 assert set(missing_technology_areas(d))=={'authentication','backend','database'}


def test_deferral_in_arbitrary_prose_or_excluded_scope_has_no_effect():
 d=doc();d['release_scope']['out_of_scope']=[DEFER];d['overview']={'summary':DEFER}
 assert missing_technology_areas(d)==['authentication']


def test_real_graph_named_rejection_then_condition_review(tmp_path):
 p,m=ready_project(tmp_path);s=p.read();s.questions=[];s.deferred_questions=[]
 s.advisory_batches=[batch(s,p.template)];p._commit(s)
 seen=[]
 def plan(payload):
  seen.append(payload['source_text'])
  assert not any(b.status=='pending' for b in p.read().advisory_batches)
  return TurnPlan(intent='requirements',operations=[TurnOperation(action='extend',path='policies.open_considerations',value=[DEFER],quotes=['구체적인 인증·인가 구현 방식은 개발 단계에서 결정할 것이므로 현재 기획에서 미정 사항으로 남겨 줘.'])])
 p.processor.plan_turn=plan
 p.processor.review_turn=lambda payload:TurnReview(valid=True,issues=[],reviewed_targets=payload['required_review_targets'])
 p.processor.assess=None
 with patch('document.document_flow.generate_document',return_value={'docx':'x','pdf':'y','status':'pending'}):
  out=p.chat(REJECT+' '+CONDITIONS)
 assert len(out['actions'])>=2 and all(a['status']=='success' for a in out['actions'])
 assert p.read().advisory_batches[0].rejected_items==['T1']
 assert seen==[CONDITIONS]
 assert DEFER in p.template.export(p.read())['policies']['open_considerations']
 assert 'JWT' not in str(p.template.export(p.read())['release_scope']['tech_stack'])
 m.assert_not_called()


def test_real_graph_generation_reaches_gate_with_conditions_preserved(tmp_path):
 p,m=ready_project(tmp_path);s=p.read();s.questions=[];s.deferred_questions=[]
 s.cells['policies.open_considerations']=Cell(value=[DEFER],evidence=[])
 s.source_review_digest=digest(p.template.export(s));p._commit(s)
 p.processor.plan_turn=lambda payload:TurnPlan(intent='requirements',operations=[])
 p.processor.review_turn=lambda payload:TurnReview(valid=True,issues=[],reviewed_targets=payload['required_review_targets'])
 p.processor.assess=None
 with patch('document.document_flow.generate_document',return_value={'docx':'x','pdf':'y','status':'pending'}) as generate:
  out=p.chat(GENERATE+' '+CONDITIONS)
 assert [a['status'] for a in out['actions']]==['success','success']
 generate.assert_called_once()
 assert '조회할 항목' not in out['message']
 assert p.template.export(p.read())['policies']['open_considerations']==[DEFER]
 m.assert_not_called()


def test_information_plan_cannot_discard_explicit_keep_and_defer_directive(tmp_path):
 p,_=ready_project(tmp_path);s=p.read();calls=[]
 def plan(payload):
  calls.append(payload)
  return TurnPlan(intent='information' if len(calls)==1 else 'requirements',operations=[])
 p.processor.plan_turn=plan
 p.processor.review_turn=lambda payload:TurnReview(valid=True,issues=[],reviewed_targets=payload['required_review_targets'])
 out=process_turn(p.processor,s,CONDITIONS)
 assert len(calls)==2 and not out.conversation_only and not out.input_rejected
 assert 'information_must_not_write_or_discard_explicit_input' in str(calls[1]['recovery_feedback'])

@pytest.mark.parametrize('blocker',['failed_review','pending_question','missing_criteria','missing_backend'])
def test_deferred_technology_never_bypasses_other_document_gates(tmp_path,blocker):
 from core.planning_schema import Question, Target
 p,m=ready_project(tmp_path);s=p.read();s.questions=[];s.deferred_questions=[]
 s.cells['policies.open_considerations']=Cell(value=[DEFER],evidence=[])
 if blocker=='failed_review':s.source_review_status='failed';s.source_review_issues=['검증 실패']
 elif blocker=='pending_question':s.questions=[Question(id='Q0900',kind='clarify',text='보관 기간은?',answer_hint=Target(path='data_rules.storage_and_management'))]
 elif blocker=='missing_criteria':
  for k in list(s.cells):
   if k.startswith('release_scope.features.done_criteria@'):del s.cells[k]
 else:
  for rid,row in list(s.rows.items()):
   if row.path=='release_scope.tech_stack' and s.cells.get('release_scope.tech_stack.choice@'+rid) and s.cells['release_scope.tech_stack.choice@'+rid].value=='Spring Boot':
    del s.rows[rid]
    for k in list(s.cells):
     if k.endswith('@'+rid):del s.cells[k]
 s.source_review_digest=digest(p.template.export(s));p._commit(s)
 with patch('document.document_flow.generate_document') as generate:
  out=p.chat('/generate-document')
 assert out['actions'][0]['status']=='blocked'
 generate.assert_not_called();m.assert_not_called()


def test_open_decision_is_visible_in_handoff_and_real_word(tmp_path):
 from io import BytesIO
 from zipfile import ZipFile
 from core.user_response import handoff_message
 from document.planning_word import render_planning_docx
 p,_=ready_project(tmp_path);s=p.read();s.questions=[];s.deferred_questions=[]
 s.cells['policies.open_considerations']=Cell(value=[DEFER],evidence=[])
 s.source_review_digest=digest(p.template.export(s))
 h=handoff_status(p.template,s)
 assert h['status']=='ready' and h['deferred_technology_areas']==['authentication']
 assert '미정 사항' in handoff_message(p.template,s)
 with ZipFile(BytesIO(render_planning_docx(p.template.export(s)))) as z:
  xml=z.read('word/document.xml').decode()
 assert DEFER in xml and 'JWT' not in xml


def test_generation_then_status_preserves_command_order():
 a=plan_actions('기획서를 생성해 줘. 기획서 상태 알려줘.')
 assert [x['command'] for x in a]==['/generate-document','/document-status']


def test_large_nested_agent_task_request_is_bounded_and_not_partially_executed():
 text=' '.join(['첫 번째 제안만 반려해 줘.']*100)
 assert plan_actions(text)==[{'text':text,'command':'@clarify'}]
