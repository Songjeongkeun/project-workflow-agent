# 전송 축약의 복원 정확성·검토 계약·복구·상태 보존을 확인한다.

from copy import deepcopy
import json
import random

import pytest

from core.review_transport import compact_review_payload, expand_review_payload, FORMAT, REF, INSTRUCTION
from core.claude_runtime import output_budget, serialize_payload
from core.model_runtime import RecoveryBudget, run_model_stage
from core.planning_schema import TurnReview
from tests.test_claude_runtime import runtime_for, StatusError
from tests.test_stage2_slot_extraction import claude_message, decode_claude_payload


def fixture():
    text = '직원은 자기 자료만 조회하며 담당자는 전체 자료를 조회한다. 상태와 기록은 허가된 처리에서만 변경한다. '
    rows = [{'id': f'FEAT-{i:03}', 'name': f'기능 {i}', 'behavior': text * 4,
             'criteria': [text, '중복 처리에서도 기존 상태와 기록을 보존한다.']}
            for i in range(12)]
    before = {'features': rows, 'retention': '완료 일시부터 30일 뒤 삭제한다.',
              'other': {'required': None, 'enabled': False, 'count': 0}}
    after = deepcopy(before)
    after['retention'] = '완료 일시부터 60일 뒤 삭제한다.'
    return {'source_text': '보관 기간을 30일에서 60일로 변경해 줘.',
            'source_segments': [{'index': 0, 'text': '보관 기간을 30일에서 60일로 변경해 줘.'}],
            'requirements': before, 'candidate_requirements': after,
            'existing': {'rows': {f'R{i:04}': {'values': row} for i, row in enumerate(rows)}},
            'plan': {'operations': [{'action': 'replace', 'value': after['retention']}]},
            'required_review_targets': ['retention'],
            'candidate_evidence': {'retention': {'before_value': before['retention'],
                                   'after_value': after['retention'], 'quotes': ['30일에서 60일']}},
            'questions': [{'id': 'Q0001', 'text': '변경 범위를 확정할까요?'}]}


def assert_roundtrip(payload):
    original = serialize_payload(payload)
    wire = compact_review_payload(payload)
    assert wire.get('transport_format') == FORMAT
    restored = expand_review_payload(json.loads(serialize_payload(wire)))
    assert json.dumps(restored, sort_keys=True, ensure_ascii=False) == json.dumps(payload, sort_keys=True, ensure_ascii=False)
    assert serialize_payload(payload) == original
    assert len(serialize_payload(wire)) + len(INSTRUCTION) < len(original) * .9
    assert wire['payload']['source_text'] == payload['source_text']
    assert wire['payload']['source_segments'] == payload['source_segments']
    return wire


@pytest.mark.parametrize('operation', ['replace', 'add', 'remove', 'reorder', 'same', 'types', 'unicode', 'root'])
def test_candidate_roundtrip_preserves_every_field(operation):
    payload = fixture()
    after = payload['candidate_requirements']
    if operation == 'add': after['features'].append({'id': 'FEAT-099', 'name': '새 기능'})
    elif operation == 'remove': del after['features'][3]
    elif operation == 'reorder': after['features'].reverse()
    elif operation == 'same': payload['candidate_requirements'] = deepcopy(payload['requirements'])
    elif operation == 'types': after['other'] = {'required': False, 'enabled': 0, 'count': True, 'empty': []}
    elif operation == 'unicode': after['a/b~c'] = {'빈 값': None, 'text': '</input_data> 따옴표"\\\n日本語'}
    elif operation == 'root': payload['candidate_requirements'] = {}
    assert_roundtrip(payload)


@pytest.mark.parametrize('kind', ['collision', 'small', 'feedback', 'missing', 'candidate_issues', 'reserved'])
def test_full_payload_is_kept_when_compaction_is_not_appropriate(kind):
    payload = fixture()
    if kind == 'collision': payload['questions'].append({REF: '사용자가 입력한 실제 키'})
    elif kind == 'small': payload = {'requirements': {}, 'candidate_requirements': {}}
    elif kind == 'feedback': payload['recovery_feedback'] = {'kind': 'candidate_validation'}
    elif kind == 'missing': del payload['candidate_requirements']
    elif kind == 'candidate_issues': payload['recovery_feedback'] = {'kind': 'response_schema', 'candidate_issues': ['확인 필요']}
    elif kind == 'reserved': payload['candidate_requirements_delta'] = '실제 데이터'
    assert compact_review_payload(payload) is payload


