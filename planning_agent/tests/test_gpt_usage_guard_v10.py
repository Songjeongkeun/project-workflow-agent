"""Opt-in GPT spending guard: real wire/runtime/validation, controlled HTTP only."""
import json
from copy import deepcopy
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

import pytest

from core.model_runtime import ModelError, RecoveryBudget, RETRYABLE_KINDS
from core.planning_schema import ProjectState
from main import gpt_http_summary, parse_args
from providers.gpt.runtime import GPTRuntime, GPTSettings
from providers.gpt.usage_guard import BUDGET_ERROR, GPTUsageGuard, estimate_request_tokens
from storage.initial_resume import activate_initial_resume, ResumeError
from tests.test_gpt_runtime import Client, response, request
from tests.test_gpt_recovery import api_error, run, session, project_at
from tests.test_initial_resume import fake_graph
from tests.test_initial_registration import filled, upload, model_draft
from extraction.structured_initial import StructuredVerdict


def guarded(client, **limits):
    runtime = GPTRuntime(GPTSettings(), client=client)
    guard = runtime.configure_usage_limits(**limits)
    return runtime, guard


def summarize_http(trace):
    events = [{'stage': name, 'data': data} for name, data in (call.args for call in trace.call_args_list)]
    return gpt_http_summary(events, initial_analysis=True)


def config(text='자료', output=100):
    return {'model':'gpt-6-luna', 'input':[{'role':'user','content':text}],
            'text':{'format':{'type':'json_object'}}, 'max_output_tokens':output}


def error_kind(call):
    with pytest.raises(ModelError) as exc:
        call()
    return exc.value.kind


@pytest.mark.parametrize('value',[0,-1,True,False,1.5,'100'])
@pytest.mark.parametrize('name',['max_total_tokens','max_http_attempts'])
def test_invalid_limits_rejected_before_api(value,name):
    r=GPTRuntime(client=Client())
    assert error_kind(lambda:r.configure_usage_limits(**{name:value}))=='request_rejected'
    assert r.usage_guard is None


def test_empty_limits_and_reset_rejected():
    c=Client(response());r=GPTRuntime(client=c)
    assert error_kind(r.configure_usage_limits)=='request_rejected'
    g=r.configure_usage_limits(max_http_attempts=1)
    assert error_kind(lambda:r.configure_usage_limits(max_http_attempts=2))=='request_rejected'
    assert request(r).value==1
    assert error_kind(lambda:r.configure_usage_limits(max_http_attempts=3))=='request_rejected'
    assert r.usage_guard is g and g.snapshot()['http_attempts']==1
    r2=GPTRuntime(client=Client(response()));request(r2)
    assert error_kind(lambda:r2.configure_usage_limits(max_http_attempts=2))=='request_rejected'


@pytest.mark.parametrize('provider',['gpt','openai'])
def test_cli_flags(provider):
    args=parse_args(['--provider',provider,'--gpt-max-total-tokens','600000','--gpt-max-http-attempts','16'])
    assert args.gpt_max_total_tokens==600000 and args.gpt_max_http_attempts==16


@pytest.mark.parametrize('args',[
    ['--gpt-max-total-tokens','200'],
    ['--provider','claude','--gpt-max-http-attempts','2'],
    ['--provider','gemini','--gpt-max-total-tokens','200'],
    ['--provider','gpt','--gpt-max-total-tokens','0'],
    ['--provider','gpt','--gpt-max-http-attempts','-1'],
    ['--provider','gpt','--gpt-max-http-attempts','1.5'],
])
def test_cli_invalid_flags(args):
    with pytest.raises(SystemExit) as e:
        parse_args(args, experimental=True)
    assert e.value.code==2


