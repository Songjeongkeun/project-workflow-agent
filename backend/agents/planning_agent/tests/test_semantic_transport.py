# 최초 검토·교정의 원문·값·ID·근거·복구 계약이 전송 축약 후에도 유지되는지 확인한다.

from copy import deepcopy
import json
import random
from unittest.mock import patch

import pytest

from core.claude_runtime import output_budget, serialize_payload
from core.model_runtime import ModelError, RecoveryBudget, run_model_stage
from core.semantic_transport import (
    FORMAT, INSTRUCTION, compact_semantic_payload, expand_semantic_payload,
)
from core.review_transport import REF
from extraction.structured_contracts import (
    CoverageVerdict, AccuracyVerdict, RecheckVerdict, IssueAuditVerdict, CoverageReadResponse,
)
from tests.test_claude_runtime import runtime_for, StatusError
from tests.test_stage2_slot_extraction import claude_message, decode_claude_payload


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


@pytest.mark.parametrize('native', [True, False])
def test_actual_correction_adapter_restores_quotes_and_keeps_internal_draft(native):
    from planning_agent import ClaudeExtractor
    from extraction.structured_contracts import StructuredDraft, StructuredField
    from core.object_contract import typed_contract
    from core.planning_logic import review_segments
    payload, seen = fixture(), []
    source = payload['source_text']
    before = StructuredDraft(fields=[StructuredField(
        path='policies.eligibility_and_permissions', value=source, quotes=[source])])
    payload['previous_draft'] = before.model_dump(mode='json')
    payload['fields'] = {'policies.eligibility_and_permissions': {'type': 'text'},
                         'release_scope.features.name': {'type': 'text'}}
    payload['identities'] = {'release_scope.features': 'name'}
    _, schema = typed_contract(payload['fields'], payload['identities'], indexed=True)
    expected_wire_response = {'remove': [], 'upsert': {'sections': [
        {'section': 'policies', 'facts': [{'field': 'eligibility_and_permissions', 'value': source,
                                        'quotes': [], 'source_refs': list(range(len(review_segments(source)))),
                                        'mode': 'set'}]}], 'rows': []}}
    def handler(**kwargs):
        wire = decode_claude_payload(kwargs)
        seen.append(wire)
        assert wire['transport_format'] == FORMAT
        restored = expand_semantic_payload(wire)
        assert restored['repair_targets'] == payload['repair_targets']
        assert restored['previous_draft']['sections'][0]['facts'][0]['value'] == source
        return claude_message(schema.model_validate(expected_wire_response).model_dump_json())
    model = ClaudeExtractor()
    model.runtime = runtime_for(handler, transform=(lambda s: s) if native else (lambda s: None))
    original = deepcopy(payload)
    actual = model.structured_correct(payload)
    assert payload == original and len(seen) == 1
    assert actual.upsert[0].value == source
    assert actual.upsert[0].quotes == review_segments(source)
    assert payload['previous_draft'] == before.model_dump(mode='json')


@pytest.mark.parametrize('schema', SCHEMAS)
@pytest.mark.parametrize('native', [True, False])
def test_actual_runtime_preserves_schema_limit_and_response(schema, native):
    payload, seen, events = fixture(), [], []
    expected = response(schema)
    def handler(**kwargs):
        seen.append(kwargs)
        assert expand_semantic_payload(decode_claude_payload(kwargs)) == payload
        return claude_message(expected.model_dump_json())
    runtime = runtime_for(handler, transform=(lambda s: s) if native else (lambda s: None))
    actual = runtime.request(payload, '원문과 후보를 독립 검토한다.', '의미 검토', schema,
                             review=True, trace=lambda stage, data: events.append((stage, data)))
    assert actual == expected
    assert seen[0]['max_tokens'] == output_budget(payload, review=True)
    assert any(stage == 'semantic_input_transport' for stage, _ in events)
    # 실제 계약의 서버 호환성 판정은 기존 runtime이 계속 담당한다.
    if not native:
        assert 'output_config' not in seen[0]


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


def test_semantic_rejection_returns_to_full_input_under_existing_budget():
    payload, seen = fixture(), []
    verdict = response(CoverageVerdict)
    def handler(**kwargs):
        seen.append(decode_claude_payload(kwargs))
        return claude_message(verdict.model_dump_json())
    runtime = runtime_for(handler)
    budget = RecoveryBudget(1)
    actual = run_model_stage(lambda p: runtime.request(p, '검토', '검토', CoverageVerdict, review=True),
        payload, CoverageVerdict, 'structured_review', budget=budget,
        check=lambda v: ['전체 값으로 다시 확인'] if len(seen) == 1 else [])
    assert actual.valid and budget.remaining == 0 and len(seen) == 2
    assert seen[0]['transport_format'] == FORMAT
    assert 'transport_format' not in seen[1]
    for key, value in payload.items():
        assert seen[1][key] == value


def test_no_budget_does_not_accept_rejected_review_or_mutate_input():
    payload, seen = fixture(), []
    original = deepcopy(payload)
    runtime = runtime_for(lambda **kw: (seen.append(kw) or claude_message(response(CoverageVerdict).model_dump_json())))
    with pytest.raises(ModelError):
        run_model_stage(lambda p: runtime.request(p, '검토', '검토', CoverageVerdict, review=True),
                        payload, CoverageVerdict, 'structured_review', budget=RecoveryBudget(0),
                        check=lambda v: ['기존 권한과 모순'])
    assert len(seen) == 1 and payload == original


def test_schema_error_fallback_keeps_compaction_without_cross_turn_cache():
    payload, seen = fixture(), []
    def handler(**kwargs):
        seen.append(kwargs)
        if 'output_config' in kwargs:
            raise StatusError(400, 'invalid_request_error', 'Schema is too complex for compilation.')
        return claude_message(response(CoverageVerdict).model_dump_json())
    runtime = runtime_for(handler)
    for _ in range(2):
        result = run_model_stage(lambda p: runtime.request(p, '검토', '검토', CoverageVerdict, review=True),
            payload, CoverageVerdict, 'structured_review', budget=RecoveryBudget(1))
        assert result.valid
    assert len(seen) == 4 and all(decode_claude_payload(x)['transport_format'] == FORMAT for x in seen)
    assert 'output_config' in seen[0] and 'output_config' in seen[2]


def test_restore_mismatch_uses_original_input():
    payload = fixture()
    with patch('core.semantic_transport.expand_semantic_payload', return_value={}):
        assert compact_semantic_payload(payload, 'CoverageVerdict', review=True) is payload


def test_non_json_values_still_fail_before_api_call():
    payload = fixture()
    payload['bad'] = float('nan')
    runtime = runtime_for(lambda **kw: pytest.fail('API 호출 전 기존 직렬화 검증에서 실패해야 함'))
    with pytest.raises(ModelError) as err:
        runtime.request(payload, '검토', '검토', CoverageVerdict, review=True)
    assert err.value.kind == 'request_payload'
