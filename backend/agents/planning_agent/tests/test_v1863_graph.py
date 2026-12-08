"""Managed workflow regression; needs installed LangGraph. No live API."""
from pathlib import Path
from unittest.mock import patch
import pytest
pytest.importorskip('langgraph')
from core.planning_logic import TurnResult
from core.planning_schema import ProjectState,Template,Extraction
from main import Project
from planning_agent import build_processor
from questions.required_check import RequiredAssessment
from tests.test_v1862_regression import replay_state

@pytest.fixture
def project(tmp_path):
 t=Template(Path(__file__).resolve().parents[1]/'templates/planning-template.json')
 p=build_processor(t,lambda _:Extraction(operations=[]),assess=lambda _:RequiredAssessment(questions=[]),require_semantic_audits=False,require_quality_audits=False)
 return Project(tmp_path,'CHAT_CHECK',t,p)

def test_read_chain_returns_natural_messages_and_no_writes(project):
 result=project.chat('질문 보여주고 제안 목록 보여줘')
 assert '답변할 질문이 없어요' in result['message']
 assert '검토 대기 중인 제안이 없어요' in result['message']
 assert [a['status'] for a in result['actions']]==['success','success']
 assert not project.state_path.exists()

def test_blocked_document_reports_precise_reason_and_skips(project):
 result=project.chat('기획서 만들고 원문 보여줘')
 assert result['actions'][0]['status']=='blocked'
 assert result['actions'][1]['status']=='skipped'
 assert '요구사항' in result['message'] and '/handoff' not in result['message']

def test_ambiguous_approval_never_calls_model_or_document(project):
 with patch('planning_graph.apply_decision') as decide, patch('document.document_flow.generate_document') as gen:
  result=project.chat('모든 제안을 승인하고 기획서 만들어줘')
 decide.assert_not_called();gen.assert_not_called()
 assert [a['status'] for a in result['actions']]==['blocked','skipped']
 assert not project.state_path.exists()

def test_user_mode_accepts_cli_with_user_facing_response(project):
 result=project.chat('/state')
 assert result['actions'][0]['status']=='success'
 assert project.turn('/questions')=='대기 중인 질문이 없어.'

def test_failed_edit_preserves_confirmed_state_and_skips(project):
 _,s=replay_state();project._commit(s);before=project.template.export(s)
 def fail(proc,state,text,source_name=None,**kwargs):
  return TurnResult(state=state.model_copy(deep=True),input_rejected=True,reviews=['검증 실패'])
 with patch('planning_graph.process_turn',fail),patch('document.document_flow.generate_document') as gen:
  result=project.chat('예약 시간을 4시간으로 변경하고 기획서 만들어줘')
 gen.assert_not_called()
 assert project.template.export(project.read())==before
 assert [a['status'] for a in result['actions']]==['failed','skipped']
 assert '유지' in result['message']
