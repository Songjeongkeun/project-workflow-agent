"""Non-blocking question visibility and persistent read-only chat inspection."""
from unittest.mock import patch
import pytest
from core.planning_logic import TurnResult
from core.planning_schema import Question, Target
from core.user_response import result_message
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