def test_cli_wires_limits_to_actual_runtime_without_reading_dotenv(tmp_path,monkeypatch,capsys):
    import main
    seen=[]
    class Project:
        def __init__(self,root,name,template,processor,**kw):
            seen.append(processor.model.runtime)
        def command(self,command):
            assert command=='/handoff';return 'handoff'
    monkeypatch.setattr(main,'load_dotenv',lambda *a,**kw:None)
    monkeypatch.setattr(main,'Project',Project)
    assert main.main(['--provider','gpt','--data-dir',str(tmp_path),'--handoff',
                      '--gpt-max-total-tokens','600000','--gpt-max-http-attempts','16'])==0
    assert isinstance(seen[0],GPTRuntime)
    assert seen[0].usage_guard.snapshot()['max_total_tokens']==600000
    assert seen[0].usage_guard.snapshot()['max_http_attempts']==16
    assert seen[0].usage_guard.snapshot()['http_attempts']==0
    assert 'GPT 실행 한도' in capsys.readouterr().err


def test_cli_defaults_no_guard_and_no_provider_change(tmp_path,monkeypatch):
    import main
    seen=[]
    class Project:
        def __init__(self,root,name,template,processor,**kw):
            seen.append(processor.model)
        def command(self,command):return 'handoff'
    monkeypatch.setattr(main,'load_dotenv',lambda *a,**kw:None)
    monkeypatch.setattr(main,'Project',Project)
    from experiment import main as experiment_main
    for p in ('gpt','claude','gemini'):
        assert experiment_main(['--provider',p,'--data-dir',str(tmp_path),'--handoff'])==0
    assert [m.provider_name for m in seen]==['gpt','anthropic','gemini']
    assert seen[0].runtime.usage_guard is None


def test_estimate_uses_unicode_full_output_and_native_schema():
    c=config('한글');ascii_c=config('ab')
    assert estimate_request_tokens(c)>estimate_request_tokens(ascii_c)
    longer=deepcopy(c);longer['max_output_tokens']+=50
    assert estimate_request_tokens(longer)-estimate_request_tokens(c)==50
    native=deepcopy(c);native['text']['format']={'type':'json_schema','schema':{'properties':{'x':{'type':'string'}}}}
    assert estimate_request_tokens(native)>estimate_request_tokens(c)


def test_exact_reservation_boundary_and_release_to_actual():
    c=config();amount=estimate_request_tokens(c)
    g=GPTUsageGuard(max_total_tokens=amount,max_http_attempts=2)
    ticket=g.reserve(c)
    assert g.snapshot()['accounted_tokens']==amount and g.snapshot()['remaining_tokens']==0
    g.settle(ticket,{'input_tokens':5,'output_tokens':7,'total_tokens':12,'reasoning_tokens':3,'cache_read_input_tokens':2})
    s=g.snapshot()
    assert s['reported_total_tokens']==12 and s['accounted_tokens']==12
    assert s['reported_components']==dict(input_tokens=5,output_tokens=7,reasoning_tokens=3,cache_read_input_tokens=2)
    assert s['in_flight_reserved_tokens']==0
    assert error_kind(lambda:g.reserve(c))==BUDGET_ERROR
    assert g.snapshot()['blocked_reason']=='estimated_token_limit'


@pytest.mark.parametrize('usage,reported,unknown',[
    ({'input_tokens':10,'output_tokens':20,'total_tokens':30,'reasoning_tokens':12,'cache_read_input_tokens':5},30,False),
    ({'input_tokens':10,'output_tokens':20},30,False),
    ({'total_tokens':40},40,False),
    ({'input_tokens':10,'output_tokens':20,'total_tokens':2},30,False),
    ({'input_tokens':10,'output_tokens':20,'total_tokens':40},40,False),
    ({'input_tokens':True,'output_tokens':-1,'total_tokens':'50'},0,True),
    ({'input_tokens':5},0,True),
    ({},0,True),
])
def test_usage_accounting(usage,reported,unknown):
    g=GPTUsageGuard(max_http_attempts=2);ticket=g.reserve(config())
    g.settle(ticket,usage);s=g.snapshot()
    assert s['reported_total_tokens']==reported
    assert s['unknown_usage_attempts']==int(unknown)
    assert s['accounted_tokens']==(ticket.estimate if unknown else reported)
    assert s['in_flight_reserved_tokens']==0


def test_partial_report_above_reservation_is_not_undercounted():
    g=GPTUsageGuard(max_http_attempts=1);ticket=g.reserve(config())
    g.settle(ticket,{'input_tokens':ticket.estimate+100})
    assert g.snapshot()['unknown_usage_reserved_tokens']==ticket.estimate+100


