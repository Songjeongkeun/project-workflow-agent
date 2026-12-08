"""Offline contract/routing tests; no live LLM or LangGraph claims."""
import pytest
from core.action_routing import plan_actions,command_for
from core.natural_commands import resolve_natural,proposal_snapshot
from core.user_response import blocker_details,proposals_message,blocked_document_message
from core.planning_schema import AdvisoryBatch,AdvisoryDraft,SuggestedCompletion,ProjectState
from core.requirement_semantics import EXPLICIT_COMPLETION_RULE,COMPLETION_AUDIT_RULE
from proposals.proposal_policy import policy_manifest
from proposals.proposal_flow import digest
from tests.test_v1862_regression import replay_state,cell

@pytest.mark.parametrize('text,cmd',[
 ('지금까지 정리한 요구사항 보여줘','/state'),('요구사항 정리가 다 끝났어?','/handoff'),
 ('미해결 입력 보여줘','/pending-inputs'),('원문 보여줘','/sources'),
 ('기획서 만들어 줘','/generate-document'),('기획서를 최종 승인할게','/approve-document'),
 ('보류한 질문 다시 보여줘','/question-history'),('질문 보류해 줘','/defer'),
 ('Q0001 질문 다시 열어줘','@resolve'),('실패한 요청 다시 처리해 줘','@resolve'),
 ('P0001 C1 승인해 줘','@resolve'),('첫 번째 제안을 승인해 줘','@resolve'),
 ('P0001 반려해 줘','@resolve'),('교육 신청 관련 제안 승인해 줘','@resolve'),
 ('모든 제안을 승인해 줘','@resolve'),('관리자만 재고 조정 신청을 승인해 줘',None),
 ('직원이 신청을 승인할 수 있어야 해',None)])
def test_natural_routes(text,cmd):
 assert command_for(text)==cmd

@pytest.mark.parametrize('text,expected',[
 ('모든 제안을 승인하고 기획서 만들어줘',['@resolve','/generate-document']),
 ('질문 보여주고 원문 보여줘',['/questions','/sources']),
 ('예약 시간을 3시간으로 변경하고 기획서 만들어줘',[None,'/generate-document']),
 ('질문 보여줘\n제안 목록 보여줘\n기획서 만들어줘',['/questions','/suggestions','/generate-document']),
 ('예약 시간을 3시간으로 변경하고 보관 기간을 30일로 변경해줘',[None]),
])
def test_compound(text,expected):
 assert [a['command'] for a in plan_actions(text)]==expected

def pending():
 t,s=replay_state();s.advisory_batches=[AdvisoryBatch(id='P0002',base_digest=digest(t.export(s)),draft=AdvisoryDraft(completion=[SuggestedCompletion(feature_id='FEAT-001',criteria=['검증 조건 1']),SuggestedCompletion(feature_id='FEAT-002',criteria=['검증 조건 2'])],technology=[],project_type=None,flow=None,exceptions=[]))];return t,s

def test_visible_ordinal_and_confirmation():
 t,s=pending();snap=proposal_snapshot(s)
 assert resolve_natural('첫 번째 제안을 승인해 줘',s,t,initial_proposals=snap)==('/approve P0002 C1',None)
 assert resolve_natural('두 번째 제안을 반려해 줘',s,t,initial_proposals=snap)==('/reject P0002 C2',None)
 assert resolve_natural('제안을 승인해 줘',s,t,initial_proposals=snap)[0] is None
 assert resolve_natural('모든 제안을 승인해 줘',s,t,initial_proposals=None)[0] is None
 s.advisory_batches[0].draft.completion[0].criteria=['변경된 조건']
 assert resolve_natural('첫 번째 제안을 승인해 줘',s,t,initial_proposals=snap)[0] is None

def test_ordinal_not_shifted_after_partial_decision():
 t,s=pending();snap=proposal_snapshot(s);s.advisory_batches[0].selected=['C1']
 assert resolve_natural('두 번째 제안을 승인해 줘',s,t,initial_proposals=snap)==('/approve P0002 C2',None)
 assert resolve_natural('첫 번째 제안을 승인해 줘',s,t,initial_proposals=snap)[0] is None

def test_complete_criteria_no_new_proposal_and_missing_still_required():
 t,s=replay_state();doc=t.export(s)
 assert not policy_manifest(doc,s)['missing_completion_feature_ids']
 rid=next(r for r,v in s.public_ids.items() if v=='FEAT-001')
 s.cells.pop('release_scope.features.done_criteria@'+rid)
 assert policy_manifest(t.export(s),s)['missing_completion_feature_ids']==['FEAT-001']
 msg=blocked_document_message(t,s)
 assert '완료 기준' in msg and '/handoff' not in msg

def test_user_proposal_message_keeps_details_and_cli_identifiers():
 t,s=pending();msg=proposals_message(t,s)
 assert '검증 조건 1' in msg and '검증 조건 2' in msg
 assert '[P0002 C1]' in msg and '[P0002 C2]' in msg
 assert '첫 번째 제안만 승인해 줘' in msg

def test_empty_state_guidance():
 t,s=replay_state();assert blocker_details(t,ProjectState())[0]['code']=='empty'

def test_explicit_completion_contract():
 from core.object_contract import EXTRACT_PROMPT
 from extraction import semantic_reviewer
 assert EXPLICIT_COMPLETION_RULE in EXTRACT_PROMPT
 assert 'done_criteria' in COMPLETION_AUDIT_RULE and '분류' in COMPLETION_AUDIT_RULE

def test_final02_recorded_empty_criteria_and_corrected_model_candidate():
 import json
 from pathlib import Path
 fixture=json.loads((Path(__file__).parent/'fixtures/v1863_completion_replay.json').read_text(encoding='utf-8'))
 doc=fixture['recorded_requirements']; features=doc['release_scope']['features']
 assert len(features)==6 and all(not f['done_criteria'] for f in features)
 assert policy_manifest(doc,ProjectState())['missing_completion_feature_ids']==[f['id'] for f in features]
 # This is a synthetic corrected model candidate, not a live Claude response.
 for f in features:f['done_criteria']=fixture['synthetic_corrected_criteria'][f['id']]
 policy=policy_manifest(doc,ProjectState())
 assert not policy['missing_completion_feature_ids'] and not policy['missing_technology_areas']
