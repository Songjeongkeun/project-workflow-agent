from providers.common.transport import OUTPUT_LIMIT, output_budget

def test_extraction_headroom_preserves_review_budget_and_hard_cap():
    assert output_budget({'source_text':'짧은 입력'},review=False)==8192
    assert output_budget({'source_text':'짧은 입력','extraction_part':'all'},review=False)==16384
    assert output_budget({'source_text':'짧은 입력','extraction_part':'all'},review=True)==8192
    assert output_budget({'source_text':'가'*200000,'extraction_part':'all'},review=False)==OUTPUT_LIMIT

from core.model_runtime import ModelError, RecoveryBudget, run_model_stage
from pydantic import BaseModel, ConfigDict, StrictInt, StrictStr
import pytest

class Result(BaseModel):
    model_config = ConfigDict(extra="forbid")
    count: StrictInt
    text: StrictStr

def test_nested_failed_stage_does_not_trigger_outer_retry():
    calls=[];budget=RecoveryBudget();draft=Result(count=1,text='ok')
    def outer(req): calls.append('generate');return draft
    def inner(req): calls.append('review');raise ModelError('connection',kind='connection')
    with pytest.raises(ModelError) as err:
        run_model_stage(outer,{},Result,'outer',budget=budget,check=lambda _:run_model_stage(inner,{},Result,'inner',budget=budget))
    assert err.value.failed_stage=='inner' and calls==['generate','review','review'] and budget.remaining==4

from unittest.mock import patch

def test_legacy_provider_retry_policy_unchanged():
    calls = []
    def model(payload):
        calls.append(payload)
        if len(calls) == 1:
            raise ModelError('legacy server error', kind='server_transient')
        return Result(count=1,text="ok")
    with patch('core.model_runtime.sleep') as sleep:
        assert run_model_stage(model, {}, Result, 'legacy').count == 1
    sleep.assert_not_called()
    assert len(calls) == 2
