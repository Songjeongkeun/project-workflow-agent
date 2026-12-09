"""전송 오류 복구는 실제 Gemini SDK 대신 결정적인 모의 HTTP 응답으로 검증한다."""
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from types import SimpleNamespace as NS
from unittest.mock import patch
import json
import sys

import pytest

from core.model_runtime import ModelError, RecoveryBudget, RetryBackoff, run_model_stage
from providers.gemini.runtime import GeminiRuntime, GeminiSettings, _new_client
from providers.gemini.recovery import api_error_diagnostics
from tests.test_gemini_runtime import Client, Result, response


def api_error(code=503, *, header=None, delay=None, status='UNAVAILABLE', message='This model is currently experiencing high demand.', reason=None):
    exc = RuntimeError('raw server body not for logs')
    exc.code = code
    exc.status = status
    exc.message = message
    details = []
    if delay is not None:
        details.append({'@type': 'type.googleapis.com/google.rpc.RetryInfo', 'retryDelay': delay})
    if reason is not None:
        details.append({'@type': 'type.googleapis.com/google.rpc.ErrorInfo', 'reason': reason,
                        'metadata': {'private_data': 'PRIVATE-USER-DATA'}})
    exc.details = {'error': {'code': code, 'status': status, 'message': message, 'details': details}}
    exc.response = NS(headers={'Retry-After': header} if header is not None else {})
    return exc


def stage(client, *, budget=None, reserve=None, events=None, payload=None, model='gemini-future-flash', level='HIGH'):
    events = [] if events is None else events
    runtime = GeminiRuntime(GeminiSettings(model, level), client=client)
    trace = lambda k, v: events.append((k, v))
    return run_model_stage(lambda p: runtime.request(p, '업무 규칙', '작업', Result, trace=trace),
                           {} if payload is None else payload, Result, 'arbitrary_stage',
                           budget=budget, retry_reserve=reserve, trace=trace)


@pytest.mark.parametrize('code', [408, 429, 500, 502, 503, 504])
def test_transient_retry_waits_once_and_preserves_request_configuration(code):
    client = Client(api_error(code), response())
    events = []
    budget = RecoveryBudget(5)
    with patch('core.model_runtime.sleep') as sleep:
        result = stage(client, budget=budget, events=events)
    assert result.value == 1 and len(client.calls) == 2 and budget.remaining == 5 and budget.transport_remaining == 3
    sleep.assert_called_once()
    assert 15 <= sleep.call_args.args[0] <= 30
    assert client.calls[0]['model'] == client.calls[1]['model'] == 'gemini-future-flash'
    assert client.calls[0] == client.calls[1]
    assert [k for k, _ in events].count('model_retry_backoff') == 1
    assert [k for k, _ in events].count('token_usage') == 1
    assert [k for k, _ in events].count('gemini_api_error') == 1
    assert [k for k, _ in events].index('model_retry_backoff') < [k for k, _ in events].index('model_stage_success')


@pytest.mark.parametrize('code', [429, 503])
def test_repeated_transport_error_stops_at_stage_transport_limit(code):
    client = Client(api_error(code), api_error(code), api_error(code), response())
    budget = RecoveryBudget(5)
    events = []
    with patch('core.model_runtime.sleep') as sleep, pytest.raises(ModelError):
        stage(client, budget=budget, events=events)
    assert sleep.call_count == 2
    assert len(client.calls) == 3 and budget.remaining == 5 and budget.transport_remaining == 2
    assert any(k == 'model_transport_exhausted' for k, _ in events)
    assert all(c == client.calls[0] for c in client.calls)
    assert not any(k == 'token_usage' for k, _ in events)


@pytest.mark.parametrize('code', [400, 401, 403, 404, 422])
def test_nontransient_never_waits_or_retries_even_with_server_hint(code):
    client = Client(api_error(code, header='30'), response())
    budget = RecoveryBudget(5)
    with patch('core.model_runtime.sleep') as sleep, pytest.raises(ModelError):
        stage(client, budget=budget)
    sleep.assert_not_called()
    assert len(client.calls) == 1 and budget.remaining == 5


@pytest.mark.parametrize('remaining,reserve', [(0, 0), (1, 1), (3, 3)])
def test_exhausted_transport_budget_prevents_sleep_and_http_call(remaining, reserve):
    budget = RecoveryBudget(remaining, transport_remaining=0)
    client = Client(api_error(), response())
    with patch('core.model_runtime.sleep') as sleep, pytest.raises(ModelError):
        stage(client, budget=budget, reserve=lambda: reserve)
    assert len(client.calls) == 1 and budget.remaining == remaining
    sleep.assert_not_called()


@pytest.mark.parametrize('header,delay,expected', [('15', None, 15), (None, '18.5s', 18.5), ('20', '25s', 25), ('60', '2s', 60)])
def test_server_retry_after_is_a_minimum_delay(header, delay, expected):
    client = Client(api_error(header=header, delay=delay), response())
    with patch('core.model_runtime.sleep') as sleep, patch('core.model_runtime.uniform', side_effect=lambda lo, hi: lo):
        assert stage(client).value == 1
    sleep.assert_called_once_with(expected)


