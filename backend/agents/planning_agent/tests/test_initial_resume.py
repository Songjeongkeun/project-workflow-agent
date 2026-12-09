"""실제 런타임/파일 저장/검증 호출을 이용한 최초 분석 재개 회귀 검사.

외부 API와 (설치되지 않은 환경의) 그래프 경계만 모의 처리한다. 운영 코드에서
테스트용 데이터나 특정 업무 이름을 참조하지 않는다.
"""
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import json
import sys

import pytest
from pydantic import BaseModel, ConfigDict
from core.model_runtime import ModelError, RecoveryBudget, run_model_stage
from core.planning_schema import ProjectState, Template
from extraction.structured_initial import ingest_initial, StructuredDraft, StructuredVerdict
from main import Project
from experiment import ExperimentPlanningProcessor
from providers.gemini.runtime import GeminiRuntime, GeminiSettings
from storage.initial_resume import InitialResume, ResumeError, activate_initial_resume, digest
from storage.file_reader import read_document
from tests.test_gemini_runtime import Client, response, Result
from tests.test_gemini_recovery import api_error
from tests.test_initial_registration import filled, upload, model_draft, ROOT


def registered():
    return ProjectState(initial_input_status='accepted', initial_analysis_status='pending',
                        initial_document_id='DOC-000001', initial_document_digest='a'*64,
                        initial_template_version='1.0', initial_registered_at='2026-01-01T00:00:00+00:00')


def open_session(path, state=None, identity=None):
    state = registered() if state is None else state
    return InitialResume.open(path, identity or {'model':'gemini-generic','thinking_level':None},
                              state, base=state if not path.exists() else None)


def run(runtime, budget, *, value=0, stage='a', trace=None, check=None):
    return run_model_stage(lambda p:runtime.request(p,'rules','task',Result,trace=trace),
                           {'value':value}, Result, stage, budget=budget, trace=trace, check=check)


def test_replay_success_prefix_and_retry_transport_with_fresh_budget(tmp_path):
    path=tmp_path/'resume.json'; session=open_session(path)
    first=Client(response(),api_error(),api_error(),api_error())
    rt=GeminiRuntime(GeminiSettings('gemini-generic'),client=first)
    budget=RecoveryBudget(); events=[]
    with activate_initial_resume(session), patch('core.model_runtime.sleep'):
        assert run(rt,budget,trace=lambda k,v:events.append((k,v))).value==1
        with pytest.raises(ModelError,match='503'):
            run(rt,budget,value=1,stage='b')
        with pytest.raises(ModelError):
            run(rt,budget,value=2,stage='c')
    assert len(first.calls)==4 and session.paused.kind=='server_transient' and budget.remaining==5
    saved=json.loads(path.read_text(encoding='utf-8'))
    assert saved['sha256']==digest(saved['record'])
    assert saved['record']['http_attempts']==4 and len(saved['record']['replies'])==1
    # A new execution in the same project starts with fresh transport quota, not new LLM outputs for the prefix.
    resumed=open_session(path); second=Client(response('{"value":2}')); rt2=GeminiRuntime(rt.settings,client=second)
    events=[]; budget2=RecoveryBudget()
    with activate_initial_resume(resumed):
        assert run(rt2,budget2,trace=lambda k,v:events.append((k,v))).value==1
        assert run(rt2,budget2,value=1,stage='b',trace=lambda k,v:events.append((k,v))).value==2
    assert second.calls==[first.calls[-1]]
    assert [k for k,_ in events].count('initial_response_replayed')==1
    assert [k for k,_ in events].count('token_usage')==1
    summary=resumed.summary()
    assert summary['http_attempts_total']==5 and summary['attempts_without_recorded_response']==3
    assert summary['usage']['total_tokens']==300 and summary['usage']['cache_read_input_tokens']==80
    assert summary['usage']['reasoning_tokens']==60
    resumed.finish(); assert not path.exists()
    assert json.loads(path.with_suffix('.usage.json').read_text())['usage']['total_tokens']==300


