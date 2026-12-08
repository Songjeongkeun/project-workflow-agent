"""Exercise production Gemini selection, transport, and shared receipt validation."""
import json
from pathlib import Path

import pytest

from core.planning_logic import review_segments
from core.model_runtime import ModelError
from core.semantic_transport import SOURCE_FORMAT, expand_recheck_source
from extraction.completion_coverage import features, receipt_errors
from extraction.structured_contracts import RecheckVerdict
from providers.factory import create_experiment_extractor
from providers.gemini.runtime import GeminiRuntime
from tests.test_completion_reference_transport import compact, payload
from tests.test_gemini_runtime import Client, response
from tests.test_gpt_recheck_source_transport import source_request
from tests.test_scoped_gpt_correction_contract import CRITERIA, PERMISSION, REMOVE, payload as correction_payload, valid_response


@pytest.fixture(params=['gemini-3.8-flash', 'gemini-3.5-flash-lite', 'gemini-4-hydrogen'])
def model(request, monkeypatch):
    monkeypatch.setenv('GEMINI_MODEL', request.param)
    return create_experiment_extractor('gemini')


def attach_client(model, value):
    settings = model.runtime.settings
    client = Client(response(json.dumps(value, ensure_ascii=False)))
    model.runtime = GeminiRuntime(settings, client=client)
    return client


@pytest.mark.parametrize('unauthorized', [False, True])
def test_requested_models_use_independent_correction_and_review(model, correction_payload, unauthorized):
    assert model.runtime.settings.model == model.runtime.settings.review_model
    assert model.supports_independent_semantic_recovery
    assert model.supports_separate_review_recovery
    assert model.supports_scoped_completion_classification
    assert model.supports_explicit_form_links

    raw = valid_response()
    if unauthorized:
        raw['upsert']['rows'][0]['key'] = 'unknown'
    client = attach_client(model, raw)
    if unauthorized:
        with pytest.raises(ModelError) as error:
            model.structured_correct(correction_payload)
        assert error.value.kind == 'response_schema'
    else:
        result = model.structured_correct(correction_payload)
        assert {(f.path, f.local_key) for f in result.upsert} == {
            (PERMISSION, None), (CRITERIA, 'request'), (CRITERIA, 'approve')}
        assert [(r.path, r.local_key) for r in result.remove] == [(REMOVE, 'code')]
        assert all(field.quotes for field in result.upsert)
    assert len(client.calls) == 1


def test_gemini_recheck_transmits_exact_source_once(model):
    request = source_request()
    raw = {'valid': True, 'issues': [], 'issue_checks': [], 'change_checks': []}
    client = attach_client(model, raw)
    assert model.structured_review(request) == RecheckVerdict.model_validate(raw)
    call, = client.calls
    wire = json.loads(call['contents'].split('\n', 1)[1].rsplit('\n', 1)[0])
    assert wire['transport_format'] == SOURCE_FORMAT
    assert expand_recheck_source(wire) == request
    assert call['model'] == model.runtime.settings.model


@pytest.mark.parametrize('bad_index', [False, True])
def test_completion_references_still_require_exact_bindings(model, bad_index):
    fixture = Path(__file__).parent / 'fixtures' / 'gpt_scoped01_source_receipt_replay.json'
    data = json.loads(fixture.read_text(encoding='utf-8'))
    request = payload(data)
    raw = compact(data['rejected_reviews'][0])
    if bad_index:
        raw['checks'][0]['bindings'][0]['criterion_index'] = 999
    client = attach_client(model, raw)
    verdict = model.review_completion_coverage(request)
    errors = receipt_errors(verdict, request['source_conditions'], review_segments(request['source_text']),
                            features(request['candidate_requirements']))
    if bad_index:
        assert 'completion_coverage_invalid_criterion_binding' in errors
    else:
        assert not errors
    assert len(client.calls) == 1
