from copy import deepcopy
import json

import pytest

from core.semantic_transport import INSTRUCTION, compact_semantic_payload
from extraction.structured_contracts import AccuracyVerdict
from providers.gpt.request_transport import (
    LEDGER_COLUMNS, LEDGER_FORMAT, compact_accuracy_ledger, expand_accuracy_ledger,
    prepare_request_data,
)
from providers.gpt.runtime import GPTRuntime, GPTSettings
from tests.test_gpt_runtime import Client, response
from tests.test_semantic_transport import fixture


def accuracy_request():
    source = fixture()
    return {**source, 'review_phase': 'accuracy', 'coverage_ledger': [
        {'fact_id': f'S{index:04d}-F01', 'source_ref': index,
         'description': f'사실 {index} <태그>&😀', 'disposition': 'represented' if index % 2 else 'unresolved',
         'targets': [{'path': 'policies.eligibility_and_permissions', 'item': None}] if index % 2 else [],
         'issue_ids': [] if index % 2 else [f'SI-{index}']}
        for index in range(80)
    ]}


def test_accuracy_ledger_roundtrips_across_shared_value_transport():
    payload = accuracy_request()
    before = deepcopy(payload)
    normal_data, normal_task = prepare_request_data(payload, 'task', 'AccuracyVerdict', review=True)
    wire = json.loads(normal_data)
    assert wire['transport_format'] == LEDGER_FORMAT
    assert wire['payload']['coverage_ledger']['columns'] == list(LEDGER_COLUMNS)
    assert wire['shared_values']
    assert expand_accuracy_ledger(wire) == before == payload
    assert LEDGER_FORMAT in normal_task
    assert '<태그>' not in normal_data


@pytest.mark.parametrize('case', ['extra_key', 'small', 'recovery', 'partial_retry', 'other_phase'])
def test_accuracy_table_falls_back_to_existing_wire(case):
    payload = accuracy_request()
    if case == 'extra_key':
        payload['coverage_ledger'][0]['future_field'] = None
    elif case == 'small':
        payload['coverage_ledger'] = payload['coverage_ledger'][:1]
    elif case == 'recovery':
        payload['recovery_feedback'] = {'kind': 'connection'}
    elif case == 'partial_retry':
        payload['retry_field_indices'] = [2, 3]
    else:
        payload['review_phase'] = 'recheck'
    wire = compact_semantic_payload(payload, 'AccuracyVerdict', review=True)
    actual, instruction = compact_accuracy_ledger(payload, wire, INSTRUCTION)
    assert actual is wire and instruction == INSTRUCTION


def test_sdk_requests_preserve_review_schema_and_log_actual_transport_bytes():
    payload = accuracy_request()
    expected = AccuracyVerdict(valid=True, issues=[], missing_checks=[])
    client = Client(response(expected.model_dump_json()))
    runtime = GPTRuntime(GPTSettings('gpt-6-luna'), client=client)
    events = []
    result = runtime.request(payload, 'system', 'task', AccuracyVerdict, review=True,
                             trace=lambda name, data: events.append((name, data)))
    call = client.calls[0]
    sent = call['input'][1]['content'].split('\n', 1)[1].rsplit('\n', 1)[0]
    assert result == expected and call['model'] == 'gpt-6-luna'
    assert expand_accuracy_ledger(json.loads(sent)) == payload
    diagnostic = next(data for name, data in events if name == 'semantic_input_transport')
    assert diagnostic['wire_utf8_bytes'] == len(sent.encode('utf-8'))
    assert diagnostic['wire_utf8_bytes'] + diagnostic['instruction_utf8_bytes'] < diagnostic['original_utf8_bytes']
