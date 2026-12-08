"""A rejected duplicate write can become a separately reviewed no-op plan."""
from hashlib import sha256
from unittest.mock import patch
import pytest
from core.model_runtime import RecoveryBudget
from core.planning_schema import Cell,TurnPlan,TurnOperation,TurnReview,TurnRepair,PendingInput
from updates.answer_flow import process_turn
from tests.test_v1867_regression import ready_project
from tests.test_v1875_compound_and_deferred_technology import DEFER,GENERATE
from proposals.proposal_flow import digest

TEXT='인증·인가 구현 방식은 개발 단계에서 결정할 미정 사항으로 유지하고 기존 권한 정책은 그대로 반영해 줘.'


def configure(p,*,bad_review=False):
 s=p.read();s.questions=[];s.deferred_questions=[]
 s.cells['policies.open_considerations']=Cell(value=[DEFER],evidence=[])
 s.source_review_digest=digest(p.template.export(s));p._commit(s)
 plans=[];reviews=[];repairs=[]
 def plan(payload):
  plans.append(payload)
  if len(plans)==1:return TurnPlan(intent='information',operations=[])
  return TurnPlan(intent='requirements',operations=[TurnOperation(action='extend',path='policies.open_considerations',value=['구체적인 인증 방식은 개발 단계에서 결정하므로 미정으로 유지한다.'],quotes=[TEXT])] if len(plans)==2 else [])
 def review(payload):
  reviews.append(payload)
  invalid=bool(payload['plan']['operations']) or bad_review
  return TurnReview(valid=not invalid,issues=['policies.open_considerations: 기존 값과 의미가 중복이다. 추가 작업 없이 유지해야 한다.'] if invalid else [],reviewed_targets=payload['required_review_targets'])
 def repair(payload):
  repairs.append(payload);return TurnRepair(explanation='부분 교정에는 작업 제거 기능이 없다.')
 p.processor.plan_turn=plan;p.processor.review_turn=review;p.processor.repair_turn=repair
 p.processor._enable_turn_repair=True;p.processor._explicit_repair_for_tests=True;p.processor.assess=None
 return s,plans,reviews,repairs


def test_rejected_duplicate_can_replan_to_independently_reviewed_noop(tmp_path):
 p,_=ready_project(tmp_path);s,plans,reviews,repairs=configure(p)
 old=s.model_dump();budget=RecoveryBudget()
 out=process_turn(p.processor,s,TEXT,budget=budget)
 assert not out.input_rejected and out.source_review_verified
 assert p.template.export(out.state)==p.template.export(s)
 assert s.model_dump()==old
 assert len(plans)==3 and len(reviews)==2 and repairs
 assert 'turn_semantic:' in str(plans[-1]['recovery_feedback'])
 assert budget.remaining>=0

@pytest.mark.parametrize('pending',[False,True])
def test_real_graph_noop_recovery_continues_to_generation(tmp_path,pending):
 p,m=ready_project(tmp_path);s,plans,reviews,repairs=configure(p)
 if pending:
  s.input_requests=[PendingInput(id='I0001',text=TEXT,digest=sha256(TEXT.encode()).hexdigest(),reason='지난 검증 실패')]
  p._commit(s)
 with patch('document.document_flow.generate_document',return_value={'docx':'x','pdf':'y','status':'pending'}) as generate:
  out=p.chat(GENERATE+' '+TEXT)
 assert all(a['status']=='success' for a in out['actions'])
 generate.assert_called_once()
 assert not any(r.status=='pending' for r in p.read().input_requests)
 assert p.template.export(p.read())['policies']['open_considerations']==[DEFER]
 m.assert_not_called()


def test_reviewer_rejection_never_becomes_automatic_success(tmp_path):
 p,_=ready_project(tmp_path);s,plans,reviews,repairs=configure(p,bad_review=True)
 out=process_turn(p.processor,s,TEXT)
 assert out.input_rejected and p.template.export(out.state)==p.template.export(s)
 assert len(plans)<=6


def test_exhausted_shared_budget_still_fails_closed(tmp_path):
 p,_=ready_project(tmp_path);s,plans,reviews,repairs=configure(p)
 out=process_turn(p.processor,s,TEXT,budget=RecoveryBudget(remaining=0))
 assert out.input_rejected and len(plans)==1
