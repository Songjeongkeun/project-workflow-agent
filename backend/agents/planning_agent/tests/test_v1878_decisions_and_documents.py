"""Reviewed preservation, request resolutions, semantic duplication and tech decisions."""
from unittest.mock import Mock,patch
from hashlib import sha256
import pytest
from core.request_planning import RequestAction as A
from core.planning_schema import (TurnPlan,TurnOperation,TurnReview,RequestDecision,PendingInput,
    Cell,TechnologyDecision,TechnologyDecisionRecord,validate_transition)
from core.planning_logic import Source,source_evidence
from core.technology_policy import deferred_technology_areas,missing_technology_areas
from proposals.proposal_flow import digest,handoff_status
from tests.test_v1867_regression import ready_project
from tests.test_v1878_semantic_requests import semantic
from tests.test_v1875_compound_and_deferred_technology import doc


def ready(p):
 s=p.read();s.questions=[];s.deferred_questions=[];p._commit(s);p.processor.assess=None
 return s

@pytest.mark.parametrize('receipt',['valid','missing','unrelated','rejected'])
def test_noop_resolution_requires_independent_receipt(tmp_path,receipt):
 p,m=ready_project(tmp_path);s=ready(p)
 text='회사 계정 로그인과 기존 역할별 권한 정책은 그대로 유지해 줘.'
 s.input_requests=[PendingInput(id='I0001',text=text,digest=sha256(text.encode()).hexdigest(),reason='이전 처리 실패')];p._commit(s)
 original=p.output_path.read_bytes()
 semantic(p,[A(action='requirements',source_text=text)])
 p.processor.plan_turn=Mock(return_value=TurnPlan(intent='requirements',operations=[],request_decisions=[RequestDecision(request_id='I0001',status='resolved',reason='현재 요구사항에 이미 반영되어 있다.')]))
 def review(payload):
  return TurnReview(valid=receipt!='rejected',issues=['기존 내용만으로 요청이 충족되지 않는다.'] if receipt=='rejected' else [],reviewed_targets=payload['required_review_targets'],resolved_request_ids=['I0001'] if receipt in ('valid','rejected') else ['I9999'] if receipt=='unrelated' else [])
 p.processor.review_turn=review
 with patch('document.document_flow.generate_document') as generate:
  out=p.chat(text)
 generate.assert_not_called()
 assert p.output_path.read_bytes()==original
 if receipt=='valid':
  assert not any(r.status=='pending' for r in p.read().input_requests)
  assert '이미 반영된 내용' in out['message']
 else:assert p.read().input_requests[0].status=='pending'
 m.assert_not_called()


def test_reviewed_duplicate_only_is_removed_and_rechecked(tmp_path):
 p,m=ready_project(tmp_path);s=ready(p)
 old='구체적인 인증 방식은 개발 단계에서 결정한다.'
 s.cells['policies.open_considerations']=Cell(value=[old],evidence=[]);s.source_review_digest=digest(p.template.export(s));p._commit(s)
 text='인증 기술은 나중에 선택한다는 기존 결정을 유지하고 사무실에서 사용하도록 추가해 줘.'
 semantic(p,[A(action='requirements',source_text=text)])
 p.processor.plan_turn=Mock(return_value=TurnPlan(intent='requirements',operations=[
  TurnOperation(action='extend',path='policies.open_considerations',value=['인증 기술은 추후 결정한다.'],quotes=[text]),
  TurnOperation(action='record',path='user_problem.usage_context',value='사무실에서 사용',quotes=[text])]))
 reviews=[]
 def review(payload):
  reviews.append(payload)
  duplicate=len(reviews)==1
  return TurnReview(valid=not duplicate,issues=['policies.open_considerations: 기존 사실과 완전히 중복이다.'] if duplicate else [],reviewed_targets=payload['required_review_targets'],redundant_operation_indices=[0] if duplicate else [])
 p.processor.review_turn=review
 with patch('document.document_flow.generate_document',return_value={'docx':'x','pdf':'y','status':'pending'}):out=p.chat(text)
 assert p.processor.plan_turn.call_count==1 and len(reviews)==2
 assert p.template.export(p.read())['policies']['open_considerations']==[old]
 assert p.template.export(p.read())['user_problem']['usage_context']=='사무실에서 사용'
 assert len(reviews[1]['plan']['operations'])==1
 assert all(a['status']=='success' for a in out['actions']);m.assert_not_called()

