"""Required technology candidates follow verified requirement decisions."""
from unittest.mock import patch
import pytest
from core.planning_schema import (Cell, AdvisoryBatch, AdvisoryDraft, SuggestedTechnology,
    SuggestedException, TurnPlan, TurnOperation, TurnReview, ProjectState, validate_transition)
from core.planning_logic import TurnResult
from core.user_response import result_message
from core.technology_policy import missing_technology_areas
from proposals.proposal_flow import (digest, invalidate_stale, active_items, record_source_review,
    apply_decision, handoff_status)
from proposals.proposal_policy import POLICY_VERSION
from tests.test_v1867_regression import ready_project
from tests.test_v1855_proposal_policy import add_stack,tech
from tests.test_v1875_compound_and_deferred_technology import DEFER


def setup(p,*,backend=False,request=None,legacy=False):
 s=p.read();s.questions=[];s.deferred_questions=[]
 for rid,row in list(s.rows.items()):
  if row.path=='release_scope.tech_stack':
   area=s.cells.get('release_scope.tech_stack.area@'+rid)
   if area and (area.value=='인증' or backend and area.value=='백엔드'):
    del s.rows[rid]
    for k in list(s.cells):
     if k.endswith('@'+rid):del s.cells[k]
 choices=[tech('JWT','authentication')]+([tech('FastAPI','backend')] if backend else [])
 ex=SuggestedException(condition='입력 누락',system_response='기존 상태 유지',user_guidance=None,recovery=None,related_features=['FEAT-001'])
 s.advisory_batches=[AdvisoryBatch(id='P0001',base_digest=digest(p.template.export(s)),proposal_policy_version=None if legacy else POLICY_VERSION,recommendation_request=request,draft=AdvisoryDraft(completion=[],technology=choices,exceptions=[ex],project_type=None,flow=None))]
 s.source_review_digest=digest(p.template.export(s));p._commit(s)
 assert 'authentication' in missing_technology_areas(p.template.export(s))
 return s


def defer(p,s):
 s.cells['policies.open_considerations']=Cell(value=[DEFER],evidence=[])
 s.source_review_digest=digest(p.template.export(s))

@pytest.mark.parametrize('reason',['deferred','selected'])
def test_only_obsolete_required_item_retires_with_stable_history(tmp_path,reason):
 p,_=ready_project(tmp_path);before=setup(p,backend=True);s=before.model_copy(deep=True)
 if reason=='deferred':defer(p,s)
 else:
  add_stack(s,tech('서버 관리 세션','인증'));s.source_review_digest=digest(p.template.export(s))
 original_draft=s.advisory_batches[0].draft.model_dump()
 assert not invalidate_stale(p.template,s) # other items remain available
 b=s.advisory_batches[0]
 assert b.invalidated_items==['T1'] and b.selected==b.rejected_items==[]
 assert [i for i,_,_ in active_items(b)]==['T2','E1']
 assert b.draft.model_dump()==original_draft
 assert not invalidate_stale(p.template,s) and b.invalidated_items==['T1']
 restored=ProjectState.model_validate_json(s.model_dump_json())
 assert restored.advisory_batches[0].invalidated_items==['T1']

@pytest.mark.parametrize('failure',['unreviewed','failed','old_digest','review_issues'])
def test_unverified_changes_never_retire_technology(tmp_path,failure):
 p,_=ready_project(tmp_path);s=setup(p);defer(p,s)
 if failure in ('unreviewed','failed'):s.source_review_status=failure
 elif failure=='old_digest':s.source_review_digest='a'*64
 else:s.source_review_issues=['검증 미완료']
 invalidate_stale(p.template,s)
 assert not s.advisory_batches[0].invalidated_items

@pytest.mark.parametrize('recommendation',['선택적인 개선 사항을 제안해 줘.','인증 기술을 추천해 줘.'])
def test_explicit_optional_recommendations_remain_reviewable(tmp_path,recommendation):
 p,_=ready_project(tmp_path);s=setup(p,request=recommendation);defer(p,s)
 invalidate_stale(p.template,s)
 assert not s.advisory_batches[0].invalidated_items


