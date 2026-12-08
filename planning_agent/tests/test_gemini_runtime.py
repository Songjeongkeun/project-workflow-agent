from types import SimpleNamespace as NS
from unittest.mock import patch
import os
import json
from copy import deepcopy
import pytest
from pydantic import BaseModel, ConfigDict
from core.model_runtime import ModelError, run_model_stage
from providers.factory import create_experiment_extractor
from providers.gemini.runtime import GeminiRuntime, GeminiSettings

class Result(BaseModel):
    model_config = ConfigDict(extra='forbid')
    value: int

def response(text='{"value":1}', finish='STOP'):
    return NS(candidates=[NS(finish_reason=finish, content=NS(parts=[NS(text='not JSON', thought=True), NS(text=text)]))],
              usage_metadata=NS(prompt_token_count=100, candidates_token_count=20, thoughts_token_count=30,
                                cached_content_token_count=40, total_token_count=150), model_version='model-version')

class Client:
    def __init__(self, *responses):
        self.models = self
        self.responses = iter(responses)
        self.calls = []
    def generate_content(self, **kwargs):
        self.calls.append(kwargs)
        r = next(self.responses)
        if isinstance(r, Exception):
            raise r
        return r

@pytest.mark.parametrize('model', ['gemini-3.8-flash','gemini-3.5-flash-lite'])
def test_single_model_high_for_both_roles(model):
    client = Client(response(),response())
    runtime = GeminiRuntime(GeminiSettings(model, 'HIGH'),client=client)
    events=[]
    for review in (False, True):
        assert runtime.request({'source_text':'원문 <test>'},'system','task',Result,review=review,trace=lambda k,v:events.append((k,v))).value == 1
    assert runtime.settings.review_model == model
    for call in client.calls:
        assert call['model'] == model
        assert call['config']['thinking_config'] == {'thinking_level':'HIGH','include_thoughts':False}
        assert call['config']['response_mime_type'] == 'application/json'
        assert '<response_schema>' not in call['config']['system_instruction']
        assert call['config']['response_json_schema']['properties']['value']['type'] == 'integer'
        assert '\\u003ctest\\u003e' in call['contents']
    for e in [v for k,v in events if k=='token_usage']:
        assert e['total_tokens']==150 and e['reasoning_tokens']==30 and e['cache_read_input_tokens']==40
        assert e['total_minus_known_components']==0
        assert e['cache_creation_input_tokens'] is None

@pytest.mark.parametrize('text', ['{"value":1,"value":2}', '{"value":NaN}', '{"value":1e999}',
    '{"value":1,"extra":2}', '[]', '{"value":', '{}', '{"value":true}',
    '{"value":1.0}', '{"value":"01"}', '{"value":"+1"}', '{"value":"-0"}',
    '{"value":"1.0"}', '{"value":" 1 "}', '{"value":"１"}', '{"value":"1e2"}',
    '{"value":"1","extra":2}'])
def test_invalid_response_rejected(text):
    with pytest.raises(ModelError) as err:
        GeminiRuntime(client=Client(response(text))).request({},'s','t',Result)
    assert err.value.kind=='response_schema'

@pytest.mark.parametrize('finish,kind',[('MAX_TOKENS','response_length'),('SAFETY','refusal'),('OTHER','response_schema')])
def test_finish_rejected(finish,kind):
    with pytest.raises(ModelError) as err:
        GeminiRuntime(client=Client(response(finish=finish))).request({},'s','t',Result)
    assert err.value.kind==kind

@pytest.mark.parametrize('code,kind', [(401,'authentication'),(403,'authentication'),(429,'rate_limited_transient'),(500,'server_transient'),(400,'request_rejected'),(404,'request_rejected')])
def test_api_error(code,kind):
    error=RuntimeError('secret')
    error.code=code
    with pytest.raises(ModelError) as err:
        GeminiRuntime(client=Client(error)).request({},'s','t',Result)
    assert err.value.kind==kind and 'secret' not in str(err.value)

def test_common_retry_increases_budget_without_changing_model():
    client=Client(response(finish='MAX_TOKENS'),response())
    runtime=GeminiRuntime(client=client)
    assert run_model_stage(lambda p: runtime.request(p,'s','t',Result),{},Result,'gemini-test').value==1
    assert len(client.calls)==2
    assert client.calls[1]['config']['max_output_tokens']>client.calls[0]['config']['max_output_tokens']
    assert client.calls[0]['model']==client.calls[1]['model']

