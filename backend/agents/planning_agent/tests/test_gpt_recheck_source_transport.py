"""Exact source reconstruction and the GPT recheck request boundary."""

from copy import deepcopy
import json
from pathlib import Path

import pytest

from core.planning_logic import review_segments
from core.semantic_transport import (
    INSTRUCTION, SOURCE_FORMAT, compact_recheck_source, compact_semantic_payload,
    expand_recheck_source,
)
from extraction.structured_contracts import RecheckVerdict
from providers.gpt.runtime import GPTRuntime, GPTSettings
from tests.test_gpt_runtime import Client, response
from tests.test_semantic_transport import fixture

ROOT = Path(__file__).resolve().parent


def source_request():
    payload = fixture()
    source = json.loads((ROOT / 'fixtures/gpt_final08_explicit_links.json').read_text(encoding='utf-8'))['source']
    source = '\t' + source.replace('\n', '\r\n') + '\r\n\t중복 문장.  중복 문장.  <태그>&😀\r\n '
    segments = [{'index': i, 'text': s} for i, s in enumerate(review_segments(source))]
    return {**payload, 'review_phase': 'recheck', 'source_text': source, 'source_segments': segments,
            'source_segment_ids': [s['index'] for s in segments]}


def compact(payload):
    old = compact_semantic_payload(payload, 'RecheckVerdict', review=True)
    return old, compact_recheck_source(payload, old, INSTRUCTION)


def test_real_source_roundtrips_with_exact_indices_whitespace_and_other_fields():
    payload = source_request()
    before = deepcopy(payload)
    old, (wire, task) = compact(payload)
    assert wire['transport_format'] == SOURCE_FORMAT and wire['shared_values']
    assert expand_recheck_source(wire) == before == payload
    assert 'source_text' not in wire['payload']
    assert len(json.dumps(wire, ensure_ascii=False) + task) < len(json.dumps(old, ensure_ascii=False) + INSTRUCTION)


@pytest.mark.parametrize('fault', ['incomplete', 'renumbered', 'different_text', 'different_phase',
                                  'small', 'recovery'])
def test_ambiguous_or_unprofitable_source_keeps_existing_transport(fault):
    payload = source_request()
    if fault == 'incomplete':
        payload['source_segments'].pop(5)
    elif fault == 'renumbered':
        payload['source_segments'][4]['index'] = 99
    elif fault == 'different_text':
        payload['source_segments'][2]['text'] += ' 수정'
    elif fault == 'different_phase':
        payload['review_phase'] = 'accuracy'
    elif fault == 'small':
        payload.update(source_text='한 줄.', source_segments=[{'index': 0, 'text': '한 줄.'}])
    else:
        payload['recovery_feedback'] = {'kind': 'candidate_validation'}
    old, (wire, instruction) = compact(payload)
    assert wire is old and instruction == INSTRUCTION


def test_gpt_runtime_sends_compacted_recheck_and_validates_same_response():
    payload = source_request()
    verdict = RecheckVerdict(valid=True, issues=[], issue_checks=[], change_checks=[])
    client = Client(response(verdict.model_dump_json()))
    events = []
    runtime = GPTRuntime(GPTSettings('gpt-6-luna'), client=client)
    actual = runtime.request(payload, 'system', 'task', RecheckVerdict, review=True,
                             trace=lambda event, data: events.append((event, data)))
    assert actual == verdict
    wire = json.loads(client.calls[0]['input'][1]['content'].split('\n', 1)[1].rsplit('\n', 1)[0])
    assert wire['transport_format'] == SOURCE_FORMAT
    assert expand_recheck_source(wire) == payload
    assert any(event == 'semantic_input_transport' and data['format'] == SOURCE_FORMAT for event, data in events)
