"""Real shared budgets and persistence with deterministic mocked HTTP responses."""
from copy import deepcopy
import json
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

import pytest
from core.model_runtime import ModelError,RecoveryBudget,run_model_stage
from core.planning_schema import Template
from main import Project
from planning_agent import build_processor
from providers.gpt.runtime import GPTRuntime,GPTSettings
from providers.gpt.recovery import classify_api_error,retry_delay
from storage.initial_resume import InitialResume,ResumeError,activate_initial_resume
from tests.test_gpt_runtime import Client,Result,response,request
from tests.test_initial_resume import registered,fake_graph
from tests.test_initial_registration import filled,upload,model_draft,ROOT
from extraction.structured_initial import StructuredVerdict


def api_error(status=503,*,code=None,headers=None,message='private input not for logs',param=None):
    exc=RuntimeError('private raw body')
    exc.status_code=status
    exc.body={'error':{'code':code,'type':code,'message':message,'param':param}}
    exc.response=NS(status_code=status,headers=headers or {})
    return exc


def run(runtime,budget=None,*,value=0,stage='extract',trace=None,check=None):
    return run_model_stage(lambda p:request(runtime,p,trace=trace),{'value':value},Result,stage,
                           budget=budget,trace=trace,check=check)


def session(path,state=None):
    state=registered() if state is None else state
    return InitialResume.open(path,{'model':'gpt-6-luna','thinking_level':None,'provider':'gpt'},state,
                              base=state if not path.exists() else None)


@pytest.mark.parametrize('status',[408,409,429,500,502,503,504])
def test_transient_retries_same_http_without_semantic_budget(status):
    client=Client(api_error(status),response());budget=RecoveryBudget();events=[]
    with patch('core.model_runtime.sleep') as sleep:
        assert run(GPTRuntime(client=client),budget,trace=lambda k,v:events.append((k,v))).value==1
    assert len(client.calls)==2 and client.calls[0]==client.calls[1]
    assert budget.remaining==5 and budget.transport_remaining==3
    sleep.assert_called_once();assert 15<=sleep.call_args.args[0]<=30
    assert [k for k,v in events].count('token_usage')==1
    assert 'private' not in json.dumps(events)


@pytest.mark.parametrize('status,kind',[(400,'request_rejected'),(401,'authentication'),(403,'authentication'),
    (404,'request_rejected'),(422,'request_rejected')])
def test_nontransient_no_fallback_or_automatic_retry(status,kind):
    c=Client(api_error(status),response());budget=RecoveryBudget()
    with patch('core.model_runtime.sleep') as sleep,pytest.raises(ModelError) as err:
        run(GPTRuntime(client=c),budget)
    assert err.value.kind==kind and 'private' not in str(err.value)
    assert len(c.calls)==1 and budget.remaining==5 and budget.transport_remaining==4
    sleep.assert_not_called()


def test_quota_exhaustion_is_not_an_automatic_retry():
    c=Client(api_error(429,code='insufficient_quota'),response());b=RecoveryBudget()
    with patch('core.model_runtime.sleep') as sleep,pytest.raises(ModelError) as err:
        run(GPTRuntime(client=c),b)
    assert err.value.kind=='quota_exhausted' and err.value.pause_initial_resume
    assert len(c.calls)==1 and b.remaining==5 and b.transport_remaining==4
    sleep.assert_not_called()


@pytest.mark.parametrize('headers,expected',[
    ({'retry-after':'30','retry-after-ms':'40000'},40),
    ({'x-ratelimit-remaining-requests':'0','x-ratelimit-reset-requests':'1m2s'},62),
    ({'x-ratelimit-remaining-tokens':'0','x-ratelimit-reset-tokens':'2.5s'},2.5),
    ({'retry-after':'NaN','retry-after-ms':'-1'},None),
    ({'x-ratelimit-remaining-tokens':'1','x-ratelimit-reset-tokens':'1h'},None)])
def test_delay_headers_are_safe_and_respect_server(headers,expected):
    assert retry_delay(headers,limited=True)==expected