def test_two_pending_reservations_count_toward_limit():
    c=config();n=estimate_request_tokens(c);g=GPTUsageGuard(max_total_tokens=n*2)
    a,b=g.reserve(c),g.reserve(c)
    assert g.snapshot()['in_flight_reserved_tokens']==n*2
    assert error_kind(lambda:g.reserve(c))==BUDGET_ERROR
    g.settle(a,{'total_tokens':10});g.settle(b,{'total_tokens':20})
    assert g.snapshot()['accounted_tokens']==30
    # Even after available headroom returns, a blocked runtime stays blocked.
    assert error_kind(lambda:g.reserve(c))==BUDGET_ERROR


def test_wire_unchanged_with_enabled_guard():
    payload={'source_text':'테스트 원문 <input_data>','source_segments':[{'text':'조건','index':0}]}
    a,b=Client(response()),Client(response());events=[]
    request(GPTRuntime(GPTSettings(),client=a),payload,review=True)
    r,g=guarded(b,max_total_tokens=10**7,max_http_attempts=1)
    assert request(r,payload,review=True,trace=lambda e,v:events.append((e,v))).value==1
    assert a.calls==b.calls
    assert g.snapshot()['reported_total_tokens']==150
    assert g.snapshot()['reported_components']['reasoning_tokens']==30
    assert g.snapshot()['reported_components']['cache_read_input_tokens']==40
    assert [e for e,_ in events if e.startswith('gpt_usage_budget')]==['gpt_usage_budget_reserved','gpt_usage_budget_settled']
    assert '테스트 원문' not in json.dumps([v for e,v in events if e.startswith('gpt_usage_budget')],ensure_ascii=False)


def test_preflight_blocks_before_client_initialization_and_http():
    r=GPTRuntime(GPTSettings());g=r.configure_usage_limits(max_total_tokens=1);events=[]
    with patch('providers.gpt.runtime._new_client',side_effect=AssertionError('no client')) as client:
        assert error_kind(lambda:request(r,trace=lambda e,v:events.append((e,v))))==BUDGET_ERROR
        client.assert_not_called()
    assert g.snapshot()['http_attempts']==0
    assert not any(e=='gpt_request' for e,_ in events)
    assert events[-1][0]=='gpt_usage_budget_blocked'
    assert BUDGET_ERROR not in RETRYABLE_KINDS


def test_actual_report_over_limit_blocks_next_call_without_discarding_response():
    result=response();result.usage.input_tokens=10**7;result.usage.total_tokens=10**7+50
    c=Client(result,response());r,g=guarded(c,max_total_tokens=1000000);events=[]
    assert request(r,trace=lambda e,v:events.append((e,v))).value==1
    assert g.snapshot()['accounted_tokens']==10**7+50
    assert g.snapshot()['blocked_reason']=='accounted_token_limit'
    assert error_kind(lambda:request(r))==BUDGET_ERROR and len(c.calls)==1
    assert [v for e,v in events if e=='gpt_usage_budget_settled'][-1]['actual_or_estimated_overrun']


def test_unknown_usage_keeps_full_wire_reservation():
    result=response();result.usage=None
    c=Client(result,response());r,g=guarded(c,max_http_attempts=2)
    assert request(r).value==1
    assert g.snapshot()['accounted_tokens']==estimate_request_tokens(c.calls[0])
    assert g.snapshot()['unknown_usage_attempts']==1
    assert request(r).value==1
    assert g.snapshot()['accounted_tokens']==estimate_request_tokens(c.calls[0])+150


def test_schema_fallback_counts_failed_attempt_and_blocked_second():
    c=Client(api_error(400,code='invalid_json_schema'),response());r,g=guarded(c,max_http_attempts=1)
    trace = Mock()
    assert error_kind(lambda:run(r, trace=trace))==BUDGET_ERROR
    summary = summarize_http(trace)
    assert summary['new_http_attempts'] == 1
    assert summary['blocked_requests'] == [{'stage': 'extract', 'reason': 'http_attempt_limit'}]
    assert len(c.calls)==1 and g.snapshot()['unknown_usage_attempts']==1
    assert g.snapshot()['accounted_tokens']==estimate_request_tokens(c.calls[0])
    assert error_kind(lambda:request(r))==BUDGET_ERROR and len(c.calls)==1


