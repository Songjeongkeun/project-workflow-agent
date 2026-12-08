# 공급자 분리 후에도 공통 운영 검증과 Claude 전송 계약을 유지하는지 확인한다.
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import os
import subprocess
import sys

import pytest

from core.model_runtime import ModelError
from core.planning_schema import AdvisoryDraft, Extraction, Template
from planning_agent import ClaudeExtractor, build_processor, system_prompt
from providers.common.extractor import CommonExtractor
from providers.factory import create_experiment_extractor
from providers.settings import selected_provider
from providers.claude.runtime import ClaudeRuntime, ClaudeSettings

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize('value', ['', 'claude', 'anthropic', ' Claude '])
def test_existing_provider_names(value):
    with patch.dict(os.environ, {'LLM_PROVIDER': value}, clear=True):
        assert isinstance(create_experiment_extractor(), ClaudeExtractor)


@pytest.mark.parametrize('value', ['unknown', 'not-connected-provider'])
def test_unimplemented_provider_cannot_silently_run_claude(value):
    with pytest.raises(ModelError, match='아직 연결되지 않은'):
        create_experiment_extractor(value)


def test_explicit_provider_overrides_environment_without_api_key():
    with patch.dict(os.environ, {'LLM_PROVIDER': 'gemini'}, clear=True):
        model = create_experiment_extractor('claude')
        assert isinstance(model, ClaudeExtractor)
        assert isinstance(model.runtime, ClaudeRuntime)


def test_existing_runtime_import_is_same_module():
    from core import claude_runtime
    from providers.claude import runtime
    assert claude_runtime is runtime
    assert claude_runtime.ClaudeRuntime is runtime.ClaudeRuntime


def test_common_import_does_not_load_provider_runtime_or_sdk():
    subprocess.run([sys.executable, '-c', 'import sys; import planning_agent; '
                    'assert "providers.claude.runtime" not in sys.modules; '
                    'assert "anthropic" not in sys.modules; '
                    'assert "google.genai" not in sys.modules; '
                    'assert "openai" not in sys.modules'], cwd=ROOT, check=True, timeout=20)


def test_old_claude_settings_unchanged():
    with patch.dict(os.environ, {'ANTHROPIC_MODEL': 'claude-generator',
                               'ANTHROPIC_REVIEW_MODEL': 'claude-reviewer',
                               'ANTHROPIC_PROMPT_CACHE': 'yes'}, clear=True):
        cfg = create_experiment_extractor().runtime.settings
        assert cfg == ClaudeSettings('claude-generator', 'claude-reviewer', True)


def test_adapter_preserves_exact_request_and_advisory_transport():
    model = create_experiment_extractor('claude')
    calls = []
    marker = object()
    model.runtime = SimpleNamespace(request=lambda *a, **kw: (calls.append((a, kw)) or marker))
    trace = lambda *_: None
    model._usage_trace = trace
    payload = {'source_text': '예약을 신청한다.'}
    assert model.request(payload, 'task', Extraction, review=True) is marker
    assert model.request(payload, 'proposal', AdvisoryDraft) is marker
    assert calls == [((payload, system_prompt(), 'task', Extraction), {'review': True, 'trace': trace}),
                     ((payload, system_prompt(), 'proposal', AdvisoryDraft),
                      {'review': False, 'trace': trace, 'prefer_native': False})]


class OtherProvider(CommonExtractor):
    # 공통 인터페이스의 테스트용 실행기. 실제 타사 SDK 연동을 주장하지 않는다.
    provider_name = 'test_provider'

    @property
    def runtime(self):
        return SimpleNamespace(settings=SimpleNamespace(model='test', review_model='test'))


def test_all_managed_providers_require_existing_audits_and_diagnostics():
    template = Template(ROOT / 'templates' / 'planning-template.json')
    model = OtherProvider()
    with patch('planning_agent.create_extractor', return_value=model):
        processor = build_processor(template)
        assert processor.model is model
        assert processor.require_semantic_audits and processor.require_quality_audits
        assert processor.use_structured_initial and processor.use_simple_questions
        trace = lambda *_: None
        with processor.model_diagnostics(trace):
            assert model._usage_trace is trace
        assert model._usage_trace is None
        with pytest.raises(ValueError, match='의미 검토 계약'):
            build_processor(template, require_semantic_audits=False)
        with pytest.raises(ValueError, match='필드·질문 검토 계약'):
            build_processor(template, require_quality_audits=False)


def test_custom_callback_does_not_initialize_provider():
    template = Template(ROOT / 'templates' / 'planning-template.json')
    fn = lambda _: Extraction(operations=[])
    with patch.dict(os.environ, {'LLM_PROVIDER': 'not-implemented'}, clear=True):
        processor = build_processor(template, fn)
        assert processor.model is fn
        assert not processor.require_semantic_audits


def test_cli_provider_option_and_legacy_defaults():
    from main import parse_args
    assert parse_args([]).provider is None
    assert parse_args(['--provider', 'claude'], experimental=True).provider == 'claude'
    assert parse_args(['--provider', 'anthropic'], experimental=True).provider == 'anthropic'
