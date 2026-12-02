"""Question answer acknowledgements depend on persisted answer decisions."""
import pytest
from core.planning_logic import TurnResult
from core.planning_schema import Question, Target
from core.user_response import result_message
from questions.required_check import record_required
from tests.test_v1867_regression import ready_project

@pytest.mark.parametrize('deferred',[False,True])
@pytest.mark.parametrize('pending',[False,True])
def test_answer_ack_without_requirement_change(tmp_path,deferred,pending):
 p,_=ready_project(tmp_path);before=p.read()
 q=Question(id='Q0900',kind='clarify',text='기존 정책을 유지할까요?',answer_hint=Target(path='policies.eligibility_and_permissions'))
 (before.deferred_questions if deferred else before.questions).append(q)
 after=before.model_copy(deep=True)
 after.questions=[];after.deferred_questions=[]
 record_required(after,q,'answered','기존 정책 유지')
 from unittest.mock import patch
 with patch('core.user_response.pending_batch',return_value=pending),patch('core.user_response.proposals_message',return_value='기존 제안 목록'):
  message,status=result_message(p.template,before,TurnResult(state=after))
 assert status=='success'
 assert '질문 1개를 해소했어요.' in message
 assert '기존 확정 요구사항은 유지했어요.' in message
 assert '새로 반영할 요구사항은 없어요.' not in message
 assert ('기존 제안 목록' in message)==pending
 assert p.template.export(before)==p.template.export(after)

@pytest.mark.parametrize('decision',['deferred','cancelled','partial',None])
def test_removed_question_is_not_automatically_answered(tmp_path,decision):
 p,_=ready_project(tmp_path);before=p.read()
 q=Question(id='Q0900',kind='clarify',text='확인할까요?',answer_hint=Target(path='policies.eligibility_and_permissions'))
 before.questions.append(q);after=before.model_copy(deep=True);after.questions=[]
 if decision:record_required(after,q,decision,'보류 또는 종료')
 message,_=result_message(p.template,before,TurnResult(state=after))
 assert '해소했어요' not in message

@pytest.mark.parametrize('failure',['input_rejected','review_blocked'])
def test_failed_answer_does_not_claim_resolution(tmp_path,failure):
 p,_=ready_project(tmp_path);before=p.read();after=before.model_copy(deep=True)
 r=TurnResult(state=after);setattr(r,failure,True)
 message,status=result_message(p.template,before,r)
 assert status=='failed' and '해소했어요' not in message