def test_replay_invalid_response_and_semantic_retry_not_treated_as_verified(tmp_path):
    path=tmp_path/'resume.json'; session=open_session(path)
    client=Client(response('{"value":false}'),response('{"value":1}'),response('{"value":2}'),api_error(),api_error(),api_error())
    rt=GeminiRuntime(GeminiSettings('gemini-generic'),client=client)
    b=RecoveryBudget(); checked=[]
    def check(value):
        checked.append(value.value)
        return [] if value.value==2 else ['not_good']
    with activate_initial_resume(session), patch('core.model_runtime.sleep'):
        assert run(rt,b,check=check).value==2
        with pytest.raises(ModelError): run(rt,b,value=3,stage='b')
    assert b.remaining==3 and checked==[1,2]
    resumed=open_session(path); c2=Client(response('{"value":9}')); rt2=GeminiRuntime(rt.settings,client=c2)
    b2=RecoveryBudget();checked.clear()
    with activate_initial_resume(resumed):
        assert run(rt2,b2,check=check).value==2
        assert b2.remaining==b.remaining and checked==[1,2]
        assert run(rt2,b2,value=3,stage='b').value==9
    assert len(c2.calls)==1 and resumed.replayed==3
    assert resumed.summary()['usage']['total_tokens']==600


@pytest.mark.parametrize('changed',['payload','prompt','model','stage','thinking','role','schema'])
def test_exact_wire_replay_mismatch_blocks_api_and_commit(tmp_path,changed):
    path=tmp_path/'resume.json';s=open_session(path)
    rt=GeminiRuntime(GeminiSettings('gemini-generic'),client=Client(response()))
    with activate_initial_resume(s):
        run(rt,RecoveryBudget())
    resumed=open_session(path); c=Client(); rt2=GeminiRuntime(GeminiSettings('gemini-changed' if changed=='model' else 'gemini-generic','LOW' if changed=='thinking' else None),client=c)
    class Other(BaseModel):
        model_config=ConfigDict(extra='forbid')
        value: str
    with activate_initial_resume(resumed), pytest.raises(ResumeError):
        schema=Other if changed=='schema' else Result
        run_model_stage(lambda p:rt2.request(p,'different' if changed=='prompt' else 'rules','task',schema,review=changed=='role'),
                        {'value':1 if changed=='payload' else 0},schema,'different' if changed=='stage' else 'a')
    assert not c.calls and resumed.invalid
    with pytest.raises(ResumeError): resumed.prepare_commit(registered(),registered())


@pytest.mark.parametrize('changed',['state','model','source','code','record'])
def test_changed_session_identity_or_corrupt_file_blocks_before_replay(tmp_path,changed):
    path=tmp_path/'resume.json';state=registered(); ident={'model':'gemini-generic','thinking_level':None,'source':'a','code':'b'}
    open_session(path,state,ident)
    if changed=='record':
        v=json.loads(path.read_text());v['record']['http_attempts']=100;path.write_text(json.dumps(v))
    elif changed=='state': state.assessment_pending=True
    else: ident[changed]='different'
    original=path.read_bytes()
    with pytest.raises(ResumeError): open_session(path,state,ident)
    assert path.read_bytes()==original


def test_cannot_commit_if_prefix_was_not_revalidated(tmp_path):
    path=tmp_path/'resume.json';s=open_session(path)
    with activate_initial_resume(s):run(GeminiRuntime(GeminiSettings('gemini-generic'),client=Client(response())),RecoveryBudget())
    r=open_session(path)
    with pytest.raises(ResumeError):r.prepare_commit(registered(),registered())


def test_resume_respects_retry_after_across_process_reopen(tmp_path):
    path=tmp_path/'resume.json';s=open_session(path)
    client=Client(api_error(header='90'))
    with activate_initial_resume(s), patch('storage.initial_resume.time',return_value=100):
        with pytest.raises(ModelError):run(GeminiRuntime(GeminiSettings('gemini-generic'),client=client),RecoveryBudget())
    assert len(client.calls)==1 and s.record.retry_not_before==190
    with patch('storage.initial_resume.time',return_value=189), pytest.raises(ResumeError,match='최소 대기'):
        open_session(path)
    with patch('storage.initial_resume.time',return_value=190): resumed=open_session(path)
    assert resumed.record.retry_not_before is None and resumed.record.executions==2


def test_state_guards_allow_atomic_commit_interruption(tmp_path):
    path=tmp_path/'resume.json';state=registered();s=open_session(path,state)
    after=state.model_copy(update={'initial_analysis_status':'failed','assessment_pending':True})
    s.prepare_commit(state,after)
    assert open_session(path,state).baseline==state
    r=open_session(path,after);r.committed(after)
    with pytest.raises(ResumeError):open_session(path,state)


def test_resume_record_write_failure_does_not_send_http(tmp_path):
    path=tmp_path/'resume.json';s=open_session(path);c=Client(response())
    with activate_initial_resume(s),patch('storage.initial_resume.atomic_write',side_effect=OSError('disk full')):
        with pytest.raises(ResumeError):run(GeminiRuntime(GeminiSettings('gemini-generic'),client=c),RecoveryBudget())
    assert not c.calls and s.invalid


