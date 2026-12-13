# 실제 SDK 호출 없이 GPT 전용 실행 경계를 검사한다.
import importlib.util
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch
import pytest
from core.model_runtime import ModelError
from core.planning_schema import Extraction, Template
from planning_agent import build_processor
from providers.factory import create_extractor
from providers.gpt.adapter import GPTExtractor
from providers.gpt.runtime import GPTSettings
from main import parse_args
ROOT = Path(__file__).resolve().parents[1]

@pytest.mark.parametrize('alias', [None, 'gpt', 'openai', ' GPT '])
def test_gpt_factory_aliases_default_luna(alias):
    with patch.dict(os.environ, {}, clear=True):
        adapter = create_extractor(alias)
        assert isinstance(adapter, GPTExtractor)
        assert adapter.runtime.settings == GPTSettings()

@pytest.mark.parametrize('alias', ['claude','anthropic','gemini','google','unknown',''])
def test_removed_provider_is_rejected(alias):
    with pytest.raises(ModelError): create_extractor(alias)
    with pytest.raises(SystemExit): parse_args(['--provider',alias])

@pytest.mark.parametrize('old', ['claude','gemini','unknown'])
def test_old_environment_cannot_select_retired_provider(old):
    with patch.dict(os.environ, {'LLM_PROVIDER':old,'GPT_MODEL':'gpt-6-sol'}, clear=True):
        assert create_extractor().runtime.settings == GPTSettings('gpt-6-sol')


def test_callback_does_not_create_provider():
    callback = lambda _: Extraction(operations=[])
    with patch('planning_agent.create_extractor', side_effect=AssertionError('unexpected provider')):
        assert build_processor(Template(ROOT/'templates/planning-template.json'), callback).model is callback


def test_retired_modules_absent_and_sdk_lazy():
    script = """import sys, importlib.util
from providers.factory import create_extractor
create_extractor().runtime
for name in ('providers.claude','providers.gemini','core.claude_runtime'):
    assert importlib.util.find_spec(name) is None, name
assert not any(x in sys.modules for x in ('anthropic','google.genai','openai'))
"""
    subprocess.run([sys.executable,'-c',script],cwd=ROOT,check=True,timeout=20)


def test_managed_gpt_keeps_audits_and_diagnostic_scope():
    template=Template(ROOT/'templates/planning-template.json')
    model=create_extractor()
    with patch('planning_agent.create_extractor', return_value=model):
        processor=build_processor(template)
        assert processor.model is model
        assert processor.require_semantic_audits and processor.require_quality_audits
        assert processor.use_structured_initial and processor.use_simple_questions
        trace=lambda *_:None
        with processor.model_diagnostics(trace):
            assert model._usage_trace is trace
        assert model._usage_trace is None
        with pytest.raises(ValueError, match='의미 검토 계약'):
            build_processor(template,require_semantic_audits=False)
        with pytest.raises(ValueError, match='필드·질문 검토 계약'):
            build_processor(template,require_quality_audits=False)


def test_gpt_adapter_preserves_exact_common_request_and_advisory_transport():
    from types import SimpleNamespace
    from planning_agent import system_prompt
    from core.planning_schema import AdvisoryDraft
    model=create_extractor()
    calls=[];marker=object()
    model.runtime=SimpleNamespace(request=lambda *args, **kwargs: (calls.append((args,kwargs)) or marker))
    trace=lambda *_:None;model._usage_trace=trace
    payload={'source_text':'예약을 신청한다.'}
    assert model.request(payload,'task',Extraction,review=True) is marker
    assert model.request(payload,'proposal',AdvisoryDraft) is marker
    assert calls==[((payload,system_prompt(),'task',Extraction),{'review':True,'trace':trace}),((payload,system_prompt(),'proposal',AdvisoryDraft),{'review':False,'trace':trace})]