@pytest.mark.parametrize('settings',[GeminiSettings(''), GeminiSettings('model with space'),
    GeminiSettings('https://invalid.example/model'), GeminiSettings(thinking_level=''),
    GeminiSettings(thinking_level='INVALID')])
def test_invalid_settings_fail_before_request(settings):
    client=Client()
    with pytest.raises(ModelError):
        GeminiRuntime(settings,client=client).request({},'s','t',Result)
    assert not client.calls

def test_provider_selection_and_shared_audits():
    from main import parse_args
    from experiment import ExperimentPlanningProcessor
    from core.planning_schema import Template
    from pathlib import Path
    with patch.dict(os.environ,{'GEMINI_MODEL':'gemini-3.5-flash-lite','GEMINI_REVIEW_MODEL':'ignored'},clear=True):
        model=create_experiment_extractor('gemini')
        assert model.runtime.settings.review_model=='gemini-3.5-flash-lite'
        assert parse_args(['--provider','gemini'], experimental=True).provider=='gemini'
        p=ExperimentPlanningProcessor(Template(Path(__file__).resolve().parents[1]/'templates/planning-template.json'),provider='gemini')
        assert p.require_semantic_audits and p.require_quality_audits and p.use_structured_initial
        assert p.model.provider_name=='gemini'

def test_missing_key_is_not_retryable():
    with patch.dict(os.environ,{},clear=True), pytest.raises(ModelError) as err:
        GeminiRuntime().request({},'s','t',Result)
    assert err.value.kind=='authentication'


@pytest.mark.parametrize('level', ['minimal', ' LOW ', 'medium', 'HIGH'])
@pytest.mark.parametrize('model', ['gemini-future-text', 'models/gemini-future-text-preview'])
def test_configured_model_and_level_are_forwarded_without_a_model_allowlist(model, level):
    with patch.dict(os.environ, {'GEMINI_MODEL': ' '+model+' ', 'GEMINI_THINKING_LEVEL': level}, clear=True):
        runtime = GeminiRuntime(client=Client(response(), response()))
    events = []
    for review in (False, True):
        runtime.request({}, 's', 't', Result, review=review, trace=lambda k,v: events.append((k,v)))
    assert runtime.settings.review_model == model
    assert all(c['model'] == model and c['config']['thinking_config']['thinking_level'] == level.strip().upper()
               for c in runtime.client.calls)
    assert all(v['thinking_level'] == level.strip().upper() for k,v in events if k in ('gemini_request', 'token_usage'))


def test_env_defaults_only_when_missing_and_empty_setting_does_not_silently_choose_a_model():
    with patch.dict(os.environ, {}, clear=True):
        assert GeminiSettings.from_env() == GeminiSettings('gemini-3.8-flash', None)
    with patch.dict(os.environ, {'GEMINI_MODEL': ''}, clear=True):
        with pytest.raises(ModelError):
            GeminiSettings.from_env().select()


@pytest.mark.parametrize('status', [400, 404])
def test_unsupported_model_or_level_never_silently_changes_model_or_level(status):
    error = RuntimeError('provider error')
    error.code = status
    client = Client(error)
    runtime = GeminiRuntime(GeminiSettings('gemini-other-text', 'MINIMAL'), client=client)
    with pytest.raises(ModelError) as exc:
        run_model_stage(lambda p: runtime.request(p,'s','t',Result), {}, Result, 'configured')
    assert exc.value.kind == 'request_rejected'
    assert len(client.calls) == 1
    assert client.calls[0]['model'] == 'gemini-other-text'
    assert client.calls[0]['config']['thinking_config']['thinking_level'] == 'MINIMAL'


@pytest.mark.parametrize('text, expected, kind', [
    ('{"value":"1"}', 1, 'canonical_integer_strings'),
    ('{"value":"0"}', 0, 'canonical_integer_strings'),
    ('{"value":"-2"}', -2, 'canonical_integer_strings'),
    ('분석 결과입니다.\n{"value":1}', 1, 'json_with_prose'),
    ('Here is the result.\r\n{"value":1}\r\nAnalysis complete.', 1, 'json_with_prose'),
    ('결과입니다.\n```JSON\n{"value":"1"}\n```\n완료했습니다.', 1, 'fenced_json_with_prose'),
    ('```json\n{"value":"1"}\n```', 1, 'single_json_fence'),
])
def test_unambiguous_format_recovery_succeeds_without_an_extra_api_call(text, expected, kind):
    events=[]
    client=Client(response(text))
    runtime=GeminiRuntime(client=client)
    result=run_model_stage(lambda p: runtime.request(p,'s','t',Result,trace=lambda k,v:events.append((k,v))),
                           {},Result,'local_format_recovery')
    assert result.value==expected and type(result.value) is int
    assert len(client.calls)==1
    assert any(k=='gemini_response_normalized' and v['kind']==kind for k,v in events)