@pytest.mark.parametrize('indices',[[99],[0,0]])
def test_invalid_duplicate_receipt_cannot_remove_operations(tmp_path,indices):
 p,_=ready_project(tmp_path);s=ready(p);text='기존 조건을 유지해 줘.'
 semantic(p,[A(action='requirements',source_text=text)])
 p.processor.plan_turn=lambda _:TurnPlan(intent='requirements',operations=[TurnOperation(action='extend',path='policies.open_considerations',value=['보존 조건'],quotes=[text])])
 p.processor.review_turn=lambda x:TurnReview(valid=True,issues=[],reviewed_targets=x['required_review_targets'],redundant_operation_indices=indices)
 out=p.chat(text)
 assert out['actions'][0]['status']=='failed'
 assert p.template.export(p.read())==p.template.export(s)


def test_auto_then_explicit_generation_calls_and_announces_once(tmp_path):
 p,_=ready_project(tmp_path);ready(p)
 text='사용 장소는 사무실로 추가해 줘. 기획서도 만들어 줘.'
 quote='사용 장소는 사무실로 추가해 줘.'
 semantic(p,[A(action='requirements',source_text=quote),A(action='generate-document',source_text='기획서도 만들어 줘.',depends_on=[0])])
 p.processor.plan_turn=lambda _:TurnPlan(intent='requirements',operations=[TurnOperation(action='record',path='user_problem.usage_context',value='사무실',quotes=[quote])])
 p.processor.review_turn=lambda x:TurnReview(valid=True,issues=[],reviewed_targets=x['required_review_targets'])
 with patch('document.document_flow.generate_document',return_value={'docx':'x','pdf':'y','status':'pending'}) as generate:out=p.chat(text)
 generate.assert_called_once()
 assert out['message'].count('최신 기획서 초안을 생성했어요.')==1


def test_failed_conditions_skip_document_generation(tmp_path):
 p,_=ready_project(tmp_path);ready(p);text='권한 정책은 유지해 줘. 기획서를 만들어 줘.'
 semantic(p,[A(action='requirements',source_text='권한 정책은 유지해 줘.'),A(action='generate-document',source_text='기획서를 만들어 줘.',depends_on=[0])])
 p.processor.plan_turn=lambda _:TurnPlan(intent='information',operations=[])
 with patch('document.document_flow.generate_document') as generate:out=p.chat(text)
 assert [a['status'] for a in out['actions']]==['failed','skipped']
 generate.assert_not_called()


def test_unchanged_requirements_preserve_document_approval(tmp_path):
 from document.document_flow import document_status
 p,_=ready_project(tmp_path);ready(p);p.chat('/approve-document')
 assert document_status(p.output_path)['status']=='approved'
 text='기존 권한을 그대로 유지해 줘.'
 semantic(p,[A(action='requirements',source_text=text)])
 p.processor.plan_turn=lambda _:TurnPlan(intent='requirements',operations=[])
 p.processor.review_turn=lambda x:TurnReview(valid=True,issues=[],reviewed_targets=x['required_review_targets'])
 with patch('document.document_flow.generate_document') as generate:p.chat(text)
 generate.assert_not_called();assert document_status(p.output_path)['status']=='approved'

