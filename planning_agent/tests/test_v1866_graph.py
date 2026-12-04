"""Managed graph integration; no live model calls, uses actual LangGraph when installed."""
import json
from unittest.mock import Mock,patch
import pytest
pytest.importorskip('langgraph')
from main import Project
from planning_agent import build_processor
from core.planning_schema import TurnPlan,Question
from storage.request_state import record_failed_input
from document.document_flow import document_paths
from hashlib import sha256
from tests.test_v1866_regression import incident_state,FIX

@pytest.fixture
def project(tmp_path):
    t,s=incident_state();model=Mock(side_effect=AssertionError('read must not call model'))
    p=build_processor(t,model,plan_turn=model,review_turn=model,assess=model,suggest=model,require_semantic_audits=False,require_quality_audits=False)
    project=Project(tmp_path,'READ_REPLAY',t,p,diagnostics=True)
    project._commit(s,'기존 원문')
    docx,pdf,review=document_paths(project.output_path)
    docx.write_bytes(b'mock docx');pdf.write_bytes(b'mock pdf')
    review.write_text(json.dumps({'status':'pending','requirements_sha256':sha256(project.output_path.read_bytes()).hexdigest(),'docx_sha256':sha256(docx.read_bytes()).hexdigest(),'pdf_sha256':sha256(pdf.read_bytes()).hexdigest(),'generated_at':'2026-11-30T02:54:45.137095+00:00','approved_at':None}),encoding='utf-8')
    return project,model


def snapshot(p):
    paths=[*p._commit_paths().values(),*p._history_paths().values(),*p.source_dir.glob('*.txt'),*document_paths(p.output_path)]
    return {str(f):f.read_bytes() for f in paths if f.exists()}

@pytest.mark.parametrize('query',FIX['queries'])
def test_incident_queries_preserve_every_file(project,query):
    p,m=project;before=snapshot(p);result=p.chat(query['text'])
    assert result['actions'][0]['status']=='success',result['message']
    assert snapshot(p)==before and not p.read().input_requests and not p.read().questions
    m.assert_not_called()
    events=[json.loads(l) for l in p.last_diagnostic.read_text(encoding='utf-8').splitlines()]
    assert not any(r['stage'] in ('turn_context','persisted') for r in events)


def test_five_reads_complete_preserve_state(project):
    p,m=project;before=snapshot(p);out=p.chat(FIX['compound']);msg=out['message']
    assert [a['status'] for a in out['actions']]==['success']*5,msg
    assert all(x in msg for x in ['답변할 질문이 없어요',FIX['deferred_question'],'검토 대기 중인 제안이 없어요','최신 기획서','필수 요구사항이 확정'])
    assert snapshot(p)==before;m.assert_not_called()


def test_unknown_read_no_state_write(project):
    p,m=project;before=snapshot(p);out=p.chat('택배 배송 기능의 완료 조건만 보여줘.')
    assert out['actions'][0]['status']=='blocked' and snapshot(p)==before
    m.assert_not_called()


def test_prior_contamination_is_not_silently_removed(project):
    p,m=project;s=p.read();record_failed_input(s,FIX['queries'][0]['text'],'old failure');s.questions=[Question(id='Q0002',kind='clarify',text='기존 기록')];s.next_question=3;p._commit(s)
    before=snapshot(p);out=p.chat(FIX['queries'][0]['text']);assert out['actions'][0]['status']=='success'
    assert snapshot(p)==before and len(p.read().input_requests)==1 and len(p.read().questions)==1
    m.assert_not_called()


def test_information_fallback_no_commit(project):
    p,m=project;p.processor.plan_turn=Mock(return_value=TurnPlan(intent='information',operations=[]));before=snapshot(p)
    out=p.chat('그동안 어떤 내용으로 합의했었지?')
    assert out['actions'][0]['status']=='blocked' and '기존 요구사항은 변경하지 않았어요' in out['message']
    assert snapshot(p)==before and p.processor.plan_turn.call_count==1
    m.assert_not_called()


def test_approved_document_read_preserves_approval(project):
    p,m=project;_,_,review=document_paths(p.output_path);record=json.loads(review.read_text(encoding='utf-8'));record.update(status='approved',approved_at='2026-11-30T03:00:00+00:00');review.write_text(json.dumps(record),encoding='utf-8')
    before=snapshot(p);out=p.chat('현재 기획서 상태 알려줘.');assert '승인' in out['message'] and out['actions'][0]['status']=='success'
    assert snapshot(p)==before;m.assert_not_called()