def test_schema_fallback_allowed_when_budget_available():
    c=Client(api_error(400,code='invalid_json_schema'),response());r,g=guarded(c,max_http_attempts=2)
    trace = Mock()
    assert run(r, trace=trace).value==1
    assert summarize_http(trace)['attempts_by_stage'] == {'extract': 2}
    assert len(c.calls)==2 and g.snapshot()['http_attempts']==2
    assert g.snapshot()['accounted_tokens']==estimate_request_tokens(c.calls[0])+150
    assert c.calls[0]['text']['format']['type']=='json_schema'
    assert c.calls[1]['text']['format']['type']=='json_object'


def test_transport_retries_count_and_stop_without_semantic_retry():
    c=Client(api_error(),api_error(),response());r,g=guarded(c,max_http_attempts=2);b=RecoveryBudget()
    with patch('core.model_runtime.sleep'):
        assert error_kind(lambda:run(r,b))==BUDGET_ERROR
    assert len(c.calls)==2 and g.snapshot()['http_attempts']==2
    assert g.snapshot()['unknown_usage_attempts']==2
    assert g.snapshot()['accounted_tokens']==sum(map(estimate_request_tokens,c.calls))
    assert b.remaining==5


def test_bad_json_still_counts_usage_and_retry_limit():
    c=Client(response('invalid JSON'),response());r,g=guarded(c,max_http_attempts=1);b=RecoveryBudget()
    assert error_kind(lambda:run(r,b))==BUDGET_ERROR
    assert len(c.calls)==1 and g.snapshot()['reported_total_tokens']==150
    assert b.remaining==4


def test_candidate_validation_retry_counts_both_responses():
    c=Client(response(),response('{"value":2}'));r,g=guarded(c,max_http_attempts=2);b=RecoveryBudget()
    assert run(r,b,check=lambda obj: [] if obj.value==2 else ['bad']).value==2
    assert len(c.calls)==2 and g.snapshot()['reported_total_tokens']==300 and b.remaining==4


def test_output_length_recovery_reserves_larger_request_before_http():
    c=Client(response(status='incomplete',reason='max_output_tokens'),response());r,g=guarded(c,max_total_tokens=50000)
    # First request fits; recovery's expanded output allowance does not.
    assert error_kind(lambda:run(r))==BUDGET_ERROR
    assert len(c.calls)==1 and g.snapshot()['reported_total_tokens']==150
    assert g.snapshot()['blocked_reason']=='estimated_token_limit'


def test_failed_checkpoint_write_cancels_unsent_reservation(tmp_path):
    s=session(tmp_path/'resume.json');c=Client(response());r,g=guarded(c,max_http_attempts=1)
    trace = Mock()
    with activate_initial_resume(s),patch('storage.initial_resume.atomic_write',side_effect=OSError('disk full')),pytest.raises(ResumeError):
        run(r, trace=trace)
    assert not c.calls and g.snapshot()['http_attempts']==0
    assert summarize_http(trace)['new_http_attempts'] == 0
    assert g.snapshot()['accounted_tokens']==0 and s.invalid


def test_client_initialization_failure_is_not_a_paid_attempt():
    r=GPTRuntime(GPTSettings());g=r.configure_usage_limits(max_http_attempts=1)
    with patch('providers.gpt.runtime._new_client',side_effect=ModelError('init failed',kind='authentication')):
        assert error_kind(lambda:request(r))=='authentication'
    assert g.snapshot()['http_attempts']==0 and g.snapshot()['accounted_tokens']==0