def test_long_retry_after_pauses_without_automatic_wait(tmp_path):
    s=session(tmp_path/'resume.json');client=Client(api_error(503,headers={'Retry-After':'120'}));b=RecoveryBudget()
    with activate_initial_resume(s),patch('core.model_runtime.sleep') as sleep,patch('storage.initial_resume.time',return_value=100),pytest.raises(ModelError):
        run(GPTRuntime(client=client),b)
    assert s.record.retry_not_before==220 and s.paused.kind=='server_transient'
    assert len(client.calls)==1 and b.transport_remaining==4
    sleep.assert_not_called()


def test_provider_no_retry_header_respected():
    c=Client(api_error(503,headers={'x-should-retry':'false'}),response())
    with patch('core.model_runtime.sleep') as sleep,pytest.raises(ModelError):run(GPTRuntime(client=c))
    assert len(c.calls)==1;sleep.assert_not_called()


def test_503_exhausted_budget_stops_then_429_preserves_existing_response_and_replays(tmp_path):
    path=tmp_path/'resume.json';s=session(path);b=RecoveryBudget()
    c=Client(response(),api_error(),api_error(),api_error())
    with activate_initial_resume(s),patch('core.model_runtime.sleep') as sleep:
        assert run(GPTRuntime(client=c),b).value==1
        with pytest.raises(ModelError):run(GPTRuntime(client=c),b,value=1,stage='review')
    assert len(c.calls)==4 and sleep.call_count==2 and b.remaining==5
    assert s.paused.kind=='server_transient' and len(s.record.replies)==1
    s2=session(path);c2=Client(api_error(429,code='insufficient_quota',headers={'Retry-After':'7200'}));b2=RecoveryBudget()
    with activate_initial_resume(s2),patch('storage.initial_resume.time',return_value=100):
        assert run(GPTRuntime(client=c2),b2).value==1
        with pytest.raises(ModelError):run(GPTRuntime(client=c2),b2,value=1,stage='review')
    assert s2.replayed==1 and len(c2.calls)==1 and c2.calls[0]==c.calls[-1]
    assert s2.paused.kind=='quota_exhausted' and s2.record.retry_not_before==7300
    with patch('storage.initial_resume.time',return_value=7299),pytest.raises(ResumeError,match='최소 대기'):
        session(path)
    with patch('storage.initial_resume.time',return_value=7300):s3=session(path)
    c3=Client(response('{"value":2}'));b3=RecoveryBudget()
    with activate_initial_resume(s3):
        assert run(GPTRuntime(client=c3),b3).value==1
        assert run(GPTRuntime(client=c3),b3,value=1,stage='review').value==2
    assert c3.calls==c2.calls and s3.replayed==1
    assert s3.summary()['http_attempts_total']==6 and s3.summary()['usage']['total_tokens']==300
    assert s3.summary()['usage']['output_tokens']==100 and s3.summary()['usage']['reasoning_tokens']==60
    assert s3.summary()['usage']['total_minus_known_components']==0


def test_native_schema_rejection_falls_back_once_and_same_schema_remembers():
    c=Client(api_error(400,code='invalid_json_schema'),response(),response())
    r=GPTRuntime(client=c);events=[]
    assert request(r,trace=lambda k,v:events.append((k,v))).value==1
    assert request(r).value==1
    assert [x['text']['format']['type'] for x in c.calls]==['json_schema','json_object','json_object']
    assert c.calls[0]['model']==c.calls[1]['model'] and c.calls[0]['input'][1]==c.calls[1]['input'][1]
    assert [k for k,v in events].count('gpt_native_schema_fallback')==1


def test_native_schema_rejection_replays_guided_contract_without_new_http(tmp_path):
    path=tmp_path/'resume.json';s=session(path);c=Client(api_error(400,code='invalid_json_schema'),response())
    with activate_initial_resume(s):assert run(GPTRuntime(client=c)).value==1
    s2=session(path);c2=Client()
    with activate_initial_resume(s2):assert run(GPTRuntime(client=c2)).value==1
    assert not c2.calls and s2.replayed==1 and s2.record.http_attempts==2


def test_guided_fallback_cannot_loop():
    c=Client(api_error(400,code='invalid_json_schema'),api_error(400,code='invalid_json_schema'),response())
    with pytest.raises(ModelError):run(GPTRuntime(client=c))
    assert len(c.calls)==2


