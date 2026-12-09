"""Chat question visibility, clarification, and answer acknowledgements."""

import pytest
from unittest.mock import patch
from core.planning_logic import TurnResult
from core.planning_schema import Question, Target, TurnPlan, TurnReview
from core.user_response import result_message
from main import Project
from questions.required_check import record_required
from tests.test_v1867_regression import ready_project


@pytest.mark.parametrize('text',['처리 가능한 기한은 언제인가요?','결과를 볼 수 있는 역할은 누구인가요?','기록의 보관 기준은 무엇인가요?'])
def test_new_deferral_visible_without_promotion(tmp_path,text):
 p,_=ready_project(tmp_path);before=p.read();after=before.model_copy(deep=True)
 q=Question(id='Q0900',kind='clarify',text=text,answer_hint=Target(path='policies.behavior_and_state_changes'))
 after.deferred_questions.append(q);original=after.model_dump()
 msg,status=result_message(p.template,before,TurnResult(state=after,saved=1))
 assert status=='success' and text in msg and '지금 답변하거나' in msg
 assert after.model_dump()==original and q not in after.questions
 assert p.template.export(before)==p.template.export(after)


def test_existing_deferral_not_repeated(tmp_path):
 p,_=ready_project(tmp_path);s=p.read()
 msg,_=result_message(p.template,s,TurnResult(state=s.model_copy(deep=True)))
 assert s.deferred_questions[0].text not in msg


def test_revised_deferral_visible(tmp_path):
 p,_=ready_project(tmp_path);before=p.read();after=before.model_copy(deep=True)
 after.deferred_questions[0].text='변경된 결정 기준을 알려 주세요.'
 msg,_=result_message(p.template,before,TurnResult(state=after))
 assert after.deferred_questions[0].text in msg


@pytest.mark.parametrize('command',['/questions','  /QUESTIONS  '])
def test_chat_command_after_restart_readonly(tmp_path,command):
 p,model=ready_project(tmp_path);s=p.read()
 s.questions.append(Question(id='Q0900',kind='clarify',text='현재 확인할 정책은 무엇인가요?',answer_hint=Target(path='policies.behavior_and_state_changes')))
 s.next_question=901;p._commit(s);before=p.state_path.read_bytes();req=p.output_path.read_bytes()
 from main import Project
 restarted=Project(tmp_path,'V1867',p.template,p.processor)
 out=restarted.chat(command)
 assert all(q.text in out['message'] for q in [*s.questions,*s.deferred_questions])
 assert all(a['status']=='success' for a in out['actions'])
 assert p.state_path.read_bytes()==before and p.output_path.read_bytes()==req
 model.assert_not_called()


@pytest.mark.parametrize('command',['/questions extra','/questions\n/approve P0001','/unknown'])
def test_invalid_slash_commands_still_blocked(tmp_path,command):
 p,model=ready_project(tmp_path);before=p.state_path.read_bytes();out=p.chat(command)
 assert out['actions'][0]['status']=='blocked' and p.state_path.read_bytes()==before
 model.assert_not_called()


def test_graph_turn_new_deferral_visible(tmp_path):
 p,_=ready_project(tmp_path);before=p.read();after=before.model_copy(deep=True)
 q=Question(id='Q0900',kind='clarify',text='판단 기준을 언제로 정할까요?',answer_hint=Target(path='policies.behavior_and_state_changes'))
 after.deferred_questions.append(q);after.next_question=901
 with patch('planning_graph.process_turn',return_value=TurnResult(state=after,saved=1)),patch('document.document_flow.generate_document'):
  out=p.chat('판단 기준을 추가해 줘.')
 assert q.text in out['message']
 assert any(x.id==q.id for x in p.read().deferred_questions)
 assert not p.read().questions
 assert p.template.export(p.read())==p.template.export(before)


@pytest.mark.parametrize('command',['/state',' /STATE ','/suggestions','/question-history','/pending-inputs','/sources','/document-status','/handoff','/brief','/help'])
def test_valid_cli_reads_in_chat_without_model_or_state_writes(tmp_path,command):
 p,model=ready_project(tmp_path);before=p.state_path.read_bytes();req=p.output_path.read_bytes()
 out=p.chat(command)
 assert out['message'] and out['actions'][0]['status']=='success'
 assert p.state_path.read_bytes()==before and p.output_path.read_bytes()==req
 model.assert_not_called()


@pytest.mark.parametrize('command',['/approve P9999','/reject P9999'])
def test_cli_decisions_reach_normal_validation(tmp_path,command):
 p,model=ready_project(tmp_path);before=p.state_path.read_bytes()
 out=p.chat(command)
 assert '명령 형식' not in out['message'] and '자연어로 알려' not in out['message']
 assert out['actions'][0]['status'] in ('blocked','failed')
 assert p.state_path.read_bytes()==before
 model.assert_not_called()


@pytest.mark.parametrize('command',['/edit 정책을 변경해 줘','/new 새로운 서비스 요구사항'])
def test_cli_writes_reach_managed_graph(tmp_path,command):
 p,_=ready_project(tmp_path);s=p.read()
 with patch('planning_graph.process_turn',return_value=TurnResult(state=s,input_rejected=True)) as process:
  out=p.chat(command)
 process.assert_called_once()
 assert out['actions'][0]['status']=='failed'
 assert p.template.export(p.read())==p.template.export(s)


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