def project_at(root, client, *, model='gemini-generic', diagnostics=True):
    t=Template(ROOT/'templates'/'planning-template.json')
    processor=ExperimentPlanningProcessor(t,provider='gemini')
    processor.model.runtime=GeminiRuntime(GeminiSettings(model),client=client)
    return Project(root,'RESUME01',t,processor,diagnostics=diagnostics)


def fake_graph(monkeypatch, *, validated=None):
    # 기존 구조화 최초 추출/원문 검증/공개 ID/저장 검증은 모두 실제 코드다.
    # LangGraph 패키지가 없는 실행 환경의 invoke 경계만 연결한다.
    def invoke(processor,state,text,**kw):
        runtime=processor.model.runtime
        def extract(p):
            return runtime.request(p,'initial rules','extract',StructuredDraft,trace=kw.get('trace'))
        def review(p):
            return runtime.request(p,'review rules','verify',StructuredVerdict,review=True,trace=kw.get('trace'))
        scripted=SimpleNamespace(template=processor.template,fields=processor.fields,
                model=SimpleNamespace(structured_extract=extract,structured_review=review))
        result=ingest_initial(scripted,state,text,kw['source_name'],budget=RecoveryBudget(),trace=kw.get('trace'))
        if validated is not None:validated.append(result.source_review_verified)
        kw['persist_action'](result,text,state,True)
        return '분석 성공' if result.source_review_verified else '검증 미완료 초안 저장'
    monkeypatch.setitem(sys.modules,'planning_graph',SimpleNamespace(invoke_managed_graph=invoke,is_proposal_request=lambda _:False))


def first_response():
    return response(model_draft().model_dump_json())


def review_response():
    return response(StructuredVerdict(valid=True,issues=[]).model_dump_json())


def test_registered_project_can_resume_partial_draft_after_reopen(tmp_path,monkeypatch):
    checks=[];fake_graph(monkeypatch,validated=checks)
    root=tmp_path/'project';doc=upload(tmp_path,filled())
    c1=Client(first_response(),api_error(),api_error(),api_error())
    p=project_at(root,c1)
    with patch('core.model_runtime.sleep'):
        message=p.turn(doc,user_facing=True)
    assert '503' in message and '/retry-initial' in message, message
    old=p.read();assert old.initial_analysis_status=='failed' and old.source_review_status=='failed'
    assert p.initial_resume_path.exists() and old.cells and checks==[False]
    original=p.output_path.read_bytes();history=p.input_path.read_bytes()
    # While paused, edits cannot silently replace the stored baseline/draft.
    assert '아직 반영하지 않았어요' in p.turn('새 기능을 추가해 줘')
    c2=Client(review_response()); p2=project_at(root,c2)
    message=p2.turn('/retry-initial',user_facing=True)
    assert message=='분석 성공',message
    after=p2.read();assert after.initial_analysis_status=='completed' and after.source_review_status=='verified'
    assert p2.output_path.read_bytes()==original and p2.input_path.read_bytes()==history
    assert len(c1.calls)==4 and len(c2.calls)==1 and c2.calls[0]==c1.calls[-1]
    assert not p2.initial_resume_path.exists() and checks==[False,True]
    ledger=json.loads(p2.initial_resume_path.with_suffix('.usage.json').read_text())
    assert ledger['usage']['total_tokens']==300 and ledger['http_attempts_total']==5
    assert ledger['replayed_responses_this_execution']==1
    assert '이미 저장' in p2.turn('/retry-initial') and len(c2.calls)==1
    events=[json.loads(l) for l in p2.last_diagnostic.read_text().splitlines()] if p2.last_diagnostic else []
    # The duplicate command does not generate API requests or change the analysis output.
    assert p2.output_path.read_bytes()==original


def test_gemini_daily_limit_reports_api_pause_as_primary_reason(tmp_path, monkeypatch):
    fake_graph(monkeypatch)
    document = upload(tmp_path, filled())
    client = Client(first_response(), api_error(
        429, delay='120s', status='RESOURCE_EXHAUSTED', message='Daily quota exceeded'))
    project = project_at(tmp_path / 'project', client)
    message = project.turn(document, user_facing=True)
    assert 'API 할당량 제한으로 최초 분석을 일시 중단했어요.' in message
    assert '기록된 응답 1개' in message and '/retry-initial' in message
    assert '검증 미완료 초안 저장' not in message
    assert project.output_path.exists() and project.initial_resume_path.exists()
    assert len(client.calls) == 2