def test_legacy_scope_is_not_guessed(tmp_path):
 p,_=ready_project(tmp_path);s=setup(p,legacy=True);defer(p,s)
 invalidate_stale(p.template,s)
 assert not s.advisory_batches[0].invalidated_items


def test_review_receipt_reconciles_after_review_not_before(tmp_path):
 p,_=ready_project(tmp_path);before=setup(p);after=before.model_copy(deep=True)
 after.cells['policies.open_considerations']=Cell(value=[DEFER],evidence=[])
 invalidate_stale(p.template,after)
 assert not after.advisory_batches[0].invalidated_items
 r=TurnResult(state=after,saved=1,source_review_verified=True)
 record_source_review(p.template,before,r)
 assert after.advisory_batches[0].invalidated_items==['T1']
 message,_=result_message(p.template,before,r)
 assert '제안 1개를 검토 목록에서 제외했어요' in message
 assert '반려했어요' not in message and '승인했어요' not in message


def test_restart_filters_obsolete_items_without_writing_on_read(tmp_path):
 p,m=ready_project(tmp_path);s=setup(p);defer(p,s);p._commit(s)
 original=p.state_path.read_bytes();out=p.chat('/suggestions')
 assert 'JWT' not in out['message'] and '[P0001 E1]' in out['message']
 assert p.state_path.read_bytes()==original
 assert p.read().advisory_batches[0].invalidated_items==['T1']
 m.assert_not_called()


def test_old_item_approval_cannot_bypass_reconciliation(tmp_path):
 p,m=ready_project(tmp_path);s=setup(p);defer(p,s)
 out=apply_decision(p.processor,s,'/approve P0001 T1')
 assert out.reviews and not out.state.advisory_batches[0].selected
 assert p.template.export(out.state)==p.template.export(s)
 m.assert_not_called()


def test_whole_expired_batch_stays_stale_and_does_not_resurrect(tmp_path):
 p,_=ready_project(tmp_path);s=setup(p);s.advisory_batches[0].rejected_items=['E1'];defer(p,s)
 assert invalidate_stale(p.template,s)
 assert s.advisory_batches[0].status=='stale'
 del s.cells['policies.open_considerations']
 s.source_review_digest=digest(p.template.export(s))
 invalidate_stale(p.template,s)
 assert 'authentication' in missing_technology_areas(p.template.export(s))
 assert s.advisory_batches[0].status=='stale' and s.advisory_batches[0].invalidated_items==['T1']


def test_actual_graph_review_save_restart_and_document_generation(tmp_path):
 p,m=ready_project(tmp_path);s=setup(p);s.advisory_batches[0].rejected_items=['E1'];p._commit(s)
 text='인증·인가 구현 방식은 개발 단계에서 결정하며 미정으로 유지해 줘.'
 p.processor.plan_turn=lambda payload:TurnPlan(intent='requirements',operations=[TurnOperation(action='extend',path='policies.open_considerations',value=[DEFER],quotes=[text])])
 p.processor.review_turn=lambda payload:TurnReview(valid=True,issues=[],reviewed_targets=payload['required_review_targets'])
 p.processor.assess=None
 with patch('document.document_flow.generate_document',return_value={'docx':'x','pdf':'y','status':'pending'}) as generate:
  out=p.chat(text)
 assert '제안 1개를 검토 목록에서 제외했어요' in out['message']
 assert 'JWT' not in out['message']
 generate.assert_called_once()
 after=p.read();assert after.advisory_batches[0].status=='stale'
 assert after.advisory_batches[0].rejected_items==['E1']
 assert handoff_status(p.template,after)['status']=='ready'
 assert p.template.export(after)['policies']['eligibility_and_permissions']==p.template.export(s)['policies']['eligibility_and_permissions']
 m.assert_not_called()