@pytest.mark.parametrize('change',['model','reasoning','payload','stage','schema_mode'])
def test_changed_wire_is_blocked_before_http(tmp_path,change):
    path=tmp_path/'resume.json';s=session(path)
    with activate_initial_resume(s):run(GPTRuntime(client=Client(response())))
    s2=session(path);c=Client();cfg=GPTSettings('gpt-6-sol' if change=='model' else 'gpt-6-luna',
        'low' if change=='reasoning' else None,'guided' if change=='schema_mode' else 'auto')
    with activate_initial_resume(s2),pytest.raises(ResumeError):
        run(GPTRuntime(cfg,client=c),value=1 if change=='payload' else 0,stage='other' if change=='stage' else 'extract')
    assert not c.calls and s2.invalid


def test_bad_model_output_is_not_accepted_or_cached_as_verified(tmp_path):
    path=tmp_path/'resume.json';s=session(path);c=Client(response('{"value":true}'),response('{"value":2}'))
    b=RecoveryBudget()
    with activate_initial_resume(s):assert run(GPTRuntime(client=c),b).value==2
    assert b.remaining==4 and len(s.record.replies)==2
    s2=session(path);c2=Client();b2=RecoveryBudget()
    with activate_initial_resume(s2):assert run(GPTRuntime(client=c2),b2).value==2
    assert b2.remaining==4 and not c2.calls and s2.replayed==2


def test_checkpoint_write_failure_prevents_paid_request(tmp_path):
    s=session(tmp_path/'resume.json');c=Client(response())
    with activate_initial_resume(s),patch('storage.initial_resume.atomic_write',side_effect=OSError('disk full')),pytest.raises(ResumeError):
        run(GPTRuntime(client=c))
    assert not c.calls and s.invalid


def project_at(root,client,model='gpt-6-luna'):
    template=Template(ROOT/'templates/planning-template.json')
    p=build_processor(template,provider='gpt')
    p.model.runtime=GPTRuntime(GPTSettings(model),client=client)
    return Project(root,'GPTRESUME01',template,p,diagnostics=True)


def test_real_project_quota_resume_keeps_source_evidence_and_ids(tmp_path,monkeypatch):
    # Only API and unavailable LangGraph boundary are mocked; ingestion, source checks,
    # state persistence, resume guard and exported JSON all use real shared code.
    validated=[];fake_graph(monkeypatch,validated=validated)
    root=tmp_path/'project';doc=upload(tmp_path,filled());c1=Client(response(model_draft().model_dump_json()),api_error(429,code='insufficient_quota',headers={'Retry-After':'60'}))
    p=project_at(root,c1)
    with patch('storage.initial_resume.time',return_value=100):
        message=p.turn(doc,user_facing=True)
    assert '429' in message and '/retry-initial' in message
    assert p.read().initial_analysis_status=='failed' and p.read().source_review_status=='failed'
    assert p.initial_resume_path.exists() and len(c1.calls)==2
    old=p.output_path.read_bytes();input_history=p.input_path.read_bytes();record=p.initial_resume_path.read_bytes()
    # Wrong provider model cannot consume new paid calls or alter existing draft.
    wrong=Client();changed=project_at(root,wrong,model='gpt-6-sol')
    assert '변경' in changed.turn('/retry-initial') and not wrong.calls
    assert p.initial_resume_path.read_bytes()==record and p.output_path.read_bytes()==old
    c2=Client(response(StructuredVerdict(valid=True,issues=[]).model_dump_json()));p2=project_at(root,c2)
    with patch('storage.initial_resume.time',return_value=159):
        assert '최소 대기' in p2.turn('/retry-initial') and not c2.calls
    with patch('storage.initial_resume.time',return_value=160):
        assert p2.turn('/retry-initial',user_facing=True)=='분석 성공'
    assert p2.read().initial_analysis_status=='completed' and p2.read().source_review_status=='verified'
    assert p2.input_path.read_bytes()==input_history and p2.output_path.read_bytes()==old
    assert len(c2.calls)==1 and c2.calls[0]==c1.calls[-1] and validated==[False,True]
    assert not p2.initial_resume_path.exists()
    usage=json.loads(p2.initial_resume_path.with_suffix('.usage.json').read_text(encoding='utf-8'))
    assert usage['usage']['total_tokens']==300 and usage['replayed_responses_this_execution']==1