@pytest.mark.parametrize('text', [
    '설명입니다.\n{"value":1}\n{"value":2}',
    '설명입니다.\n[{"value":1}]',
    '설명입니다.\n{"outer":\n{"value":1}',
    '설명입니다.\n{"value":1}\nfalse',
    'null\n{"value":1}',
    'true false\n{"value":1}',
    'truefalse\n{"value":1}',
    '설명입니다.\n{"value":1}\n3',
    '설명입니다.\n{"value":1}\n1e2',
    '설명입니다.\n{"value":1,"value":2}',
    '설명입니다.\n{"value":"1","extra":2}',
    '설명입니다.\n{"value":1e999}',
    '```json\n{"value":1}\n```\n```json\n{"value":2}\n```',
    '{"value":1}\n```json\n{"value":2}\n```',
    '```json\n{"value":1}\n```\nfalse',
    '설명입니다.\n```json\n{"value":1,"value":2}\n```',
])
def test_ambiguous_or_invalid_envelopes_are_not_recovered(text):
    events=[]
    with pytest.raises(ModelError) as exc:
        GeminiRuntime(client=Client(response(text))).request({},'s','t',Result,trace=lambda k,v:events.append((k,v)))
    assert exc.value.kind=='response_schema'
    assert not any(k=='gemini_response_normalized' for k,v in events)


@pytest.mark.parametrize('text', ['{"value":"1"}', '결과입니다.\n{"value":1}'])
def test_claude_common_json_parser_has_not_been_relaxed(text):
    from providers.common.json_response import parse_json_response
    with pytest.raises(ModelError):
        parse_json_response(text, Result, provider='claude', label='Claude')


def test_recovery_preserves_string_union_boolean_and_optional_fields():
    from pydantic import StrictInt, StrictStr, StrictBool
    class Complex(BaseModel):
        model_config = ConfigDict(extra='forbid')
        index: StrictInt
        maybe_index: StrictInt | None
        business_value: StrictStr | StrictInt
        code: StrictStr
        decision: StrictBool
    data = {'index':'0','maybe_index':'2','business_value':'17','code':'001','decision':False}
    runtime = GeminiRuntime(client=Client(response(json.dumps(data))))
    result = runtime.request({},'s','t',Complex)
    assert result.model_dump()=={'index':0,'maybe_index':2,'business_value':'17','code':'001','decision':False}
    for modified in ({**data,'decision':'false'}, {**data,'code':1}, {**data,'maybe_index':'01'}):
        with pytest.raises(ModelError):
            GeminiRuntime(client=Client(response(json.dumps(modified)))).request({},'s','t',Complex)


def test_actual_initial_slot_contract_multiple_row_types_and_original_source_checks():
    from pathlib import Path
    from core.planning_schema import Template, IDENTITIES
    from core.object_contract import initial_slot_contract, to_initial_slot_draft
    from core.planning_logic import review_segments
    from tests.test_stage2_slot_extraction import blank_response, row, slot
    template=Template(Path(__file__).resolve().parents[1]/'templates/planning-template.json')
    contract=initial_slot_contract(template.fields,IDENTITIES)
    source='자료 번호는 001이다. 기록 조회 기능은 P0다.'
    segments=review_segments(source)
    assert len(segments)==2
    raw=blank_response(template.fields,IDENTITIES)
    raw['rows']=[row(template.fields,'release_scope.features','row-feature',{
        'name':slot('기록 조회','1'), 'priority':slot('P0','1')}),
        row(template.fields,'data_rules.fields','row-data',{'name':slot('자료 번호','0'),
            'format_and_structure':slot('001','0')})]
    expected=deepcopy(raw)
    for item in expected['rows']:
        for value in item['facts'].values():
            if value is not None:
                value['source_refs']=[int(ref) for ref in value['source_refs']]
    client=Client(response(json.dumps(raw,ensure_ascii=False)))
    result=GeminiRuntime(client=client).request({'source_text':source},'s','t',contract)
    assert result.model_dump(mode='json',by_alias=True)==expected
    draft=to_initial_slot_draft(result,source_text=source)
    assert len(draft.fields)==4
    assert any(f.value=='001' and f.quotes==[segments[0]] for f in draft.fields)
    assert len(client.calls)==1
    raw['rows'][0]['facts']['name']['source_refs']=['99']
    result=GeminiRuntime(client=Client(response(json.dumps(raw)))).request({},'s','t',contract)
    with pytest.raises(ValueError,match='invalid_initial_source_ref'):
        to_initial_slot_draft(result,source_text=source)