@pytest.mark.parametrize('header,delay', [('61', None), (None, '120s'), ('3', '90.1s')])
def test_long_server_retry_after_defers_without_spending_budget(header, delay):
    client = Client(api_error(header=header, delay=delay), response())
    budget = RecoveryBudget(5)
    events = []
    with patch('core.model_runtime.sleep') as sleep, pytest.raises(ModelError):
        stage(client, budget=budget, events=events)
    sleep.assert_not_called()
    assert len(client.calls) == 1 and budget.remaining == 5
    assert any(k == 'model_retry_deferred' and v['retry_after_seconds'] > 60 for k, v in events)


@pytest.mark.parametrize('header,delay', [('NaN', 'infs'), ('-1', '-1s'), ('nonsense', 'oops'), ('Infinity', '1e100s'), (True, {}), (None, '999999999999999999999999999999999999999s')])
def test_bad_retry_hints_do_not_mask_error_or_produce_invalid_sleep(header, delay):
    client = Client(api_error(header=header, delay=delay), response())
    with patch('core.model_runtime.sleep') as sleep:
        assert stage(client).value == 1
    assert 15 <= sleep.call_args.args[0] <= 30


def test_retry_after_http_date():
    date = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=30), usegmt=True)
    diagnostics = api_error_diagnostics(api_error(header=date), 503, 'server_transient')
    assert 28 < diagnostics['retry_after_seconds'] <= 30


def test_mixed_transient_kinds_use_exponential_backoff_within_same_budget():
    client = Client(api_error(), TimeoutError('private endpoint'), response())
    budget = RecoveryBudget(5)
    with patch('core.model_runtime.sleep') as sleep, patch('core.model_runtime.uniform', side_effect=lambda lo, hi: lo):
        assert stage(client, budget=budget).value == 1
    assert [c.args[0] for c in sleep.call_args_list] == [15, 30]
    assert len(client.calls) == 3 and budget.remaining == 5 and budget.transport_remaining == 2


def test_exponential_delay_cap():
    policy = RetryBackoff(10, 60)
    with patch('core.model_runtime.uniform', side_effect=lambda lo, hi: hi):
        assert [policy.delay(i) for i in range(1, 7)] == [10, 20, 40, 60, 60, 60]


def test_transport_then_schema_failure_does_not_inherit_transport_sleep():
    client = Client(api_error(), response('{}'), response())
    with patch('core.model_runtime.sleep') as sleep:
        assert stage(client).value == 1
    sleep.assert_called_once()
    assert len(client.calls) == 3


def test_legacy_provider_retry_policy_unchanged():
    calls = []
    def model(payload):
        calls.append(payload)
        if len(calls) == 1:
            raise ModelError('legacy server error', kind='server_transient')
        return Result(value=1)
    with patch('core.model_runtime.sleep') as sleep:
        assert run_model_stage(model, {}, Result, 'legacy').value == 1
    sleep.assert_not_called()
    assert len(calls) == 2


def test_diagnostics_record_real_request_sizes_and_safe_server_fields_only():
    client = Client(api_error(header='13', delay='15s', reason='MODEL_OVERLOADED',
                            message='This model is currently experiencing high demand. PRIVATE-USER-DATA APIKEY-SECRET'))
    events = []
    payload = {'source_text': 'PRIVATE-USER-DATA 한글', 'source_segments': [{'text': '한글'}]}
    runtime = GeminiRuntime(client=client)
    with pytest.raises(ModelError) as err:
        runtime.request(payload, '업무 규칙', '작업', Result, trace=lambda k,v:events.append((k,v)))
    assert err.value.kind == 'server_transient'
    request = next(v for k,v in events if k=='gemini_request')
    api = next(v for k,v in events if k=='gemini_api_error')
    actual = client.calls[0]
    system = actual['config']['system_instruction']
    contents = actual['contents']
    assert request['text_utf8_bytes'] == len(system.encode()) + len(contents.encode())
    assert request['system_chars'] == len(system) and request['input_data_chars'] == len(contents)
    assert request['source_chars'] == len(payload['source_text']) and request['source_segment_count'] == 1
    assert request['schema_chars'] > 0 and request['sdk_http_attempts'] == 1
    assert api['http_status'] == 503 and api['provider_status'] == 'UNAVAILABLE'
    assert api['provider_error_category'] == 'high_demand'
    assert api['provider_error_reasons'] == ['MODEL_OVERLOADED']
    assert api['provider_detail_types'] == ['ErrorInfo', 'RetryInfo']
    assert api['retry_after_seconds'] == 15
    assert not {'temperature','top_p','top_k'} & actual['config'].keys()
    serialized = json.dumps(events, ensure_ascii=False) + str(err.value)
    assert 'PRIVATE-USER-DATA' not in serialized and 'APIKEY-SECRET' not in serialized
    assert not any(k == 'token_usage' for k, _ in events)


