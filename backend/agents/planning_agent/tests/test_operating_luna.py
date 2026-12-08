"""Production selection and established experiment paths, with no paid calls."""
import os
import subprocess
import sys
from pathlib import Path

import pytest

from core.model_runtime import ModelError, RecoveryBudget, run_model_stage
from core.planning_schema import ProjectState, Template
from experiment import ExperimentPlanningProcessor
from main import Project, main, parse_args
from planning_agent import PlanningProcessor, build_processor
from providers.factory import create_extractor
from providers.gpt.runtime import DEFAULT_MODEL
from storage.initial_resume import ResumeError
from tests.test_gpt_recovery import api_error
from tests.test_gpt_runtime import Client, Result, response
from tests.test_initial_registration import filled, upload

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def template():
    return Template(ROOT / 'templates' / 'planning-template.json')


@pytest.mark.parametrize('provider', ['claude', 'gemini', 'unknown', 'gpt'])
def test_operating_builders_ignore_provider_and_model_environment(template, monkeypatch, provider):
    monkeypatch.setenv('LLM_PROVIDER', provider)
    monkeypatch.setenv('GPT_MODEL', 'gpt-6-sol')
    monkeypatch.setenv('GPT_REASONING_EFFORT', 'low')
    monkeypatch.setenv('GPT_SCHEMA_MODE', 'guided')
    builders = (create_extractor, lambda: build_processor(template).model,
                lambda: PlanningProcessor(template).model,
                lambda: build_processor(template, provider='openai').model)
    for build in builders:
        settings = build().runtime.settings
        assert settings.select() == settings.select(review=True) == DEFAULT_MODEL
        assert (settings.reasoning_effort, settings.schema_mode) == ('low', 'guided')


@pytest.mark.parametrize('provider', ['anthropic', 'gemini', 'unknown'])
def test_explicit_operating_provider_is_rejected_before_creation(template, provider):
    with pytest.raises(SystemExit) as error:
        parse_args(['--provider', provider])
    assert error.value.code == 2
    with pytest.raises(ModelError, match='experiment.py'):
        build_processor(template, provider=provider)


def test_operating_cli_first_file_builds_luna_with_limits_without_selection(tmp_path, monkeypatch):
    import main as cli
    from tests.test_initial_registration import filled

    monkeypatch.setenv('LLM_PROVIDER', 'gemini')
    monkeypatch.setenv('GPT_MODEL', 'gpt-6-sol')
    seen = []

    class ProjectRecorder:
        def __init__(self, root, name, template, processor, *, diagnostics):
            assert name == 'LUNA' and diagnostics
            assert processor.model.runtime.settings.select() == DEFAULT_MODEL
            assert processor.model.runtime.usage_guard.snapshot()['max_http_attempts'] == 5
            self.last_diagnostic = None

        def chat(self, source):
            assert source.name == 'formal.txt'
            seen.append(source.text)
            return {'message': 'recorded'}

        def read(self):
            return ProjectState(initial_input_status='accepted')

    monkeypatch.setattr(cli, 'Project', ProjectRecorder)
    monkeypatch.setattr(cli, 'load_dotenv', lambda *_: None)
    source = tmp_path / 'formal.txt'
    source.write_text(filled(), encoding='utf-8')
    assert main(['--project', 'LUNA', '--data-dir', str(tmp_path), '--file', str(source),
                 '--chat', '--diagnostics', '--once', '--gpt-max-http-attempts', '5']) == 0
    assert len(seen) == 1


def test_luna_remains_on_wire_through_generation_review_and_transport_retry(template, monkeypatch):
    monkeypatch.setenv('GPT_MODEL', 'gpt-6-sol')
    monkeypatch.setenv('GPT_SCHEMA_MODE', 'auto')
    monkeypatch.delenv('GPT_REASONING_EFFORT', raising=False)
    monkeypatch.setattr('core.model_runtime.sleep', lambda _: None)
    extractor = build_processor(template).model
    client = Client(api_error(503), response(), api_error(400, code='invalid_json_schema'), response())
    monkeypatch.setattr('providers.gpt.runtime._new_client', lambda: client)
    events = []
    for stage, review in [('structured_extract', False), ('structured_review_accuracy', True)]:
        def call(payload):
            return extractor.runtime.request(payload, 'system', 'task', Result, review=review,
                                             trace=lambda key, data: events.append((key, data)))
        assert run_model_stage(call, {'source_text': '예문'}, Result, stage,
                               budget=RecoveryBudget()).value == 1
    assert [call['model'] for call in client.calls] == [DEFAULT_MODEL] * 4
    assert [call['text']['format']['type'] for call in client.calls] == ['json_schema'] * 3 + ['json_object']
    assert {data['model'] for key, data in events if key == 'gpt_request'} == {DEFAULT_MODEL}
    assert {data['role'] for key, data in events if key == 'gpt_request'} == {'generate', 'review'}


def test_production_restart_uses_luna_and_blocks_other_model_checkpoint(tmp_path, template, monkeypatch):
    monkeypatch.setenv('GPT_MODEL', 'gpt-6-sol')
    experiment = Project(tmp_path, 'RESUME', template, ExperimentPlanningProcessor(template, provider='gpt'))
    experiment.register_initial_document(upload(tmp_path, filled()))
    state = experiment.read()
    checkpoint = experiment._open_initial_resume(state, experiment._registered_document(state))
    assert checkpoint.record.identity['model'] == 'gpt-6-sol'
    before = experiment.initial_resume_path.read_bytes()
    monkeypatch.setenv('LLM_PROVIDER', 'gemini')

    def no_client():
        pytest.fail('incompatible checkpoint must not initiate a request')

    monkeypatch.setattr('providers.gpt.runtime._new_client', no_client)
    project = Project(tmp_path, 'RESUME', template, build_processor(template))
    assert project.read() == state
    assert project.processor.model.runtime.settings.select() == DEFAULT_MODEL
    with pytest.raises(ResumeError, match='기존 분석을 안전하게 재개'):
        project._open_initial_resume(state, project._registered_document(state))
    assert project.initial_resume_path.read_bytes() == before


def test_operating_factory_defers_other_models_and_sdk_initialization():
    script = '''
import sys
from planning_agent import PlanningProcessor
from core.planning_schema import Template
from pathlib import Path
p = PlanningProcessor(Template(Path("templates/planning-template.json")))
assert p.model.runtime.settings.select() == "gpt-6-luna"
assert not any(m in sys.modules for m in ("providers.claude.adapter", "providers.gemini.adapter",
                                          "anthropic", "google.genai", "openai"))
'''
    env = {**os.environ, 'LLM_PROVIDER': 'claude', 'GPT_MODEL': 'gpt-6-sol'}
    subprocess.run([sys.executable, '-c', script], cwd=ROOT, env=env, check=True, timeout=20)
