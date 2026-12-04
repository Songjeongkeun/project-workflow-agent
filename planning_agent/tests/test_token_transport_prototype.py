# 토큰 절감 후보의 전송 변경이 내용·검증·모델별 오류 분리에 미치는 영향을 확인한다.
from copy import deepcopy
from unittest.mock import patch
import pytest
from core.claude_runtime import ClaudeSettings, output_budget, OUTPUT_LIMIT
from core.model_runtime import RecoveryBudget, ModelError, run_model_stage
from tests.test_claude_runtime import runtime_for, Result, good, StatusError
from tests.test_stage2_slot_extraction import decode_claude_payload

@pytest.mark.parametrize('native', [True, False])
def test_cache_changes_only_system_block_metadata(native):
    captured=[]
    transform=(lambda schema:schema) if native else (lambda schema:None)
    def handler(**kw):
        captured.append(deepcopy(kw));return good()
    plain=runtime_for(handler,settings=ClaudeSettings(prompt_cache_enabled=False),transform=transform)
    cached=runtime_for(handler,settings=ClaudeSettings(prompt_cache_enabled=True),transform=transform)
    payload={'source_text':'직원은 자기 신청만 조회한다.','value':{'limit':60,'enabled':False}}
    baseline=deepcopy(payload)
    a=plain.request(payload,'원문과 권한을 보존한다.','조회 작업을 해석한다.',Result)
    b=cached.request(payload,'원문과 권한을 보존한다.','조회 작업을 해석한다.',Result)
    assert a==b and payload==baseline
    left,right=captured
    assert right['system']==[{'type':'text','text':left['system'],'cache_control':{'type':'ephemeral'}}]
    assert left['messages']==right['messages']
    assert left.get('output_config')==right.get('output_config')
    assert decode_claude_payload(left)==decode_claude_payload(right)==payload


def test_schema_rejection_remains_scoped_to_turn_and_model():
    calls=[]
    def handler(**kw):
        calls.append(kw)
        if 'output_config' in kw:raise StatusError(400,'invalid_request_error','Schema is too complex for compilation.')
        return good()
    r=runtime_for(handler)
    def turn():
        budget=RecoveryBudget(1)
        value=run_model_stage(lambda p:r.request(p,'system','task',Result),{},Result,'transport',budget=budget)
        return value,budget
    assert turn()[0].count==1
    first=len(calls)
    _,next_budget=turn()
    assert first==2 and len(calls)==4 and next_budget.remaining==0
    assert 'output_config' in calls[-2]
    assert 'output_config' not in calls[-1]
    r.settings=ClaudeSettings('claude-other-model',r.settings.review_model)
    assert turn()[0].count==1 and len(calls)==6
    assert 'output_config' in calls[-2]


@pytest.mark.parametrize('status', [401,403,500])
def test_other_failures_do_not_poison_schema_cache(status):
    calls=[]
    def handler(**kw):
        calls.append(kw);raise StatusError(status,'authentication_error' if status<500 else 'api_error','request failed')
    r=runtime_for(handler)
    for _ in range(2):
        with pytest.raises(ModelError):r.request({},'system','task',Result)
    assert len(calls)==2 and all('output_config' in c for c in calls)


def test_extraction_headroom_preserves_review_budget_and_hard_cap():
    assert output_budget({'source_text':'짧은 입력'},review=False)==8192
    assert output_budget({'source_text':'짧은 입력','extraction_part':'all'},review=False)==16384
    assert output_budget({'source_text':'짧은 입력','extraction_part':'all'},review=True)==8192
    assert output_budget({'source_text':'가'*200000,'extraction_part':'all'},review=False)==OUTPUT_LIMIT


def test_cache_option_defaults_off_and_can_be_enabled_without_model_changes():
    with patch.dict('os.environ',{},clear=True):assert not ClaudeSettings.from_env().prompt_cache_enabled
    with patch.dict('os.environ',{'ANTHROPIC_PROMPT_CACHE':'1','ANTHROPIC_MODEL':'claude-one','ANTHROPIC_REVIEW_MODEL':'claude-one'},clear=True):settings=ClaudeSettings.from_env()
    assert settings.prompt_cache_enabled and settings.model==settings.review_model=='claude-one'