def test_unknown_provider_status_and_reason_do_not_leak_untrusted_text():
    exc = api_error(status='SENSITIVE_STATUS', reason='SENSITIVE_REASON', message='SENSITIVE_MESSAGE')
    data = api_error_diagnostics(exc, 503, 'server_transient')
    assert data['provider_status'] is None and data['provider_error_reasons'] == []
    assert 'SENSITIVE' not in json.dumps(data)


def test_sdk_constructor_keeps_one_http_attempt_without_changing_timeout(monkeypatch):
    captured = {}
    def make_client(**kw):
        captured.update(kw)
        return object()
    types = NS(HttpOptions=lambda **kw: NS(**kw), HttpRetryOptions=lambda **kw: NS(**kw))
    genai = NS(Client=make_client, types=types)
    monkeypatch.setitem(sys.modules, 'google', NS(genai=genai))
    monkeypatch.setitem(sys.modules, 'google.genai', genai)
    monkeypatch.setenv('GEMINI_API_KEY', 'fake-unit-test-key')
    _new_client()
    assert captured['http_options'].retry_options.attempts == 1
    assert captured['http_options'].timeout == 600000
    assert captured['vertexai'] is False


@pytest.mark.parametrize('remaining,reserve', [(0, 0), (1, 1), (3, 3)])
def test_transport_does_not_consume_reserved_semantic_budget(remaining, reserve):
    budget = RecoveryBudget(remaining)
    client = Client(api_error(), response())
    with patch('core.model_runtime.sleep'):
        assert stage(client, budget=budget, reserve=lambda: reserve).value == 1
    assert budget.remaining == remaining and budget.transport_remaining == 3
    assert client.calls[0] == client.calls[1]


def test_transport_budget_shared_across_distinct_stages():
    budget = RecoveryBudget(5)
    with patch('core.model_runtime.sleep') as sleep:
        for _ in range(2):
            client = Client(api_error(), api_error(), response())
            assert stage(client, budget=budget).value == 1
            assert len(client.calls) == 3
        client = Client(api_error(), response())
        with pytest.raises(ModelError) as err:
            stage(client, budget=budget)
    assert err.value.kind == 'server_transient'
    assert len(client.calls) == 1 and budget.transport_remaining == 0 and budget.remaining == 5
    assert sleep.call_count == 4


def test_transport_retry_preserves_semantic_repair_request_and_does_not_restart_adapter():
    budget = RecoveryBudget(1)
    client = Client(response('{"value":0}'), api_error(), response())
    runtime = GeminiRuntime(GeminiSettings(thinking_level=None), client=client)
    calls = []
    payload = {'source_text':'독립 요구사항', 'source_segments':[{'index':0,'text':'독립 요구사항'}]}
    def invoke(p):
        calls.append(p)
        return runtime.request(p, 's', 't', Result)
    with patch('core.model_runtime.sleep') as sleep:
        result = run_model_stage(invoke, payload, Result, 'semantic', budget=budget,
                                 check=lambda r: ['invalid_value'] if r.value == 0 else [])
    assert result.value == 1 and budget.remaining == 0 and budget.transport_remaining == 3
    assert len(calls) == 2 and len(client.calls) == 3
    assert client.calls[1] == client.calls[2] and client.calls[0] != client.calls[1]
    assert 'recovery_feedback' not in payload and 'recovery_feedback' in calls[1]
    assert all('thinking_config' not in c['config'] for c in client.calls)
    sleep.assert_called_once()


def test_only_failed_http_call_is_replayed_inside_multi_call_adapter():
    budget = RecoveryBudget()
    client = Client(response(), api_error(), response())
    runtime = GeminiRuntime(client=client)
    invocations = []
    def invoke(p):
        invocations.append(p)
        runtime.request(p, 's', 'first', Result)
        return runtime.request(p, 's', 'second', Result)
    with patch('core.model_runtime.sleep'):
        assert run_model_stage(invoke, {}, Result, 'compound', budget=budget).value == 1
    assert len(invocations) == 1 and len(client.calls) == 3
    assert client.calls[0] != client.calls[1] == client.calls[2]
    assert budget.remaining == 5 and budget.transport_remaining == 3


@pytest.mark.parametrize('reason,message', [('BILLING_DISABLED','Resource exhausted'),
    ('BILLING_NOT_ACTIVE','Request rejected'), (None,'Daily quota exhausted')])
def test_permanent_daily_quota_or_billing_error_does_not_retry(reason, message):
    client = Client(api_error(429, reason=reason, message=message), response())
    budget = RecoveryBudget()
    with patch('core.model_runtime.sleep') as sleep, pytest.raises(ModelError) as err:
        stage(client, budget=budget)
    assert err.value.kind == 'quota_exhausted'
    assert len(client.calls) == 1 and budget.remaining == 5 and budget.transport_remaining == 4
    sleep.assert_not_called()


def test_transport_scope_does_not_leak_after_failed_stage():
    from core.model_runtime import current_transport_scope, current_recovery_budget
    client = Client(api_error(), api_error(), api_error())
    with patch('core.model_runtime.sleep'), pytest.raises(ModelError):
        stage(client)
    assert current_transport_scope() is None and current_recovery_budget() is None
