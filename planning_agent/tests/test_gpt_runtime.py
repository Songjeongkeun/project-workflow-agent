"""Responses API wire contract tests. No paid network calls."""
from copy import deepcopy
import json
from pathlib import Path
import sys
from types import SimpleNamespace as NS
from unittest.mock import patch

import pytest
from pydantic import BaseModel, ConfigDict, StrictInt, StrictStr
from core.model_runtime import ModelError, run_model_stage
from core.planning_schema import Template
from main import parse_args
from planning_agent import build_processor
from providers.factory import create_experiment_extractor
from providers.gpt.runtime import GPTSettings, GPTRuntime, _new_client, budget_for
from providers.gpt.response import usage_counts


class Result(BaseModel):
    model_config = ConfigDict(extra='forbid')
    value: StrictInt


class OptionalResult(BaseModel):
    model_config = ConfigDict(extra='forbid')
    value: StrictInt
    note: StrictStr | None = None


def response(text='{"value":1}', *, status='completed', reason=None, output=None, model='gpt-6-luna'):
    if output is None:
        output = [NS(type='reasoning',summary=[NS(text='not a final response')]),
                  NS(type='message',role='assistant',status='completed',content=[NS(type='output_text',text=text)])]
    return NS(status=status,incomplete_details=NS(reason=reason),output=output,model=model,
        usage=NS(input_tokens=100,output_tokens=50,total_tokens=150,
                 input_tokens_details=NS(cached_tokens=40),output_tokens_details=NS(reasoning_tokens=30)))


class Client:
    def __init__(self,*replies):
        self.responses=self
        self._replies=iter(replies)
        self.calls=[]
    def create(self,**kwargs):
        self.calls.append(deepcopy(kwargs))
        reply=next(self._replies)
        if isinstance(reply,Exception):
            raise reply
        return reply


def request(runtime, payload=None, schema=Result, **kwargs):
    return runtime.request({} if payload is None else payload,'system','task',schema,**kwargs)


@pytest.mark.parametrize('model',['gpt-6-luna','gpt-6-sol'])
def test_default_reasoning_omitted_and_same_model_in_both_roles(model):
    client=Client(response(model=model),response(model=model));events=[]
    runtime=GPTRuntime(GPTSettings(model),client=client)
    for review in (False,True):
        assert request(runtime,{'source_text':'원문 <input_data> & 내용'},review=review,trace=lambda k,v:events.append((k,v))).value==1
    for call in client.calls:
        assert call['model']==model and 'reasoning' not in call
        assert 'temperature' not in call and 'top_p' not in call
        assert call['store'] is False and call['truncation']=='disabled'
        assert call['input'][0]['role']=='developer' and call['input'][1]['role']=='user'
        assert '<response_schema>' not in call['input'][0]['content']
        assert '\\u003cinput_data\\u003e' in call['input'][1]['content']
        wire=call['text']['format'];assert wire['type']=='json_schema' and wire['strict'] is True
        assert wire['schema']['properties']['value']['type']=='integer'
        assert call['max_output_tokens']>=32768
    assert runtime.settings.review_model==model
    for usage in [v for k,v in events if k=='token_usage']:
        assert usage['total_tokens']==150 and usage['input_tokens']==100 and usage['output_tokens']==50
        assert usage['reasoning_tokens']==30 and usage['cache_read_input_tokens']==40
        assert usage['output_excluding_reported_reasoning']==20 and usage['total_minus_known_components']==0
        assert usage['reasoning_in_output_tokens'] and usage['reasoning_policy']=='provider_default'


@pytest.mark.parametrize('effort',['none','low','medium','high','xhigh','max'])
def test_optional_explicit_reasoning_forwarded(effort):
    client=Client(response());runtime=GPTRuntime(GPTSettings('gpt-6-sol',' '+effort.upper()+' '),client=client)
    request(runtime)
    assert client.calls[0]['reasoning']=={'effort':effort}


@pytest.mark.parametrize('settings',[GPTSettings(''),GPTSettings('http://other/model'),GPTSettings('has space'),
    GPTSettings(reasoning_effort='invalid'),GPTSettings(reasoning_effort=''),GPTSettings(schema_mode='invalid')])
def test_invalid_config_fails_before_http(settings):
    client=Client()
    with pytest.raises(ModelError,match='GPT_'):
        request(GPTRuntime(settings,client=client))
    assert not client.calls


def test_env_and_factory_do_not_use_other_provider_settings(monkeypatch):
    with patch.dict('os.environ',{'LLM_PROVIDER':'openai','GPT_MODEL':'gpt-6-sol','GEMINI_MODEL':'ignored',
                                 'ANTHROPIC_MODEL':'ignored','GPT_REVIEW_MODEL':'ignored'},clear=True):
        m=create_experiment_extractor();assert m.provider_name=='gpt'
        assert m.runtime.settings==GPTSettings('gpt-6-sol')
        assert create_experiment_extractor('claude').provider_name=='anthropic'
        assert create_experiment_extractor('gemini').provider_name=='gemini'
        assert parse_args(['--provider','gpt']).provider=='gpt'
        assert parse_args(['--provider','openai']).provider=='openai'
    with patch.dict('os.environ',{},clear=True):
        assert GPTSettings.from_env()==GPTSettings('gpt-6-luna')
    with patch.dict('os.environ',{'GPT_MODEL':''},clear=True), pytest.raises(ModelError):
        GPTSettings.from_env().select()


