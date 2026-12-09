"""Reviewed clarification across real planner, graph, persistence and chat UI."""
from unittest.mock import patch
import pytest
from core.planning_logic import TurnResult
from core.planning_schema import TurnPlan, TurnReview, Question, Target
from core.user_response import result_message
from main import Project
from tests.test_v1867_regression import ready_project

@pytest.mark.parametrize('repair',[False,True])
def test_reviewed_question_shown_on_first_chat_response_and_restart(tmp_path,repair):
 p,model=ready_project(tmp_path);original=p.template.export(p.read());requests=[];reviews=[]
 question='직원의 조회 범위를 기존대로 유지할까요, 확대할까요?'
 def plan(payload):
  requests.append(payload)
  return TurnPlan(intent='clarify',operations=[],clarification='조회 범위와 표시 항목은 무엇인가요?' if repair and len(requests)==1 else question,clarification_target=Target(path='policies.eligibility_and_permissions'))
 def review(payload):
  reviews.append(payload);valid=not repair or len(reviews)>1
  return TurnReview(valid=valid,issues=[] if valid else ['결정 두 개를 묻는다. 조회 범위 하나만 물어라.'],reviewed_targets=payload['required_review_targets'],clarification_decisions=['조회 범위'] if valid else [])
 p.processor.plan_turn=plan;p.processor.review_turn=review
 with patch('document.document_flow.generate_document') as generate:
  out=p.chat('직원의 조회 권한을 변경하기 전에 나에게 확인 질문을 해 줘.')
 generate.assert_not_called()
 assert question in out['message'] and '완료하지 못했어요' not in out['message']
 assert out['actions'][0]['status']=='blocked'
 assert p.template.export(p.read())==original
 assert any(q.text==question for q in p.read().questions)
 assert not any(r.status=='pending' for r in p.read().input_requests)
 restarted=Project(tmp_path,'V1867',p.template,p.processor)
 assert question in restarted.chat('/questions')['message']
 assert len(requests)==len(reviews)==(2 if repair else 1)
 model.assert_not_called()

@pytest.mark.parametrize('fault',['input_rejected','review_blocked','unrelated_warning','unmarked','missing_question'])
def test_real_errors_not_hidden_by_existing_question(tmp_path,fault):
 p,_=ready_project(tmp_path);s=p.read();q=Question(id='Q0900',kind='clarify',text='확인할까요?',answer_hint=Target(path='policies.eligibility_and_permissions'))
 s.questions.append(q)
 r=TurnResult(state=s,reviews=[q.text],clarification_question_ids=[q.id])
 if fault in ('input_rejected','review_blocked'):setattr(r,fault,True)
 elif fault=='unrelated_warning':r.reviews.append('독립 검증 실패')
 elif fault=='unmarked':r.clarification_question_ids=[]
 else:r.state.questions=[]
 msg,status=result_message(p.template,s,r)
 assert not r.awaiting_clarification and status=='failed'
 assert '확인할 사항이 있어요' not in msg