def test_paused_project_cannot_resume_with_other_model_or_edited_state(tmp_path,monkeypatch):
    fake_graph(monkeypatch);root=tmp_path/'project';doc=upload(tmp_path,filled());c=Client(first_response(),api_error(header='90'))
    p=project_at(root,c)
    with patch('storage.initial_resume.time',return_value=100):p.turn(doc)
    orig=p.state_path.read_bytes();output=p.output_path.read_bytes();record=p.initial_resume_path.read_bytes()
    c2=Client();changed=project_at(root,c2,model='another-model')
    assert '변경' in changed.turn('/retry-initial')
    assert changed.state_path.read_bytes()==orig and changed.output_path.read_bytes()==output and changed.initial_resume_path.read_bytes()==record
    assert not c2.calls
    p2=project_at(root,Client())
    state=p2.read();state.assessment_pending=False;p2._commit(state)
    before=p2.state_path.read_bytes()
    assert '변경' in p2.turn('/retry-initial')
    assert p2.state_path.read_bytes()==before


def test_checkpoint_does_not_depend_on_diagnostics(tmp_path,monkeypatch):
    fake_graph(monkeypatch);doc=upload(tmp_path,filled());root=tmp_path/'p'
    p=project_at(root,Client(first_response(),api_error(),api_error(),api_error()),diagnostics=False)
    with patch('core.model_runtime.sleep'):p.turn(doc)
    assert p.initial_resume_path.exists() and not p.diagnostic_dir.exists()
    p2=project_at(root,Client(review_response()),diagnostics=False)
    assert p2.turn('/retry-initial')=='분석 성공'
    assert p2.initial_resume_path.with_suffix('.usage.json').exists() and not p2.initial_resume_path.exists()


def test_resume_after_actual_semantic_correction_and_final_review_transport_failure(tmp_path):
    from tests.test_v1885_initial_audit_order import RecordedPrintAdapter, FIX
    from tests.initial_form_fixtures import recorded_form

    document = recorded_form(tmp_path, FIX['source_text'])
    template = Template(ROOT/'templates'/'planning-template.json')
    baseline = registered()

    class FixtureClient:
        def __init__(self):
            self.models = self
            self.calls = []
            self.failed = []
        def generate_content(self, **kwargs):
            self.calls.append(deepcopy(kwargs))
            if self.fail:
                self.failed.append(deepcopy(kwargs))
                raise api_error()
            return response(self.value.model_dump_json())

    class WireAdapter(RecordedPrintAdapter):
        supports_partitioned_initial = False
        def __init__(self, fail_final=False):
            super().__init__(submitted=document.text)
            self.client = FixtureClient()
            self.runtime = GeminiRuntime(GeminiSettings('gemini-generic'), client=self.client)
            self.fail_final = fail_final
        def forward(self, method, payload):
            self.client.value = getattr(super(), method)(payload)
            self.client.fail = (self.fail_final and method == 'structured_review'
                                and payload.get('verification_kind') == 'final'
                                and payload.get('review_phase') != 'recheck')
            return self.runtime.request(payload, 'recorded contract', method, type(self.client.value),
                                        review=method != 'structured_extract')
        def structured_extract(self, p): return self.forward('structured_extract', p)
        def structured_review(self, p): return self.forward('structured_review', p)
        def structured_correct(self, p): return self.forward('structured_correct', p)
        def completion_inventory(self, p): return self.forward('completion_inventory', p)
        def review_completion_coverage(self, p): return self.forward('review_completion_coverage', p)

    def execute(model, session):
        with activate_initial_resume(session), patch('core.model_runtime.sleep'):
            return ingest_initial(SimpleNamespace(model=model, template=template, fields=template.fields),
                                  baseline, document.text, budget=RecoveryBudget(5))

    path = tmp_path/'resume.json'
    first = WireAdapter(fail_final=True)
    session = open_session(path, baseline)
    draft = execute(first, session)
    assert session.paused and not draft.source_review_verified
    assert first.corrections and len(first.client.failed) == 3
    prefix = len(session.record.replies)
    resumed = open_session(path, baseline)
    second = WireAdapter()
    final = execute(second, resumed)
    assert final.source_review_verified and not final.review_blocked, final.reviews
    assert resumed.replayed == prefix
    assert second.client.calls[0] == first.client.failed[-1]
    direct = execute(WireAdapter(), open_session(tmp_path/'direct.json', baseline))
    assert direct.source_review_verified
    assert template.export(final.state) == template.export(direct.state)