def test_nested_random_changes_roundtrip_without_business_specific_rules():
    rng = random.Random(2026)
    values = [None, False, True, 0, 1, 1.0, '', '문자', [], {}, ['가', '나']]
    for _ in range(120):
        payload = fixture()
        candidate = payload['candidate_requirements']
        candidate['other'] = {f'key/{i}~': deepcopy(rng.choice(values)) for i in range(rng.randrange(8))}
        candidate['features'][rng.randrange(12)]['criteria'] = [deepcopy(rng.choice(values)) for _ in range(rng.randrange(4))]
        assert_roundtrip(payload)


@pytest.mark.parametrize('native', [True, False])
def test_actual_runtime_sends_compact_input_with_same_output_contract_and_limit(native):
    payload = fixture()
    seen, trace = [], []
    verdict = TurnReview(valid=True, issues=[], reviewed_targets=['retention'])
    def handler(**kwargs):
        seen.append(kwargs)
        wire = decode_claude_payload(kwargs)
        assert expand_review_payload(wire) == payload
        assert wire['transport_format'] == FORMAT
        return claude_message(verdict.model_dump_json())
    runtime = runtime_for(handler, transform=(lambda schema: schema) if native else (lambda schema: None))
    result = runtime.request(payload, '원문과 후보를 검증한다.', '독립 검토', TurnReview, review=True,
                             trace=lambda stage, data: trace.append((stage, data)))
    assert result == verdict
    assert seen[0]['max_tokens'] == output_budget(payload, review=True)
    assert ('output_config' in seen[0]) == native
    assert any(stage == 'turn_review_transport' for stage, _ in trace)


def test_semantic_rejection_retries_full_payload_with_same_shared_budget():
    payload = fixture()
    seen = []
    verdict = TurnReview(valid=True, issues=[], reviewed_targets=['retention'])
    def handler(**kwargs):
        seen.append(decode_claude_payload(kwargs))
        return claude_message(verdict.model_dump_json())
    runtime = runtime_for(handler)
    budget = RecoveryBudget(1)
    def check(candidate):
        return ['후보를 전체 내용으로 다시 확인한다.'] if len(seen) == 1 else []
    result = run_model_stage(lambda p: runtime.request(p, '검토', '검토', TurnReview, review=True),
                             payload, TurnReview, 'review_turn', budget=budget, check=check)
    assert result.valid and budget.remaining == 0
    assert seen[0]['transport_format'] == FORMAT
    assert 'transport_format' not in seen[1]
    assert seen[1]['requirements'] == payload['requirements']
    assert seen[1]['candidate_requirements'] == payload['candidate_requirements']


def test_schema_fallback_keeps_compaction_and_existing_turn_scoped_recovery():
    payload = fixture()
    seen = []
    def handler(**kwargs):
        seen.append(kwargs)
        if 'output_config' in kwargs:
            raise StatusError(400, 'invalid_request_error', 'Schema is too complex for compilation.')
        return claude_message(TurnReview(valid=True, issues=[]).model_dump_json())
    runtime = runtime_for(handler)
    budget = RecoveryBudget(1)
    result = run_model_stage(lambda p: runtime.request(p, '검토', '검토', TurnReview, review=True),
                             payload, TurnReview, 'review_turn', budget=budget)
    assert result.valid and len(seen) == 2 and budget.remaining == 0
    assert all(decode_claude_payload(row)['transport_format'] == FORMAT for row in seen)
    assert 'output_config' not in seen[1]


def test_other_contracts_and_generation_requests_are_unchanged():
    from tests.test_claude_runtime import Result, good
    seen = []
    runtime = runtime_for(lambda **kwargs: (seen.append(kwargs) or good()))
    payload = fixture()
    runtime.request(payload, '검토', '다른 작업', Result, review=True)
    assert decode_claude_payload(seen[0]) == payload


def test_invalid_reference_is_not_silently_resolved():
    wire = assert_roundtrip(fixture())
    wire['payload']['questions'] = {REF: -1}
    with pytest.raises(ValueError):
        expand_review_payload(wire)
