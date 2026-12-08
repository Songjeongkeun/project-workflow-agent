"""Planner repair, request lifecycle messages and composable query output."""
from hashlib import sha256
from unittest.mock import Mock
import pytest
from core.planning_schema import TurnPlan, TurnReview, Target, PendingInput, AdvisoryBatch, AdvisoryDraft, SuggestedException
from core.planning_logic import TurnResult
from core.user_response import result_message, proposals_message, proposal_rows
from core.model_runtime import RecoveryBudget
from updates.answer_flow import process_turn
from proposals.proposal_flow import digest
from tests.test_v1867_regression import ready_project

@pytest.mark.parametrize('audits',[False,True])
@pytest.mark.parametrize('question',['이용 범위와 표시 항목은 무엇인가요?','보관 기간과 삭제 대상은 무엇인가요?','신청 권한과 승인 권한은 누구에게 있나요?'])
def test_rejected_question_returns_to_planner(tmp_path,question,audits):
 p,_=ready_project(tmp_path);s=p.read();original=s.model_dump();plans=[];reviews=[]
 def plan(payload):
  plans.append(payload)
  return TurnPlan(intent='clarify',operations=[],clarification=question if len(plans)==1 else '어떤 이용 범위로 확정할까요?',clarification_target=Target(path='policies.eligibility_and_permissions'))
 def review(payload):
  reviews.append(payload)
  return TurnReview(valid=len(reviews)>1,issues=[] if len(reviews)>1 else ['서로 다른 두 결정을 묻고 있다. 하나의 결정만 질문하라.'],reviewed_targets=payload['required_review_targets'],clarification_decisions=['이용 범위'] if len(reviews)>1 else [])
 p.processor.plan_turn=plan;p.processor.review_turn=review;p.processor._semantic_audits=audits
 out=process_turn(p.processor,s,'기존 이용 범위와 충돌하니 바로 변경하지 말고 확인 질문을 해 줘.')
 assert not out.input_rejected and len(plans)==len(reviews)==2
 assert 'turn_clarification_semantic:' in str(plans[1]['recovery_feedback'])
 assert plans[1]['recovery_feedback']['previous_response']['clarification']==question
 assert any(q.text=='어떤 이용 범위로 확정할까요?' for q in out.state.questions)
 assert p.template.export(out.state)==p.template.export(s) and s.model_dump()==original

def test_repeated_bad_question_fails_closed(tmp_path):
 p,_=ready_project(tmp_path);s=p.read();old=s.model_dump();calls=[]
 def plan(payload):
  calls.append(payload);return TurnPlan(intent='clarify',operations=[],clarification='기간과 대상은 무엇인가요?',clarification_target=Target(path='policies.behavior_and_state_changes'))
 def review(payload):return TurnReview(valid=False,issues=['두 결정이므로 질문을 줄여라'],reviewed_targets=payload['required_review_targets'])
 p.processor.plan_turn=plan;p.processor.review_turn=review
 budget=RecoveryBudget();out=process_turn(p.processor,s,'정책이 충돌하니 확인해 줘.',budget=budget)
 assert out.input_rejected and out.state.model_dump()==old and len(calls)<=6
 assert budget.remaining>=0

@pytest.mark.parametrize('remaining',[0,1])
def test_withdrawal_message_from_actual_transition(tmp_path,remaining):
 p,_=ready_project(tmp_path);s=p.read()
 s.input_requests=[PendingInput(id='I0001',text='잘못된 요청',digest='a'*64,reason='검증 실패')]
 if remaining:s.input_requests.append(PendingInput(id='I0002',text='다른 요청',digest='b'*64,reason='검증 실패'))
 after=s.model_copy(deep=True);after.input_requests[0].status='withdrawn'
 msg,_=result_message(p.template,s,TurnResult(state=after,saved=1))
 assert '요청 1개를 철회했어요' in msg
 assert p.template.export(after)==p.template.export(s)
 msg,_=result_message(p.template,after,TurnResult(state=after.model_copy(deep=True)))
 assert '철회했어요' not in msg