@pytest.mark.parametrize('receipt',[True,False])
def test_explicit_technology_deferral_is_structured_and_reviewed(tmp_path,receipt):
 p,_=ready_project(tmp_path);s=ready(p)
 for rid,row in list(s.rows.items()):
  if row.path=='release_scope.tech_stack' and s.cells.get('release_scope.tech_stack.area@'+rid) and s.cells['release_scope.tech_stack.area@'+rid].value=='인증':
   del s.rows[rid]
   for k in list(s.cells):
    if k.endswith('@'+rid):del s.cells[k]
 s.source_review_digest=digest(p.template.export(s));p._commit(s)
 text='로그인 수단은 후속 회의에서 고르기로 하고 지금은 선택을 유보할게.'
 note='로그인 수단은 후속 회의에서 고른다.'
 semantic(p,[A(action='requirements',source_text=text)])
 p.processor.plan_turn=lambda _:TurnPlan(intent='requirements',operations=[TurnOperation(action='extend',path='policies.open_considerations',value=[note],quotes=[text])],technology_decisions=[TechnologyDecision(area='authentication',status='deferred',quotes=[text])])
 p.processor.review_turn=lambda x:TurnReview(valid=True,issues=[],reviewed_targets=x['required_review_targets'],technology_decision_areas=['authentication'] if receipt else [])
 with patch('document.document_flow.generate_document',return_value={'docx':'x','pdf':'y','status':'pending'}):out=p.chat(text)
 after=p.read()
 if receipt:
  assert after.technology_decisions['authentication'].status=='deferred'
  assert 'authentication' not in deferred_technology_areas(p.template.export(after)) # prose alone does not drive this decision
  assert 'authentication' in deferred_technology_areas(p.template.export(after),after)
  assert handoff_status(p.template,after)['status']=='ready'
 else:
  assert not after.technology_decisions and out['actions'][0]['status']=='failed'


def test_structured_reversal_overrides_legacy_note_without_affecting_other_areas(tmp_path):
 p,_=ready_project(tmp_path);s=p.read();d=doc()
 d['policies']['open_considerations']=['인증 구현 방식은 개발 단계에서 결정하므로 미정으로 유지한다.']
 text='인증 방식 유보를 철회하고 지금 선정하기로 한다.';src=Source(text)
 s.technology_decisions['authentication']=TechnologyDecisionRecord(area='authentication',status='required',evidence=source_evidence(src,0,len(text),[text]))
 assert 'authentication' in missing_technology_areas(d,s)
 assert 'authentication' not in deferred_technology_areas(d,s)
 with pytest.raises(ValueError):
  changed=s.model_copy(deep=True);changed.technology_decisions={};validate_transition(p.template,s,changed,text)


def test_semantic_request_preserves_active_question_binding(tmp_path):
 from core.planning_schema import Question,Target,TurnQuestionDecision
 p,_=ready_project(tmp_path);s=ready(p)
 s.questions=[Question(id='Q0900',kind='clarify',text='팀 이름은 무엇인가요?',answer_hint=Target(path='overview.team_name'))];s.next_question=901;p._commit(s)
 text='기획팀'
 semantic(p,[A(action='requirements',source_text=text)])
 p.processor.plan_turn=lambda _:TurnPlan(intent='answer',operations=[TurnOperation(action='answer',path='overview.team_name',value='기획팀',quotes=[text],reply_to='Q0900')],question_decisions=[TurnQuestionDecision(question_id='Q0900',status='answered')])
 p.processor.review_turn=lambda x:TurnReview(valid=True,issues=[],reviewed_targets=x['required_review_targets'])
 with patch('document.document_flow.generate_document',return_value={'docx':'x','pdf':'y','status':'pending'}):out=p.chat(text)
 assert not p.read().questions and p.template.export(p.read())['overview']['team_name']=='기획팀'
 assert '질문 1개를 해소했어요' in out['message']


def test_clarification_cannot_change_technology_decisions(tmp_path):
 p,_=ready_project(tmp_path);s=ready(p);text='인증 방식을 바꾸기 전에 물어봐 줘.'
 semantic(p,[A(action='requirements',source_text=text)])
 p.processor.plan_turn=lambda _:TurnPlan(intent='clarify',operations=[],clarification='어떤 방식인가요?',clarification_target={'path':'policies.open_considerations'},technology_decisions=[TechnologyDecision(area='authentication',status='deferred',quotes=[text])])
 p.processor.review_turn=Mock(side_effect=AssertionError('invalid candidate must not reach reviewer'))
 out=p.chat(text)
 assert out['actions'][0]['status']=='failed' and not p.read().technology_decisions