def test_resume_replays_do_not_count_as_new_requests(tmp_path):
    path=tmp_path/'resume.json';s=session(path);c=Client(response());r,g=guarded(c,max_http_attempts=1)
    with activate_initial_resume(s):
        assert run(r).value==1
        assert error_kind(lambda:run(r,value=1,stage='review'))==BUDGET_ERROR
    assert len(c.calls)==1 and s.paused.kind==BUDGET_ERROR and len(s.record.replies)==1
    s2=session(path);c2=Client(response('{"value":2}'));r2,g2=guarded(c2,max_http_attempts=1)
    trace = Mock()
    with activate_initial_resume(s2):
        assert run(r2, trace=trace).value==1
        assert g2.snapshot()['http_attempts']==0 and g2.snapshot()['accounted_tokens']==0
        assert run(r2,value=1,stage='review',trace=trace).value==2
    summary = summarize_http(trace)
    assert summary['attempts_by_stage'] == {'review': 1}
    assert summary['replayed_by_stage'] == {'extract': 1}
    assert s2.replayed==1 and s2.record.http_attempts==2 and g2.snapshot()['http_attempts']==1
    assert g2.snapshot()['reported_total_tokens']==150


def test_initial_project_stops_and_reopens_without_losing_state(tmp_path,monkeypatch):
    # Real registration, ingestion, verification, commit and replay. The
    # graph invocation boundary and HTTP are controlled, as in v1's resume test.
    validated=[];fake_graph(monkeypatch,validated=validated)
    doc=upload(tmp_path,filled());root=tmp_path/'project'
    c=Client(response(model_draft().model_dump_json()));p=project_at(root,c)
    p.processor.model.runtime.configure_usage_limits(max_http_attempts=1)
    message=p.turn(doc,user_facing=True)
    assert '설정한 GPT 실행 한도' in message and '/retry-initial' in message, message
    assert p.read().initial_analysis_status=='failed' and p.read().source_review_status=='failed'
    assert len(c.calls)==1 and p.initial_resume_path.exists() and validated==[False]
    prior_output=p.output_path.read_bytes();history=p.input_path.read_bytes()
    c2=Client(response(StructuredVerdict(valid=True,issues=[]).model_dump_json()));p2=project_at(root,c2)
    g2=p2.processor.model.runtime.configure_usage_limits(max_http_attempts=1)
    assert p2.turn('/retry-initial',user_facing=True)=='분석 성공'
    assert p2.read().initial_analysis_status=='completed' and p2.read().source_review_status=='verified'
    assert p2.output_path.read_bytes()==prior_output and p2.input_path.read_bytes()==history
    assert len(c2.calls)==1 and g2.snapshot()['http_attempts']==1 and validated==[False,True]
    assert not p2.initial_resume_path.exists()


def test_turn_budget_stop_preserves_existing_requirements():
    from tests.test_v1883_request_and_receipts import _basic_six_steps_case
    from updates.answer_flow import process_turn
    t,state,key,criteria,added,texts,current,calls,processor=_basic_six_steps_case()
    current['kind']='addition';original=state.model_dump(mode='json')
    fixture=processor.model.request
    class WireClient:
        def __init__(self):self.responses=self;self.calls=[];self.pending=None
        def create(self,**wire):
            self.calls.append(wire);payload,prompt,schema,kwargs=self.pending
            return response(fixture(payload,prompt,schema,**kwargs).model_dump_json())
    client=WireClient();runtime,g=guarded(client,max_http_attempts=2)
    def call(payload,prompt,schema,**kwargs):
        client.pending=(payload,prompt,schema,kwargs)
        return runtime.request(payload,'rules',prompt,schema,review=kwargs.get('review',False))
    processor.model.request=call
    result=process_turn(processor,state,texts['addition'],budget=RecoveryBudget(5),request_plan_verified=True)
    assert result.input_rejected and not result.request_verified, result.reviews
    assert result.state.model_dump(mode='json')==original and state.model_dump(mode='json')==original
    assert result.state.cells[key].value==criteria and len(client.calls)==2
    assert g.snapshot()['blocked_reason']=='http_attempt_limit'
    # A fresh, explicitly authorized execution can complete the same request.
    runtime,g=guarded(client,max_http_attempts=20)
    retry=process_turn(processor,ProjectState.model_validate(original),texts['addition'],budget=RecoveryBudget(5),request_plan_verified=True)
    assert retry.request_verified and not retry.input_rejected, retry.reviews
    assert retry.state.cells[key].value==criteria+[added]