def test_pending_input_ids_are_visible_and_readonly(tmp_path):
 p,m=ready_project(tmp_path);s=p.read();s.input_requests=[PendingInput(id='I0001',text='처리할 요청',digest=sha256('처리할 요청'.encode()).hexdigest(),reason='검증 실패')];p._commit(s)
 old=p.state_path.read_bytes();out=p.chat('/pending-inputs')
 assert '[I0001]' in out['message'] and p.state_path.read_bytes()==old
 m.assert_not_called()

def test_proposal_identifiers_stable_after_partial_decision(tmp_path):
 p,_=ready_project(tmp_path);s=p.read()
 ex=lambda i:SuggestedException(condition=f'조건 {i}',system_response='상태 유지',user_guidance=None,recovery=None,related_features=['FEAT-001'])
 s.advisory_batches=[AdvisoryBatch(id='P0027',base_digest=digest(p.template.export(s)),draft=AdvisoryDraft(completion=[],technology=[],project_type=None,flow=None,exceptions=[ex(1),ex(2),ex(3)]))]
 assert '[P0027 E1]' in proposals_message(p.template,s)
 s.advisory_batches[0].selected=['E1'];s.advisory_batches[0].rejected_items=['E2']
 rows=proposal_rows(p.template,s)
 assert len(rows)==1 and rows[0]['number']==1 and rows[0]['item_id']=='E3'
 assert '[P0027 E3]' in proposals_message(p.template,s)

@pytest.mark.parametrize('kind',['동작 정책','이용 권한 정책'])
def test_policy_query_does_not_repeat_completion_criteria(tmp_path,kind):
 p,m=ready_project(tmp_path);old=p.state_path.read_bytes()
 out=p.chat('신청 취소 기능의 완료 기준과 '+kind+'을 보여줘.')
 assert all(a['status']=='success' for a in out['actions'])
 assert out['message'].count('신청 취소 완료 기준')==1
 assert '완료 기준:' not in out['message']
 assert '신청 취소 동작:' in out['message'] and '프로젝트 전체' in out['message']
 assert p.state_path.read_bytes()==old;m.assert_not_called()

@pytest.mark.parametrize('failure',['scope','missing_receipt'])
def test_malformed_review_receipt_retries_review_not_planner(tmp_path,failure):
 p,_=ready_project(tmp_path);s=p.read();plans=[];reviews=[]
 def plan(payload):
  plans.append(payload);return TurnPlan(intent='clarify',operations=[],clarification='어떤 권한으로 확정할까요?',clarification_target=Target(path='policies.eligibility_and_permissions'))
 def review(payload):
  reviews.append(payload)
  return TurnReview(valid=True,issues=[],reviewed_targets=['invalid.path'] if len(reviews)==1 and failure=='scope' else payload['required_review_targets'],clarification_decisions=[] if len(reviews)==1 and failure=='missing_receipt' else ['권한'])
 p.processor.plan_turn=plan;p.processor.review_turn=review;p.processor._semantic_audits=True
 out=process_turn(p.processor,s,'권한 정책을 바꾸기 전에 확인 질문을 해 줘.')
 assert not out.input_rejected and len(plans)==1 and len(reviews)==2
 assert p.template.export(out.state)==p.template.export(s)


def test_withdrawal_acknowledgement_precedes_pending_proposals(tmp_path):
 p,_=ready_project(tmp_path);s=p.read()
 ex=SuggestedException(condition='입력 누락',system_response='저장하지 않는다.',user_guidance=None,recovery=None,related_features=['FEAT-001'])
 s.advisory_batches=[AdvisoryBatch(id='P0001',base_digest=digest(p.template.export(s)),draft=AdvisoryDraft(completion=[],technology=[],project_type=None,flow=None,exceptions=[ex]))]
 text='처리할 요청';s.input_requests=[PendingInput(id='I0001',text=text,digest=sha256(text.encode()).hexdigest(),reason='검증 실패')]
 after=s.model_copy(deep=True);after.input_requests[0].status='withdrawn';after.input_requests[0].resolved_by='사용자 철회'
 msg,status=result_message(p.template,s,TurnResult(state=after,saved=1))
 assert msg.index('철회했어요')<msg.index('아직 확정하지 않은 제안')
 assert '[P0001 E1]' in msg and status=='success'