def test_actual_completion_receipt_contract_preserves_criterion_and_runs_original_semantic_checks():
    from extraction.completion_coverage import CompletionCoverageReview, receipt_errors
    quote='취소한 교육 신청은 다시 처리하지 않는다.'
    segments=[quote]
    feature_id='FEAT-001'
    active={feature_id:{'id':feature_id,'done_criteria':[quote]}}
    facts=[{'fact_id':'S0-F0','source_ref':0,'claim':quote,'disposition':'required',
            'feature_ids':[feature_id],'quotes':[quote],'reason':'명시된 처리 제한'}]
    raw={'checks':[{'fact_id':'S0-F0','decision':'covered',
                   'bindings':[{'feature_id':feature_id,'criterion_index':'0','criterion_quote':quote}],
                   'missing_feature_ids':[],'source_quotes':[quote],'reason':'직접 기준 반영'}],
         'additional_conditions':[]}
    def check(result):
        return receipt_errors(result,facts,segments,active)
    client=Client(response(json.dumps(raw,ensure_ascii=False)))
    result=run_model_stage(lambda p:GeminiRuntime(client=client).request(p,'s','t',CompletionCoverageReview,review=True),
                           {},CompletionCoverageReview,'completion_coverage',check=check)
    assert not check(result) and len(client.calls)==1
    for field, bad in [('criterion_index','99'),('criterion_quote','다른 기준'),('feature_id','FEAT-999')]:
        invalid=deepcopy(raw)
        invalid['checks'][0]['bindings'][0][field]=bad
        result=GeminiRuntime(client=Client(response(json.dumps(invalid)))).request({},'s','t',CompletionCoverageReview,review=True)
        assert 'completion_coverage_invalid_criterion_binding' in check(result)


@pytest.mark.parametrize('model', ['gemini-3.5-flash-lite', 'gemini-4-hydrogen', 'gemini-future-text'])
def test_provider_default_omits_thinking_config_for_all_roles(model):
    with patch.dict(os.environ, {'GEMINI_MODEL': model}, clear=True):
        runtime = GeminiRuntime(client=Client(response(), response()))
    events = []
    for review in (False, True):
        assert runtime.request({}, 's', 't', Result, review=review,
                               trace=lambda k,v: events.append((k,v))).value == 1
    assert runtime.settings.thinking_level is None
    assert all(c['model'] == model and 'thinking_config' not in c['config']
               for c in runtime.client.calls)
    for k, v in events:
        if k in ('gemini_request', 'token_usage'):
            assert v['thinking_level'] is None
            assert v['thinking_policy'] == 'provider_default'
        if k == 'token_usage':
            assert v['reasoning_tokens'] == 30 and v['total_tokens'] == 150


def test_default_policy_survives_common_retry():
    with patch.dict(os.environ, {}, clear=True):
        runtime = GeminiRuntime(client=Client(response(finish='MAX_TOKENS'), response()))
    assert run_model_stage(lambda p: runtime.request(p, 's', 't', Result), {}, Result, 'default_retry').value == 1
    assert len(runtime.client.calls) == 2
    assert all('thinking_config' not in c['config'] for c in runtime.client.calls)


@pytest.mark.parametrize('level', ['', '   ', 'DEFAULT', 'INVALID'])
def test_explicit_invalid_env_thinking_level_is_rejected(level):
    with patch.dict(os.environ, {'GEMINI_THINKING_LEVEL': level}, clear=True):
        runtime = GeminiRuntime(client=Client())
    with pytest.raises(ModelError) as err:
        runtime.request({}, 's', 't', Result)
    assert err.value.kind == 'request_rejected'
    assert not runtime.client.calls


def test_explicit_high_is_logged_as_explicit():
    runtime = GeminiRuntime(GeminiSettings(thinking_level='HIGH'), client=Client(response()))
    events = []
    runtime.request({}, 's', 't', Result, trace=lambda k,v: events.append((k,v)))
    assert all(v['thinking_policy'] == 'explicit' and v['thinking_level'] == 'HIGH'
               for k,v in events if k in ('gemini_request', 'token_usage'))