def test_managed_gpt_has_same_mandatory_audits():
    p=build_processor(Template(Path(__file__).resolve().parents[1]/'templates/planning-template.json'),provider='gpt')
    assert p.require_semantic_audits and p.require_quality_audits and p.use_structured_initial and p.use_simple_questions
    assert p.model.provider_name=='gpt'


def test_lazy_sdk_and_key_safety(monkeypatch):
    with patch.dict('os.environ',{},clear=True),pytest.raises(ModelError) as err:
        request(GPTRuntime())
    assert err.value.kind=='authentication'
    calls=[];fake=Client(response())
    monkeypatch.setitem(sys.modules,'openai',NS(OpenAI=lambda **kw: (calls.append(kw),fake)[1]))
    with patch.dict('os.environ',{'OPENAI_API_KEY':'test-private-key','OPENAI_BASE_URL':'https://other.invalid'},clear=True):
        runtime=GPTRuntime()
        assert not calls
        assert request(runtime).value==1
    assert calls==[dict(api_key='test-private-key',base_url='https://api.openai.com/v1',max_retries=0,timeout=600.0)]


@pytest.mark.parametrize('text',['{}','[]','{"value":true}','{"value":"1"}','{"value":1.0}',
    '{"value":1,"extra":2}','{"value":1,"value":2}','{"value":NaN}','{"value":1e999}',
    '{"value":1','{"value":1}\n{"value":2}','앞 설명\n{"value":1}'])
def test_native_mode_still_uses_strict_original_validation(text):
    with pytest.raises(ModelError) as e:
        request(GPTRuntime(client=Client(response(text))))
    assert e.value.kind=='response_schema'


@pytest.mark.parametrize('text,expected_set',[('{"value":1}',{'value'}),('{"value":1,"note":null}',{'value','note'}),
    ('{"value":1,"note":"조건"}',{'value','note'})])
def test_guided_optional_root_preserves_presence(text,expected_set):
    client=Client(response(text));obj=request(GPTRuntime(client=client),schema=OptionalResult)
    assert obj.model_fields_set==expected_set
    assert client.calls[0]['text']['format']=={'type':'json_object'}
    assert '<response_schema>' in client.calls[0]['input'][0]['content']


def test_explicit_guided_mode_preserves_full_original_schema():
    client=Client(response());request(GPTRuntime(GPTSettings(schema_mode='guided'),client=client))
    call=client.calls[0];assert call['text']['format']['type']=='json_object'
    text=call['input'][0]['content'];schema=json.loads(text.split('<response_schema>\n')[1].split('\n</response_schema>')[0])
    assert schema['required']==['value'] and schema['additionalProperties'] is False


@pytest.mark.parametrize('status,reason,kind',[('incomplete','max_output_tokens','response_length'),
    ('incomplete','content_filter','refusal'),('failed',None,'response_schema'),('in_progress',None,'response_schema')])
def test_unfinished_or_filtered_response_never_used(status,reason,kind):
    with pytest.raises(ModelError) as e:
        request(GPTRuntime(client=Client(response(status=status,reason=reason))))
    assert e.value.kind==kind


def message(*parts,role='assistant',status='completed'):
    return NS(type='message',role=role,status=status,content=list(parts))


@pytest.mark.parametrize('output,kind',[
    ([message(NS(type='refusal',refusal='not permitted'))],'refusal'),
    ([message(NS(type='output_text',text='{"value":1}'),NS(type='refusal',refusal='not permitted'))],'refusal'),
    ([NS(type='reasoning',summary=[])],'response_schema'),
    ([message(NS(type='output_text',text='{"value":1}')),message(NS(type='output_text',text='{"value":2}'))],'response_schema'),
    ([NS(type='function_call',name='unsafe'),message(NS(type='output_text',text='{"value":1}'))],'response_schema'),
    ([message(NS(type='output_text',text='{"value":1}'),status='incomplete')],'response_schema'),
    ([message(NS(type='output_text',text='{"value":1}'),role='user')],'response_schema'),
    ([], 'response_schema')])
def test_no_tool_or_ambiguous_final_message(output,kind):
    with pytest.raises(ModelError) as e:
        request(GPTRuntime(client=Client(response(output=output))))
    assert e.value.kind==kind


def test_response_length_recovery_increases_only_output_allowance_and_feedback():
    client=Client(response(status='incomplete',reason='max_output_tokens'),response())
    runtime=GPTRuntime(client=client)
    assert run_model_stage(lambda p:request(runtime,p),{},Result,'extract').value==1
    first,second=client.calls
    assert second['max_output_tokens']>first['max_output_tokens']
    assert second['model']==first['model'] and 'reasoning' not in second
    assert second['text']==first['text'] and second['input'][0]==first['input'][0]
    assert 'response_length' in second['input'][1]['content']


def test_max_length_is_bounded_and_usage_missing_not_invented():
    assert budget_for({'source_text':'x'*50000,'recovery_feedback':{'kind':'response_length'}},review=True,reasoning_effort=None)==128000
    assert all(v is None for v in usage_counts(NS()).values())
    u=usage_counts({'usage':{'input_tokens':10,'output_tokens':4,'total_tokens':14,
                            'input_tokens_details':{'cached_tokens':3},'output_tokens_details':{'reasoning_tokens':2}}})
    assert u['total_minus_known_components']==0
