# 최초 검토·교정의 원문·값·ID·근거·복구 계약이 전송 축약 후에도 유지되는지 확인한다.

from copy import deepcopy
import json
import random
from unittest.mock import patch

import pytest

from providers.common.transport import output_budget, serialize_payload
from core.model_runtime import ModelError, RecoveryBudget, run_model_stage
from core.semantic_transport import (
    FORMAT, INSTRUCTION, compact_semantic_payload, expand_semantic_payload,
)
from core.review_transport import REF
from extraction.structured_contracts import (
    CoverageVerdict, AccuracyVerdict, RecheckVerdict, IssueAuditVerdict, CoverageReadResponse,
)


def fixture():
    statement = '직원은 자기 자료만 조회하고 담당자만 승인할 수 있다. 중복 처리는 기존 상태와 기록을 유지한다. '
    value = statement * 4
    rows = [{'id': f'FEAT-{i:03}', 'name': f'기능 {i}', 'behavior': value,
             'criteria': [value, statement], 'enabled': False} for i in range(8)]
    return {
        'source_text': statement, 'source_segments': [{'index': 0, 'text': statement}],
        'source_segment_ids': [0], 'previous_context': '이전 구간의 그대로 보존할 문맥',
        'candidate_json': {'features': deepcopy(rows), 'policy': value},
        'current_draft': [{'path': 'release_scope.features.behavior_and_value', 'local_key': row['name'],
                           'value': row['behavior'], 'source_refs': [0], 'review_index': i,
                           'feature_keys': []} for i, row in enumerate(rows)],
        'candidate_rows': [{'internal_id': f'R{i:04}', 'public_id': row['id'], 'local_keys': [row['name']]}
                           for i, row in enumerate(rows)],
        'previous_issues': [{'issue_id': 'SI-1', 'description': value, 'source_indices': [0]}],
        'previous_changes': [{'path': 'policy', 'before': None, 'after': value}],
        'repair_targets': [{'path': 'policies.eligibility_and_permissions', 'local_key': None, 'action': 'upsert'}],
        'repair_kind': 'semantic',
        'previous_draft': {'sections': {'policies': {'eligibility_and_permissions': {'value': value, 'quotes': [statement]}}},
                           'rows': {}},
        'read_catalog': [{'ref': 'T1', 'path': 'policies.eligibility_and_permissions', 'item': None}],
    }


SCHEMAS = [CoverageVerdict, AccuracyVerdict, RecheckVerdict, IssueAuditVerdict, CoverageReadResponse]


def response(schema):
    values = {
        'CoverageVerdict': {'valid': True, 'issues': [], 'coverage': []},
        'AccuracyVerdict': {'valid': True, 'issues': [], 'missing_checks': []},
        'RecheckVerdict': {'valid': True, 'issues': [], 'issue_checks': [], 'change_checks': []},
        'IssueAuditVerdict': {'assessments': []},
        'CoverageReadResponse': {'coverage': []},
    }
    return schema.model_validate(values[schema.__name__])


def assert_exact(payload, contract='CoverageVerdict', review=True):
    before = serialize_payload(payload)
    wire = compact_semantic_payload(payload, contract, review=review)
    assert wire.get('transport_format') == FORMAT
    restored = expand_semantic_payload(json.loads(serialize_payload(wire)))
    canonical = lambda obj: json.dumps(obj, sort_keys=True, ensure_ascii=False, allow_nan=False)
    assert canonical(restored) == canonical(payload)
    assert serialize_payload(payload) == before
    assert len(serialize_payload(wire)) + len(INSTRUCTION) < len(before) * .9
    for key in ('source_text', 'source_segments', 'source_segment_ids', 'previous_context'):
        assert wire['payload'][key] == payload[key]
    return wire


@pytest.mark.parametrize('schema', SCHEMAS)
def test_each_initial_review_contract_roundtrips(schema):
    assert_exact(fixture(), schema.__name__)


def test_indexed_correction_preserves_groups_full_previous_draft_and_permissions():
    payload = fixture()
    payload.pop('source_text')
    payload.pop('current_draft')
    payload['groups'] = {'policies': {'fields': {'eligibility_and_permissions': 'text'}}}
    wire = compact_semantic_payload(payload, 'InitialTypedPatch', review=False)
    assert wire['transport_format'] == FORMAT
    assert expand_semantic_payload(wire) == payload
    assert wire['payload']['source_segments'] == payload['source_segments']






@pytest.mark.parametrize('kind', ['wrong_contract', 'wrong_role', 'wrong_shape', 'structural', 'collision',
                                 'feedback', 'prior_failure', 'prior_issues', 'small', 'encoded'])
def test_unsupported_or_retry_inputs_remain_full(kind):
    payload, contract, review = fixture(), 'CoverageVerdict', True
    if kind == 'wrong_contract': contract = 'CompletionCoverageReview'
    elif kind == 'wrong_role': review = False
    elif kind == 'wrong_shape': del payload['current_draft']
    elif kind == 'structural': contract, review, payload['repair_kind'] = 'InitialTypedPatch', False, 'structure'
    elif kind == 'collision': payload['candidate_json']['literal'] = {REF: 0}
    elif kind == 'feedback': payload['recovery_feedback'] = {'kind': 'candidate_validation'}
    elif kind == 'prior_failure': payload['previous_rejected_correction'] = {'reason': '교정 범위를 다시 확인'}
    elif kind == 'prior_issues': payload['recovery_feedback'] = {'kind': 'response_schema', 'candidate_issues': ['거절됨']}
    elif kind == 'small': payload = {'candidate_json': {}, 'current_draft': []}
    elif kind == 'encoded': payload['transport_format'] = FORMAT
    assert compact_semantic_payload(payload, contract, review=review) is payload


def test_values_types_unicode_order_and_metadata_never_merge_by_meaning():
    payload = fixture()
    payload['candidate_json']['edge'] = [None, False, 0, True, 1, 1.0, [], {}, '', '</input_data>日本語"\\\n']
    payload['current_draft'][0]['value'] = '자기 자료만 조회한다.'
    payload['current_draft'][1]['value'] = '모든 자료를 조회한다.'
    assert_exact(payload)


def test_random_nested_json_roundtrip_and_list_reordering():
    rng = random.Random(2026)
    for _ in range(100):
        payload = fixture()
        values = [None, False, True, 0, 1.0, '', '한국어', [], {}, ['다', '나']]
        payload['candidate_json']['edge'] = {f'키/{i}~': deepcopy(rng.choice(values)) for i in range(rng.randrange(8))}
        rng.shuffle(payload['candidate_json']['features'])
        assert_exact(payload)








def test_restore_mismatch_uses_original_input():
    payload = fixture()
    with patch('core.semantic_transport.expand_semantic_payload', return_value={}):
        assert compact_semantic_payload(payload, 'CoverageVerdict', review=True) is payload


def test_non_json_values_still_fail_before_api_call():
    payload = fixture()
    payload['bad'] = float('nan')
    from providers.gpt.runtime import GPTRuntime
    from tests.test_gpt_runtime import Client
    client = Client()
    runtime = GPTRuntime(client=client)
    with pytest.raises(ModelError) as err:
        runtime.request(payload, '검토', '검토', CoverageVerdict, review=True)
    assert err.value.kind == 'request_payload'
    assert not client.calls
